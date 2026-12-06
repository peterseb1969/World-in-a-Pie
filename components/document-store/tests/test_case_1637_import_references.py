"""Reference and term columns through the import job, end to end.

Each row runs the single-document create, but in a background job, from a
cell that is text. What the import adds on top of a create is pinned here:

- A reference cell resolves like a reference in a create: by the target's
  identity value, narrowed by the field's target_templates (a document of
  another template carrying the same value does not make it ambiguous).
- A reference that resolves to nothing fails its row with
  reference_not_found in the row's errors; the other rows are written, and
  the report counts each.
- A qualified NS:VALUE cell resolves in the namespace it names.
- A reference into a closed namespace: a writer who can read it may import
  it; one who cannot gets reference_not_found on that row, exactly as for a
  target that does not exist, and the job still completes.
- A term cell reaches term resolution as written: a value with colons (an
  OBO id) is not split. A term value is opaque; the namespace of its
  vocabulary is the template's terminology_ref, not part of the cell.
- Each written row publishes one document event (created or updated), and
  an unchanged row publishes none: those events are what the reporting
  tables are built from.
"""

import json
import uuid

import pytest
from httpx import AsyncClient

from document_store.models.document import Document
from document_store.services import document_service as ds
from document_store.services import validation_service as vs
from document_store.services.nats_client import EventType

from .test_case_1140_import import finish_job

URL = "/api/document-store/import"
DOCS = "/api/document-store/documents"
READER = {"X-API-Key": "test_xns_reader_key"}  # writes 'wip', reads 'xns-closed'
WRITER = {"X-API-Key": "test_xns_writer_key"}  # writes 'wip', cannot read 'xns-closed'


def _tag() -> str:
    return uuid.uuid4().hex[:8]


async def _doc(client: AsyncClient, headers: dict, template: str, namespace: str, data: dict) -> str:
    response = await client.post(
        DOCS, headers=headers,
        json=[{"template_id": f"wip:{template}", "namespace": namespace, "data": data}],
    )
    assert response.status_code == 200, response.text
    [result] = response.json()["results"]
    assert result["status"] == "created", result
    return result["document_id"]


async def _import(
    client: AsyncClient, headers: dict, template: str, header: list[str], rows: list[list[str]],
) -> dict:
    lines = [",".join(header), *(",".join(r) for r in rows)]
    response = await client.post(
        URL, headers=headers,
        files={"file": ("data.csv", "\n".join(lines).encode(), "text/csv")},
        data={"template_id": template, "namespace": "wip",
              "column_mapping": json.dumps({h: h for h in header})},
    )
    assert response.status_code == 202, response.text
    return (await finish_job(client, headers, response.json()["job_id"]))["result"]


async def _reference_of(name: str) -> str | None:
    doc = await Document.find_one({"data.name": name, "namespace": "wip"})
    assert doc is not None, name
    refs = [r for r in doc.references if r["field_path"] == "ref"]
    return refs[0]["resolved"]["document_id"] if refs else None


def _row_error_codes(report: dict, row: int) -> list[str]:
    [error] = [e for e in report["errors"] if e["row"] == row]
    assert error["error_code"] == "validation_failed", error
    return [e["code"] for e in error["details"]["errors"]]


@pytest.mark.asyncio
async def test_a_reference_column_resolves_and_a_miss_fails_only_its_row(
    client: AsyncClient, auth_headers: dict,
):
    t = _tag()
    chapter = await _doc(client, auth_headers, "CHAPTER_Q", "wip", {"title": f"Ch-{t}"})
    # A scene carrying the same title: the field's target_templates
    # (CHAPTER_Q) narrow the value to the chapter.
    await _doc(client, auth_headers, "SCENE_Q", "wip", {"title": f"Ch-{t}"})

    report = await _import(client, auth_headers, "HOLDER_Q", ["name", "ref"], [
        [f"H1-{t}", f"Ch-{t}"],
        [f"H2-{t}", f"Missing-{t}"],
        [f"H3-{t}", chapter],
    ])

    assert (report["succeeded"], report["failed"], report["created"]) == (2, 1, 2), report
    assert _row_error_codes(report, 3) == ["reference_not_found"]
    assert await _reference_of(f"H1-{t}") == chapter
    assert await _reference_of(f"H3-{t}") == chapter

    # The scene does bear the value: a field that targets both templates
    # finds two documents and refuses the row as ambiguous.
    both = await _import(client, auth_headers, "HOLDER_TWO_Q", ["name", "ref"], [[f"H4-{t}", f"Ch-{t}"]])
    assert _row_error_codes(both, 2) == ["ambiguous_reference"]


