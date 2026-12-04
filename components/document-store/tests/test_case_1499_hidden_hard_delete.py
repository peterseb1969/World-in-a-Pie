"""DELETE /files/{id}/hard answers a file in a namespace the caller cannot read
exactly as an id that names nothing.

The door asked `check_namespace_permission` for admin on the file's namespace,
which answers an invisible namespace "Namespace not found" — a text an id that
names nothing never gets, so the refusal said that the file exists and in which
namespace. It now asks `check_entity_permission`, which gives the door's own
miss, the text the other file doors already answer (files.py builds it once for
both outcomes).

The admin requirement itself is unchanged: a caller who reads the namespace but
is not admin still gets the 403.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from document_store.models.file import File
from tests.test_files import file_client  # noqa: F401 — fixture

FILES = "/api/document-store/files"
# Scoped to 'wip' and 'xns-closed': no namespace to resolve an id in, and
# 'hidden-1499' is invisible to it.
MULTI_NS = {"X-API-Key": "test_xns_reader_key"}
HIDDEN_NS = "hidden-1499"


async def _hidden_file() -> str:
    """A stored file in a namespace MULTI_NS cannot read."""
    file_id = str(uuid.uuid4())
    await File(
        namespace=HIDDEN_NS, file_id=file_id, filename="hidden.pdf",
        content_type="application/pdf", size_bytes=1024, checksum=uuid.uuid4().hex * 2,
        storage_key=file_id,
    ).insert()
    return file_id


@pytest.mark.asyncio
async def test_a_hidden_file_answers_as_a_missing_one(file_client: AsyncClient):  # noqa: F811
    hidden_id, missing_id = await _hidden_file(), str(uuid.uuid4())
    hidden = await file_client.delete(f"{FILES}/{hidden_id}/hard", headers=MULTI_NS)
    missing = await file_client.delete(f"{FILES}/{missing_id}/hard", headers=MULTI_NS)

    assert missing.status_code == 404, missing.text
    assert hidden.status_code == missing.status_code, (hidden.text, missing.text)
    assert hidden.text.replace(hidden_id, "<id>") == missing.text.replace(missing_id, "<id>")
    assert "Namespace" not in hidden.text, hidden.text


@pytest.mark.asyncio
async def test_a_reader_without_admin_on_a_visible_file_is_still_refused(
    file_client: AsyncClient,  # noqa: F811
):
    """The gate the miss hides is not loosened: 'wip' is readable by MULTI_NS,
    which holds write there, so the admin requirement still answers 403."""
    file_id = str(uuid.uuid4())
    await File(
        namespace="wip", file_id=file_id, filename="visible.pdf",
        content_type="application/pdf", size_bytes=1024, checksum=uuid.uuid4().hex * 2,
        storage_key=file_id,
    ).insert()

    response = await file_client.delete(f"{FILES}/{file_id}/hard", headers=MULTI_NS)
    assert response.status_code == 403, response.text
    assert "admin" in response.json()["detail"]
