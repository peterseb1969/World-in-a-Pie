"""What DELETE declares about a start that failed.

Its 503 promised "nothing was deleted and the namespace is unlocked again".
Three places answer that 503, and they leave the namespace in three different
states: the journal could not be stored, so the name was never locked
(``_open_journal``); the steps could not be stored and the undo gave the
namespace its prior status back; or the undo could not release the lock, and the
detail says it stays locked until the recovery loop or resume-delete finishes the
deletion (``_undo_outcome``). A declaration that promises the unlock for all three
is wrong for the last.

Provenance: CASE-1454.
"""

from registry.main import app

NS = "/api/registry/namespaces"


def _declared_503() -> str:
    route = app.openapi()["paths"][f"{NS}/{{prefix}}"]["delete"]
    return str(route["responses"]["503"]["description"])


def test_declaration_names_both_ways_to_finish_a_lock_that_stayed():
    """The detail names two ways to finish a deletion whose lock stayed; the
    declaration must name both."""
    declared = _declared_503()
    for way in ("recovery loop", "resume-delete"):
        assert way in declared, f"{way!r} missing from the 503 declaration: {declared}"


def test_declaration_names_every_state_a_failed_start_leaves():
    declared = _declared_503()
    for state in ("not locked", "prior status", "still locked"):
        assert state in declared, f"{state!r} missing from the 503 declaration: {declared}"
    assert "unlocked again" not in declared, declared
