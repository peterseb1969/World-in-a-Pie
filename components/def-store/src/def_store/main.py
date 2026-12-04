"""
WIP Def-Store Service - Main Application

A terminology and ontology management service for the World In a Pie system.
Provides controlled vocabulary management with import/export capabilities.
"""

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import OperationFailure

from wip_auth import (
    PERMISSION_KEY,
    PRIVILEGED_GROUPS,
    REGISTRY_KEY,
    TEMPLATE_STORE_KEY,
    HealthCache,
    RejectUnknownQueryParamsMiddleware,
    build_metadata,
    check_production_security,
    configure_logging,
    declare_api_key_security,
    init_beanie_with_retry,
    install_liveness,
    require_service_keys,
    retry_mongo_step,
    retry_until_done,
    service_api_key,
    setup_auth,
    setup_key_sync,
    setup_rate_limiting,
)
from wip_auth.mongo import mongo_client_options, mongo_identity, mongo_ping

from . import __version__
from .api import api_router
from .api.auth import require_groups
from .models.audit_log import TermAuditLog
from .models.term import TERM_INDEXES_BUILT_AT_STARTUP, Term
from .models.term_relation import TermRelation
from .models.terminology import Terminology
from .services.nats_client import close_nats_client, configure_nats_client, nats_stats
from .services.registry_client import configure_registry_client, get_registry_client
from .services.system_terminologies import ensure_system_terminologies
from .services.term_names import drop_retired_terminology_fields, migrate_legacy_term_names

# Before anything logs: uvicorn configures only its own loggers.
configure_logging()

# The startup, bootstrap and shutdown lines of this process.
logger = logging.getLogger("def_store.startup")


# Application configuration
class Settings:
    """Application settings loaded from environment."""

    MONGO_URI: str = os.getenv("MONGO_URI", "mongodb://localhost:27017/")
    DATABASE_NAME: str = os.getenv("DATABASE_NAME", "wip_def_store")
    REGISTRY_URL: str = os.getenv("REGISTRY_URL", "http://localhost:8001")
    NATS_URL: str = os.getenv("NATS_URL", "")
    CORS_ORIGINS: list[str] = os.getenv("CORS_ORIGINS", "https://localhost:8443").split(",")


settings = Settings()

# Every key this service presents to another service, as the variable chains
# it reads them from: the Registry (its client, key sync and synonym
# resolution), Template-Store (the terminology dependency check) and the
# Registry's permission doors. The lifespan refuses to start while any is unset.
OUTBOUND_KEYS = (REGISTRY_KEY, TEMPLATE_STORE_KEY, PERMISSION_KEY)


async def _bootstrap_system_terminologies() -> None:
    """Background bootstrap of system terminologies.

    Runs as a background task: once Registry is healthy, creates the built-in
    system terminologies (_TIME_UNITS, _ONTOLOGY_RELATIONSHIP_TYPES, …). Off
    the critical path so def-store's HTTP listener doesn't block on Registry
    startup. It never gives up: Registry may come up minutes after def-store,
    and terminologies left uncreated would otherwise stay missing until a
    restart. An attempt with errors counts as not done; ensure_system_terminologies
    only creates what is missing, so a repeat is harmless.
    """
    registry_client = get_registry_client()

    async def attempt() -> bool:
        if not await registry_client.health_check():
            logger.info("[bootstrap] Registry not healthy yet.")
            return False
        result = await ensure_system_terminologies()
        for err in result["errors"]:
            logger.warning("[bootstrap] %s", err)
        logger.info(
            "[bootstrap] System terminologies: %s created, %s existed, "
            "%s terms created, %s terms existed",
            result["terminologies_created"], result["terminologies_existed"],
            result["terms_created"], result["terms_existed"],
        )
        return not result["errors"]

    await retry_until_done(attempt, description="System terminology bootstrap", sleep=_bootstrap_sleep)


_bootstrap_sleep = asyncio.sleep  # replaced in tests


SUPERSEDED_TERM_INDEXES = (
    # {namespace, terminology_id, sort_order}: replaced by
    # ns_terminology_sort_value_idx, which adds value (the listing's
    # tiebreaker) and so serves every query the old index did.
    "ns_terminology_sort_idx",
)


