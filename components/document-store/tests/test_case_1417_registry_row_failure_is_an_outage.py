"""A Registry row that reports its own failure is an outage, not a refusal.

The Registry answers every write as a bulk envelope, so a failure of its
database arrives as an ordinary ``status: "error"`` row on a 200, shaped like a
refusal of the request. document-store classified only the HTTP status above the
rows: an upload whose file id could not be written answered 502 with no outage
rule, a bulk create reported the item as a plain ``registry_error``, and the
auto-synonym stage turned an answer that said nothing into a refusal. An import,
which stops at a row that met an outage, ran to the end of the file reporting
every row as refused.

A row is now read by what it codes, at every site that mints or registers
against a 200: the Registry's own failure — ``internal_error``, a batch that
stopped, or a code naming no decision about the item — is the outage, with
``details.rule: registry_unavailable`` and 503 where a route has a status. A row
that settled the item (``already_exists``, ``not_found``, ``invalid_*``) stays a
refusal, which a retry would meet again.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from httpx import AsyncClient

from document_store.api.files import _file_error_status
from document_store.services.document_service import _registry_error_outcome
from document_store.services.errors import error_fields
from document_store.services.file_service import FileService, FileServiceError
from document_store.services.registry_client import (
    RegistryClient,
    RegistryError,
    RegistryUnreachableError,
)
from wip_auth.registry_client import clear_registry_transport, set_registry_transport

from .test_case_1140_import import finish_job, start_import

REGISTER_PATH = "/api/registry/entries/register"
SYNONYMS_PATH = "/api/registry/synonyms/add"

ROWS = [
    ("141710001", "Ann", "Lee"),
    ("141710002", "Bob", "Lee"),
    ("141710003", "Cat", "Lee"),
]

FAULT = "Batch insert failed (OperationFailure); see the Registry log"

FAULT_ROWS: list[dict[str, Any]] = [
    {"status": "error", "error_code": "internal_error", "error": FAULT},
    {"status": "error", "error_code": "internal_error",
     "details": {"rule": "batch_stopped", "failed_index": 0}},
    {"status": "error"},
    {"status": "error", "error_code": "a_code_invented_later"},
]
REFUSAL_ROWS: list[dict[str, Any]] = [
    {"status": "error", "error_code": "already_exists",
     "error": "entry_id 'DOC-1' already exists", "details": {"rule": "entry_id_taken"}},
    {"status": "error", "error_code": "invalid_request",
     "error": "Invalid entity_type", "details": {"rule": "invalid_entity_type"}},
]


def _indexed(rows: list[dict[str, Any]]):
    """The rows of a bulk answer, numbered by position."""
    return lambda index: {**rows[index % len(rows)], "index": index}


class _AnsweredRows(httpx.AsyncBaseTransport):
    """The real Registry, except that one route answers 200 with one row per
    item, built by ``row``."""

    def __init__(self, inner: httpx.AsyncBaseTransport, path: str, row: Any) -> None:
        self.inner, self.path, self.row = inner, path, row

    async def handle_async_request(self, request) -> httpx.Response:
        if request.url.path.endswith(self.path):
            asked = json.loads(request.content)
            rows = [self.row(i) for i in range(len(asked))]
            return httpx.Response(200, json={"results": rows, "total": len(rows)})
        return await self.inner.handle_async_request(request)


@pytest.fixture
def registry_rows():
    """Install a Registry that answers one route's rows as ``row`` says, and
    the rest as the in-process Registry does."""
    def install(path: str, row: Any) -> _AnsweredRows:
        import wip_auth.registry_client as base

        transport = _AnsweredRows(base._registry_transport, path, row)
        previous = set_registry_transport(transport)
        installed.append(previous)
        return transport

    installed: list[Any] = []
    try:
        yield install
    finally:
        _restore(installed[-1] if installed else None)


def _restore(previous) -> None:
    if previous is None:
        clear_registry_transport()
    else:
        set_registry_transport(previous)


def _client() -> RegistryClient:
    return RegistryClient(base_url="http://registry.test", api_key="k")


def _rule(fields: dict[str, Any]) -> str | None:
    return (fields.get("details") or {}).get("rule")


# -- minting a document id -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("row", FAULT_ROWS)
async def test_a_registry_that_failed_to_write_the_entry_is_an_outage(registry_rows, row):
    registry_rows(REGISTER_PATH, _indexed([row]))
    with pytest.raises(RegistryUnreachableError) as info:
        await _client().generate_document_id("T1", "ns", {"a": 1})
    fields = error_fields(info.value)
    assert fields["error_code"] == "registry_error", fields
    assert _rule(fields) == "registry_unavailable", fields


@pytest.mark.asyncio
@pytest.mark.parametrize("row", REFUSAL_ROWS)
async def test_a_row_that_settled_the_key_stays_a_refusal(registry_rows, row):
    """Nothing about the Registry failed, so a retry would meet the same
    answer: no outage rule, and the item keeps the code the row gave it."""
    registry_rows(REGISTER_PATH, _indexed([row]))
    with pytest.raises(RegistryError) as info:
        await _client().generate_document_id("T1", "ns", {"a": 1})
    assert not isinstance(info.value, RegistryUnreachableError)
    assert "details" not in error_fields(info.value)


# -- the file id, minted outside the client's transport ----------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("row", FAULT_ROWS)
async def test_a_file_id_the_registry_could_not_write_is_an_outage(httpx_mock, row):
    """An upload mints its file id with its own Registry call. A row coded for
    the Registry's failure answers 503, like a Registry that was unreachable."""
    httpx_mock.add_response(
        url=f"http://registry.test{REGISTER_PATH}",
        json={"results": [{**row, "index": 0}]},
    )
    with pytest.raises(RegistryUnreachableError) as info:
        await FileService()._generate_file_id(
            _client(), "checksum-value", "tester", namespace="ns",
        )
    assert _rule(error_fields(info.value)) == "registry_unavailable"
    assert _file_error_status(
        FileServiceError(str(info.value), "registry_error", rule="registry_unavailable")
    ) == 503


