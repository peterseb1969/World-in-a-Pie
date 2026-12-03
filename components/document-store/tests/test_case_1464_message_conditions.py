"""Two merge messages that stated less than the rule they report.

Provenance: CASE-1464 (sweep 3, G79 row 3; the settling-order row is a
docs-only fix, so no message of it is held here).

The unplaceable-documents warning advised migrating and re-exporting without
its condition: a migrated document's superseded rows keep pinning the old
version only on a versioned:true template, where a migrate appends a version.
On a versioned:false template the single row is rewritten in place, so the old
pin is gone. And the draft refusal's scope clause read "a version they pin
names it" — one hop — while the scope is _reachable's closure, so a version two
references deep is in scope too.
"""

from __future__ import annotations

from document_store.services.backup_engine import DirectRestoreEngine
from document_store.services.merge_definitions import _pinned_draft


def _report() -> dict:
    return {
        "templates": [
            {
                "value": "NOTE",
                "versions": [
                    {
                        "archive_version": 2,
                        "target_version": None,
                        "outcome": "unplaced",
                        "rows": 1,
                        "held_rows": 0,
                        "history": False,
                        "reason": "it requires a field the target's v1 lacks",
                    }
                ],
            }
        ],
        "unplaceable_count": 1,
    }


def test_the_unplaceable_warning_keeps_its_versioned_condition():
    events: list = []
    engine = DirectRestoreEngine(None, None, events.append)

    engine._emit_alignment("ns", _report(), dry_run=True)

    [warning] = [e.message for e in events if e.phase == "warning"]
    assert "does not help on a versioned:true template" in warning
    assert "align_templates" in warning


def test_the_draft_refusal_names_the_transitive_scope():
    reason = _pinned_draft("NOTE", 3).reason

    assert "following version references transitively" in reason
