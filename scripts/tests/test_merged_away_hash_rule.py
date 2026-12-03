"""Every rewrite of a Registry entry's primary key hash goes through the one
rule that keeps a merged-away entry claiming nothing.

An entry merged into another has an empty key hash: its key belongs to the
survivor. Each path that recomputed the hash once had to remember that on its
own, and three in a row did not (a merge rewrite, the identity rehash,
/rekey-identity), so a merged-away entry claimed its survivor's key again.
The rule now lives in wip_auth.composite_key.entry_key_hash. This test finds
every place a service rewrites the field on an entry that exists (an
attribute or item assignment, or a copied dict that sets it) and fails on any
whose value is not the empty string or a call to the rule, so the next new
writer is caught here rather than in review.

Building a new entry (a dict literal without a spread, a keyword argument),
carrying an entry's hash over as it is, and querying by the field are not
rewrites and are not checked. Activation is the one allowed direct write: it
gives a reserved entry, which no merge can have touched, its first key.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FIELD = "primary_composite_key_hash"
RULE_CALLS = {"entry_key_hash", "_rehashed"}  # _rehashed delegates to the rule
ALLOWED = {
    # A reserved entry's first key, set when it is activated.
    ("components/registry/src/registry/api/entries.py", "_prepare_keyed_activation"),
}


def _rewrites(tree: ast.AST):
    """(node, value) for every rewrite of the field in ``tree``."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                named = (isinstance(target, ast.Attribute) and target.attr == FIELD) or (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == FIELD
                )
                if named and node.value is not None:
                    yield node, node.value
        elif isinstance(node, ast.Dict) and None in node.keys:  # {**entry, ...}: a copy
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == FIELD:
                    yield node, value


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
