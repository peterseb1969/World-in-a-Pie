"""Pytest configuration and fixtures for Template Store tests.

Uses transport injection to mount the real Registry in-process.
No mock registry, no mock resolution — all ID generation and synonym
resolution goes through the real Registry code via ASGITransport.

Def-Store client is still mocked (template-store validates terminology
references via Def-Store, which is a separate service).
"""

import json
import os
import sys
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from beanie import init_beanie
from httpx import ASGITransport, AsyncClient
from motor.motor_asyncio import AsyncIOMotorClient

# Add registry src to path for in-process mounting
_registry_src = str(Path(__file__).resolve().parents[2] / "registry" / "src")
if _registry_src not in sys.path:
    sys.path.insert(0, _registry_src)

# Use existing env vars if set, otherwise defaults for local testing
os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017/")
os.environ.setdefault("DATABASE_NAME", "wip_template_store_test")
# Under pytest-xdist every worker gets its own database — without it,
# workers wipe each other's fixtures mid-flight. Dropped at session end
# (_drop_worker_database).
_XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "")
if _XDIST_WORKER:
    os.environ["DATABASE_NAME"] = f"{os.environ['DATABASE_NAME']}_{_XDIST_WORKER}"
os.environ.setdefault("API_KEY", "test_api_key")
os.environ.setdefault("REGISTRY_URL", "http://registry")
os.environ.setdefault("REGISTRY_API_KEY", "test_api_key")
os.environ.setdefault("MASTER_API_KEY", "test_api_key")
# A non-privileged key, alongside the legacy admin key from API_KEY, so
# permission gates can be exercised: an admin key passes every check,
# which makes a gate untestable with it alone. Read by setup_auth when
# template_store.main is imported below.
os.environ.setdefault("WIP_AUTH_API_KEYS_JSON", json.dumps([{
    "name": "test-scoped",
    "key": "test_scoped_key",
    "owner": "test-scoped",
    "groups": [],
    "namespaces": ["scoped-test-ns"],
}, {
    # Writers into 'wip' that differ only in whether they can read the
    # closed namespace 'xns-closed' — the inbound-reference gate's two sides.
    "name": "test-xns-reader",
    "key": "test_xns_reader_key",
    "owner": "test-xns-reader",
    "groups": [],
    "namespaces": ["wip", "xns-closed"],
    "grants": {"wip": "write"},
}, {
    "name": "test-xns-writer",
    "key": "test_xns_writer_key",
    "owner": "test-xns-writer",
    "groups": [],
    "namespaces": ["wip"],
    "grants": {"wip": "write"},
}, {
    # Reads 'xns-closed' and nothing else: a caller with a grant, but none on
    # 'wip' (the authorization matrix, test_case_845_authz).
    "name": "test-xns-only",
    "key": "test_xns_only_key",
    "owner": "test-xns-only",
    "groups": [],
    "namespaces": ["xns-closed"],
    "grants": {"xns-closed": "read"},
}, {
    # Admin on 'wip' alone, not a privileged group.
    "name": "test-wip-admin",
    "key": "test_wip_admin_key",
    "owner": "test-wip-admin",
    "groups": [],
    "namespaces": ["wip"],
    "grants": {"wip": "admin"},
}, {
    # Read on 'wip' and nothing more: a write gate weakened to "read" lets it
    # through (test_case_845_authz).
    "name": "test-wip-reader",
    "key": "test_wip_reader_key",
    "owner": "test-wip-reader",
    "groups": [],
    "namespaces": ["wip"],
    "grants": {"wip": "read"},
}, {
    # A platform service key (wip-services, never namespace-scoped): passes
    # the privileged gates.
    "name": "test-services",
    "key": "test_services_key",
    "owner": "test-services",
    "groups": ["wip-services"],
}]))
os.environ.setdefault("DEF_STORE_URL", "http://localhost:8002")
os.environ.setdefault("DEF_STORE_API_KEY", "test_def_store_key")

# Models and apps (must be after env var setup; sorted as one block for ruff I001)
from registry.main import app as registry_app  # noqa: E402
from registry.models.composite_key_claim import CompositeKeyClaim  # noqa: E402
from registry.models.deletion_journal import DeletionJournal  # noqa: E402
from registry.models.entry import RegistryEntry  # noqa: E402
from registry.models.grant import NamespaceGrant  # noqa: E402
from registry.models.id_counter import IdCounter  # noqa: E402
from registry.models.namespace import Namespace  # noqa: E402
from registry.services.auth import AuthService  # noqa: E402
from template_store.api.auth import set_api_key  # noqa: E402
from template_store.main import app  # noqa: E402
from template_store.models.template import Template  # noqa: E402
from template_store.services import dependency_service  # noqa: E402
from template_store.services.def_store_client import DefStoreClient  # noqa: E402
from template_store.services.registry_client import RegistryClient  # noqa: E402
from wip_auth.resolve import clear_resolution_cache, set_resolve_transport  # noqa: E402