@pytest.mark.asyncio
async def test_a_file_id_the_registry_refused_stays_a_refusal(httpx_mock):
    httpx_mock.add_response(
        url=f"http://registry.test{REGISTER_PATH}",
        json={"results": [{**REFUSAL_ROWS[0], "index": 0}]},
    )
    with pytest.raises(RegistryError) as info:
        await FileService()._generate_file_id(
            _client(), "checksum-value", "tester", namespace="ns",
        )
    assert not isinstance(info.value, RegistryUnreachableError)
    assert _file_error_status(FileServiceError(str(info.value), "registry_error")) == 502


# -- the bulk answer's rows, and the auto-synonym stage ----------------------


def test_a_bulk_mint_row_that_failed_is_reported_as_the_outage():
    """The bulk id mint hands its rows to Stage 4 unchanged; the item a fault
    row describes carries the outage rule, exactly as the single-item path
    reports the same fault. A row that settled its item keeps what it said."""
    outage = _registry_error_outcome(0, {"status": "error", "error_code": "internal_error",
                                         "error": FAULT})
    assert outage.result.error_code == "registry_error", outage
    assert outage.result.details["rule"] == "registry_unavailable", outage

    refused = _registry_error_outcome(1, {
        "status": "error", "error_code": "not_found",
        "error": "Namespace 'ns' does not exist or is not active",
        "details": {"rule": "namespace"},
    })
    assert refused.result.error_code == "not_found", refused
    assert refused.result.details["rule"] == "namespace", refused


@pytest.mark.asyncio
async def test_auto_synonym_rows_are_read_one_by_one(registry_rows):
    """One document's synonym failed because the Registry could not write it,
    another's because its key was taken: both documents fail, but only the
    first reads as an outage, and the document whose row said ``added`` is
    untouched."""
    rows = [
        {"status": "error", "error_code": "internal_error", "error": FAULT},
        {"status": "error", "error_code": "synonym_conflict", "error": "key taken by DOC-9"},
        {"status": "added"},
    ]
    registry_rows(SYNONYMS_PATH, _indexed(rows))
    documents = [{"document_id": f"d{i}", "template_value": "T", "identity_hash": f"h{i}",
                  "has_identity_fields": True} for i in range(3)]

    failures = await _client().register_auto_synonyms_per_item(documents, namespace="ns")

    assert [f is None for f in failures] == [False, False, True], failures
    assert failures[0].outage and FAULT in failures[0].reason
    assert not failures[1].outage and "key taken by DOC-9" in failures[1].reason


@pytest.mark.asyncio
async def test_a_document_whose_row_the_answer_omits_is_left_without_an_answer(
    registry_rows,
):
    """A row that cannot be read says nothing about its document, which is not
    a refusal of what that document sent."""
    registry_rows(SYNONYMS_PATH, lambda index: "not-a-row" if index == 0 else {"index": index, "status": "added"})
    documents = [{"document_id": f"d{i}", "template_value": "T", "identity_hash": f"h{i}",
                  "has_identity_fields": True} for i in range(2)]

    failures = await _client().register_auto_synonyms_per_item(documents, namespace="ns")

    assert failures[0] is not None and failures[0].outage, failures
    assert failures[1] is None, failures


# -- end to end --------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_import_stops_on_a_registry_that_could_not_write_the_entry(
    client: AsyncClient, auth_headers, registry_rows,
):
    """The Registry is up and answers 200 to every id registration, but its
    write failed: the first row meets the outage and the import stops there,
    the rows after it skipped. Before, every row read as refused and the job
    completed."""
    registry_rows(REGISTER_PATH, _indexed(FAULT_ROWS[:1]))
    job_id = (await start_import(client, auth_headers, ROWS))["job_id"]
    job = await finish_job(client, auth_headers, job_id, status="failed")
    assert "stopped at row 2" in job["error"], job
    report = job["result"]
    assert (report["succeeded"], report["failed"], report["skipped"]) == (0, 1, 2), report
    [error] = report["errors"]
    assert error["error_code"] == "registry_error", error
    assert _rule(error) == "registry_unavailable", error
