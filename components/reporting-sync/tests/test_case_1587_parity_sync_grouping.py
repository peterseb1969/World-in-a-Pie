"""CASE-1587 (G107 row 1): parity groups the templates whose documents reach
reporting, so a template that does not sync neither takes documents into a
count nor holds a table behind which a syncing template's documents go
unchecked.

A non-syncing shared template under a syncing owned one was folded into the
owned row's expected count though it writes no rows, giving a count_mismatch
no sync can close. A syncing shared template under a non-syncing owned one was
folded into the owned row and then skipped, so its documents were never
checked. Two shared templates on one table had the same defect between
themselves.
"""

from __future__ import annotations

import httpx
import pytest

from reporting_sync import parity

NS = "rs1587"


def _store(facets, templates):
    """A transport answering the facet listing and the template reads."""
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/template-facets"):
            return httpx.Response(200, json={"facets": facets})
        return httpx.Response(200, json=templates[request.url.path.rsplit("/", 1)[-1]])
    return handle


def _with_transport(monkeypatch, handle):
    real = httpx.AsyncClient
    monkeypatch.setattr(parity.httpx, "AsyncClient",
                        lambda *a, **k: real(*a, transport=httpx.MockTransport(handle), **k))


def _facet(template_id: str, value: str, count: int) -> dict:
    return {"template_id": template_id, "template_value": value,
            "template_namespace": "other", "document_count": count}


def _off() -> dict:
    return {"sync_enabled": False}


@pytest.mark.asyncio
async def test_a_non_syncing_shared_template_takes_no_documents_into_the_owned_count(monkeypatch):
    """It writes no rows, so the owned row's expected count must not cover its
    documents — and it stays a row of its own, which the caller counts as
    skipped rather than dropping."""
    _with_transport(monkeypatch, _store(
        [_facet("t-off", "ORDER", 5)],
        {"t-off": {"template_id": "t-off", "namespace": "other", "value": "ORDER",
                   "reporting": _off()}},
    ))
    owned = [{"template_id": "t-own", "value": "ORDER", "reporting": {"sync_enabled": True}}]
    foreign, unreadable = await parity._fetch_foreign_templates(NS, owned)
    assert unreadable == []
    assert "_count_template_ids" not in owned[0]
    assert [t["template_id"] for t in foreign] == ["t-off"]
    assert foreign[0]["_count_template_ids"] == ["t-off"]


@pytest.mark.asyncio
async def test_a_syncing_shared_template_is_checked_under_a_non_syncing_one(monkeypatch):
    """The non-syncing template is read first here: folding it into a holder
    would have skipped the syncing one's documents. The two shared templates
    share a table name, so each keeps its own row."""
    _with_transport(monkeypatch, _store(
        [_facet("t-off", "ORDER", 4), _facet("t-shared", "ORDER", 2)],
        {"t-off": {"template_id": "t-off", "namespace": "other", "value": "ORDER",
                   "reporting": _off()},
         "t-shared": {"template_id": "t-shared", "namespace": "wip", "value": "ORDER"}},
    ))
    owned = [{"template_id": "t-own", "value": "ORDER", "reporting": _off()}]
    foreign, unreadable = await parity._fetch_foreign_templates(NS, owned)
    assert unreadable == []
    assert "_count_template_ids" not in owned[0]
    assert [(t["template_id"], t["_count_template_ids"]) for t in foreign] == [
        ("t-shared", ["t-shared"]), ("t-off", ["t-off"]),
    ]