# Test terminologies that template fields reference
_TEST_TERMINOLOGIES = ("GENDER", "COUNTRY", "DOC_STATUS")


def _create_mock_def_store_client():
    """Create a mock Def-Store client for testing.

    Template-store validates terminology references via Def-Store.
    We mock this because Def-Store is a separate service not mounted
    in-process. The Registry handles ID generation and resolution;
    Def-Store handles terminology existence/validation.
    """
    mock_client = AsyncMock(spec=DefStoreClient)

    async def mock_terminology_exists(terminology_ref: str, namespace=None):
        # Accept any UUID-shaped ID (from real Registry) or known test names
        if len(terminology_ref) > 8 and "-" in terminology_ref:
            return True
        return terminology_ref in _TEST_TERMINOLOGIES

    async def mock_get_terminology(terminology_id=None, terminology_value=None, namespace=None):
        if terminology_id:
            return {"terminology_id": terminology_id, "status": "active"}
        if terminology_value in _TEST_TERMINOLOGIES:
            return {"terminology_id": f"TERM-{terminology_value}", "status": "active"}
        return None

    async def mock_validate_value(terminology_ref: str, value: str):
        return {"valid": True, "matched_term": {"term_id": "0190b000-0000-7000-0000-000000000001", "value": value}}

    async def mock_health_check():
        return True

    mock_client.terminology_exists = mock_terminology_exists
    mock_client.get_terminology = mock_get_terminology
    mock_client.validate_value = mock_validate_value
    mock_client.health_check = mock_health_check

    return mock_client


async def _register_test_terminologies(registry_transport):
    """Register test terminologies in Registry so resolution can find them.

    Mimics what def-store does: register entry + auto-synonym.
    """
    api_key = os.environ["MASTER_API_KEY"]
    headers = {"X-API-Key": api_key, "Content-Type": "application/json"}

    async with AsyncClient(transport=registry_transport, base_url="http://registry") as client:
        for value in _TEST_TERMINOLOGIES:
            # Register entry
            resp = await client.post(
                "/api/registry/entries/register",
                headers=headers,
                json=[{
                    "namespace": "wip",
                    "entity_type": "terminologies",
                    "composite_key": {"value": value, "label": value},
                }],
            )
            entry_id = resp.json()["results"][0]["registry_id"]

            # Register auto-synonym for resolution
            await client.post(
                "/api/registry/synonyms/add",
                headers=headers,
                json=[{
                    "target_id": entry_id,
                    "synonym_namespace": "wip",
                    "synonym_entity_type": "terminologies",
                    "synonym_composite_key": {
                        "ns": "wip",
                        "type": "terminology",
                        "value": value,
                    },
                }],
            )


async def _ensure_mongo_reachable(mongo_client: AsyncIOMotorClient, uri: str) -> None:
    """Fail fast with a clear error if MongoDB isn't reachable.

    motor's default behavior is retry-forever-with-backoff; before this
    check, an unreachable mongo (CASE-320) caused tests to hang silently
    with no diagnostic. The 5s serverSelectionTimeoutMS bound + explicit
    ping turns that into a clear, actionable error inside 5 seconds —
    regardless of whether pytest was invoked via wip-test.sh, an IDE,
    or directly.
    """
    from pymongo.errors import ServerSelectionTimeoutError

    try:
        await mongo_client.admin.command("ping")
    except ServerSelectionTimeoutError:
        raise RuntimeError(
            f"MongoDB at {uri} is not reachable within 5s. "
            f"Run scripts/wip-test.sh (auto-provisions test-mongo), "
            f"or set MONGO_URI to your own instance, or start test-mongo manually: "
            f"podman run -d --name test-mongo -p 27017:27017 mongo:7"
        ) from None


