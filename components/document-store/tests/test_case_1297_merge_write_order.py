"""A multi-namespace merge writes in two steps across all its namespaces.

A merge wrote one namespace completely (definitions, documents, files) before
it started the next, so namespace B could fail after A had been fully merged,
and the job reported a plain refusal with nothing saying what A had received.
Now every namespace's definitions are written, then every namespace's
documents, files and remaining entries, and any failure in those writes
answers the same way: the merge did not complete, and the namespace being
written holds an undefined state — some or all of its writes may have landed.
The error carries result_kind merge_partial and, per target in
details.written, what is known to have landed (possibly nothing).

Reporting is verified at the end of each namespace's documents: it never
stands between the steps, because a reporting problem is reported, not
acted on.

A step is recorded by the rows that land in it: a namespace with no
definitions to write is not reported as having received them, and a later
batch or update of the definitions or the documents step failing, like a step
after it, still reports the rows that landed, while a step that lands no row
is not reported at all.
"""

from __future__ import annotations

from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest
from pymongo.errors import BulkWriteError

from document_store.services.backup_engine import (
    COLLECTION_MAP,
    DirectRestoreEngine,
    RestoreEngineError,
    _StagedMerge,
)
from document_store.services.merge_definitions import DefinitionsPlan
from document_store.services.merge_plan import Clash, EntityPlan

POLICY = {"on_clash": "skip", "older_versions": "retire"}


def _stage(tgt: str, *, definitions: bool = True, rows: int = 1) -> _StagedMerge:
    plan = DefinitionsPlan()
    if definitions:
        plan.to_add["terms"].append({"term_id": f"TERM-{tgt}", "value": "v"})
    return _StagedMerge(
        src=tgt, tgt=tgt, definitions=plan, remapper=MagicMock(),
        built={"documents": EntityPlan("documents", to_insert=[
            {"document_id": f"D{i}", "template_id": f"T-{tgt}"} for i in range(rows)
        ])},
        doc_groups={}, streamed=None, arriving={}, wanted={},
    )


def _engine(
    calls: list[tuple],
    *,
    fail_at: tuple | None = None,
    real_documents: bool = False,
) -> DirectRestoreEngine:
    """An engine whose pipeline steps are recorded, and one of which can be
    made to fail. ``real_documents`` leaves ``_apply_merge`` alone, so the
    documents step runs against the collection the test puts in ``_mongo``;
    the file recount it does afterwards is stood aside."""
    eng = DirectRestoreEngine(MagicMock(), None, lambda e: None)

    def step(name):
        async def record(namespace, *args, **kwargs):
            call = (name, namespace)
            calls.append(call)
            if call == fail_at:
                raise RestoreEngineError(f"{name} refused in {namespace}", details={"cause": name})
            # The step got through its writes: that is what it represents.
            # The definitions step has rows only where its plan adds some.
            if name == "documents" or (name == "definitions" and any(args[0].to_add.values())):
                eng._record_rows_landed(1)
        return record

    eng._apply_definitions = step("definitions")
    eng._apply_merge_definitions = step("definition rows")
    if not real_documents:
        eng._apply_merge = step("documents")
    eng._release_retired_synonyms = step("synonyms")
    eng._reporting_phase_verify = step("verify")

    async def provenance(*args, target, **kwargs):
        calls.append(("provenance", target))

    async def recount(namespace):
        return None

    eng._write_restore_provenance = provenance
    eng._recount_file_references = recount
    eng.result = {"namespaces": {"a": {}, "b": {}}}
    return eng


class _CollectionThatLosesItsSecondBatch:
    """A documents collection whose first insert lands and whose second fails,
    as a lost connection or a timeout between two batches does."""

    def __init__(self) -> None:
        self.inserted: list[list[dict[str, Any]]] = []

    async def insert_many(self, rows: list[dict[str, Any]], ordered: bool = False) -> None:
        if self.inserted:
            raise RuntimeError("connection reset by peer")
        self.inserted.append(list(rows))


