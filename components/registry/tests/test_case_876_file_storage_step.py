"""CASE-876 — the namespace-deletion journal deletes stored objects via document-store.

The Registry's own object-store step was only built when MINIO_URL was set,
which no deployer ever did, and it authenticated with HTTP basic auth, which
MinIO and Garage both reject. Every namespace deletion therefore reported
"completed" while leaving its stored files behind. The step is now always
built when the namespace has files, and it sends the journal's persisted
storage keys to document-store, which owns the storage client.
"""

import httpx
import pytest

import registry.services.namespace_deletion as mod
from registry.models.deletion_journal import DeletionStep
from registry.services.namespace_deletion import NamespaceDeletionService

DOC_STORE = "http://document-store.test"


class _Recorder:
    """Stands in for httpx.AsyncClient; answers each POST from `respond`."""

    def __init__(self, respond):
        self.respond = respond
        self.posts: list[tuple[str, dict, dict]] = []

    def __call__(self, *a, **kw):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        self.posts.append((url, json, headers))
        return self.respond(json)


class _Response:
    def __init__(self, status_code: int, body: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._body = body or {}
        self.text = text

    def json(self):
        return self._body


def _all_deleted(payload: dict) -> _Response:
    return _Response(200, {
        "namespace": payload["namespace"],
        "deleted": len(payload["storage_keys"]),
        "refused": [],
        "failed": [],
    })


@pytest.fixture
def service():
    svc = NamespaceDeletionService()
    svc._document_store_url = DOC_STORE
    return svc


def _step(keys: list[str], store: str = "file_storage") -> DeletionStep:
    return DeletionStep(order=1, store=store, action="delete_objects", storage_keys=keys)


async def test_journal_builds_the_step_without_any_storage_env(client, monkeypatch):
    # `client` initialises Beanie; _build_journal needs it for the Mongo steps.
    for var in ("MINIO_URL", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY", "MINIO_BUCKET"):
        monkeypatch.delenv(var, raising=False)
    svc = NamespaceDeletionService()

    async def keys(prefix):
        for k in ("k1", "k2"):
            yield k

    monkeypatch.setattr(svc, "_iter_storage_keys", keys)
    journal = await svc._build_journal("probe-ns", False, None, [], namespace_id="test-namespace-id")

    first = journal.steps[0]
    assert first.store == "file_storage"
    assert await mod.step_storage_keys(first) == ["k1", "k2"]
    # It is the first step, so it runs before any metadata (the files
    # records included) is deleted.
    assert all(s.order > first.order for s in journal.steps[1:])


async def test_keys_go_to_document_store_in_batches(service, monkeypatch):
    rec = _Recorder(_all_deleted)
    monkeypatch.setattr(mod.httpx, "AsyncClient", rec)
    keys = [f"k{i}" for i in range(2500)]
    step = _step(keys)

    deleted = await service._execute_step(step, "probe-ns", "journal-1")

    assert deleted == 2500
    assert step.error is None
    assert [len(p[1]["storage_keys"]) for p in rec.posts] == [1000, 1000, 500]
    url, payload, headers = rec.posts[0]
    assert url == f"{DOC_STORE}/api/document-store/files/storage/delete"
    assert payload["namespace"] == "probe-ns"
    # The request names the deletion and the step, so document-store can
    # delete only what this step's journal recorded.
    assert payload["journal_id"] == "journal-1"
    assert payload["step_order"] == 1
    assert headers == {"X-API-Key": mod._service_api_key()}


async def test_legacy_minio_step_runs_the_same_way(service, monkeypatch):
    rec = _Recorder(_all_deleted)
    monkeypatch.setattr(mod.httpx, "AsyncClient", rec)

    assert await service._execute_step(
        _step(["k1"], store="minio"), "probe-ns", "journal-1"
    ) == 1
    assert len(rec.posts) == 1


async def test_refused_and_failed_keys_degrade_the_step(service, monkeypatch):
    def respond(payload):
        return _Response(200, {
            "deleted": 1,
            "refused": [{"storage_key": "k2", "owner_namespaces": ["other"]}],
            "failed": [{"storage_key": "k3", "error": "boom"}],
        })

    monkeypatch.setattr(mod.httpx, "AsyncClient", _Recorder(respond))
    step = _step(["k1", "k2", "k3"])

    assert await service._execute_step(step, "probe-ns", "journal-1") == 1
    assert step.error is not None
    assert "1 of 3" in step.error
    assert "refused" in step.error and "failed" in step.error


async def test_document_store_error_status_degrades_the_step(service, monkeypatch):
    monkeypatch.setattr(
        mod.httpx, "AsyncClient", _Recorder(lambda p: _Response(409, text="namespace is 'active'"))
    )
    step = _step(["k1"])

    assert await service._execute_step(step, "probe-ns", "journal-1") == 0
    assert "409" in step.error


async def test_unreachable_document_store_defers_the_step(service, monkeypatch):
    """Unreachable is not refused: the step is retried later, not closed degraded."""
    def respond(payload):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(mod.httpx, "AsyncClient", _Recorder(respond))
    step = _step(["k1"])

    with pytest.raises(mod._Unreachable, match="could not reach document-store"):
        await service._execute_step(step, "probe-ns", "journal-1")


async def test_missing_document_store_url_degrades_without_calling(service, monkeypatch):
    rec = _Recorder(_all_deleted)
    monkeypatch.setattr(mod.httpx, "AsyncClient", rec)
    service._document_store_url = None
    step = _step(["k1"])

    assert await service._execute_step(step, "probe-ns", "journal-1") == 0
    assert "DOCUMENT_STORE_URL" in step.error
    assert rec.posts == []


async def test_a_rerun_does_not_keep_the_previous_error(service, monkeypatch):
    monkeypatch.setattr(mod.httpx, "AsyncClient", _Recorder(_all_deleted))
    step = _step(["k1"])
    step.error = "could not reach document-store: earlier attempt"

    assert await service._execute_step(step, "probe-ns", "journal-1") == 1
    assert step.error is None


def _batches_answer(*answers):
    """Answer the n-th POST with answers[n]: an int is that many keys found
    gone, None a 400 refusing the batch."""
    calls = iter(answers)

    def respond(payload: dict) -> _Response:
        got = next(calls)
        if got is None:
            return _Response(400, text="refused")
        return _Response(200, {"deleted": got, "refused": [], "failed": []})
    return respond


async def test_a_step_counts_each_batch_once_across_runs(service, monkeypatch):
    # 1500 keys go in two batches (1000, 500). The first two runs delete the
    # first batch and are refused the second; the third is refused the first
    # and deletes the second. 1500 objects are gone, each counted once.
    step = _step([f"k{i}" for i in range(1500)])
    counts = []
    for answers in ((1000, None), (1000, None), (None, 500)):
        monkeypatch.setattr(mod.httpx, "AsyncClient", _Recorder(_batches_answer(*answers)))
        counts.append(await service._execute_step(step, "probe-ns", "journal-1"))

    assert counts == [1000, 1000, 1500]
    assert step.deleted_per_batch == [1000, 500]


async def test_a_resumed_step_keeps_the_batch_counts_of_earlier_runs(
    client, service, monkeypatch,
):
    # `client` initialises Beanie: the journal is stored and resumed.
    from registry.models.deletion_journal import DeletionJournal

    prefix = "batch-counts"
    journal = DeletionJournal(namespace_id="test-namespace-id", namespace=prefix, status="completed_with_warnings", steps=[
        DeletionStep(order=1, store="file_storage", storage_keys=[f"k{i}" for i in range(1500)],
                     status="completed_with_errors", deleted_count=1000,
                     deleted_per_batch=[1000, 0], error="400 refused"),
    ])
    await journal.insert()
    monkeypatch.setattr(service, "start_recovery", lambda: None)
    monkeypatch.setattr(mod.httpx, "AsyncClient", _Recorder(_batches_answer(None, 500)))

    resumed = await service.resume_deletion(prefix)

    assert resumed.steps[0].deleted_count == 1500
    stored = await DeletionJournal.find_one({"namespace": prefix})
    assert stored.steps[0].deleted_per_batch == [1000, 500]
    assert stored.steps[0].deleted_count == 1500
