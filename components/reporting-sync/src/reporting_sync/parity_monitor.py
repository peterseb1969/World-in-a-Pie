"""Standing parity check with bounded self-heal.

The restore verifies the reporting layer once, inside a time limit. A gap
that outlives that window, or appears later (a missed event, a reporting
rebuild that lost registered views), stayed invisible until a query returned
wrong results. This loop runs the namespace parity check on an interval and
repairs what it finds with the narrowest sync that closes the gap.

Rules that keep it from fighting the rest of the service:
- A gap is repaired only when two consecutive passes see it. Event-driven
  sync and the closure's rebuild debounce make short-lived gaps normal; one
  sighting is not evidence.
- A namespace with a sync of its own still in flight is skipped for that
  pass: that sync owns it until it finishes. In flight covers a document job,
  a definitions sweep or a closure rebuild queued or writing — whatever is
  writing the rows this check would otherwise call missing.
- Each gap gets at most ``settings.parity_repair_attempts`` repairs. One
  that persists past them is logged once at error level and left alone
  until it closes; it stays visible in the status.
- Some gaps have no safe automatic repair (a legacy pre-split table,
  old-shape bookkeeping, a check that could not run, rows no syncing
  template counts). They are reported once as needing an operator and
  never repaired.

The last pass's result per namespace and the recent repairs are served by
``GET /parity/status``.
"""

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import asyncpg
import httpx
from pydantic import BaseModel, Field

from .batch_sync import BatchSyncService
from .config import settings
from .parity import NamespaceParityResult, check_namespace_parity
from .schema_manager import SchemaManager

logger = logging.getLogger(__name__)

# Repair order within one pass: terminologies before terms (the term sync
# walks the terminology listing), terms before relations (the relation sync
# ends with the closure rebuild, which needs every term), and a closure
# repair only when neither of those ran.
_ORDER = ("terminologies", "terms", "term_relations", "term_closure", "views")


class ParityAction(BaseModel):
    at: datetime
    namespace: str
    gap: str
    action: str
    attempt: int
    error: str | None = None


class NamespaceParityStatus(BaseModel):
    checked_at: datetime | None = None
    ok: bool | None = None
    # Gaps seen this pass, by key: template:<value>,
    # shared_template:<namespace>:<value>, terminologies, terms,
    # term_relations, term_closure, views, and the operator-only kinds.
    gaps: list[str] = Field(default_factory=list)
    # Repairs made so far per gap still open.
    repair_attempts: dict[str, int] = Field(default_factory=dict)
    # Gaps that outlived their repairs, or have no automatic repair.
    not_healing: list[str] = Field(default_factory=list)
    skipped: str | None = None
    error: str | None = None


class ParityMonitorStatus(BaseModel):
    enabled: bool
    interval_seconds: int
    repair_attempts: int
    last_pass_started_at: datetime | None = None
    last_pass_finished_at: datetime | None = None
    last_pass_error: str | None = None
    namespaces: dict[str, NamespaceParityStatus] = Field(default_factory=dict)
    recent_actions: list[ParityAction] = Field(default_factory=list)


def _gaps(result: NamespaceParityResult) -> tuple[set[str], set[str]]:
    """(repairable, operator-only) gap keys of one parity result."""
    repairable: set[str] = set()
    operator = _namespace_gaps(result)
    for t in result.templates:
        kind, key = _template_gap(t)
        if kind == "operator":
            operator.add(key)
        elif kind == "repairable":
            repairable.add(key)
    for d in result.derived_tables:
        if d.issue == "check_failed":
            operator.add(f"check_failed:{d.table}")
        elif d.issue in ("terms_mismatch", "term_names_missing"):
            repairable.add("terms")
        elif d.issue:
            repairable.add(d.table)
    if any(not v.present for v in result.views):
        repairable.add("views")
    return repairable, operator


def _namespace_gaps(result: NamespaceParityResult) -> set[str]:
    """The operator-only gaps of the namespace itself. A check that could
    not run, or a schema that is gone, is never a gap-less "not ok"."""
    gaps: set[str] = set()
    if not result.bookkeeping_tables_ok:
        gaps.add("bookkeeping")
    if result.bookkeeping_error:
        gaps.add("parity_check_failed")
    if not result.schema_present and (result.templates or result.views):
        gaps.add("schema_missing")
    # Rows no syncing template counts: no sync removes them, and deleting
    # rows is not a repair the monitor makes. A table that could not be
    # checked for them is a check that did not run.
    gaps.update(
        f"check_failed:{u.table}" if u.error else f"unclaimed_rows:{u.table}"
        for u in result.unclaimed_rows
    )
    return gaps


