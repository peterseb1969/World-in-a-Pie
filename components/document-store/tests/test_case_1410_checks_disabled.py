"""What the caller switched off is named in the answer.

Provenance: CASE-1410. The convention is that one integrity answer tells
*not asked* from *not scanned* from *could not look*. `truncated` and
`checks_not_run` carried the last two, but a scan run with
`check_term_refs=false` — the cheaper form that skips term references —
answered `healthy` with every unchecked list empty, indistinguishable from a
full scan that found nothing, and the validation job's record said the same
weeks later.

The summary now carries `checks_disabled`, naming the checks the request switched
off. It is a record of the request, not a finding: it never changes the verdict,
and it stays apart from `checks_not_run`, which is for a check the scan would
have done and could not.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio

from document_store.models.backup_job import BackupJob, BackupJobKind, BackupJobStatus
from document_store.models.document import Document, DocumentStatus
from document_store.services import backup_service
from document_store.services import integrity_service as svc
from document_store.services.def_store_client import DefStoreError
from document_store.services.template_store_client import TemplateStoreError

NS = "integ1410"

ACTIVE = {"status": "active", "identity_fields": [], "fields": []}


@pytest_asyncio.fixture
async def documents(session_mongo_client):
    """Two documents, each with two term references, so a run that was asked to
    check terms has work to do and one that was not has none."""
    from tests.conftest import _ensure_beanie

    await _ensure_beanie(session_mongo_client)
    await Document.find({"namespace": NS}).delete()
    for i in (1, 2):
        await Document(
            namespace=NS, document_id=f"{NS}-D{i}", template_id="T-1410",
            template_version=1, identity_hash="", version=1, data={},
            status=DocumentStatus.ACTIVE,
            term_references=[
                {"field_path": f"f{j}", "term_id": f"{NS}-TERM{i}{j}"} for j in (1, 2)
            ],
        ).insert()
    yield
    await Document.find({"namespace": NS}).delete()


class _DefStore:
    """Answers, or refuses every ask the way an unreachable service does."""

    def __init__(self, *, dead: bool = False):
        self.calls: list[str] = []
        self._dead = dead

    async def get_term(self, term_id: str) -> dict[str, Any]:
        self.calls.append(term_id)
        if self._dead:
            raise DefStoreError("connection refused", unavailable=True)
        return {"term_id": term_id}


class _TemplateStore:
    def __init__(self, *, dead: bool = False):
        self.calls: list[tuple[str, int | None]] = []
        self._dead = dead

    async def get_template(self, template_id: str | None = None, version: int | None = None,
                          **_kw: Any) -> dict[str, Any]:
        self.calls.append((template_id, version))
        if self._dead:
            raise TemplateStoreError("no route to host", unavailable=True)
        return dict(ACTIVE)


async def _scan(*, term_refs: bool, identity: bool, dead_def_store: bool = False):
    def_store, template_store = _DefStore(dead=dead_def_store), _TemplateStore()
    with (
        patch.object(svc, "get_def_store_client", return_value=def_store),
        patch.object(svc, "get_template_store_client", return_value=template_store),
    ):
        result = await svc.check_all_documents(
            namespace=NS, check_term_refs=term_refs, check_identity=identity,
        )
    return result, def_store


@pytest.mark.asyncio
@pytest.mark.parametrize(("term_refs", "identity", "disabled"), [
    (True, True, []),
    (False, True, ["term_reference"]),
    (True, False, ["identity_hash"]),
    (False, False, ["term_reference", "identity_hash"]),
])
async def test_the_answer_names_the_checks_the_request_switched_off(
    documents, term_refs, identity, disabled,
):
    """Every combination reads differently in `checks_disabled`, so a cheap scan
    is never mistaken for a full one — and none of them changes the verdict: a
    check the caller declined is not a finding and not an unchecked one."""
    result, def_store = await _scan(term_refs=term_refs, identity=identity)

    assert result.summary.checks_disabled == disabled
    assert result.summary.checks_not_run == {}
    assert result.status == "healthy", result.summary
    assert (len(def_store.calls) > 0) == term_refs


@pytest.mark.asyncio
async def test_a_check_that_was_not_asked_is_not_reported_as_unchecked(documents):
    """def-store is down, but terms were not asked for: nothing the scan tried to
    do failed, so `checks_not_run` stays empty and only `checks_disabled` says
    term references went unchecked. The two lists mean different things."""
    result, def_store = await _scan(term_refs=False, identity=True, dead_def_store=True)

    assert def_store.calls == []
    assert result.summary.checks_disabled == ["term_reference"]
    assert result.summary.checks_not_run == {}
    assert result.status == "healthy"


@pytest.mark.asyncio
async def test_a_disabled_check_and_an_unchecked_one_are_named_apart(documents):
    """One answer carries both: the pinned-version checks could not run, and term
    references were not asked. The reader sees which is which."""
    with (
        patch.object(svc, "get_def_store_client", return_value=_DefStore()),
        patch.object(svc, "get_template_store_client",
                    return_value=_TemplateStore(dead=True)),
    ):
        partial = await svc.check_all_documents(namespace=NS, check_term_refs=False)

    assert partial.summary.checks_disabled == ["term_reference"]
    # The class that was not asked for is absent from the unchecked counts;
    # the ones the scan tried and could not do are all there.
    assert "term_reference:def-store" not in partial.summary.checks_not_run
    assert partial.summary.checks_not_run == {
        "template_reference:template-store": 2,
        "identity_hash:template-store": 2,
        "mandatory_fields:template-store": 2,
    }
    assert partial.status == "incomplete"


@pytest.mark.asyncio
async def test_the_validation_job_records_what_it_was_not_asked_to_check(
    documents, session_mongo_client,
):
    """The job record is the only copy a later reader has: it must say that this
    run never looked at term references or identity hashes, not just that it
    found nothing."""
    from tests.conftest import _ensure_beanie

    await _ensure_beanie(session_mongo_client)
    job = BackupJob(
        job_id=f"val-{uuid.uuid4().hex[:16]}", kind=BackupJobKind.VALIDATE,
        namespace=NS, namespaces=[NS], created_by="test",
    )
    await job.insert()
    runner = backup_service.make_validation_runner(
        job.job_id, NS, {"check_term_refs": False, "check_identity": False},
    )
    with (
        patch.object(svc, "get_def_store_client", return_value=_DefStore()),
        patch.object(svc, "get_template_store_client", return_value=_TemplateStore()),
    ):
        task = await backup_service.start_async_job(job.job_id, runner)
        await asyncio.wait_for(task, timeout=10.0)

    updated = await BackupJob.find_one(BackupJob.job_id == job.job_id)
    assert updated is not None and updated.status == BackupJobStatus.COMPLETE
    assert updated.result["status"] == "healthy"
    assert updated.result["summary"]["checks_disabled"] == [
        "term_reference", "identity_hash",
    ]
    await job.delete()