@pytest_asyncio.fixture(scope="function")
async def client() -> AsyncGenerator[AsyncClient, None]:
    """Create test client with real Registry mounted in-process."""
    mongo_uri = os.environ["MONGO_URI"]
    mongo_client = AsyncIOMotorClient(mongo_uri, serverSelectionTimeoutMS=5000)
    await _ensure_mongo_reachable(mongo_client, mongo_uri)
    test_db = mongo_client[os.environ["DATABASE_NAME"]]

    # Single init_beanie for all models — avoids database binding drift
    await init_beanie(
        database=test_db,
        document_models=[
            # Registry models
            Namespace, RegistryEntry, IdCounter, NamespaceGrant, DeletionJournal,
            CompositeKeyClaim,  # CASE-427: register_keys now claims keys here
            # Template-Store models
            Template,
        ],
    )

    # Clean all collections
    await RegistryEntry.delete_all()
    await Namespace.delete_all()
    await IdCounter.delete_all()
    await NamespaceGrant.delete_all()
    await DeletionJournal.delete_all()
    await CompositeKeyClaim.delete_all()
    await Template.delete_all()

    registry_app.state.mongodb_client = mongo_client
    AuthService.initialize(master_key=os.environ["MASTER_API_KEY"])

    # Create test namespaces
    for prefix in ("wip", "test-ns", "xns-closed"):
        await Namespace(namespace_id=str(uuid.uuid4()), prefix=prefix, description=f"Test namespace: {prefix}").insert()

    # Mount Registry in-process
    registry_transport = ASGITransport(app=registry_app)

    # Register test terminologies so resolution works for template fields
    await _register_test_terminologies(registry_transport)

    app.state.mongodb_client = mongo_client
    set_api_key(os.environ["API_KEY"])

    # Wire real RegistryClient with module-level transport injection
    # (CASE-398: per-instance transport= kwarg is gone).
    from template_store.services.registry_client import set_registry_transport
    set_registry_transport(registry_transport)
    real_registry = RegistryClient(
        base_url="http://registry",
        api_key=os.environ["MASTER_API_KEY"],
    )

    # Wire real resolution with transport injection
    set_resolve_transport(registry_transport)
    clear_resolution_cache()

    # Mock Def-Store client (separate service, not mounted in-process)
    mock_def_store = _create_mock_def_store_client()

    # Patch singleton getters
    with (
        patch('template_store.services.template_service.get_registry_client', return_value=real_registry),
        patch('template_store.services.template_service.get_def_store_client', return_value=mock_def_store),
        patch('template_store.main.get_registry_client', return_value=real_registry),
        patch('template_store.main.get_def_store_client', return_value=mock_def_store),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac

    # Cleanup
    set_resolve_transport(None)
    from template_store.services.registry_client import clear_registry_transport
    clear_registry_transport()
    clear_resolution_cache()


@pytest.fixture
def api_key() -> str:
    """Return the test API key."""
    return os.environ["API_KEY"]


@pytest.fixture
def auth_headers(api_key: str) -> dict:
    """Return headers with API key for authenticated requests."""
    return {"X-API-Key": api_key}


@pytest.fixture(autouse=True)
def _registry_permission_answers(monkeypatch):
    """Permission lookups answer each test key's declared grants, as the
    Registry does once it imported them. The shared lookup
    (wip_auth.permissions) makes its own HTTP call, and the in-process
    Registry is not reachable at the URL it names."""
    from wip_auth.testing import answer_permissions_from_declared_grants

    async def namespaces_with_data():
        from template_store.models.template import Template

        return await Template.get_motor_collection().distinct("namespace")

    answer_permissions_from_declared_grants(
        monkeypatch, admin_namespaces=namespaces_with_data,
    )


@pytest.fixture(scope="session", autouse=True)
def _drop_worker_database():
    """Drop this xdist worker's suffixed database when its session ends,
    so per-worker databases don't accumulate on the test MongoDB."""
    yield
    if _XDIST_WORKER:
        from pymongo import MongoClient

        mongo_client = MongoClient(os.environ["MONGO_URI"], serverSelectionTimeoutMS=5000)
        try:
            mongo_client.drop_database(os.environ["DATABASE_NAME"])
        finally:
            mongo_client.close()

# --- Document Store stand-in -------------------------------------------------
# Template deletes ask Document Store how many documents use a version, and
# refuse when it cannot answer. Every test gets a reachable stand-in that
# answers 0 unless the test sets counts or makes it unreachable.

_REAL_ASYNC_CLIENT = httpx.AsyncClient


class FakeDocumentStore:
    """Answers the active-document count per template version."""

    def __init__(self):
        self.active_by_version: dict[int, int] = {}
        self.unreachable = False
        self.requests: list[dict] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("Connection refused", request=request)
        params = dict(request.url.params)
        self.requests.append(params)
        if "template_version" in params:
            total = self.active_by_version.get(int(params["template_version"]), 0)
        else:
            total = sum(self.active_by_version.values())
        return httpx.Response(200, json={"items": [], "total": total})


@pytest.fixture(autouse=True)
def doc_store(monkeypatch):
    fake = FakeDocumentStore()
    shim = SimpleNamespace(
        AsyncClient=lambda **kw: _REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(fake.handle), **kw
        )
    )
    monkeypatch.setattr(dependency_service, "httpx", shim)
    return fake