class _CollectionHoldingOneAppendedHead:
    """A documents collection that keeps one of the heads a failed batch of
    overwrites tried to write, and answers the reads that error path makes."""

    def __init__(self, landed: list[dict[str, Any]]) -> None:
        self.landed = landed

    async def find(self, spec: dict, projection: dict) -> Any:
        for row in self.landed:
            yield row

    async def update_many(self, spec: dict, update: dict) -> Any:
        return MagicMock(modified_count=1)


class _CollectionRejectingOneRowOfTheBatch:
    """A collection whose batch insert comes back with one row refused, as a
    duplicate key does: with ``ordered=False`` the driver wrote the rest of the
    batch and reports the one it did not."""

    async def insert_many(self, rows: list[dict[str, Any]], ordered: bool = False) -> None:
        raise BulkWriteError(
            {"writeErrors": [{"index": 0, "code": 11000, "errmsg": "duplicate key"}]}
        )


async def _write(eng: DirectRestoreEngine, *, definitions: bool = True) -> None:
    await eng._write_staged_merges(
        [_stage("a", definitions=definitions), _stage("b", definitions=definitions)],
        MagicMock(), MagicMock(), MagicMock(),
        policy=POLICY, batch_size=10, skip_documents=False,
    )


@pytest.mark.asyncio
async def test_definitions_everywhere_then_the_documents():
    calls: list[tuple] = []
    await _write(_engine(calls))
    order = [c for c in calls if c[0] in ("definitions", "documents")]
    assert order == [
        ("definitions", "a"), ("definitions", "b"),
        ("documents", "a"), ("documents", "b"),
    ]


@pytest.mark.asyncio
async def test_reporting_is_verified_after_each_namespaces_documents():
    """Nothing waits on reporting between the steps: the verify phase follows
    the documents it reports on."""
    calls: list[tuple] = []
    await _write(_engine(calls))
    assert [c[0] for c in calls if c[1] == "a"] == [
        "definitions", "definition rows", "documents", "synonyms", "verify", "provenance",
    ]


@pytest.mark.asyncio
async def test_a_later_namespaces_definition_failure_says_what_the_earlier_got():
    calls: list[tuple] = []
    eng = _engine(calls, fail_at=("definitions", "b"))
    with pytest.raises(RestoreEngineError) as refused:
        await _write(eng)
    assert not any(c[0] == "documents" for c in calls)
    err = refused.value
    assert err.details["result_kind"] == "merge_partial"
    assert err.details["written"] == {"a": ["definitions"], "b": []}
    assert err.details["cause"] == "definitions"
    assert "definitions refused in b" in str(err)
    assert "'a': definitions" in str(err)


@pytest.mark.asyncio
async def test_a_failure_in_a_later_namespace_names_the_earlier_one_complete():
    calls: list[tuple] = []
    with pytest.raises(RestoreEngineError) as refused:
        await _write(_engine(calls, fail_at=("documents", "b")))
    assert refused.value.details["written"] == {
        "a": ["definitions", "documents"], "b": ["definitions"],
    }
    assert "'a': definitions" in str(refused.value)


@pytest.mark.asyncio
async def test_a_failure_with_nothing_recorded_still_reports_the_merge_incomplete():
    """Nothing had been written when this failure comes: no namespace had
    definitions to write, and the first namespace's documents step fails
    without a row landing. Whether rows landed is unknown, so the merge
    answers as not completed — the namespace being written holds an undefined
    state — and no step is recorded, because no row of any step landed."""
    calls: list[tuple] = []
    with pytest.raises(RestoreEngineError) as refused:
        await _write(_engine(calls, fail_at=("documents", "a")), definitions=False)
    assert ("definitions", "a") in calls
    err = refused.value
    assert err.details["result_kind"] == "merge_partial"
    assert err.details["written"] == {"a": [], "b": []}
    assert err.details["cause"] == "documents"
    assert "did not complete" in str(err)
    assert "known to have landed" not in str(err)


