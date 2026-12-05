"""Merge messages that said less, or other, than what happened.

The general reference refusal names an edge document the merge itself left out
under drop_unresolved_edges only when a missing document is among what it names
and edges were in fact dropped: an edge left out is a document, so a terms or
template refusal cannot be about one. That advice points at the job's warnings,
which say how many edges were left out that way and are emitted only when some
were — this refusal carries no structured account, so the per-edge list the plan
assembled is not on the job record.

Provenance: CASE-1194 (3-R11, 3-R12), CASE-1441 (G38 row 7), CASE-1481 (G80
row 1), CASE-1581 (G101 row 2).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from document_store.services.backup_engine import DirectRestoreEngine, RestoreEngineError


@pytest.mark.asyncio
async def test_the_reference_refusal_counts_every_missing_entity():
    engine = DirectRestoreEngine(None, None, lambda _e: None)
    engine._resolvable_ids = AsyncMock(return_value=set())
    missing = {f"T{i}" for i in range(7)}

    with pytest.raises(RestoreEngineError) as refused:
        await engine._check_merge_wanted("ns", {"terms": missing}, {})

    assert "reference 7 entit(ies)" in str(refused.value)
    assert "and 2 more" in str(refused.value)
    assert "drop_unresolved_edges" not in str(refused.value)


@pytest.mark.asyncio
async def test_a_missing_document_is_advised_about_dropped_edges():
    """An edge left out under drop_unresolved_edges is in the archive, so
    "include the missing entities in the archive" alone is the wrong advice,
    and the advice names the warnings, which carry a count."""
    engine = DirectRestoreEngine(None, None, lambda _e: None)
    engine._resolvable_ids = AsyncMock(return_value=set())

    with pytest.raises(RestoreEngineError) as refused:
        await engine._check_merge_wanted(
            "ns", {"documents": {"D1"}}, {}, dropped={"D1"},
        )

    message = str(refused.value)
    assert "drop_unresolved_edges left out" in message
    assert "the job's warnings say how many edges" in message


@pytest.mark.asyncio
async def test_a_missing_document_without_dropped_edges_gets_no_edge_advice():
    """A document the merge does not carry at all is not a dropped edge, so
    the refusal does not point at warnings that were never emitted."""
    engine = DirectRestoreEngine(None, None, lambda _e: None)
    engine._resolvable_ids = AsyncMock(return_value=set())

    with pytest.raises(RestoreEngineError) as refused:
        await engine._check_merge_wanted("ns", {"documents": {"D1"}}, {})

    assert "drop_unresolved_edges" not in str(refused.value)


def test_the_definitions_plan_line_shows_retirements():
    events: list = []
    engine = DirectRestoreEngine(None, None, events.append)
    plan = MagicMock()
    plan.summary.return_value = {"terms": {"unchanged": 0, "add": 0, "mapped": 0, "retire": 3}}
    plan.target_wins = []
    plan.retirements_not_carried = []

    engine._emit_definitions_plan("ns", plan, dry_run=True)

    [line] = [e.message for e in events]
    assert "3 to retire" in line
