"""The settling passes' search_truncated adds up, and an aligned pair is
compared in the form that says what it means.

Provenance: CASE-1580 (sweep G100 rows 1-2; 742f6f63 R1, CASE-1464 R3,
5dad1846 R1).

- A merge whose template versions settle in more than one pass (a pass that
  leaves a document out unholds a document identified through it) wrote each
  pass's search_truncated over the plan's, and the report carried only the
  last pass's. A search cut short in pass 1 — whose documents stay left out —
  lost its warning when a later pass's search finished. The flag is now the
  OR of every pass's.
- The judge of an aligned pair compared the two rows as they were stored, so
  an endpoint spelled two ways with one resolved id — which maps, since the
  schema check reads each entry as resolved-or-lookup — was reported as a
  field the target kept. The pair is now compared through the same reduction
  _classify uses, and the report keeps the rows as they are.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from motor.motor_asyncio import AsyncIOMotorClient

from document_store.services.backup_engine import COLLECTION_MAP, DirectRestoreEngine
from document_store.services.merge_definitions import (
    DefinitionsPlan,
    DefinitionsPlanner,
    TemplateAlignment,
    VersionAlignment,
)

NAMESPACE = "align-1580-ns"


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


@pytest_asyncio.fixture
async def db():
    client = AsyncIOMotorClient(os.environ.get("MONGO_URI", "mongodb://localhost:27017/"))

    async def _clear():
        for db_name, coll_name in COLLECTION_MAP.values():
            await client[db_name][coll_name].delete_many({"namespace": NAMESPACE})

    await _clear()
    yield client
    await _clear()
    client.close()


def _edge(tid: str, source: list, target: list) -> dict:
    return {
        "template_id": tid, "namespace": NAMESPACE, "value": "LINK", "label": "Link",
        "version": 1, "status": "active", "usage": "relationship",
        "identity_fields": ["source_ref", "target_ref"],
        "source_templates": source, "target_templates": target,
        "fields": [
            {"name": "source_ref", "label": "Source", "type": "reference",
             "reference_type": "document"},
            {"name": "target_ref", "label": "Target", "type": "reference",
             "reference_type": "document"},
        ],
    }


@pytest.mark.asyncio
async def test_an_endpoint_spelled_two_ways_with_one_resolved_is_not_a_kept_field(db):
    """The two spellings map — the schema check reads each entry as
    resolved-or-lookup, and both name T-e — so the judge compares them in
    the form that says what they mean, and source_templates is not reported
    as a field the target kept."""
    db_name, coll_name = COLLECTION_MAP["templates"]
    await db[db_name][coll_name].insert_many([
        _edge("T-e",
              [{"lookup_value": "LINK", "resolved": "T-e"}],
              [{"lookup_value": "LINK", "resolved": "T-e"}]),
    ])
    planner = DefinitionsPlanner(
        db, COLLECTION_MAP, align_templates=True, defer_alignment=True,
    )
    plan = await planner.plan({"templates": [
        _edge("A-e",
              [{"lookup_value": f"{NAMESPACE}:LINK", "resolved": "T-e"}],
              [{"lookup_value": "LINK", "resolved": "T-e"}]),
    ]}, NAMESPACE)
    planner.settle_alignment(plan, {("A-e", 1)})

    assert plan.compatible, plan.incompatibilities
    assert plan.alignment["A-e"].versions[1].target_version == 1
    assert plan.aligned == 1
    assert plan.target_wins == []
