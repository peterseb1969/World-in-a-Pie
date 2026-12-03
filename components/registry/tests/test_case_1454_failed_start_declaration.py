"""What DELETE declares about a start that failed.

Its 503 promised "nothing was deleted and the namespace is unlocked again".
Three places answer that 503, and they leave the namespace in three different
states: the journal could not be stored, so the name was never locked
(``_open_journal``); the steps could not be stored and the undo gave the
namespace its prior status back; or the undo could not release the lock, and the
detail says it stays locked until resume-delete finishes the deletion
(``_undo_outcome``). A declaration that promises the unlock for all three is
wrong for the last.

Provenance: CASE-1454.
"""

from registry.main import app
from registry.services.namespace_deletion import _undo_outcome

NS = "/api/registry/namespaces"


def _declared_503() -> str:
    route = app.openapi()["paths"][f"{NS}/{{prefix}}"]["delete"]
    return str(route["responses"]["503"]["description"])


def test_a_failed_start_leaves_two_different_undo_states():
    """Both are reachable on DELETE, and one of them stays locked."""
    assert "active again" in _undo_outcome("active", undone=True)
    assert "stays locked" in _undo_outcome("active", undone=False)


def test_declaration_names_every_state_a_failed_start_leaves():
    declared = _declared_503()
    for state in ("not locked", "prior status", "still locked"):
        assert state in declared, f"{state!r} missing from the 503 declaration: {declared}"
    assert "unlocked again" not in declared, declared
