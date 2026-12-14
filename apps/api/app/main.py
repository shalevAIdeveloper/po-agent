import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.api.routes import health, me, orgs
from app.auth.jwt import JwksClient, KeySource
from app.config import API_REQUIRED_OUTSIDE_LOCAL, AppEnv, Settings, get_settings
from app.db import DatabaseBusyError, dispose_engine
from app.logging import configure_logging
from app.middleware import REQUEST_ID_HEADER, request_context
from app.secret_guard import enforce_no_admin_secrets
from app.services.orgs import OrgServiceError

log = structlog.get_logger(__name__)


class ApiSettingsMissingError(RuntimeError):
    """The API can't start outside local without these; carries variable names only."""

    def __init__(self, variables: tuple[str, ...]) -> None:
        self.variables = variables
        super().__init__(f"missing required API settings outside local: {', '.join(variables)}")


def require_api_settings(settings: Settings) -> None:
    """Outside APP_ENV=local, refuse to start without the API's upload settings (D8).

    Not a Settings validator: the worker shares Settings and has neither variable
    (Q-PR13-7). The error and the log line name the variables, never a value.
    """
    if settings.app_env is AppEnv.LOCAL:
        return
    missing = tuple(
        name.upper() for name in API_REQUIRED_OUTSIDE_LOCAL if getattr(settings, name) is None
    )
    if missing:
        log.error("startup.refused", variables=list(missing))
        raise ApiSettingsMissingError(missing)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    yield
    await dispose_engine()


async def handle_org_service_error(_request: Request, error: Exception) -> JSONResponse:
    if not isinstance(error, OrgServiceError):
        raise error
    return JSONResponse(status_code=error.status_code, content={"detail": error.code})


BUSY_RETRY_AFTER_SECONDS = 2


async def handle_database_busy(_request: Request, _error: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": "busy"},
        headers={"Retry-After": str(BUSY_RETRY_AFTER_SECONDS)},
    )


def create_app(settings: Settings | None = None, *, jwks: KeySource | None = None) -> FastAPI:
    # P4 (ADR 0013, Q-PR11-6): the API never holds an admin key; checked before Settings.
    enforce_no_admin_secrets(os.environ)
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    # After the secret scan (P5: the images smoke expects that refusal first).
    require_api_settings(settings)

    # Interactive docs and the schema only locally (L5); the web's types come from the
    # committed openapi.json, never from a deployed API.
    is_local = settings.app_env is AppEnv.LOCAL
    app = FastAPI(
        title="PO Agent API",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if is_local else None,
        redoc_url=None,
        openapi_url="/openapi.json" if is_local else None,
        # Behind Railway's proxy the app sees http; a trailing-slash redirect would point
        # at http:// and a script client could resend its bearer token in clear (L4, 0.5c
        # `sec`). Wrong paths get a plain 404 instead.
        redirect_slashes=False,
    )
    app.state.settings = settings
    # Tests inject a static key source; otherwise keys come from the project's JWKS.
    app.state.jwks = jwks or (JwksClient(settings.jwks_url) if settings.jwks_url else None)

    app.middleware("http")(request_context)
    if settings.web_origin:
        # Added last, so it is the outermost middleware and also covers error responses.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[settings.web_origin],
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "X-Org-Id", REQUEST_ID_HEADER],
            # Retry-After: the web backs off on 503 `busy` (A8).
            expose_headers=[REQUEST_ID_HEADER, "Retry-After"],
        )

    app.add_exception_handler(OrgServiceError, handle_org_service_error)
    app.add_exception_handler(DatabaseBusyError, handle_database_busy)
    app.include_router(health.router)
    app.include_router(me.router)
    app.include_router(orgs.router)
    return app


app = create_app()
