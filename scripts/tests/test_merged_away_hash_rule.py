"""Every rewrite of a Registry entry's primary key hash goes through the one
rule that keeps a merged-away entry claiming nothing.

An entry merged into another has an empty key hash: its key belongs to the
survivor. Each path that recomputed the hash once had to remember that on its
own, and three in a row did not (a merge rewrite, the identity rehash,
/rekey-identity), so a merged-away entry claimed its survivor's key again.
The rule now lives in wip_auth.composite_key.entry_key_hash. This test scans
the services and the libraries for a literal write of the field onto an entry
that exists — an attribute or item assignment, a copied dict that sets it, the
field staged under "$set", an update() keyword, or a setattr naming it — and
fails unless the value clears the field, carries an existing hash over, or
comes from the rule, so the next new writer is caught here rather than in
review. A field name held in a variable is invisible to it.

Building a new entry (a dict literal without a spread, a constructor keyword),
carrying an entry's hash over as it is, and querying by the field are not
rewrites and are not checked. A value that clears the field is allowed, and
activation is the one write allowed by name: it gives a reserved entry, which
no merge can have touched, its first key.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FIELD = "primary_composite_key_hash"
RULE_CALLS = {"entry_key_hash", "_rehashed"}  # _rehashed delegates to the rule
ALLOWED = {
    # A reserved entry's first key, set when it is activated.
    ("components/registry/src/registry/api/entries.py", "_prepare_keyed_activation"),
}


def _names_field(node: ast.AST) -> bool:
    """The field named outright: an attribute (``entry.FIELD``) or a literal
    key (``doc["FIELD"]``)."""
    return (isinstance(node, ast.Attribute) and node.attr == FIELD) or (
        isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == FIELD
    )


def _staged_writes(stage: ast.Dict):
    """Writes of the field inside a Mongo update stage (``{"$set": {...}}``)."""
    for key, value in zip(stage.keys, stage.values, strict=True):
        if isinstance(key, ast.Constant) and key.value == FIELD:
            yield stage, value


def _dict_rewrites(node: ast.Dict):
    """Rewrites written as a dict literal: a copy of an entry that replaces the
    field (``{**entry, FIELD: ...}``), or the field staged in an update document
    (``{"$set": {FIELD: ...}}``). A dict without a spread that names the field
    builds a new entry, so it is not a rewrite."""
    builds_a_copy = None in node.keys
    for key, value in zip(node.keys, node.values, strict=True):
        if not isinstance(key, ast.Constant):
            continue
        if key.value == FIELD:
            if builds_a_copy:
                yield node, value
        elif key.value == "$set" and isinstance(value, ast.Dict):
            yield from _staged_writes(value)


def _call_rewrites(node: ast.Call):
    """Rewrites through a call: ``record.update(FIELD=...)`` and
    ``setattr(entry, "FIELD", ...)``."""
    callee = node.func
    name = callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", "")
    if name == "update":
        for keyword in node.keywords:
            if keyword.arg == FIELD:
                yield node, keyword.value
    elif name == "setattr" and len(node.args) == 3:
        _, field, value = node.args
        if isinstance(field, ast.Constant) and field.value == FIELD:
            yield node, value


def _rewrites(tree: ast.AST):
    """(node, value) for every literal rewrite of the field in ``tree``: an
    attribute or item assignment, a copied dict that sets it, the field staged
    under ``"$set"``, an ``update`` keyword, or a ``setattr`` naming it. The
    field has to appear as a literal name; one held in a variable is not seen."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if _names_field(target) and node.value is not None:
                    yield node, node.value
        elif isinstance(node, ast.Dict):
            yield from _dict_rewrites(node)
        elif isinstance(node, ast.Call):
            yield from _call_rewrites(node)


def _follows_the_rule(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant) and value.value == "":
        return True
    if isinstance(value, ast.Attribute) and value.attr == FIELD:
        return True  # carries an entry's hash over as it is: no new hash
    if isinstance(value, ast.Call):
        func = value.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        return name in RULE_CALLS
    return False


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    names: dict[int, str] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                names[id(node)] = fn.name  # innermost wins: walk order is outer first
    return names


@pytest.mark.parametrize(
    "snippet",
    [
        'coll.update_one(query, {"$set": {"primary_composite_key_hash": h}})',
        "record.update(primary_composite_key_hash=h)",
        'setattr(entry, "primary_composite_key_hash", h)',
    ],
)
def test_the_scan_sees_the_staged_update_and_setattr_forms(snippet):
    """The repo scan reads only components/*/src and libs/*/src, and no file
    there writes the field in these three forms, so the branches that see them
    would never run: parse each snippet and assert the scan sees exactly one
    rewrite, and that its value breaks the rule."""
    hits = list(_rewrites(ast.parse(snippet)))
    assert len(hits) == 1, f"{snippet!r}: expected one rewrite, got {len(hits)}"
    assert not _follows_the_rule(hits[0][1]), f"{snippet!r}: value should break the rule"


def test_every_rewrite_of_the_primary_key_hash_goes_through_the_rule():
    sources = sorted(REPO.glob("components/*/src/**/*.py")) + sorted(REPO.glob("libs/*/src/**/*.py"))
    assert sources, "found no service sources to scan"
    offenders = []
    for path in sources:
        tree = ast.parse(path.read_text(), filename=str(path))
        functions = _enclosing_functions(tree)
        rel = path.relative_to(REPO).as_posix()
        for node, value in _rewrites(tree):
            if _follows_the_rule(value) or (rel, functions.get(id(node), "")) in ALLOWED:
                continue
            offenders.append(f"{rel}:{node.lineno}: {FIELD} = {ast.unparse(value)}")
    assert not offenders, (
        "These rewrite a Registry entry's primary key hash without the rule that keeps a "
        "merged-away entry claiming nothing; use "
        "wip_auth.composite_key.entry_key_hash(merged_into, current_hash, new_key):\n"
        + "\n".join(offenders)
    )
