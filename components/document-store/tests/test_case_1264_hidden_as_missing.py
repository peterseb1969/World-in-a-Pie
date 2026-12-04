"""A document or file in a namespace the caller cannot read answers exactly as an
id that names nothing, for a key scoped to several namespaces too.

Provenance: CASE-1264 (commit-review backfill, ee9b8eac R2). A key scoped to
more than one namespace has no namespace to resolve an id in, so the id
passes through unresolved: an unknown id then got the door's own miss
("Document not found"), a hidden one "Could not resolve document_id … in
namespace 'None'". The doors now answer a hidden id with miss_detail, as
def-store and template-store do: the same text either way.

Both key modes run on every door, because their misses differ (the ghost bed
test_case_1300_ghost_answers_as_missing.py compares the same two modes): a key
scoped to one namespace resolves ids there, so a canonical id of another
namespace passes the Registry check, the door reads the row, and its read gate is
what answers; a key scoped to several namespaces has none to resolve in, ids pass
through unresolved, and the door's own miss is the answer.

The doors are the ten this fix gave miss_detail to: six under /documents and
four under /files.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.conftest import SAMPLE_TEMPLATES
from tests.test_files import _insert_file, file_client  # noqa: F401 — fixtures
from wip_auth.resolve import EntityNotFoundError, resolve_entity_id

DOCS = "/api/document-store/documents"
FILES = "/api/document-store/files"
# Scoped to 'wip' alone: ids resolve there, and 'xns-closed' is invisible to it.
SINGLE_NS = {"X-API-Key": "test_xns_writer_key"}
# Scoped to 'wip' and 'xns-closed': no namespace to resolve an id in, and
# 'test-ns' is invisible to it.
MULTI_NS = {"X-API-Key": "test_xns_reader_key"}
# The namespace the entity hides in, and the key that cannot read it.
MODES = {"resolving": ("xns-closed", SINGLE_NS), "pass-through": ("test-ns", MULTI_NS)}

DOC_DOORS = [
    ("GET", "{id}"),
    ("GET", "{id}/versions"),
    ("GET", "{id}/versions/1"),
    ("GET", "{id}/latest"),
    ("GET", "{id}/relationships"),
    ("GET", "{id}/traverse"),
]
FILE_DOORS = [
    ("GET", "{id}"),
    ("GET", "{id}/download"),
    ("GET", "{id}/content"),
    ("GET", "{id}/documents"),
]


async def _hidden_document(client: AsyncClient, auth_headers: dict, namespace: str) -> str:
    """A stored document, written with the admin key, in a namespace neither bed
    key can read."""
    national_id = f"{uuid.uuid4().int % 10**9:09d}"  # the template wants nine digits
    response = await client.post(DOCS, headers=auth_headers, json=[{
        "namespace": namespace,
        "template_id": SAMPLE_TEMPLATES["PERSON"]["template_id"],
        "data": {
            "national_id": national_id, "first_name": "Hidden",
            "last_name": "Entry", "birth_date": "1990-01-15", "gender": "M", "age": 34,
        },
    }])
    result = response.json()["results"][0]
    assert result["status"] in ("created", "updated"), result
    return result["id"]


async def _resolves(entity_id: str, entity_type: str) -> bool:
    """Whether the Registry verifies this id in 'wip', as a single-namespace
    key's door asks it to."""
    try:
        await resolve_entity_id(entity_id, entity_type, "wip")
    except EntityNotFoundError:
        return False
    return True


async def _assert_answers_as_missing(
    client: AsyncClient, headers: dict, base: str, method: str, path: str,
    hidden_id: str, entity_type: str, resolving: bool,
) -> None:
    missing_id = str(uuid.uuid4())
    hidden = await client.request(method, f"{base}/{path.format(id=hidden_id)}", headers=headers)
    missing = await client.request(method, f"{base}/{path.format(id=missing_id)}", headers=headers)
    assert missing.status_code not in (401, 403), missing.text  # the key is in effect
    if resolving:
        assert "Could not resolve" in missing.text, missing.text  # the resolving path
        # The hidden id passes the same Registry check the unknown one fails, so
        # this answer came from the door's read gate, not from resolution.
        assert await _resolves(hidden_id, entity_type), hidden_id
    else:
        assert "None" not in missing.text, missing.text  # no namespace was searched
    assert hidden.status_code == missing.status_code, (hidden.text, missing.text)
    assert hidden.text.replace(hidden_id, "<id>") == missing.text.replace(missing_id, "<id>")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("method,path", DOC_DOORS)
async def test_a_hidden_document_answers_as_a_missing_one(
    client: AsyncClient, auth_headers: dict, mode: str, method: str, path: str,
):
    namespace, headers = MODES[mode]
    hidden_id = await _hidden_document(client, auth_headers, namespace)
    await _assert_answers_as_missing(
        client, headers, DOCS, method, path, hidden_id, "document", mode == "resolving",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("method,path", FILE_DOORS)
async def test_a_hidden_file_answers_as_a_missing_one(
    file_client: AsyncClient,  # noqa: F811 — the fixture imported for pytest to find
    auth_headers: dict, mode: str, method: str, path: str,
):
    namespace, headers = MODES[mode]
    hidden = await _insert_file(namespace=namespace)
    await _assert_answers_as_missing(
        file_client, headers, FILES, method, path, hidden.file_id, "file", mode == "resolving",
    )