@pytest.mark.asyncio
async def test_a_later_batch_failing_names_the_documents_that_landed():
    """The common merge: its definitions match the target's, so the definitions
    step writes nothing, and its documents go in batch by batch. The second
    batch fails after the first landed, and those rows stay in the live
    namespace — so the failure names the documents step as written."""
    calls: list[tuple] = []
    eng = _engine(calls, real_documents=True)
    docs_db, docs_coll = COLLECTION_MAP["documents"]
    documents = _CollectionThatLosesItsSecondBatch()
    eng._mongo = {docs_db: {docs_coll: documents}}
    with pytest.raises(RestoreEngineError) as refused:
        await eng._write_staged_merges(
            [_stage("a", definitions=False, rows=2), _stage("b", definitions=False, rows=2)],
            MagicMock(), MagicMock(), MagicMock(),
            policy=POLICY, batch_size=1, skip_documents=False,
        )
    err = refused.value
    assert len(documents.inserted) == 1
    assert err.details["result_kind"] == "merge_partial"
    assert err.details["written"] == {"a": ["documents"], "b": []}
    assert "'a': documents, files and the remaining entries" in str(err)
    assert "connection reset by peer" in str(err)


@pytest.mark.asyncio
async def test_a_documents_step_that_lands_no_row_is_not_recorded():
    """The other side of the same rule: a documents step with nothing to insert
    writes no row, so a failure in a step after it does not name the documents
    as written. A step is recorded by what landed, not by having run."""
    calls: list[tuple] = []
    eng = _engine(calls, fail_at=("synonyms", "a"), real_documents=True)
    docs_db, docs_coll = COLLECTION_MAP["documents"]
    documents = _CollectionThatLosesItsSecondBatch()
    eng._mongo = {docs_db: {docs_coll: documents}}
    with pytest.raises(RestoreEngineError) as refused:
        await eng._write_staged_merges(
            [_stage("a", rows=0), _stage("b")],
            MagicMock(), MagicMock(), MagicMock(),
            policy=POLICY, batch_size=1, skip_documents=False,
        )
    assert documents.inserted == []
    assert refused.value.details["written"] == {
        "a": ["definitions"], "b": ["definitions"],
    }
    assert "documents" not in str(refused.value)


@pytest.mark.asyncio
async def test_the_rows_a_failed_overwrite_batch_left_record_the_documents():
    """A lost connection inside one batch of appended heads: the batch raised,
    but the head already in the namespace is a row the documents step wrote, so
    the step is named on the way out."""
    eng = DirectRestoreEngine(MagicMock(), None, lambda e: None)
    written: list[str] = []
    eng._landed_step = (written, "documents")
    rows = [{"document_id": "D1", "version": 3}, {"document_id": "D2", "version": 3}]
    collection = _CollectionHoldingOneAppendedHead([{"document_id": "D1", "version": 3}])

    err = await eng._partial_overwrite_error(
        RuntimeError("connection reset by peer"), collection, "a", rows, "retire",
    )

    assert written == ["documents"]
    assert "1 of 2 overwriting version(s) in that batch were written" in str(err)


@pytest.mark.asyncio
async def test_the_rows_a_bulk_error_left_in_a_batch_record_the_documents():
    """A batch Mongo refused row by row still took the others: those rows are
    the documents step's write, so the step is named as the error leaves."""
    eng = DirectRestoreEngine(MagicMock(), None, lambda e: None)
    written: list[str] = []
    eng._landed_step = (written, "documents")
    rows = [{"document_id": "D1"}, {"document_id": "D2"}]

    with pytest.raises(RestoreEngineError) as refused:
        await eng._insert_batch(_CollectionRejectingOneRowOfTheBatch(), rows, "documents")

    assert written == ["documents"]
    assert "Bulk insert failed for documents" in str(refused.value)


