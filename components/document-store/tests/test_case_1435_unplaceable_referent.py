"""align_templates: a document left out as unplaceable keeps the identity the
target holds it under, and the held probe plans only what the merge writes.

Three archived documents, each identified through the one before it. The
patient is the target's copy under another id. The visit is the target's copy
too, but its row pins a VISIT version that maps nowhere, so the visit stays
out. The invoice is identified by its visit reference: it is the target's copy
only once the visit is known as the target's visit.

The held-document probe ran on every archived document, so it counted the
invoice as held while the visit was still in the input; the alignment then left
the visit out, and pass 2 planned the invoice against a visit that neither the
target held nor the merge supplied. Nothing was written: every namespace is
checked before any is written, so the reference check refused the merge. The
probe now runs again on the rows that survive, and a document the target holds
keeps its mapping even when its own row stays out, so the invoice resolves to
the target's copy and the merge writes no duplicate and refuses nothing.
"""

from __future__ import annotations

import copy

import pytest

from document_store.services.remap_restore import rehash_document_row
from tests.test_case_1043_align_templates import (  # noqa: F401  (mongo is a fixture)
    _result,
    mongo,
)
from tests.test_merge_restore import NAMESPACE, _archive, _rows, _run_merge, _seed, _seed_namespace

CODE = {"name": "code", "type": "string"}
NOTE = {"name": "note", "type": "string"}

_TARGET_VISIT_FIELDS = [{"name": "patient", "type": "reference", "reference_type": "document",
                        "target_templates": ["B-pat"]}]
_TARGET_INVOICE_FIELDS = [{"name": "visit", "type": "reference", "reference_type": "document",
                          "target_templates": ["B-vis"]}]
_ARCHIVE_VISIT_FIELDS = [{"name": "patient", "type": "reference", "reference_type": "document",
                         "target_templates": ["A-pat"]}, NOTE]
_ARCHIVE_INVOICE_FIELDS = [{"name": "visit", "type": "reference", "reference_type": "document",
                           "target_templates": ["A-vis"]}]


def _tpl(template_id: str, value: str, version: int, fields: list[dict], identity: list[str]) -> dict:
    return {
        "template_id": template_id, "namespace": NAMESPACE, "value": value, "label": value,
        "version": version, "status": "active", "identity_fields": identity, "fields": fields,
    }


def _hashed(row: dict, identity: list[str], fields: list[dict]) -> dict:
    row = copy.deepcopy(row)
    row["identity_hash"] = ""
    rehash_document_row(row, identity, fields)
    return row


def _reference(field: str, target: str, template_id: str) -> dict:
    return {
        "field_path": field, "reference_type": "document", "lookup_value": target,
        "resolved": {"document_id": target, "template_id": template_id, "namespace": NAMESPACE},
    }


def _patient(doc_id: str, template_id: str) -> dict:
    return _hashed({
        "document_id": doc_id, "namespace": NAMESPACE, "template_id": template_id,
        "template_version": 1, "version": 1, "status": "active", "data": {"code": "p1"},
    }, ["code"], [CODE])


def _visit(doc_id: str, template_id: str, version: int, patient: str, pat_tpl: str,
           data: dict, fields: list[dict]) -> dict:
    return _hashed({
        "document_id": doc_id, "namespace": NAMESPACE, "template_id": template_id,
        "template_version": version, "version": 1, "status": "active",
        "data": {"patient": patient, **data},
        "references": [_reference("patient", patient, pat_tpl)],
    }, ["patient"], fields)


def _invoice(doc_id: str, template_id: str, visit: str, visit_tpl: str, fields: list[dict]) -> dict:
    return _hashed({
        "document_id": doc_id, "namespace": NAMESPACE, "template_id": template_id,
        "template_version": 1, "version": 1, "status": "active",
        "data": {"visit": visit}, "references": [_reference("visit", visit, visit_tpl)],
    }, ["visit"], fields)


def _target_documents() -> list[dict]:
    """The target's three copies, each identified by the one before it."""
    return [
        _patient("P-B", "B-pat"),
        _visit("V-B", "B-vis", 1, "P-B", "B-pat", {}, _TARGET_VISIT_FIELDS),
        _invoice("I-B", "B-inv", "V-B", "B-vis", _TARGET_INVOICE_FIELDS),
    ]


def _archive_entities(streaming: bool) -> dict:
    """P-A is the target's patient; V-A is its visit but pins VISIT v2, which
    no target version takes (only V-A fills the `note` v2 adds); I-A is
    identified by V-A. Sorted, the merge streams the chains; unsorted, it
    holds them all in memory."""
    entities = {
        "templates": [
            _tpl("A-pat", "PATIENT", 1, [CODE], ["code"]),
            _tpl("A-vis", "VISIT", 2, _ARCHIVE_VISIT_FIELDS, ["patient"]),
            _tpl("A-inv", "INVOICE", 1, _ARCHIVE_INVOICE_FIELDS, ["visit"]),
        ],
        "documents": [
            _patient("P-A", "A-pat"),
            _visit("V-A", "A-vis", 2, "P-A", "A-pat", {"note": "only here"},
                   _ARCHIVE_VISIT_FIELDS),
            _invoice("I-A", "A-inv", "V-A", "A-vis", _ARCHIVE_INVOICE_FIELDS),
        ],
    }
    if not streaming:
        entities["documents"] = list(reversed(entities["documents"]))
    return entities


async def _merge_visit_that_stays_out(client, streaming: bool) -> list:
    await _seed_namespace(client)
    await _seed(client, "templates", [
        _tpl("B-pat", "PATIENT", 1, [CODE], ["code"]),
        _tpl("B-vis", "VISIT", 1, _TARGET_VISIT_FIELDS, ["patient"]),
        _tpl("B-inv", "INVOICE", 1, _TARGET_INVOICE_FIELDS, ["visit"]),
    ])
    await _seed(client, "documents", _target_documents())
    events: list = []
    await _run_merge(
        client, _archive(_archive_entities(streaming)), events,
        align_templates=True, on_clash="overwrite",
    )
    return events


def _documents(events) -> dict:
    complete = next(e for e in events if e.phase == "complete")
    return complete.details["namespaces"][NAMESPACE]["entities"]["documents"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_an_unplaceable_visit_leaves_no_document_behind_it(mongo, streaming: bool):  # noqa: F811
    """The invoice resolves to the target's copy, so nothing is written."""
    events = await _merge_visit_that_stays_out(mongo, streaming)

    rows = {row["document_id"]: row for row in await _rows(mongo, "documents")}
    assert sorted(rows) == ["I-B", "P-B", "V-B"], sorted(rows)
    assert _documents(events)["insert"] == 0, _documents(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_the_probe_counts_the_documents_the_merge_matches(mongo, streaming: bool):  # noqa: F811
    """The held probe plans on exactly the documents pass 2 gets: the visit it
    left out is not counted as held, and the invoice it still matches is."""
    events = await _merge_visit_that_stays_out(mongo, streaming)

    report = _result(events)
    assert report["unplaceable_count"] == 1, report
    assert [d["document_id"] for d in report["unplaceable_documents"]] == ["V-A"]
    documents = _documents(events)
    # The patient and the invoice clash with the target's copies; the visit,
    # left out, is neither held nor written.
    assert report["held_by_target_count"] == documents["not_compared"] == 2, (
        report, documents
    )
