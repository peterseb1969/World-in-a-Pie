"""A deleted file in a namespace the caller cannot read answers its content
door exactly as an id that names nothing (CASE-1264, review of 73b29b96, R1).

The door answered 409 "File has been deleted" before it checked whether the
caller can read the file's namespace, so the 409 told an outsider the file
exists. Readability is checked first now.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from document_store.models.file import FileStatus
from tests.test_files import _insert_file, auth_headers, file_client  # noqa: F401 — fixtures

FILES = "/api/document-store/files"
# Scoped to a namespace no test data lives in: it cannot read "wip".
OUTSIDER = {"X-API-Key": "test_scoped_key"}


@pytest.mark.asyncio
async def test_a_deleted_file_the_caller_cannot_read_answers_as_a_missing_one(
    file_client: AsyncClient,  # noqa: F811
):
    deleted = await _insert_file(namespace="wip", status=FileStatus.INACTIVE)
    hidden = await file_client.get(f"{FILES}/{deleted.file_id}/content", headers=OUTSIDER)
    missing = await file_client.get(f"{FILES}/{uuid.uuid4()}/content", headers=OUTSIDER)
    assert missing.status_code == 404, missing.text
    assert hidden.status_code == 404, hidden.text
    assert "deleted" not in hidden.text


@pytest.mark.asyncio
async def test_a_reader_still_learns_the_file_was_deleted(
    file_client: AsyncClient, auth_headers: dict,  # noqa: F811
):
    deleted = await _insert_file(namespace="wip", status=FileStatus.INACTIVE)
    r = await file_client.get(f"{FILES}/{deleted.file_id}/content", headers=auth_headers)
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "File has been deleted"


# ---- Edge-type filters naming another namespace (review of 73b29b96, R2) ----
# The filter is resolved through the Registry with the service's access, so an
# edge type hidden from the caller answered 200 when it existed and 404 when
# it did not. Each value is now resolved with readable=True, which answers a
# hidden one, by NS:VALUE or by id, as the miss (tests/test_case_1434_hidden_filter.py
# pins the answers end to end).


@pytest.mark.asyncio
async def test_each_filter_value_is_resolved_strict_and_readable(monkeypatch):
    from document_store.api import documents
    from wip_auth.models import UserIdentity

    calls: list[tuple[str, dict]] = []

    async def resolve(value, *_args, **kwargs):
        calls.append((value, kwargs))
        return f"T-{value}"

    monkeypatch.setattr(documents, "resolve_or_404", resolve)
    caller = UserIdentity(user_id="u", username="u", auth_method="api_key")
    ids = await documents._resolve_edge_type_filter("secret:EDGE, EDGE,", "mine", "types", caller)
    assert ids == ["T-secret:EDGE", "T-EDGE"]
    assert [value for value, _ in calls] == ["secret:EDGE", "EDGE"]
    assert all(kw.get("strict") and kw.get("readable") for _, kw in calls), calls
