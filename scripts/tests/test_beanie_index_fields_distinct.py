"""A Beanie model's Settings.indexes declares each set of fields once.

Beanie (1.x, as pinned) merges the indexes a model declares into a dict keyed
by their fields, so of two declared indexes on the same fields only the last
is built: a partial unique index listed beside a plain one on the same field
silently costs the plain one on every fresh install. An index that has to
share another's fields is built explicitly at startup instead.

Run with:  .venv/bin/pytest scripts/tests/test_beanie_index_fields_distinct.py
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

_DIRECTIONS = {"ASCENDING": "1", "DESCENDING": "-1"}


def _direction(node: ast.expr) -> str:
    text = ast.unparse(node)
    return _DIRECTIONS.get(text.rsplit(".", 1)[-1], text)


def _fields(entry: ast.expr) -> tuple[tuple[str, str], ...] | None:
    """The (field, direction) pairs an indexes entry declares, as Beanie keys
    it; None for a form this check cannot read (a name, a call result)."""
    keys = entry.args[0] if isinstance(entry, ast.Call) and entry.args else entry
    if isinstance(keys, ast.Constant) and isinstance(keys.value, str):
        return ((keys.value, "1"),)
    if isinstance(keys, ast.List | ast.Tuple):
        pairs = []
        for item in keys.elts:
            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                pairs.append((item.value, "1"))
            elif (isinstance(item, ast.Tuple) and len(item.elts) == 2
                  and isinstance(item.elts[0], ast.Constant)):
                pairs.append((str(item.elts[0].value), _direction(item.elts[1])))
            else:
                return None
        return tuple(pairs)
    return None


def shared_fields(source: str) -> list[tuple[int, tuple[tuple[str, str], ...]]]:
    """(line, fields) for every set of fields a Settings.indexes in ``source``
    declares more than once."""
    found = []
    for cls in ast.walk(ast.parse(source)):
        if not (isinstance(cls, ast.ClassDef) and cls.name == "Settings"):
            continue
        for stmt in cls.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                names, value = [stmt.target.id], stmt.value
            elif isinstance(stmt, ast.Assign):
                names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
                value = stmt.value
            else:
                continue
            if "indexes" not in names or not isinstance(value, ast.List):
                continue
            seen: set[tuple[tuple[str, str], ...]] = set()
            for entry in value.elts:
                fields = _fields(entry)
                if fields is None:
                    continue
                if fields in seen:
                    found.append((entry.lineno, fields))
                seen.add(fields)
    return found


def test_the_check_catches_two_indexes_on_one_field():
    source = textwrap.dedent("""
        class Journal(Document):
            class Settings:
                indexes: ClassVar = [
                    IndexModel([("namespace", 1)], name="namespace_idx"),
                    IndexModel([("status", 1)], name="status_idx"),
                    IndexModel([("namespace", ASCENDING)], name="open_idx", unique=True),
                    "status",
                ]
    """)
    assert [fields for _, fields in shared_fields(source)] == [
        (("namespace", "1"),), (("status", "1"),),
    ]


def test_no_model_declares_two_indexes_on_the_same_fields():
    paths = sorted(_REPO_ROOT.glob("components/*/src/**/*.py"))
    assert paths, "no component sources found"
    offenders = [
        f"{path.relative_to(_REPO_ROOT)}:{line}: {fields}"
        for path in paths
        for line, fields in shared_fields(path.read_text())
    ]
    assert offenders == []
