"""The settling passes' search_truncated adds up instead of replacing.

Provenance: CASE-1580 (sweep G100 rows 1-2; 742f6f63 R1, CASE-1464 R3,
5dad1846 R1).

A merge whose template versions settle in more than one pass (a pass that
leaves a document out unholds a document identified through it) wrote each
pass's search_truncated over the plan's, and the report carried only the
last pass's. A search cut short in pass 1 — whose documents stay left out —
lost its warning when a later pass's search finished. The flag is now the
OR of every pass's.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from document_store.services.backup_engine import DirectRestoreEngine
from document_store.services.merge_definitions import (
    DefinitionsPlan,
    TemplateAlignment,
    VersionAlignment,
)


def _plan_with_an_unplaced_version() -> DefinitionsPlan:
    """One aligned template: v1 mapped, v2 no target version takes."""
    return DefinitionsPlan(
        alignment={
            "tpl-a": TemplateAlignment(
                value="ORDER", archive_template_id="tpl-a", target_template_id="tpl-t",
                versions={
                    1: VersionAlignment(archive_version=1, target_version=1,
                                        reason="same schema"),
                    2: VersionAlignment(archive_version=2, target_version=None,
                                        reason="not compatible with target v1: x"),
                },
            ),
        },
    )


@pytest.mark.asyncio
async def test_a_search_cut_short_in_an_earlier_pass_still_warns():
    """Pass 1's search stops early and leaves a document out; pass 2's
    finishes. The document stays out, and the warning rides the report the
    caller emits, so the flag must survive into it."""
    flags = iter([True, False])
    planner = MagicMock()
    planner.settle_alignment.side_effect = (
        lambda plan, pinned: setattr(plan, "alignment_search_truncated", next(flags))
    )
    engine = DirectRestoreEngine(MagicMock(), None, lambda e: None)
    engine._held_documents = AsyncMock(
        side_effect=[(set(), set(), {}) for _ in range(2)]
    )
    # The document's only written row pins v2, which maps nowhere: pass 1
    # leaves it out, pass 2 re-judges the same rows and finds nothing new.
    doc_groups = {
        "DOC-1": [{"document_id": "DOC-1", "template_id": "tpl-a", "template_version": 2}],
    }

    _, left_out, report = await engine._leave_out_unplaceable(
        _plan_with_an_unplaced_version(), planner, MagicMock(), MagicMock(),
        [("src", "tgt")], "src", "tgt", {}, doc_groups, MagicMock(), {},
        on_clash="skip", dropped=set(), tallied=(0, 0, 0),
    )

    assert set(left_out) == {"DOC-1"}
    assert report["search_truncated"] is True


@pytest.mark.asyncio
async def test_a_search_that_never_stops_is_not_truncated():
    planner = MagicMock()
    planner.settle_alignment.side_effect = (
        lambda plan, pinned: setattr(plan, "alignment_search_truncated", False)
    )
    engine = DirectRestoreEngine(MagicMock(), None, lambda e: None)
    engine._held_documents = AsyncMock(side_effect=[(set(), set(), {})])
    # Nothing arrives, so one pass leaves nothing out and the loop ends.
    _, left_out, report = await engine._leave_out_unplaceable(
        _plan_with_an_unplaced_version(), planner, MagicMock(), MagicMock(),
        [("src", "tgt")], "src", "tgt", {}, {}, MagicMock(), {},
        on_clash="skip", dropped=set(), tallied=(0, 0, 0),
    )

    assert left_out == {}
    assert report["search_truncated"] is False
