"""The aggregate mirrors what its stores were not asked to check.

Provenance: CASE-1410. `GET /health/integrity?check_term_refs=false` is the
cheaper scan that skips term references. With def-store up, every term reference
in every document went unchecked, and the answer read exactly like a full scan
that found nothing: `healthy`, with `services_unavailable`, `services_incomplete` and
`services_truncated` all empty. A reader of the convention — *tell not asked
from not scanned from could not look* — had nothing to tell them apart.

The stores now name what the caller switched off in their own summary
(`summary.checks_disabled`), and the aggregate mirrors those names. It stays a
record of the request, not a verdict: it changes no status and joins no
`services_*` list, which remain about what could not be checked.
"""

from __future__ import annotations

import pytest

from .test_case_1213_low_findings import P, _call, _integrity_upstream

CLEAN_TPL = {"status": "healthy", "summary": {}}
CLEAN_DOC = {"status": "healthy", "summary": {"total_documents": 5, "documents_checked": 5}}


@pytest.mark.asyncio
async def test_the_aggregate_mirrors_what_the_caller_switched_off(monkeypatch):
    """The cheap scan, with nothing else wrong: the answer still says term
    references were not part of it."""
    _integrity_upstream(
        monkeypatch,
        CLEAN_TPL,
        {**CLEAN_DOC, "summary": {**CLEAN_DOC["summary"], "checks_disabled": ["term_reference"]}},
    )
    body = (await _call("GET", f"{P}/health/integrity?check_term_refs=false")).json()

    assert body["checks_disabled"] == ["term_reference"]
    # Naming what was declined is not a finding: the verdict is untouched, and
    # the services_* lists stay about what could not be checked.
    assert body["status"] == "healthy"
    assert body["services_unavailable"] == []
    assert body["services_incomplete"] == []
    assert body["services_truncated"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("store_summary", [
    {},                                            # an older build sends no such field
    {"checks_disabled": []},                       # a full scan
])
async def test_a_full_scan_names_nothing_disabled(monkeypatch, store_summary):
    _integrity_upstream(
        monkeypatch, CLEAN_TPL,
        {**CLEAN_DOC, "summary": {**CLEAN_DOC["summary"], **store_summary}},
    )
    body = (await _call("GET", f"{P}/health/integrity")).json()
    assert body["checks_disabled"] == []
    assert body["status"] == "healthy"


@pytest.mark.asyncio
async def test_not_asked_and_could_not_look_are_listed_apart(monkeypatch):
    """One answer carries both: term references were not asked for, and the
    template scan's references could not be checked. The reader sees which is
    which, and only the second one moves the verdict."""
    _integrity_upstream(
        monkeypatch,
        {"status": "incomplete", "summary": {"total_templates": 4, "checks_skipped": 2}},
        {**CLEAN_DOC, "summary": {
            **CLEAN_DOC["summary"],
            "checks_disabled": ["term_reference", "identity_hash"],
        }},
    )
    body = (await _call("GET", f"{P}/health/integrity?check_term_refs=false")).json()

    assert body["checks_disabled"] == ["term_reference", "identity_hash"]
    assert body["services_incomplete"] == ["template-store"]
    assert body["status"] == "incomplete"


@pytest.mark.asyncio
async def test_a_store_that_gave_no_verdict_contributes_nothing_to_the_list(monkeypatch):
    """document-store is gone: its disabled checks are not mirrored, because no
    answer carried them — the store itself is what the reader is told about."""
    _integrity_upstream(monkeypatch, CLEAN_TPL, {"detail": "Service Unavailable"},
                       document_status=503)
    body = (await _call("GET", f"{P}/health/integrity?check_term_refs=false")).json()

    assert body["checks_disabled"] == []
    assert body["services_unavailable"] == ["document-store"]
    assert body["status"] == "partial"