@pytest.mark.asyncio
async def test_a_document_replaced_in_place_records_the_documents():
    """A versioned:false clash the policy takes over is replaced in place, not
    inserted: that row is one the documents step wrote, so it names the step."""
    eng = DirectRestoreEngine(MagicMock(), None, lambda e: None)
    written: list[str] = []
    eng._landed_step = (written, "documents")
    archive_head = {
        "document_id": "D1", "template_id": "TPL-1", "version": 1, "status": "active",
    }
    target_head = {
        "document_id": "D1", "template_id": "TPL-1", "version": 1, "revision": 1,
        "status": "active",
    }
    plan = EntityPlan(
        "documents", diffable=False,
        clashes=[Clash(entity=archive_head, targets=[target_head])],
    )
    replaced: list[dict[str, Any]] = []

    class _CollectionReplacingInPlace:
        async def replace_one(self, spec: dict, row: dict[str, Any]) -> Any:
            replaced.append(row)
            return MagicMock(matched_count=1)

    async def versioned(namespace, template_ids):
        return {"TPL-1": False}

    async def full_heads(collection, namespace, clashes):
        return {}

    eng._template_versioned_flags = versioned
    eng._full_target_heads = full_heads
    docs_db, docs_coll = COLLECTION_MAP["documents"]
    eng._mongo = {docs_db: {docs_coll: _CollectionReplacingInPlace()}}

    await eng._overwrite_documents("ns", plan, {}, on_clash="overwrite", batch_size=10)

    assert len(replaced) == 1
    assert written == ["documents"]


@pytest.mark.asyncio
async def test_documents_that_landed_are_recorded_when_a_later_step_fails():
    """The documents are recorded as written as soon as they land, so a
    failure in the steps after them does not report them as missing."""
    calls: list[tuple] = []
    with pytest.raises(RestoreEngineError) as refused:
        await _write(_engine(calls, fail_at=("synonyms", "a")))
    assert refused.value.details["written"] == {
        "a": ["definitions", "documents"], "b": ["definitions"],
    }


@pytest.mark.asyncio
async def test_a_failure_in_the_first_write_reports_the_merge_incomplete():
    """The very first write call fails: whether it landed anything is
    unknown, so the failure is not raised as it is — the merge answers as
    not completed, with an empty written."""
    calls: list[tuple] = []
    with pytest.raises(RestoreEngineError) as refused:
        await _write(_engine(calls, fail_at=("definitions", "a")))
    err = refused.value
    assert err.details["result_kind"] == "merge_partial"
    assert err.details["written"] == {"a": [], "b": []}
    assert err.details["cause"] == "definitions"
    assert "did not complete" in str(err)


@pytest.mark.asyncio
async def test_definition_entries_are_claimed_with_the_definitions():
    """No definition entry is left unclaimed: the claims are reported once,
    with the remaining entries'."""
    events: list[tuple] = []
    eng = DirectRestoreEngine(MagicMock(), None, lambda e: None)

    async def insert_rows(namespace, collection, entity_type, rows, batch_size):
        events.append(("insert", entity_type, [r["entry_id"] for r in rows if "entry_id" in r]))

    async def claim(namespace, rows):
        events.append(("claim", [r["entry_id"] for r in rows]))
        return len(rows), 0

    async def recount(namespace):
        return None

    eng._merge_insert_rows = insert_rows
    eng._claim_inserted_entries = claim
    eng._recount_file_references = recount
    eng._report_claims = lambda ns, claimed, theirs: events.append(("report", claimed, theirs))
    entries = [
        {"entry_id": "TPL-1", "entity_type": "templates"},
        {"entry_id": "DOC-1", "entity_type": "documents"},
    ]
    plans: dict[str, Any] = {"registry_entries": EntityPlan("registry_entries", to_insert=entries)}

    await eng._apply_merge_definitions("ns", plans, batch_size=10)
    assert events == [("insert", "registry_entries", ["TPL-1"]), ("claim", ["TPL-1"])]

    await eng._apply_merge("ns", plans, {}, on_clash="skip", batch_size=10)
    assert events[2:] == [
        ("insert", "registry_entries", ["DOC-1"]), ("claim", ["DOC-1"]), ("report", 2, 0),
    ]


class _TermsCollectionFailingOnSecondUpdate:
    """A terms collection whose first update changes its row and whose second
    fails, as a lost connection between two updates does. ``modified`` is what
    the first update reports it changed."""

    def __init__(self, modified: int = 1) -> None:
        self.modified = modified
        self.updates = 0

    async def update_one(self, spec: dict, update: dict) -> Any:
        self.updates += 1
        if self.updates > 1:
            raise RuntimeError("connection reset by peer")
        return MagicMock(modified_count=self.modified)


