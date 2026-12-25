"""Only the worker reaches the secret key and the `parses` bucket (M1 PR 14 plan D2a).

ADR 0013 / P4: SUPABASE_SECRET_KEY sits on the dev worker only. The API's modules never
import the worker's storage (or anything under app.worker) and never read the setting;
`app/worker/storage.py` is the one module that does. An AST scan, so a lazy import inside
a function counts too.
"""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
# Everything outside app/worker/ counts as API side (`sec` PR 14 I-1): a new module is
# covered without editing this list. config.py (presence checks, the API's refusal) and
# secret_guard.py (the prod scan that refuses the variable) may name the setting; they
# still never import the worker or name the bucket.
API_SIDE = sorted(p for p in APP.rglob("*.py") if p.relative_to(APP).parts[0] != "worker")
SETTING_EXEMPT = frozenset({"config.py", "secret_guard.py"})
SECRET_ATTRIBUTE = "supabase_secret_key"
PARSE_BUCKET_LITERAL = "parses"


def _imports(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def test_the_scan_sees_the_api_side() -> None:
    names = {p.relative_to(APP).as_posix() for p in API_SIDE}
    assert {
        "main.py",
        "storage.py",
        "db.py",
        "middleware.py",
        "storage_errors.py",
        "messages.py",
        "api/routes/documents.py",
        "services/documents.py",
    } <= names
    assert not any(name.startswith("worker/") for name in names)


def test_the_api_side_never_imports_the_worker() -> None:
    offenders = {
        f"{path.relative_to(APP).as_posix()}: {name}"
        for path in API_SIDE
        for name in _imports(ast.parse(path.read_text("utf-8")))
        if name == "app.worker" or name.startswith("app.worker.")
    }
    assert offenders == set()


def test_the_api_side_never_reads_the_secret_key_or_names_the_parses_bucket() -> None:
    offenders: list[str] = []
    for path in API_SIDE:
        exempt = path.relative_to(APP).as_posix() in SETTING_EXEMPT
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == SECRET_ATTRIBUTE and not exempt:
                offenders.append(f"{path.name}:{node.lineno} reads {SECRET_ATTRIBUTE}")
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            # `getattr(settings, "supabase_secret_key")` counts as a read.
            names_setting = node.value.lower() == SECRET_ATTRIBUTE or (
                "SUPABASE_SECRET_KEY" in node.value
            )
            if node.value == PARSE_BUCKET_LITERAL or (names_setting and not exempt):
                offenders.append(f"{path.name}:{node.lineno} names {node.value!r}")
    assert offenders == []


def test_only_the_worker_storage_reads_the_secret_key() -> None:
    readers = sorted(
        path.relative_to(APP).as_posix()
        for path in APP.rglob("*.py")
        if any(
            isinstance(node, ast.Attribute) and node.attr == SECRET_ATTRIBUTE
            for node in ast.walk(ast.parse(path.read_text("utf-8")))
        )
    )
    # config.py's missing_worker_settings checks presence only; storage.py builds the client.
    # __main__ hands the key to WorkerStorage.create, once.
    assert set(readers) <= {"config.py", "worker/storage.py", "worker/__main__.py"}
