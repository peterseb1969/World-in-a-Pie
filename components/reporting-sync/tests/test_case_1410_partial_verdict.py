"""A store's verdict is read whatever status it arrives on.

Provenance: CASE-1410. The aggregator's rule was "any status but 200 = the
store gave no verdict", and it dropped the body with the status. A store whose
scan could not check everything answered exactly that way — template-store sent
its findings and its skipped checks at 503 — so during a def-store outage the
aggregate named the store unavailable, its orphans vanished, and
`wip-toolkit status --integrity` reported none of what the store had found.

The convention now: a verdict travels at 200 (a scan that answered is not an
outage of the scanner), and a reader folds a parseable verdict whatever the
status. `services_unavailable` is reserved for a store that gave nothing to
read — unreachable, or an answer that is not a scan result.
"""

from __future__ import annotations

import pytest

from .test_case_1213_low_findings import P, _call, _integrity_upstream

CLEAN_TPL = {"status": "healthy", "summary": {}}
CLEAN_DOC = {"status": "healthy", "summary": {"total_documents": 5, "documents_checked": 5}}


def _issue(severity: str, **ids) -> dict:
    return {"type": "orphaned_terminology_ref", "severity": severity,
            "reference": "GENDER", "message": "gone", **ids}


@pytest.mark.asyncio
async def test_a_verdict_at_503_keeps_its_findings(monkeypatch):
    """The shape template-store used to send: real findings, some references
    unchecked, on a failure status. The findings reach the aggregate and the
    store is named incomplete, not unavailable."""
    _integrity_upstream(
        monkeypatch,
        {
            "status": "error",
            "summary": {"total_templates": 12, "templates_with_issues": 1,
                        "orphaned_terminology_refs": 1, "checks_skipped": 3},
            "issues": [_issue("error", template_id="t1", template_value="T1")],
            "checks_skipped": [{"template_id": "t2", "template_version": 1,
                               "reference": "COUNTRY", "reason": "Def-Store did not answer"}],
        },
        CLEAN_DOC,
        template_status=503,
    )
    body = (await _call("GET", f"{P}/health/integrity")).json()
    assert body["services_unavailable"] == []
    assert body["services_checked"] == ["template-store", "document-store"]
    assert body["services_incomplete"] == ["template-store"]
    assert body["summary"]["orphaned_terminology_refs"] == 1
    assert body["summary"]["total_templates"] == 12
    assert [i["entity_id"] for i in body["issues"]] == ["t1"]
    assert body["status"] == "error"


@pytest.mark.asyncio
async def test_a_failure_status_is_never_a_full_scan(monkeypatch):
    """A store that answers 503 without naming a skipped check still did not
    finish: it is not listed as a scan that checked everything."""
    _integrity_upstream(
        monkeypatch,
        {"status": "healthy", "summary": {"total_templates": 4}},
        CLEAN_DOC,
        template_status=503,
    )
    body = (await _call("GET", f"{P}/health/integrity")).json()
    assert body["services_unavailable"] == []
    assert body["services_incomplete"] == ["template-store"]
    assert body["services_truncated"] == []
    assert body["status"] == "incomplete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,store_body",
    [
        # An error envelope says nothing about the data: no verdict.
        (503, {"detail": "Def-Store did not answer"}),
        # A 200 with nothing to read is no verdict either — and never reads as
        # a scan that came back clean.
        (200, {}),
        (200, {"summary": {"total_templates": 3}}),
    ],
)
async def test_an_answer_with_no_verdict_names_the_store_unavailable(
    monkeypatch, status, store_body,
):
    _integrity_upstream(monkeypatch, store_body, CLEAN_DOC, template_status=status)
    body = (await _call("GET", f"{P}/health/integrity")).json()
    assert body["services_unavailable"] == ["template-store"]
    assert body["services_incomplete"] == []
    assert body["status"] == "partial"


@pytest.mark.asyncio
async def test_a_store_that_never_answers_costs_only_its_own_verdict(monkeypatch):
    """One dead store leaves the other's findings intact and is named."""
    _integrity_upstream(
        monkeypatch,
        {"status": "error", "issues": [_issue("error", template_id="t1")],
         "summary": {"total_templates": 7, "orphaned_terminology_refs": 1}},
        CLEAN_DOC,
        document_status=None,
    )
    body = (await _call("GET", f"{P}/health/integrity")).json()
    assert body["services_unavailable"] == ["document-store"]
    assert body["services_checked"] == ["template-store"]
    assert body["summary"]["orphaned_terminology_refs"] == 1
    assert body["summary"]["total_documents"] == 0
    # A store that never answered outranks a finding: partial says this is not
    # a whole-instance verdict, whatever it found.
    assert body["status"] == "partial"


@pytest.mark.asyncio
async def test_the_retired_spelling_of_incomplete_is_still_read(monkeypatch):
    """An older template-store answered `unknown` for unchecked references; a
    mixed-version install must still name it incomplete, not clean."""
    _integrity_upstream(
        monkeypatch, {"status": "unknown", "summary": {"total_templates": 2,
                                                      "checks_skipped": 1}},
        CLEAN_DOC,
    )
    body = (await _call("GET", f"{P}/health/integrity")).json()
    assert body["services_incomplete"] == ["template-store"]
    assert body["services_unavailable"] == []
    assert body["status"] == "incomplete"
