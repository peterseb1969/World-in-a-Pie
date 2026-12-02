"""An unanswered active-version lookup is not "no active version" (CASE-1420).

The eager ensure asks Template Store for a template's latest ACTIVE version
when the version in hand is inactive. That lookup answered None for both
"none is active" and "Template Store did not answer", and the second reading
travelled on as the first: ``_force_drop`` saw no active version plus no
documents, skipped its drop, and the job said the template has no active
version — an outage reported as a fact about the template.

Pinned here: a store that cannot answer fails the job, before anything is
dropped; an answer of "none is active" still skips the eager ensure and the
force drop with the note, unchanged. And a 200 whose body is not a listing
answers nothing either: it fails the job as the outage it is, instead of
reading as an empty result (CASE-1453).
"""

from unittest.mock import AsyncMock

import httpx
import pytest

from reporting_sync import batch_sync
from reporting_sync.batch_sync import SourceUnavailable
from reporting_sync.models import BatchSyncStatus

from .test_case_1161_run_batch_sync import _job, _template, svc  # noqa: F401  # fixture

TPL_LIST = "/api/template-store/templates"


def _answer(monkeypatch, handle):
    """Route Template Store's two read doors through `handle`."""
    real = httpx.AsyncClient
    monkeypatch.setattr(
        batch_sync.httpx, "AsyncClient",
        lambda *a, **k: real(*a, transport=httpx.MockTransport(handle), **k),
    )


def _refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused")


def _answered_http_503(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, json={"detail": "draining"})


def _no_active_row(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"items": [], "total": 0})


@pytest.mark.asyncio
@pytest.mark.parametrize("handle", [_refuse, _answered_http_503], ids=["unreachable", "http-503"])
async def test_an_unanswered_lookup_is_not_read_as_no_active_version(svc, monkeypatch, handle):  # noqa: F811
    _answer(monkeypatch, handle)

    with pytest.raises(SourceUnavailable):
        await svc._fetch_latest_active_version("CT_X", "ct")


@pytest.mark.asyncio
async def test_an_answer_of_none_is_still_an_answer(svc, monkeypatch):  # noqa: F811
    _answer(monkeypatch, _no_active_row)

    assert await svc._fetch_latest_active_version("CT_X", "ct") is None


@pytest.mark.asyncio
async def test_the_outage_names_the_store_and_what_was_asked(svc, monkeypatch):  # noqa: F811
    _answer(monkeypatch, _answered_http_503)

    with pytest.raises(SourceUnavailable, match=r"Template Store answered HTTP 503.*CT_X"):
        await svc._fetch_latest_active_version("CT_X", "ct")


@pytest.mark.asyncio
async def test_a_force_run_fails_and_drops_nothing_when_the_store_cannot_answer(
    svc, monkeypatch  # noqa: F811
):
    _answer(monkeypatch, _refuse)
    svc._fetch_documents = AsyncMock(return_value=([], 0, None))
    svc.schema_manager.drop_relations_for_template = AsyncMock(return_value=[])
    template = {**_template(2, ["a"], strategy="latest_only"), "status": "inactive"}

    job = _job()
    await svc._run_batch_sync(job, template, force=True, page_size=10)

    assert job.status == BatchSyncStatus.FAILED
    assert "connection refused" in job.error_message
    assert "no active version" not in job.error_message
    svc.schema_manager.drop_relations_for_template.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_force_run_still_skips_the_drop_when_nothing_is_active(svc):  # noqa: F811
    # The contrast the fix turns on: an ANSWER of "no active version" keeps
    # the documented skip and its note (CASE-1263), untouched.
    svc._fetch_latest_active_version = AsyncMock(return_value=None)
    svc._fetch_documents = AsyncMock(return_value=([], 0, None))
    svc.schema_manager.drop_relations_for_template = AsyncMock(return_value=[])
    template = {**_template(2, ["a"], strategy="latest_only"), "status": "inactive"}

    job = _job()
    await svc._run_batch_sync(job, template, force=True, page_size=10)

    assert job.status == BatchSyncStatus.COMPLETED
    assert "nothing dropped" in job.error_message
    svc.schema_manager.drop_relations_for_template.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreadable_resolution_of_the_active_version_fails_too(svc, monkeypatch):  # noqa: F811
    # The listing hands back an extending row; resolving it is a second read,
    # and a refused second read is not an answer of "none is active" either.
    def listing_then_refuse(request: httpx.Request) -> httpx.Response:
        if request.url.path == TPL_LIST:
            return httpx.Response(200, json={
                "items": [{"template_id": "TPL-1", "value": "CT_X", "version": 1,
                          "status": "active", "extends": "TPL-PARENT", "fields": []}],
                "total": 1,
            })
        return httpx.Response(503, json={"detail": "draining"})

    _answer(monkeypatch, listing_then_refuse)

    with pytest.raises(SourceUnavailable, match="could not be read resolved"):
        await svc._fetch_latest_active_version("CT_X", "ct")