class _IdentityRemapper:
    term_map: ClassVar[dict[str, str]] = {}

    def remap_term(self, row: dict[str, Any]) -> dict[str, Any]:
        return row


def _definitions_stage(tgt: str, plan: DefinitionsPlan) -> _StagedMerge:
    return _StagedMerge(
        src=tgt, tgt=tgt, definitions=plan, remapper=_IdentityRemapper(),
        built={"documents": EntityPlan("documents", to_insert=[])},
        doc_groups={}, streamed=None, arriving={}, wanted={},
    )


async def _write_definitions(
    plan: DefinitionsPlan, terms: Any, *, fail_at: tuple | None = None,
) -> RestoreEngineError:
    """Merge ``plan`` into "a" with the real definitions step, against ``terms``
    as the terms collection, and return the error the merge raised."""
    calls: list[tuple] = []
    eng = _engine(calls, fail_at=fail_at)
    del eng._apply_definitions  # the real step
    terms_db, terms_coll = COLLECTION_MAP["terms"]
    eng._mongo = {terms_db: {terms_coll: terms}}
    with pytest.raises(RestoreEngineError) as refused:
        await eng._write_staged_merges(
            [_definitions_stage("a", plan), _stage("b", definitions=False)],
            MagicMock(), MagicMock(), MagicMock(),
            policy=POLICY, batch_size=1, skip_documents=False,
        )
    return refused.value


@pytest.mark.asyncio
async def test_a_later_definitions_batch_failing_names_the_terms_that_landed():
    """Terms the merge adds go in batch by batch. The second batch fails after
    the first landed, and those terms stay in the live namespace — so the
    failure names the definitions step as written."""
    plan = DefinitionsPlan()
    plan.to_add["terms"] = [{"term_id": "T1", "value": "a"}, {"term_id": "T2", "value": "b"}]
    terms = _CollectionThatLosesItsSecondBatch()
    err = await _write_definitions(plan, terms)
    assert len(terms.inserted) == 1
    assert err.details["result_kind"] == "merge_partial"
    assert err.details["written"] == {"a": ["definitions"], "b": []}
    assert "connection reset by peer" in str(err)


@pytest.mark.asyncio
async def test_a_later_name_extension_failing_names_the_definitions():
    plan = DefinitionsPlan()
    plan.extend_names = [
        {"term_id": "T1", "names": [{"value": "x"}], "name": "a"},
        {"term_id": "T2", "names": [{"value": "y"}], "name": "b"},
    ]
    err = await _write_definitions(plan, _TermsCollectionFailingOnSecondUpdate())
    assert err.details["result_kind"] == "merge_partial"
    assert err.details["written"] == {"a": ["definitions"], "b": []}


@pytest.mark.asyncio
async def test_a_later_retirement_failing_names_the_definitions():
    plan = DefinitionsPlan()
    plan.retire_terms = [
        {"term_id": "T1", "status": "deprecated"},
        {"term_id": "T2", "status": "deprecated"},
    ]
    err = await _write_definitions(plan, _TermsCollectionFailingOnSecondUpdate())
    assert err.details["result_kind"] == "merge_partial"
    assert err.details["written"] == {"a": ["definitions"], "b": []}


@pytest.mark.asyncio
async def test_a_definitions_update_that_changed_nothing_is_not_recorded():
    """A name extension that matched no row wrote nothing, so no step is
    recorded — but whether the merge's writes landed is unknown, so the
    failure reports the merge as not completed, with an empty written."""
    plan = DefinitionsPlan()
    plan.extend_names = [{"term_id": "T1", "names": [{"value": "x"}], "name": "a"}]
    err = await _write_definitions(
        plan, _TermsCollectionFailingOnSecondUpdate(modified=0), fail_at=("documents", "a"),
    )
    assert err.details["result_kind"] == "merge_partial"
    assert err.details["written"] == {"a": [], "b": []}
    assert err.details["cause"] == "documents"
    assert "did not complete" in str(err)