async def reconcile_term_indexes(db) -> list[dict]:
    """Bring the terms collection's indexes to what the model needs.

    Runs after init_beanie. It builds the indexes Beanie cannot (see
    TERM_INDEXES_BUILT_AT_STARTUP), then drops the indexes a newer one has
    replaced — in that order, so a term query never loses its index.
    Idempotent: an index that already exists is left alone.

    The unique value index cannot be built while the collection holds two
    terms with the same value in one terminology. Startup then carries on
    without it and logs the duplicates at CRITICAL — refusing to start would
    take def-store down over data an operator has to resolve by hand.

    Returns the duplicate groups found (empty when the constraint holds).
    """
    coll = db["terms"]
    duplicates: list[dict] = []
    for index in TERM_INDEXES_BUILT_AT_STARTUP:
        try:
            await coll.create_indexes([index])
        except OperationFailure as e:
            if e.code != 11000:  # anything but a duplicate key is a real fault
                raise
            duplicates = await coll.aggregate([
                {"$group": {
                    "_id": {"namespace": "$namespace", "terminology_id": "$terminology_id",
                            "value": "$value"},
                    "term_ids": {"$push": "$term_id"},
                    "n": {"$sum": 1},
                }},
                {"$match": {"n": {"$gt": 1}}},
                {"$limit": 20},
            ], allowDiskUse=True).to_list(None)
            logging.getLogger("def_store.startup").critical(
                "Index %s not built: terms share a value within one terminology, "
                "so term values are not unique-constrained in MongoDB. Resolve "
                "the duplicates (deprecate or merge) and restart. First %d groups: %s",
                index.document["name"], len(duplicates), duplicates,
            )

    for name in SUPERSEDED_TERM_INDEXES:
        with contextlib.suppress(Exception):
            await coll.drop_index(name)
    return duplicates


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager for startup and shutdown."""
    # Startup — security check first
    check_production_security()
    require_service_keys(OUTBOUND_KEYS, service="def-store")
    registry_api_key = service_api_key(*REGISTRY_KEY)
    logger.info("Starting WIP Def-Store Service...")

    # Initialize MongoDB connection
    logger.info("Connecting to MongoDB at %s as %s...", settings.MONGO_URI, mongo_identity())
    client: AsyncIOMotorClient = AsyncIOMotorClient(settings.MONGO_URI, **mongo_client_options())

    # Initialize Beanie ODM with retry — tolerates MongoDB not being ready
    # yet on fresh k8s boot, node drain, pod reschedule.
    await init_beanie_with_retry(
        database=client[settings.DATABASE_NAME],
        document_models=[Terminology, Term, TermAuditLog, TermRelation],
        description=f"MongoDB init ({settings.DATABASE_NAME})",
    )
    logger.info("MongoDB connection and Beanie initialization successful.")

    # Convert legacy term aliases/translations to the unified names shape
    # BEFORE serving traffic — a term whose aliases live only in the legacy
    # field would be unresolvable by alias until converted. Runs once: a
    # completion marker skips it on every later boot. Each step retries
    # while MongoDB does not answer, as the connection above does, and is
    # safe to run again from the start.
    await retry_mongo_step(
        drop_retired_terminology_fields, description="Drop retired terminology fields",
    )
    migration = await retry_mongo_step(
        migrate_legacy_term_names, description="Term-name migration",
    )
    if migration["converted"] or migration["initialized"]:
        logger.info(
            "Term-name migration: %s converted, %s initialized.",
            migration["converted"], migration["initialized"],
        )

    await retry_mongo_step(
        lambda: reconcile_term_indexes(client[settings.DATABASE_NAME]),
        description="Term index reconcile",
    )

    # Store client in app state
    app.state.mongodb_client = client

    # Configure Registry client (no network call — just stores URL/key).
    configure_registry_client(
        base_url=settings.REGISTRY_URL,
        api_key=registry_api_key
    )
    logger.info("Registry client configured for %s", settings.REGISTRY_URL)

    # Configure NATS client (optional — for event publishing to reporting-sync).
    # Connects in the background and heals itself; events wait in a retry
    # queue meanwhile.
    if await configure_nats_client(settings.NATS_URL):
        logger.info("NATS event bus started for %s (connecting in background)", settings.NATS_URL)
    else:
        logger.info("NATS URL not configured, event publishing disabled")

    # Background bootstrap: wait for Registry to be healthy, then run
    # ensure_system_terminologies. Off the critical path so the HTTP
    # listener becomes Ready as soon as Mongo init completes. Callers
    # (e.g., reporting-sync's startup metadata sync) can then reach
    # def-store immediately; system-terminology creation catches up
    # once Registry is available.
    app.state.bootstrap_task = asyncio.create_task(
        _bootstrap_system_terminologies()
    )
    logger.info("System-terminology bootstrap scheduled (background).")

    # Start key sync (picks up runtime API keys from Registry)
    key_sync = await setup_key_sync(
        _providers,
        registry_url=settings.REGISTRY_URL,
        api_key=registry_api_key,
    )
    if key_sync:
        logger.info("Key sync started (polling Registry for runtime API keys).")

    yield

    # Shutdown
    logger.info("Shutting down WIP Def-Store Service...")

    # Cancel the background bootstrap task if it's still running
    bootstrap_task = getattr(app.state, "bootstrap_task", None)
    if bootstrap_task and not bootstrap_task.done():
        bootstrap_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await bootstrap_task

    if key_sync:
        await key_sync.stop()
    await close_nats_client()
    app.state.mongodb_client.close()
    logger.info("MongoDB connection closed.")


# Create FastAPI application
app = FastAPI(
    title="WIP Def-Store Service",
    description="""