def _empty_object(request: httpx.Request) -> httpx.Response:
    """A 200 that is a well-formed body and not a listing: no items, no total."""
    return httpx.Response(200, json={})


def _not_json(request: httpx.Request) -> httpx.Response:
    """A 200 carrying something else entirely — a proxy's error page."""
    return httpx.Response(
        200, text="<html>502 Bad Gateway</html>",
        headers={"content-type": "text/html"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handle", [_empty_object, _not_json], ids=["body-without-items", "body-not-json"]
)
@pytest.mark.parametrize(
    "ask",
    [
        lambda service: service._fetch_latest_active_version("CT_X", "ct"),
        lambda service: service._list_templates(),
        lambda service: service._fetch_documents("TPL-1", 1, 10),
    ],
    ids=["active-versions", "template-listing", "documents-page"],
)
async def test_a_200_with_an_unusable_body_is_an_outage(svc, monkeypatch, handle, ask):  # noqa: F811
    _answer(monkeypatch, handle)

    with pytest.raises(SourceUnavailable, match="answered 200 with an unusable body"):
        await ask(svc)


@pytest.mark.asyncio
async def test_the_unusable_body_names_the_store_and_the_question(svc, monkeypatch):  # noqa: F811
    _answer(monkeypatch, _empty_object)

    with pytest.raises(
        SourceUnavailable,
        match=r"Document Store's listing of documents of template TPL-1 "
              r"answered 200 with an unusable body",
    ):
        await svc._fetch_documents("TPL-1", 1, 10)


@pytest.mark.asyncio
async def test_a_documents_page_without_a_total_is_an_outage(svc, monkeypatch):  # noqa: F811
    # items alone would answer the probe with nothing, and a force run that
    # believes it drops the template's tables and completes as "ensured empty".
    _answer(monkeypatch, lambda request: httpx.Response(200, json={"items": []}))

    with pytest.raises(SourceUnavailable, match="no total count"):
        await svc._fetch_documents("TPL-1", 1, 10)


@pytest.mark.asyncio
async def test_a_force_run_drops_nothing_when_the_documents_page_is_unusable(
    svc, monkeypatch  # noqa: F811
):
    # The probe's answer gates the drop: an HTTP 200 whose body says nothing
    # about the documents is not an answer of "there are none".
    def docs_unusable(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/document-store"):
            return _empty_object(request)
        return _no_active_row(request)

    _answer(monkeypatch, docs_unusable)
    svc.schema_manager.drop_relations_for_template = AsyncMock(return_value=[])
    template = {**_template(2, ["a"], strategy="latest_only"), "status": "inactive"}

    job = _job()
    await svc._run_batch_sync(job, template, force=True, page_size=10)

    assert job.status == BatchSyncStatus.FAILED
    assert "unusable body" in job.error_message
    assert "no active version" not in job.error_message
    svc.schema_manager.drop_relations_for_template.assert_not_awaited()
