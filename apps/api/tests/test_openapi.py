from pathlib import Path

import pytest

from app.openapi_export import openapi_schema, render

COMMITTED = Path(__file__).resolve().parents[1] / "openapi.json"


def test_committed_openapi_is_up_to_date() -> None:
    """Regenerate with: uv run python -m app.openapi_export openapi.json"""
    assert COMMITTED.read_text(encoding="utf-8") == render()


def test_export_ignores_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    # A prod-like environment with missing settings would fail Settings() validation.
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("SUPABASE_URL", "http://not-https.example")

    assert render() == COMMITTED.read_text(encoding="utf-8")


def test_protected_operations_declare_bearer_auth() -> None:
    schema = openapi_schema()

    assert "HTTPBearer" in schema["components"]["securitySchemes"]
    for path in ("/me", "/orgs", "/orgs/current", "/documents", "/documents/{document_id}"):
        for operation in schema["paths"][path].values():
            assert {"HTTPBearer": []} in operation["security"], path
    assert "security" not in schema["paths"]["/health"]["get"]


ERROR_REF = {"$ref": "#/components/schemas/ErrorResponse"}


@pytest.mark.parametrize(
    ("path", "method", "statuses"),
    [
        ("/me", "get", {"401", "503"}),
        ("/orgs", "post", {"400", "401", "409", "503"}),
        ("/orgs/current", "get", {"400", "401", "404", "503"}),
        ("/orgs/current", "patch", {"400", "401", "403", "404", "503"}),
        (
            "/documents",
            "post",
            {"400", "401", "404", "408", "409", "413", "415", "422", "429", "500", "503"},
        ),
        ("/documents", "get", {"400", "401", "404", "500", "503"}),
        ("/documents/{document_id}", "get", {"400", "401", "404", "500", "503"}),
    ],
)
def test_error_responses_are_typed(path: str, method: str, statuses: set[str]) -> None:
    responses = openapi_schema()["paths"][path][method]["responses"]

    for status in statuses:
        assert responses[status]["content"]["application/json"]["schema"] == ERROR_REF, status


def test_upload_documents_its_multipart_body_and_both_success_codes() -> None:
    operation = openapi_schema()["paths"]["/documents"]["post"]
    schema = operation["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert schema["required"] == ["file"]
    assert schema["properties"]["file"] == {"type": "string", "format": "binary"}
    for status in ("200", "201"):
        content = operation["responses"][status]["content"]["application/json"]["schema"]
        assert content == {"$ref": "#/components/schemas/DocumentUploadResponse"}


def test_document_schema_never_exposes_internal_fields() -> None:
    schemas = openapi_schema()["components"]["schemas"]
    for name in ("Document", "DocumentUploadResponse"):
        for hidden in ("sha256", "storage_path", "uploaded_by", "sender_email", "org_id"):
            assert hidden not in schemas[name]["properties"], (name, hidden)
