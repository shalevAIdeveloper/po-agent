"""Rule (M1 PR 9b, `sec` L): an `ImagePart` is built in `app/` only where its identity is
computed or checked.

`ImagePart.content_key()` (mode, size, SHA-256 of the decoded pixels) keys replay and
`document_id`. It is computed in one place, `inputs/image.py` (`image_part`, in the parse
child), and rebuilt from the child's reply in `inputs/wire.py` after its shape is
checked. Any other construction could carry an identity that matches nothing. This test
parses app/**.py and fails on an `ImagePart(...)` call, or an alias of the class,
anywhere else.
"""

import ast
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[1]
APP = API_ROOT / "app"
ALLOWED = frozenset({"app/extraction/inputs/image.py", "app/extraction/inputs/wire.py"})


def _constructions(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Name) and func.id == "ImagePart") or (
                isinstance(func, ast.Attribute) and func.attr == "ImagePart"
            ):
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "ImagePart" and alias.asname not in (None, "ImagePart"):
                    lines.append(node.lineno)  # an alias would hide a call
    return lines


def test_image_part_is_built_only_where_its_identity_is_computed_or_checked() -> None:
    found: dict[str, list[int]] = {}
    for path in sorted(APP.rglob("*.py")):
        relative = path.relative_to(API_ROOT).as_posix()
        lines = _constructions(ast.parse(path.read_text(encoding="utf-8")))
        if lines:
            found[relative] = lines
    assert set(found) <= ALLOWED, {k: v for k, v in found.items() if k not in ALLOWED}
    assert set(found) == ALLOWED  # the rule still points at real code


def test_the_checker_sees_a_call_and_an_alias() -> None:
    assert _constructions(ast.parse("ImagePart(data=b'', media_type='image/png')")) == [1]
    assert _constructions(ast.parse("types.ImagePart(data=b'')")) == [1]
    assert _constructions(ast.parse("from app.llm.types import ImagePart as P")) == [1]
    assert _constructions(ast.parse("from app.llm.types import ImagePart")) == []