@pytest.mark.asyncio
async def test_a_qualified_cell_resolves_in_the_namespace_it_names(
    client: AsyncClient, auth_headers: dict,
):
    t = _tag()
    here = await _doc(client, auth_headers, "CHAPTER_Q", "wip", {"title": f"Q-{t}"})
    there = await _doc(client, auth_headers, "CHAPTER_Q", "other-ns", {"title": f"Q-{t}"})

    report = await _import(client, auth_headers, "HOLDER_Q", ["name", "ref"], [
        [f"Bare-{t}", f"Q-{t}"],
        [f"Qualified-{t}", f"other-ns:Q-{t}"],
    ])

    assert (report["succeeded"], report["failed"]) == (2, 0), report
    assert await _reference_of(f"Bare-{t}") == here
    assert await _reference_of(f"Qualified-{t}") == there


@pytest.mark.asyncio
async def test_a_reference_into_a_closed_namespace_needs_read(
    client: AsyncClient, auth_headers: dict,
):
    t = _tag()
    closed = await _doc(client, auth_headers, "CHAPTER_Q", "xns-closed", {"title": f"X-{t}"})

    read = await _import(client, READER, "HOLDER_Q", ["name", "ref"], [[f"R-{t}", closed]])
    assert (read["succeeded"], read["failed"]) == (1, 0), read
    assert await _reference_of(f"R-{t}") == closed

    # By id and by qualified value alike, the refusal reads as a target that
    # does not exist; the job completes (finish_job checks "complete").
    await _doc(client, auth_headers, "CHAPTER_Q", "wip", {"title": f"Open-{t}"})
    refused = await _import(client, WRITER, "HOLDER_Q", ["name", "ref"], [
        [f"W1-{t}", closed], [f"W2-{t}", f"xns-closed:X-{t}"], [f"W3-{t}", f"Open-{t}"],
    ])
    assert (refused["succeeded"], refused["failed"]) == (1, 2), refused
    assert _row_error_codes(refused, 2) == ["reference_not_found"]
    assert _row_error_codes(refused, 3) == ["reference_not_found"]
    assert "candidates" not in json.dumps(refused["errors"])


@pytest.mark.asyncio
async def test_a_term_cell_reaches_resolution_as_written(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    mock = vs.get_def_store_client()
    asked: list[str] = []

    async def recording(items, namespace=None):
        asked.extend(i["value"] for i in items)
        return [{"valid": True, "matched_term": {"term_id": "0190b000-0000-7000-8000-00000000a637",
                                                  "value": i["value"]}} for i in items]

    monkeypatch.setattr(mock, "validate_values_bulk", recording)
    report = await _import(
        client, auth_headers, "PERSON",
        ["national_id", "first_name", "last_name", "gender"],
        [["163700001", "Ann", "Lee", "GO:0000278"]],
    )
    assert report["succeeded"] == 1, report
    assert asked == ["GO:0000278"]


@pytest.mark.asyncio
async def test_each_written_row_publishes_one_event(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    published: list[str] = []

    async def record(event_type, payload, changed_by=None):
        published.append(event_type)

    monkeypatch.setattr(ds, "publish_document_event", record)
    header = ["national_id", "first_name", "last_name"]
    await _import(client, auth_headers, "PERSON", header,
                  [["163700002", "Ann", "Lee"], ["163700003", "Bob", "Lee"]])
    assert published == [EventType.DOCUMENT_CREATED, EventType.DOCUMENT_CREATED]

    published.clear()
    report = await _import(client, auth_headers, "PERSON", header,
                           [["163700002", "Ann", "Lee"], ["163700003", "Bea", "Lee"]])
    assert (report["unchanged"], report["updated"]) == (1, 1), report
    assert published == [EventType.DOCUMENT_UPDATED]