def _template_gap(t: Any) -> tuple[str | None, str]:
    """("operator" | "repairable" | None, key) for one template's row. A
    batch sync rebuilds tables, rows, entity views and the bookkeeping row."""
    if t.legacy_table:
        return "operator", f"legacy_table:{t.template_value}"
    if t.error:
        return "operator", f"template_check_failed:{t.template_value}"
    if not t.structural_ok or t.counts_match is False or not t.derived_ok:
        if t.template_namespace:
            # A shared template: the repair must find it in its own namespace.
            return "repairable", f"{_SHARED}{t.template_namespace}:{t.template_value}"
        return "repairable", f"template:{t.template_value}"
    return None, ""


# Gap key prefix of a shared template's tables: "shared_template:<its
# namespace>:<value>". A namespace never contains ':' (the platform's
# NS:VALUE form splits on the first one), so the first ':' after the prefix
# separates them.
_SHARED = "shared_template:"
_TEMPLATE_KEYS = ("template:", _SHARED)


async def _list_namespaces() -> list[str]:
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{settings.registry_url}/api/registry/namespaces",
            headers={"X-API-Key": settings.api_key},
            timeout=30.0,
        )
        response.raise_for_status()
        return [ns["prefix"] for ns in response.json()]


class ParityMonitor:
    def __init__(
        self,
        pool: asyncpg.Pool,
        batch_sync: BatchSyncService,
        *,
        interval_seconds: int | None = None,
        repair_attempts: int | None = None,
        list_namespaces: Callable[[], Awaitable[list[str]]] = _list_namespaces,
    ):
        self.pool = pool
        self.batch_sync = batch_sync
        self.interval = (
            settings.parity_check_interval_seconds if interval_seconds is None else interval_seconds
        )
        self.max_attempts = (
            settings.parity_repair_attempts if repair_attempts is None else repair_attempts
        )
        self._list_namespaces = list_namespaces
        self._status = ParityMonitorStatus(
            enabled=self.interval > 0,
            interval_seconds=self.interval,
            repair_attempts=self.max_attempts,
        )
        self._actions: deque[ParityAction] = deque(maxlen=200)
        # Gaps seen on the previous pass, per namespace — a repair needs a
        # second sighting.
        self._seen: dict[str, set[str]] = {}
        # Gaps already reported at error level, so a persistent one is not
        # logged every pass.
        self._reported: dict[str, set[str]] = {}

    def status(self) -> ParityMonitorStatus:
        return self._status.model_copy(update={"recent_actions": list(self._actions)})

    async def run_forever(self) -> None:
        """Pass after pass, the first one an interval after start-up, so the
        start-up backfill has its head start."""
        if self.interval <= 0:
            logger.info("Standing parity check disabled (PARITY_CHECK_INTERVAL_SECONDS=0)")
            return
        while True:
            await asyncio.sleep(self.interval)
            await self.run_once()

    async def run_once(self) -> None:
        self._status.last_pass_started_at = datetime.now(UTC)
        self._status.last_pass_error = None
        try:
            namespaces = await self._list_namespaces()
        except Exception as e:  # registry away: try again next pass
            self._status.last_pass_error = f"namespace list unavailable: {e}"
            logger.warning(f"Parity check pass skipped: {self._status.last_pass_error}")
            return
        for namespace in namespaces:
            try:
                await self.check_namespace(namespace)
            except Exception as e:  # one namespace must never stop the pass
                ns_status = self._status.namespaces.setdefault(namespace, NamespaceParityStatus())
                ns_status.checked_at, ns_status.error = datetime.now(UTC), str(e)
                logger.warning(f"Parity check of {namespace} failed: {e}")
        # Namespaces gone from the registry drop out of the status.
        for gone in set(self._status.namespaces) - set(namespaces):
            self._status.namespaces.pop(gone, None)
            self._seen.pop(gone, None)
            self._reported.pop(gone, None)
        self._status.last_pass_finished_at = datetime.now(UTC)

    def _sync_active(self, namespace: str) -> bool:
        """Whether reporting-sync still has work in flight for this namespace.
        Asked of the service that runs it, which knows the definitions sweeps
        and the closure rebuilds too — the job list alone would leave a term
        backfill mid-flight looking like a gap to repair, and a repair started
        here is itself work the next pass must not mistake for an idle
        namespace."""
        return self.batch_sync.is_namespace_sync_running(namespace)

    async def check_namespace(self, namespace: str) -> None:
        ns_status = self._status.namespaces.setdefault(namespace, NamespaceParityStatus())
        ns_status.checked_at = datetime.now(UTC)
        ns_status.error = None
        if self._sync_active(namespace):
            # The sync in flight owns the namespace; a gap it is closing is
            # not a gap to repair. Forget sightings so the next pass starts
            # its two-pass count afresh.
            ns_status.skipped = "batch sync active"
            self._seen.pop(namespace, None)
            return
        ns_status.skipped = None

        result = await check_namespace_parity(self.pool, namespace, include_counts=True)
        repairable, operator = _gaps(result)
        current = repairable | operator
        ns_status.ok = result.ok
        ns_status.gaps = sorted(current)

        previous = self._seen.get(namespace, set())
        self._seen[namespace] = current
        reported = self._reported.setdefault(namespace, set())
        # A closed gap forgets its repairs and its report.
        for key in list(ns_status.repair_attempts):
            if key not in current:
                del ns_status.repair_attempts[key]
        reported &= current

        for key in sorted(operator - reported):
            logger.error(
                f"Reporting parity gap in {namespace} needs an operator: {key} "
                "(no automatic repair) — see GET /api/reporting-sync/parity"
                f"?namespace={namespace}"
            )
            reported.add(key)

        confirmed = repairable & previous
        ran: set[str] = set()
        templates = sorted(k for k in confirmed if k.startswith(_TEMPLATE_KEYS))
        for key in [k for k in _ORDER if k in confirmed] + templates:
            if key == "term_closure" and ran & {"terms", "term_relations"}:
                continue  # those syncs end with a closure rebuild
            attempts = ns_status.repair_attempts.get(key, 0)
            if attempts >= self.max_attempts:
                if key not in reported:
                    logger.error(
                        f"Reporting parity gap in {namespace} not healed after "
                        f"{attempts} repair(s): {key} — see GET "
                        f"/api/reporting-sync/parity?namespace={namespace}"
                    )
                    reported.add(key)
                continue
            ns_status.repair_attempts[key] = attempts + 1
            await self._repair(namespace, key, attempts + 1)
            ran.add(key)

        ns_status.not_healing = sorted(reported)

    async def _sync_shared(self, value: str, owner: str, namespace: str) -> Any:
        """Batch-sync ``namespace``'s documents of a template another
        namespace owns. The template is read in its own namespace: looked up
        by value in ``namespace`` it is not there, and the repair would fail
        on a gap one sync closes."""
        template = await self.batch_sync._fetch_template_by_value(value, owner)
        if template is None:
            raise RuntimeError(f"shared template {owner}:{value} could not be read from template-store")
        return await self.batch_sync.start_batch_sync(value, namespace=namespace, template=template)

    async def _repair(self, namespace: str, key: str, attempt: int) -> None:
        sm = self.batch_sync.schema_manager
        repairs: dict[str, tuple[str, Callable[[], Awaitable[Any]]]] = {
            "terminologies": (
                "terminology batch sync",
                lambda: self.batch_sync.batch_sync_terminologies(namespace=namespace),
            ),
            "terms": ("term batch sync", lambda: self.batch_sync.batch_sync_terms(namespace=namespace)),
            "term_relations": (
                "term-relation batch sync",
                lambda: self.batch_sync.batch_sync_term_relations(namespace=namespace),
            ),
            "term_closure": ("closure rebuild", lambda: self.batch_sync.closure.rebuild(namespace)),
            "views": ("registered views re-applied", lambda: _recreate_views(sm, namespace)),
        }
        if key.startswith("template:"):
            value = key.split(":", 1)[1]
            repairs[key] = (
                "template batch sync",
                lambda: self.batch_sync.start_batch_sync(value, namespace=namespace),
            )
        elif key.startswith(_SHARED):
            owner, shared_value = key.removeprefix(_SHARED).split(":", 1)
            repairs[key] = (
                "template batch sync",
                lambda: self._sync_shared(shared_value, owner, namespace),
            )
        label, run = repairs[key]
        action = ParityAction(
            at=datetime.now(UTC), namespace=namespace, gap=key, action=label, attempt=attempt
        )
        try:
            action.error = _repair_failure(await run())
        except Exception as e:
            action.error = str(e)
        if action.error:
            logger.error(f"Reporting parity repair of {namespace}/{key} failed: {action.error}")
        else:
            # A template repair only starts a job; the next pass's check is
            # what says whether the gap closed.
            verb = "triggered" if key.startswith(_TEMPLATE_KEYS) else "ran"
            logger.warning(
                f"Reporting parity repair {verb} in {namespace} ({label}, "
                f"attempt {attempt}/{self.max_attempts}): {key}"
            )
        self._actions.append(action)


def _repair_failure(result: Any) -> str | None:
    """Why a repair's result says it did not do its work, or None.

    The sweeps answer a dict ({complete, failed, ...}); a template repair
    answers the job it started, which may already have failed (a template
    that could not be read).
    """
    if isinstance(result, dict):
        if not result.get("complete", True):
            return "the source listing could not be read to the end"
        if result.get("failed"):
            return f"{result['failed']} item(s) failed"
        return None
    status = getattr(result, "status", None)
    if status is not None and str(getattr(status, "value", status)) == "failed":
        return getattr(result, "error_message", None) or "the batch job failed"
    return None


async def _recreate_views(sm: SchemaManager, namespace: str) -> None:
    _, failed = await sm.recreate_registered_views(namespace)
    if failed:
        raise RuntimeError(f"{failed} registered view(s) could not be recreated")