## World In a Pie - Terminology & Ontology Management

The Def-Store service manages controlled vocabularies (terminologies) for the WIP ecosystem.

### Key Features

- **Terminology Management**: Create and manage controlled vocabularies
- **Term Management**: Add, update, deprecate terms within terminologies
- **Validation API**: Validate values against terminologies
- **Import/Export**: JSON and CSV support for bulk operations
- **Multi-language**: Translation support for internationalization
- **Hierarchical Terms**: Support for parent-child relations
- **Namespace Isolation**: Multi-tenant data isolation

### Authentication

All endpoints require API key authentication via the `X-API-Key` header.

### Integration with Registry

Terminologies and terms are registered with the WIP Registry service to get
unique, system-wide identifiers. IDs are configurable per namespace (default: UUID7).
    """,
    version=__version__,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# Setup authentication (reads from WIP_AUTH_* env vars, falls back to API_KEY).
# public_paths exempts the api-prefixed /health route from auth so external
# monitors and stale-key clients can probe it without a 401 (CASE-60).
_providers = setup_auth(app, public_paths=["/api/def-store/health"])
# Process-alive probe (no I/O) — the k8s liveness and startup probes' target,
# kept apart from the dependency-checking health and readiness endpoints.
install_liveness(app)

# Rate limiting (WIP_RATE_LIMIT) per client address on requests through the
# proxy; internal calls and probes are exempt — see wip_auth.ratelimit. After
# setup_auth so it runs before authentication, before CORS so preflights pass.
setup_rate_limiting(app)

# Reject unknown query parameters (returns 422 for undeclared params)
app.add_middleware(RejectUnknownQueryParamsMiddleware)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "X-API-Key", "Content-Type", "Accept"],
)

# Include API router
app.include_router(api_router)

# Declare the X-API-Key requirement in the OpenAPI contract — runtime
# Depends() enforcement emits nothing into the schema, and a client
# generated from an auth-silent schema would not send a key.
declare_api_key_security(app)


# Root endpoint. The prefixed alias matters: Caddy preserves the
# /api/def-store prefix on the way to this app, so the bare "/" is reachable
# only container-direct — without the alias, router-side consumers (the
# console's build-provenance probe at /api/def-store/) get a 404 and the
# dashboard shows no build info for this service.
@app.get("/", tags=["Health"])
@app.get("/api/def-store/", include_in_schema=False, tags=["Health"])
async def root():
    """Root endpoint with service information."""
    return {
        "service": "WIP Def-Store",
        "version": __version__,
        # Uniform build-provenance block (sha/built_at/image_tag).
        "build": build_metadata(__version__),
        "documentation": "/docs",
        "health": "/health",
    }


# /health's dependency probes are cached for its timed callers — the
# image's HEALTHCHECK and peer services checking this one — which read only
# the status code. Orchestrators rendered by wip-deploy probe /ready and
# /livez, not this. The api-prefixed route below asks for a fresh value, so
# a human reading the body never sees a stale dependency.
_health_cache: HealthCache[dict[str, str]] = HealthCache()


async def _mongo_status() -> str:
    try:
        await mongo_ping(app.state.mongodb_client)
        return "connected"
    except Exception as e:
        logging.getLogger("def_store.health").error("Health check failed: %s", e)
        return "error"


async def _probe_dependencies() -> dict[str, str]:
    """Derive the dependency half of the health response.

    Concurrent, not sequential: these checks are independent, and run one
    after another their timeouts ADD — two independent 5s DNS stalls once
    produced a single 10.272s response, against a 5s probe budget.
    """
    mongo, registry_ok = await asyncio.gather(
        _mongo_status(),
        get_registry_client().health_check(),
    )
    return {
        "database": mongo,
        "registry": "connected" if registry_ok else "disconnected",
    }


# Health check endpoint
@app.get("/health", tags=["Health"])
async def health_check(fresh: bool = False):
    """
    Health check endpoint.

    Verifies MongoDB and Registry connectivity. `status`, though, reports
    this service's own storage (MongoDB) and nothing else: a peer that cannot
    be reached is named in its own key (`registry`) while `status` stays
    `healthy` and the answer stays 200. Only MongoDB failing sets `unhealthy`,
    which answers 503 with the same body — a probe reading only the status code
    (the image's HEALTHCHECK, curl -f) must not see 200. Orchestrators probe
    /ready and /livez instead.

    Peers stay out of `status` deliberately: services start in parallel with no
    ordering gate, each carrying its own startup retry, so a status that
    followed peers would have to converge along the dependency chain and would
    re-serialise cold boot; /livez does no I/O because restarting a process
    cannot restore a dependency. Read the per-dependency keys for peer state —
    a store whose Registry is unreachable still refuses writes at the request
    layer, so `status: healthy` means "my storage is up", not "every request
    will succeed".
    """
    deps = await _health_cache.get(_probe_dependencies, force=fresh)

    status = "healthy" if deps["database"] == "connected" else "unhealthy"

    body = {
        "status": status,
        **deps,
    }
    if status != "healthy":
        return JSONResponse(status_code=503, content=body)
    return body


async def health_check_fresh():
    """Uncached health for callers that read the dependency keys: a live probe,
    not the 30s cached fan-out root /health serves by default (root
    /health?fresh=true probes live too)."""
    return await health_check(fresh=True)


# Also expose /health under the api-prefix so external callers through
# Caddy can reach it. Root /health stays for direct container probes.
app.add_api_route(
    "/api/def-store/health", health_check_fresh, methods=["GET"], tags=["Health"]
)


@app.get(
    "/api/def-store/health/events",
    tags=["Health"],
    dependencies=[Depends(require_groups(PRIVILEGED_GROUPS))],
)
async def events_health():
    """NATS event-bus state and counters: published, queued for retry, and
    dropped (by reason). Dropped events are missing from reporting until a
    batch sync repairs them. Operator-only: its last error can name a
    subject, and subjects carry namespaces and entity IDs."""
    return nats_stats()


# Ready check endpoint (for Kubernetes)
@app.get("/ready", tags=["Health"])
async def ready_check():
    """
    Readiness check endpoint.

    Returns 200 when the service is ready to accept traffic.
    """
    try:
        await mongo_ping(app.state.mongodb_client)
        return {"ready": True}
    except Exception:
        raise HTTPException(status_code=503, detail={"ready": False}) from None
