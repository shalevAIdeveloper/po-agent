"""Rule (M1 PR 9b, `sec` L): an `ImagePart` is built in `app/` only where its identity is
computed or checked.

`ImagePart.content_key()` (mode, size, SHA-256 of the decoded pixels) keys replay and
`document_id`. It is computed in one place, `inputs/image.py` (`image_part`, in the parse
child), and rebuilt from the child's reply in `inputs/wire.py` after its shape is
checked. Any other construction could carry an identity that matches nothing. This test
parses app/**.py and fails on an `ImagePart(...)` call, or an alias of the class,
anywhere else.

M1-SALT-WORKER (PR 9b `sec` delta L3, PR 14): it also fails, anywhere in `app/`, on the
ways to get an `ImagePart` with another identity without calling the class: a
`replace` / `dataclasses.replace` / `copy.replace` that sets an identity field (or passes
`**kwargs`), `object.__new__`, `object.__setattr__` / `setattr` naming an identity field
(or a computed name, outside `HookStatement`'s own immutability), and assigning an
identity field as an attribute.
"""

import ast
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[1]
APP = API_ROOT / "app"
ALLOWED = frozenset({"app/extraction/inputs/image.py", "app/extraction/inputs/wire.py"})
IDENTITY = frozenset({"data", "media_type", "mode", "width", "height", "pixels_sha256"})
# HookStatement's __setattr__ guard calls object.__setattr__(self, name, value) on itself.
COMPUTED_SETATTR_ALLOWED = frozenset({"app/worker/hook.py"})


def _name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return f"{_name(func.value)}.{func.attr}"
    return ""


def _bypasses(tree: ast.AST, *, computed_setattr_ok: bool = False) -> list[int]:
    """Identity changes without an `ImagePart(...)` call (M1-SALT-WORKER)."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _name(node.func)
            if name in {"replace", "dataclasses.replace", "copy.replace"}:
                if any(k.arg is None or k.arg in IDENTITY for k in node.keywords):
                    lines.append(node.lineno)
            elif name == "object.__new__":
                lines.append(node.lineno)
            elif name in {"object.__setattr__", "setattr"} and len(node.args) >= 2:
                field = node.args[1]
                if isinstance(field, ast.Constant):
                    if field.value in IDENTITY:
                        lines.append(node.lineno)
                elif not computed_setattr_ok:
                    lines.append(node.lineno)
        elif isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                # `self.data = ...` is a class setting its own field; ImagePart is frozen.
                is_self = isinstance(target, ast.Attribute) and _name(target.value) == "self"
                if isinstance(target, ast.Attribute) and target.attr in IDENTITY and not is_self:
                    lines.append(node.lineno)
    return lines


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


def test_no_image_identity_is_changed_without_construction() -> None:
    found: dict[str, list[int]] = {}
    for path in sorted(APP.rglob("*.py")):
        relative = path.relative_to(API_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        lines = _bypasses(tree, computed_setattr_ok=relative in COMPUTED_SETATTR_ALLOWED)
        if lines:
            found[relative] = lines
    assert found == {}


def test_the_bypass_checker_sees_each_pattern() -> None:
    for source in (
        "dataclasses.replace(part, pixels_sha256='0' * 64)",
        "replace(part, data=b'x')",
        "copy.replace(part, width=1)",
        "replace(part, **changes)",
        "object.__new__(ImagePart)",
        "object.__setattr__(part, 'pixels_sha256', h)",
        "object.__setattr__(part, name, h)",
        "setattr(part, 'data', b'')",
        "part.pixels_sha256 = h",
        "part.mode: str = 'RGB'",
        "part.width += 1",
    ):
        assert _bypasses(ast.parse(source)) == [1], source


def test_the_bypass_checker_leaves_other_code_alone() -> None:
    for source in (
        "replace(parsed, text=clean_text(parsed.text))",
        "dataclasses.replace(failed, calls=tuple(calls))",
        "object.__setattr__(self, 'other', 1)",
        "text.replace('a', 'b')",
        "row.number = 3",
        "self.data = bytearray()",
    ):
        assert _bypasses(ast.parse(source)) == [], source
    assert _bypasses(ast.parse("object.__setattr__(self, name, v)"), computed_setattr_ok=True) == []
