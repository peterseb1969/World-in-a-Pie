"""A reporting-sync that answers and refuses is not one that went away.

Provenance: CASE-1410. The restore's parity client mapped every non-200 to
None, the value that means "reporting-sync did not answer", and the engine read
that as the service being gone: it switched reporting off for the whole run. A
two-namespace restore started while PostgreSQL was still warming up lost both
targets' stale-reporting-schema gate from one refusal — the second namespace was
never even asked — and the run said nothing about which targets had lost the
only check that refuses a restore over shadowing tables.

Now: a refusal is an answer about one namespace, the run keeps asking about the
rest, and the targets that lost the gate are named together at the end of the
validation phase. A reporting-sync that gives no answer at all still costs the
run only one question.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from document_store.services import reporting_client
from document_store.services.backup_engine import DirectRestoreEngine
from document_store.services.reporting_client import (
    REFUSED_KEY,
    ReportingSyncClient,
    is_refused,
    refused_parity,
)
from tests.test_case_689_restore_phases import CLEAN, _engine, _reporting_stub

REFUSED = refused_parity("ns1", 503, "PostgreSQL not connected")


def _answer_with(monkeypatch, status: int, body: Any) -> None:
    """Report anything reporting-sync answers, at this status."""
    transport = httpx.MockTransport(
        lambda request: (
            httpx.Response(status, json=body) if isinstance(body, (dict, list))
            else httpx.Response(status, text=str(body))
        )
    )
    real = httpx.AsyncClient
    monkeypatch.setattr(
        reporting_client.httpx, "AsyncClient",
        lambda *a, **kw: real(
            transport=transport, **{k: v for k, v in kw.items() if k != "transport"}
        ),
    )


def _warnings(events) -> list[str]:
    return [e.message for e in events if e.phase == "warning"]


class TestTheClientTellsRefusalFromSilence:
    @pytest.mark.asyncio
    async def test_a_refusal_comes_back_as_an_answer_naming_the_reason(self, monkeypatch):
        _answer_with(monkeypatch, 503, {"detail": "PostgreSQL not connected"})
        answer = await ReportingSyncClient().parity("ns1")
        assert is_refused(answer)
        assert answer[REFUSED_KEY] is True
        assert answer["http_status"] == 503
        assert answer["verdict"] == "unverified"
        assert "PostgreSQL not connected" in answer["reasons"][0]["detail"]

    @pytest.mark.asyncio
    async def test_a_refusal_with_an_unreadable_body_is_still_an_answer(self, monkeypatch):
        _answer_with(monkeypatch, 502, "<html>bad gateway</html>")
        answer = await ReportingSyncClient().parity("ns1")
        assert is_refused(answer)
        assert "502" in answer["reasons"][0]["detail"]

    @pytest.mark.asyncio
    async def test_nothing_answering_is_no_answer(self, monkeypatch):
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        transport = httpx.MockTransport(refuse)
        real = httpx.AsyncClient
        monkeypatch.setattr(
            reporting_client.httpx, "AsyncClient",
            lambda *a, **kw: real(
                transport=transport, **{k: v for k, v in kw.items() if k != "transport"}
            ),
        )
        assert await ReportingSyncClient().parity("ns1") is None

    @pytest.mark.asyncio
    async def test_a_200_that_is_not_a_result_is_no_answer(self, monkeypatch):
        _answer_with(monkeypatch, 200, "not json at all")
        assert await ReportingSyncClient().parity("ns1") is None
        _answer_with(monkeypatch, 200, ["unexpected", "list"])
        assert await ReportingSyncClient().parity("ns1") is None


class TestARefusalStaysWithItsNamespace:
    @pytest.mark.asyncio
    async def test_every_target_still_gets_its_stale_schema_checked(self):
        """The finding: one refused precondition must not cost the run the
        gate for the namespaces after it."""
        stub = _reporting_stub(refused_parity("ns1", 503, "PostgreSQL not connected"))
        events: list[Any] = []
        eng = _engine(stub, events)
        await eng._check_reporting_precondition("ns1", drop_stale=False)
        await eng._check_reporting_precondition("ns2", drop_stale=False)
        eng._name_unchecked_preconditions()

        assert stub.parity.await_count == 2, "reporting-sync was switched off mid-run"
        assert eng._reporting is stub
        warnings = _warnings(events)
        assert any("ns1" in m and "PostgreSQL not connected" in m for m in warnings)
        assert any("ns2" in m and "PostgreSQL not connected" in m for m in warnings)
        assert any("did not run for 2 target(s)" in m for m in warnings)

    @pytest.mark.asyncio
    async def test_a_refused_precondition_leaves_the_verdict_open(self):
        """The precondition is not the phase that owns the verdict: reporting
        may be up by the time the documents are in, and then this namespace
        earns a real verdict instead of inheriting an early no."""
        eng = _engine(_reporting_stub(REFUSED), [])
        await eng._check_reporting_precondition("ns1", drop_stale=False)
        assert eng._reporting_verdicts == {}
        eng._reporting = _reporting_stub(CLEAN)
        await eng._reporting_phase_verify("ns1", skip_documents=False)
        eng._finish_reporting_verification(["ns1"], "not run")
        assert eng.result["reporting_verification"]["namespaces"]["ns1"]["status"] == (
            "verified"
        )

    @pytest.mark.asyncio
    async def test_a_refused_verification_is_recorded_and_the_run_keeps_asking(self):
        events: list[Any] = []
        eng = _engine(_reporting_stub(REFUSED), events)
        await eng._reporting_phase_verify("ns1", skip_documents=False)
        assert eng._reporting is not None, "a refusal switched reporting off"
        eng._reporting = _reporting_stub(CLEAN)
        await eng._reporting_phase_verify("ns2", skip_documents=False)
        eng._finish_reporting_verification(["ns1", "ns2"], "not run")
        verdict = eng.result["reporting_verification"]
        assert verdict["namespaces"]["ns1"]["status"] == "unverified"
        assert "PostgreSQL not connected" in verdict["namespaces"]["ns1"]["reason"]
        assert verdict["namespaces"]["ns2"]["status"] == "verified"
        assert verdict["status"] == "unverified"


class TestASilenceStillCostsOneQuestion:
    @pytest.mark.asyncio
    async def test_an_unreachable_reporting_sync_is_asked_once_and_named(self):
        """A service that gives no answer is the case the whole-run disable is
        for — but the targets that lost the gate are still listed."""
        stub = _reporting_stub(None)
        events: list[Any] = []
        eng = _engine(stub, events)
        await eng._check_reporting_precondition("ns1", drop_stale=False)
        await eng._check_reporting_precondition("ns2", drop_stale=False)
        eng._name_unchecked_preconditions()

        assert stub.parity.await_count == 1
        warnings = _warnings(events)
        assert any("ns1" in m and "unreachable" in m for m in warnings)
        assert any("ns2" in m and "did not run" in m for m in warnings)

    @pytest.mark.asyncio
    async def test_a_clean_run_names_nothing(self):
        events: list[Any] = []
        eng = _engine(_reporting_stub(CLEAN), events)
        await eng._check_reporting_precondition("ns1", drop_stale=False)
        eng._name_unchecked_preconditions()
        assert _warnings(events) == []

    @pytest.mark.asyncio
    async def test_an_engine_built_without_a_client_warns_about_nothing(self):
        """An engine built without a client — only tests do that; production
        always injects one — has no gate to lose: nothing is recorded and
        nothing is warned about."""
        events: list[Any] = []
        eng = DirectRestoreEngine(MagicMock(), None, events.append)
        await eng._check_reporting_precondition("ns1", drop_stale=False)
        await eng._check_merge_reporting_precondition("ns1")
        eng._name_unchecked_preconditions()
        assert _warnings(events) == []
        assert eng._precondition_unchecked == {}
