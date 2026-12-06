"""Canonical HTTP client for the WIP Registry service.

CASE-398 consolidates three drifting clients across def-store,
document-store, and template-store into this shared module. The
duplication was ~700 LOC; the per-domain methods that genuinely differ
(register_terminology, register_template, generate_document_id) stay on
per-component subclasses, but the universal infrastructure
(authentication headers, client construction, health checks, hard-delete,
namespace deletion-mode lookup, synonym add/lookup, bulk-register
envelope, retry, RegistryError) lives here.

Transport injection follows the resolve.py precedent — module-level
set_registry_transport()/clear_registry_transport(), not per-instance
transport= constructor argument. Test fixtures call set_registry_transport
during setup and clear during teardown, mirroring how set_resolve_transport
is already used today.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Literal, cast
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from .service_keys import REGISTRY_KEY, service_api_key

logger = logging.getLogger(__name__)


# ── Module-level transport injection ────────────────────────────────────────
#
# Matches the wip_auth.resolve precedent. Tests call set_registry_transport
# in fixture setup; teardown clears.

_registry_transport: httpx.AsyncBaseTransport | None = None


def set_registry_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Inject an httpx transport for Registry calls (in-process testing).

    Pass None to clear. Mirrors set_resolve_transport in this module's
    sibling resolve.py.
    """
    global _registry_transport
    _registry_transport = transport


def clear_registry_transport() -> None:
    """Clear the injected Registry transport."""
    global _registry_transport
    _registry_transport = None


# Entries per /entries/deactivate or /reactivate request: a bulk soft delete
# can retire thousands of documents at once.
_LIFECYCLE_BATCH = 500


# ── Errors ──────────────────────────────────────────────────────────────────


class RegistryError(Exception):
    """Error communicating with the Registry service.

    Canonical across all backend services — components import this class
    rather than defining their own. The drift CASE-398 closes had each
    component carrying its own RegistryError that was structurally
    identical but couldn't be caught by `except wip_auth.registry_client.RegistryError`
    from another component.
    """


class AmbiguousIdentifierError(RegistryError):
    """A value resolves to several entries, and nothing narrows it to one.

    Raised instead of picking one of them: an arbitrary pick resolves to the
    wrong entity some of the time, which callers cannot tell from the right
    one. ``candidates`` holds the Registry's candidate list (entry_id,
    namespace, entity_type, matched_composite_key — the qualifier) and
    ``total`` the full count, which may exceed the list.
    """

    def __init__(self, value: str, candidates: list[dict[str, Any]], total: int):
        self.value = value
        self.candidates = candidates
        self.total = total
        keys = ", ".join(
            f"{c.get('entry_id')} via {c.get('matched_composite_key') or c.get('matched_via')}"
            for c in candidates[:5]
        )
        super().__init__(
            f"'{value}' is ambiguous: it resolves to {total} entries ({keys}"
            f"{', …' if total > 5 else ''}); use a canonical ID or a qualified value"
        )


class DependencyUnavailableError(Exception):
    """A service the request needs did not answer: unreachable, timed out, or
    an error status. ``dependency`` names it ("registry", "def-store",
    "template-store").

    The class for "could not be asked" of these three dependencies, as
    opposed to any answer — not found, no access, invalid. A caller that
    catches it refuses the request: ``setup_auth`` registers a handler that
    turns it into HTTP 503, and a bulk write reports it per item. It is
    never read as a miss, as a warning, or as a pass. Other outages have
    classes of their own, outside this one, among them a Registry outage
    met by document-store's write client (its RegistryUnreachableError, a
    RegistryError; see RegistryUnavailableError), the object store's
    (document-store's FileStorageUnavailableError) and a permission read's
    (``reference_policy.PermissionUnavailableError``).
    """

    def __init__(self, message: str, dependency: str):
        self.dependency = dependency
        super().__init__(message)


class RegistryUnavailableError(DependencyUnavailableError):
    """The Registry did not answer: unreachable, timed out, or an error status.

    Distinct from every "the Registry answered no" outcome (not found, no
    candidates, permission none, deletion_mode retain), so an outage can
    never be read as one of them. Deliberately a subclass of neither
    RegistryError nor EntityNotFoundError: handlers written for those treat
    the error as a definite answer (a miss, an unresolvable reference), and
    must not absorb this one. ``setup_auth`` registers a handler that turns
    it into HTTP 503 in every service; a bulk write that catches it reports
    it per item as ``registry_error``. Nothing caches it.

    Not the only outage class on the platform: document-store's write client
    reports an outage as its own ``RegistryUnreachableError``, which is a
    ``RegistryError`` so that every write path's per-item handler catches it,
    and so shares no base with this one. What distinguishes an outage from a
    refusal in an answer is ``details.rule: registry_unavailable``, which
    both classes produce, never the exception class.
    """

    def __init__(self, message: str, operation: str | None = None):
        self.operation = operation
        super().__init__(message, "registry")


# What an error row can be coded with when the Registry understood the
# request and settled this item: its key is taken, nothing matches it, the
# value names several entries, a stamp the caller carried is stale. A
# definite answer about the item, which a retry would meet again. Anything
# else the Registry reports with ``status: "error"`` is its own work failing
# — the insert of a new entry, a step an earlier item stopped — and says
# nothing about the item.
_ITEM_ANSWER_CODES = frozenset({
    "already_exists", "ambiguous", "concurrency_conflict", "not_found", "synonym_conflict",
})


def registry_row_is_outage(row: dict[str, Any]) -> bool:
    """Whether an error row of a Registry bulk answer reports the Registry's
    own failure rather than a refusal of what was sent.

    The Registry answers 200 with one row per item, so a failure of its
    database arrives as an ordinary error row, coded like a refusal of the
    request. Only a row that names an answer about the item is a refusal; a
    fault, or a row whose code names nothing the Registry decided, is an
    outage: an answer a retry can change.
    """
    code = str(row.get("error_code") or "")
    return not (code.startswith("invalid_") or code in _ITEM_ANSWER_CODES)


def _raise_item_error(results: list[dict[str, Any]], operation: str, value: str) -> None:
    """A lookup answered 200 with an item whose status is ``error``: never
    "no match". An item of any other status, a ``not_found`` one included,
    is an answer and passes through.

    registry_row_is_outage decides between the two classes. An error item
    whose code names an answer about what was sent (an ``invalid_*`` code,
    or one of _ITEM_ANSWER_CODES) is a refusal a retry would meet again:
    RegistryError. Any other error item is the Registry's own failure:
    RegistryUnavailableError."""
    if not results or results[0].get("status") != "error":
        return
    item = results[0]
    if not registry_row_is_outage(item):
        raise RegistryError(
            f"Registry refused to look up {value!r} ({operation}): {item.get('error')}"
        )
    raise RegistryUnavailableError(
        f"Registry could not look up {value!r} ({operation}): {item.get('error')}",
        operation,
    )


def registry_unavailable_from(
    operation: str, response: httpx.Response | None = None, error: Exception | None = None,
) -> RegistryUnavailableError:
    """The RegistryUnavailableError for a failed call: its status or transport error."""
    cause = (
        f"HTTP {response.status_code}" if response is not None
        else f"{type(error).__name__}: {error}"
    )
    return RegistryUnavailableError(f"Registry unavailable ({operation}): {cause}", operation)


# ── Pydantic response models ────────────────────────────────────────────────
#
# Typed Registry-endpoint responses. Replace the cast() calls CASE-337
# Angle A's tactical sweep added in three registry_client.py files.

class RegisterEntryResult(BaseModel):
    """One result item from POST /api/registry/entries/register."""

    status: Literal["created", "already_exists", "error"]
    registry_id: str | None = None
    error: str | None = None
    error_code: str | None = None


class RegisterEntryResponse(BaseModel):
    """Top-level response from POST /api/registry/entries/register."""

    results: list[RegisterEntryResult]


class AddSynonymResult(BaseModel):
    """One result item from POST /api/registry/synonyms/add."""

    status: str  # "added", "already_exists", "error"
    error: str | None = None


class AddSynonymResponse(BaseModel):
    """Top-level response from POST /api/registry/synonyms/add."""

    results: list[AddSynonymResult] | None = None


# ── Canonical client ────────────────────────────────────────────────────────


def _failed_lookup_item(
    item: dict[str, Any], asked: list[str],
) -> tuple[str, str, dict[str, Any]]:
    """(the id asked for, the reason, the row it came in) for a bulk lookup's
    error item."""
    index = item.get("index")
    entry_id = asked[index] if isinstance(index, int) and 0 <= index < len(asked) else "?"
    reason = f"{item.get('error_code') or 'error'}: {item.get('error') or ''}".rstrip(": ")
    return entry_id, reason, item


def _lookup_rows(response: httpx.Response) -> list[dict[str, Any]]:
    """The result rows of a 200 bulk lookup answer. Raises ValueError (or
    AttributeError) when the body is not an object whose "results" is a list
    of objects."""
    rows = response.json().get("results") or []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError(f"results is not a list of objects: {rows!r:.80}")
    return cast(list[dict[str, Any]], rows)


def _rows_or_outage(response: httpx.Response, operation: str) -> list[dict[str, Any]]:
    """The result rows of a 200 lookup answer; a body that is not that answer
    raises RegistryUnavailableError: nothing was learned from it."""
    try:
        return _lookup_rows(response)
    except (ValueError, AttributeError) as e:
        raise registry_unavailable_from(operation, error=e) from e


class RegistryClientBase:
    """Canonical Registry HTTP client.

    Per-component subclasses add domain-specific wrapper methods
    (register_terminology, register_template, generate_document_id) that
    delegate to the protected helpers here. The shared infrastructure —
    auth headers, httpx.AsyncClient construction with optional injected
    transport, health checks, hard-delete, namespace metadata fetches —
    lives on this class, not duplicated per service.
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 10.0,
    ):
        """Initialize the Registry client.

        Args:
            base_url: Registry API base URL (default from REGISTRY_URL env).
            api_key: API key (default from REGISTRY_API_KEY env, then
                API_KEY; neither set raises MissingServiceKeyError).
            timeout: Default request timeout in seconds.
        """
        # base_url has a `os.getenv(key, default)` fallback so it's always str
        # at runtime; mypy needs cast() to see that (the `or` chain combined
        # with str|None inputs doesn't narrow on its own).
        self.base_url: str = cast(
            str, base_url or os.getenv("REGISTRY_URL", "http://localhost:8001")
        )
        self.api_key: str = api_key or service_api_key(*REGISTRY_KEY)
        self.timeout: float = timeout

    def _get_headers(self) -> dict[str, str]:
        """Standard auth + content-type headers for Registry requests."""
        return {
            "X-API-Key": self.api_key,
            "Content-Type": "application/json",
        }

    def _make_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        """Create an httpx.AsyncClient, honouring the module-level transport
        when one is injected (test fixtures use this for in-process Registry
        mounting)."""
        kwargs: dict[str, Any] = {"timeout": timeout or self.timeout}
        if _registry_transport is not None:
            kwargs["transport"] = _registry_transport
            kwargs["base_url"] = self.base_url
        return httpx.AsyncClient(**kwargs)

    # ── Generic bulk-register helper ────────────────────────────────────

    async def _register_entries_bulk(
        self,
        items: list[dict[str, Any]],
    ) -> list[RegisterEntryResult]:
        """POST a list of items to /api/registry/entries/register.

        Each item is a dict with keys: namespace, entity_type, composite_key,
        created_by (optional), entry_id (optional), metadata (optional).
        Returns the parsed result list — caller branches on per-item
        status / error_code.
        """
        async with self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/entries/register",
                headers=self._get_headers(),
                json=items,
            )
            if response.status_code != 200:
                raise RegistryError(
                    f"Failed to register entries: {response.status_code} - {response.text}"
                )
            parsed = RegisterEntryResponse.model_validate(response.json())
            return parsed.results

    async def _register_entry(
        self,
        namespace: str,
        entity_type: str,
        composite_key: dict[str, Any],
        created_by: str | None = None,
        entry_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> RegisterEntryResult:
        """Single-item convenience wrapper around _register_entries_bulk."""
        item: dict[str, Any] = {
            "namespace": namespace,
            "entity_type": entity_type,
            "composite_key": composite_key,
            "created_by": created_by,
        }
        if metadata is not None:
            item["metadata"] = metadata
        if entry_id:
            item["entry_id"] = entry_id
        results = await self._register_entries_bulk([item])
        return results[0]

    # ── Generic synonym helpers ─────────────────────────────────────────

    async def _add_synonym(
        self,
        target_id: str,
        synonym_namespace: str,
        synonym_entity_type: str,
        synonym_composite_key: dict[str, Any],
        created_by: str | None = None,
    ) -> bool:
        """POST one synonym to /api/registry/synonyms/add. Returns True
        if status=='added'. Raises on HTTP failure."""
        async with self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/synonyms/add",
                headers=self._get_headers(),
                json=[{
                    "target_id": target_id,
                    "synonym_namespace": synonym_namespace,
                    "synonym_entity_type": synonym_entity_type,
                    "synonym_composite_key": synonym_composite_key,
                    "created_by": created_by,
                }],
            )
            if response.status_code != 200:
                raise RegistryError(
                    f"Failed to add synonym: {response.status_code} - {response.text}"
                )
            data = response.json()
            # /synonyms/add response can be wrapped {"results": [...]} or
            # bare [...] — handle both for compatibility.
            results = data.get("results", data) if isinstance(data, dict) else data
            if isinstance(results, list) and results:
                return cast(bool, results[0].get("status") == "added")
            return False

    async def _register_auto_synonym(
        self,
        target_id: str,
        namespace: str,
        entity_type: str,
        composite_key: dict[str, Any],
        created_by: str | None = None,
    ) -> None:
        """Register an auto-synonym; raise on failure.

        Used by services as part of entity creation — auto-synonyms enable
        human-readable resolution (e.g., "PATIENT" -> template ID). Failure
        prevents entity creation, so we raise rather than return a status.

        Failure includes PER-ITEM failure: /synonyms/add is bulk-first and
        returns HTTP 200 even when the item was refused (e.g. the synonym
        key is owned by a DIFFERENT entry — the Registry's never-auto-steal
        guard). Swallowing that leaves the entity created but resolving its
        value to the wrong entry, and the callers' rollback paths never
        fire. `already_exists` is success: the target entry already owns
        this exact key (restore-mode creates re-register the value per
        version, and archive synonym replays re-add the same key).
        """
        try:
            async with self._make_client() as client:
                response = await client.post(
                    f"{self.base_url}/api/registry/synonyms/add",
                    headers=self._get_headers(),
                    json=[{
                        "target_id": target_id,
                        "synonym_namespace": namespace,
                        "synonym_entity_type": entity_type,
                        "synonym_composite_key": composite_key,
                        "created_by": created_by,
                    }],
                )
                if response.status_code != 200:
                    raise RegistryError(
                        f"Failed to register auto-synonym for {target_id}: {response.text}"
                    )
                data = response.json()
                results = data.get("results", data) if isinstance(data, dict) else data
                if isinstance(results, list) and results:
                    status = results[0].get("status")
                    if status not in ("added", "already_exists"):
                        error = results[0].get("error") or ""
                        raise RegistryError(
                            f"Failed to register auto-synonym for {target_id}: "
                            f"status={status}{': ' + error if error else ''}"
                        )
        except RegistryError:
            raise
        except Exception as e:
            raise RegistryError(
                f"Failed to register auto-synonym for {target_id}: {e}"
            ) from e

    async def _register_auto_synonyms_bulk(
        self,
        items: list[dict[str, Any]],
    ) -> list[AddSynonymResult]:
        """Bulk auto-synonym registration. items: list of dicts with keys
        target_id, namespace (or synonym_namespace), entity_type (or
        synonym_entity_type), composite_key (or synonym_composite_key),
        created_by.

        Raises on PER-ITEM failure, not just HTTP failure — the endpoint is
        bulk-first (200 even when items were refused) and the real callers
        discard the returned results, so a swallowed refusal leaves entities
        created but mis-resolving. `already_exists` counts as success (the
        idempotent re-registration path)."""
        normalised: list[dict[str, Any]] = []
        for it in items:
            normalised.append({
                "target_id": it["target_id"],
                "synonym_namespace": it.get("synonym_namespace") or it["namespace"],
                "synonym_entity_type": it.get("synonym_entity_type") or it["entity_type"],
                "synonym_composite_key": it.get("synonym_composite_key") or it["composite_key"],
                "created_by": it.get("created_by"),
            })
        async with self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/synonyms/add",
                headers=self._get_headers(),
                json=normalised,
            )
            if response.status_code != 200:
                raise RegistryError(
                    f"Failed to register auto-synonyms: {response.status_code} - {response.text}"
                )
            data = response.json()
            results_data = data.get("results", data) if isinstance(data, dict) else data
            if not isinstance(results_data, list):
                return []
            results = [AddSynonymResult.model_validate(r) for r in results_data]
            failed = [
                (i, r) for i, r in enumerate(results)
                if r.status not in ("added", "already_exists")
            ]
            if failed:
                detail = "; ".join(
                    f"item {i}: status={r.status}"
                    + (f" ({r.error})" if r.error else "")
                    for i, r in failed[:5]
                )
                if len(failed) > 5:
                    detail += f"; … {len(failed) - 5} more"
                raise RegistryError(
                    f"{len(failed)} auto-synonym registration(s) failed: {detail}"
                )
            return results

    # ── Universal public methods ────────────────────────────────────────

    async def resolve_candidates(
        self,
        namespace: str | None,
        entity_type: str | None,
        value: str,
        limit: int = 20,
        template_ids: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Every entry a value resolves to, via
        POST /api/registry/entries/lookup/candidates: ``(candidates, total)``.
        With ``template_ids``, only documents of those templates match.

        An exact entry ID is the only candidate; otherwise the value is
        matched against every active key's values, as by-id's search_values
        fallback is (CASE-433: value-form references need it), but all
        matches come back, each with the key that carried the value. A
        Registry predating the route (404, during a rollout) is asked by-id
        instead, which answers at most one entry. Any other failure raises
        RegistryUnavailableError: an outage is not "no candidates".
        """
        item: dict[str, Any] = {"value": value, "limit": limit}
        if template_ids is not None:
            item["template_ids"] = template_ids
        if namespace:
            item["namespace"] = namespace
        if entity_type:
            item["entity_type"] = entity_type
        try:
            async with self._make_client() as client:
                response = await client.post(
                    f"{self.base_url}/api/registry/entries/lookup/candidates",
                    headers=self._get_headers(),
                    json=[item],
                )
                if response.status_code == 404:
                    legacy = await self._lookup_by_id(client, namespace, entity_type, value)
                    return ([{"entry_id": legacy}] if legacy else []), (1 if legacy else 0)
        except httpx.HTTPError as e:
            raise registry_unavailable_from("candidate lookup", error=e) from e
        if response.status_code != 200:
            raise registry_unavailable_from("candidate lookup", response)
        results = _rows_or_outage(response, "candidate lookup")
        _raise_item_error(results, "candidate lookup", value)
        if not results or results[0].get("status") != "found":
            return [], 0
        return list(results[0].get("candidates") or []), int(results[0].get("total") or 0)

    async def _lookup_by_id(
        self, client: httpx.AsyncClient, namespace: str | None,
        entity_type: str | None, value: str,
    ) -> str | None:
        lookup_item: dict[str, Any] = {"entry_id": value}
        if namespace:
            lookup_item["namespace"] = namespace
        if entity_type:
            lookup_item["entity_type"] = entity_type
        response = await client.post(
            f"{self.base_url}/api/registry/entries/lookup/by-id",
            headers=self._get_headers(),
            json=[lookup_item],
        )
        if response.status_code != 200:
            raise registry_unavailable_from("by-id lookup", response)
        results = _rows_or_outage(response, "by-id lookup")
        _raise_item_error(results, "by-id lookup", value)
        if results and results[0].get("status") == "found":
            return cast("str | None", results[0].get("entry_id"))
        return None

    async def resolve_identifier(
        self,
        namespace: str | None,
        entity_type: str | None,
        value: str,
    ) -> str | None:
        """Resolve any identifier to its canonical entry_id: the entry ID
        itself, or the one entry whose keys carry the value. None when
        nothing matches; AmbiguousIdentifierError when several entries do —
        never an arbitrary one of them."""
        candidates, total = await self.resolve_candidates(namespace, entity_type, value)
        if total > 1:
            raise AmbiguousIdentifierError(value, candidates, total)
        return cast("str | None", candidates[0].get("entry_id")) if candidates else None

    async def lookup_entry_namespaces(
        self,
        entry_ids: list[str],
        raise_on_error: bool = False,
    ) -> dict[str, str]:
        """Bulk-fetch each entry's owning namespace via
        POST /api/registry/entries/lookup/by-id.

        Returns entry_id -> namespace for the entries that were found
        (active only — the route's status filter); missing/inactive IDs
        are simply absent from the result. Used by isolation enforcement,
        which needs each resolved reference's namespace, not another
        resolution.

        A failed lookup answers {} unless ``raise_on_error``: a reference
        check must refuse when it cannot learn where a target lives, not
        pass it as if it had none. With ``raise_on_error`` both ways of
        failing raise: a lookup whose answer holds an item with status
        ``error`` — the Registry answered the request but not that id, which
        is an outage for that id, not a sign it is nowhere — and a request
        the Registry did not answer, which raises out of the lookup itself.
        An ``ambiguous`` or ``not_found`` item is a definite answer, and the
        id is simply absent.

        The raise names which failure it was: a row coded for the Registry's
        own failure, and a request left unanswered (a transport failure, a
        5xx, a 429, a 200 whose body is not the lookup answer), raise
        RegistryUnavailableError; a row that refused this id for what was
        asked, and a request the Registry refused outright, raise RegistryError.
        """
        if not entry_ids:
            return {}
        try:
            namespaces, failed = await self._lookup_namespaces(entry_ids)
        except (RegistryError, RegistryUnavailableError):
            if raise_on_error:
                raise
            return {}
        if raise_on_error and failed:
            asked, reason, row = failed[0]
            if registry_row_is_outage(row):
                raise RegistryUnavailableError(
                    f"Registry could not look up {asked!r}: {reason}",
                    "entry namespace lookup",
                )
            raise RegistryError(f"Registry refused to look up {asked!r}: {reason}")
        return namespaces

    async def _post_namespace_lookup(self, entry_ids: list[str]) -> list[dict[str, Any]]:
        """POST the bulk by-id lookup and return its result rows. A request the
        Registry did not answer — a transport failure, a 5xx, a 429, or a 200
        whose body cannot be read as the lookup answer — raises
        RegistryUnavailableError: nothing was learned about where any of the ids
        live. Any other non-200 is its definite refusal of the request and
        raises RegistryError."""
        operation = "entry namespace lookup"
        try:
            async with self._make_client() as client:
                response = await client.post(
                    f"{self.base_url}/api/registry/entries/lookup/by-id",
                    headers=self._get_headers(),
                    json=[{"entry_id": eid} for eid in entry_ids],
                )
        except httpx.HTTPError as e:
            raise registry_unavailable_from(operation, error=e) from e
        if response.status_code >= 500 or response.status_code == 429:
            raise registry_unavailable_from(operation, response)
        if response.status_code != 200:
            raise RegistryError(f"Registry entry lookup failed: HTTP {response.status_code}")
        return _rows_or_outage(response, operation)

    async def _lookup_namespaces(
        self, entry_ids: list[str],
    ) -> tuple[dict[str, str], list[tuple[str, str, dict[str, Any]]]]:
        """One bulk lookup: (entry_id -> namespace for the active entries
        found, [(entry_id, reason, row)] for the ids the Registry answered
        with an error item). A request the Registry did not answer raises; see
        _post_namespace_lookup for which answer is the outage and which the
        refusal."""
        namespaces: dict[str, str] = {}
        failed: list[tuple[str, str, dict[str, Any]]] = []
        for r in await self._post_namespace_lookup(entry_ids):
            if r.get("status") == "error":
                failed.append(_failed_lookup_item(r, entry_ids))
            elif r.get("status") == "found" and r.get("entry_id") and r.get("namespace"):
                namespaces[r["entry_id"]] = r["namespace"]
        return namespaces, failed

    async def place_entries(self, entry_ids: list[str]) -> dict[str, str]:
        """Each entry's owning namespace, whatever the entry's status.

        lookup_entry_namespaces sees active entries only; an entry merged
        away, deactivated or never activated still lives in a namespace, and
        a caller deciding who may see a target needs that namespace too. The
        entries the bulk lookup misses, or answers with an error item, are
        read one by one. An id absent from the result has no Registry entry
        at all. Raises when the Registry cannot answer, so a caller can refuse
        instead of treating "could not ask" as "nowhere": a request left
        unanswered (a transport failure, a 5xx, a 429, a 200 whose body is not
        the answer), bulk or per id, raises RegistryUnavailableError; a request
        the Registry refused outright (any other non-200, but a per-id 404,
        which means no entry) raises RegistryError.
        """
        if not entry_ids:
            return {}
        placed, _failed = await self._lookup_namespaces(entry_ids)
        missing = [eid for eid in entry_ids if eid not in placed]
        if not missing:
            return placed
        try:
            async with self._make_client() as client:
                for entry_id in missing:
                    namespace = await self._read_entry_namespace(client, entry_id)
                    if namespace:
                        placed[entry_id] = namespace
        except httpx.HTTPError as e:
            raise registry_unavailable_from("entry read", error=e) from e
        return placed

    async def _read_entry_namespace(self, client: httpx.AsyncClient, entry_id: str) -> str | None:
        """One entry's namespace from GET /entries/{id}; None when the Registry
        has no such entry (404). An unanswered read (a 5xx, a 429, a body that
        is not an entry) raises RegistryUnavailableError; any other non-200 is
        a refusal and raises RegistryError."""
        response = await client.get(
            f"{self.base_url}/api/registry/entries/{quote(entry_id, safe='')}",
            headers=self._get_headers(),
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 500 or response.status_code == 429:
            raise registry_unavailable_from("entry read", response)
        if response.status_code != 200:
            raise RegistryError(f"Registry entry read failed: HTTP {response.status_code}")
        try:
            namespace = response.json().get("namespace")
        except (ValueError, AttributeError) as e:
            raise registry_unavailable_from("entry read", error=e) from e
        return namespace if isinstance(namespace, str) and namespace else None

    async def hard_delete_entry(
        self,
        entry_id: str,
        updated_by: str | None = None,
        rollback_uncommitted: bool = False,
        owner_hard_deleted: bool = False,
    ) -> bool:
        """Hard-delete a Registry entry. Returns True if deleted, False if
        the entry was already gone; raises RegistryError when the Registry
        refused (e.g. the namespace's deletion_mode gate) or could not be
        reached.

        The endpoint is bulk-first — a refusal comes back as a per-item
        error inside HTTP 200 — so the item's own status is checked, never
        just the HTTP code.

        rollback_uncommitted: abort a just-allocated entry whose backing
        object was never committed (e.g. a document create that failed on
        synonym registration). owner_hard_deleted: the owning service has
        already permanently deleted the backing object under a
        deletion_mode exemption (terms of a mutable terminology). Both
        bypass the namespace deletion_mode='full' gate and are honored only
        for privileged (service/admin) callers — see DeleteItem.
        """
        item: dict[str, Any] = {
            "entry_id": entry_id,
            "hard_delete": True,
            "rollback_uncommitted": rollback_uncommitted,
            "updated_by": updated_by,
        }
        # Sent only when set: a Registry predating the flag rejects unknown
        # fields, and services restart at different moments during a rollout.
        if owner_hard_deleted:
            item["owner_hard_deleted"] = True
        try:
            async with self._make_client() as client:
                response = await client.request(
                    "DELETE",
                    f"{self.base_url}/api/registry/entries",
                    headers=self._get_headers(),
                    json=[item],
                )
        except httpx.HTTPError as e:
            # Every caller handles RegistryError (a rollback logs it); a bare
            # transport error escaped them as a 500.
            raise RegistryError(f"Registry unreachable hard-deleting entry {entry_id}: {e}") from e
        if response.status_code != 200:
            raise RegistryError(
                f"Failed to hard-delete entry {entry_id}: "
                f"{response.status_code} - {response.text}"
            )
        results = response.json().get("results") or [{}]
        status = results[0].get("status")
        if status == "deleted":
            return True
        if status == "not_found":
            return False
        raise RegistryError(
            f"Registry refused to hard-delete entry {entry_id}: "
            f"{results[0].get('error') or status}"
        )

    async def deactivate_entries(
        self,
        entry_ids: list[str],
        updated_by: str | None = None,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        """Tell the Registry these entities were retired: their synonyms are
        released (inactive — they neither block another entity's claim nor
        resolve), while the canonical ID, primary key and auto-synonym keep
        resolving. Returns the per-item results (status deactivated /
        unchanged / not_found / error, with the released keys). Raises
        RegistryUnavailableError when the Registry does not answer, and
        RegistryError when it refuses the request.
        """
        return await self._entry_lifecycle(
            "deactivate", entry_ids, updated_by, {"dry_run": "true"} if dry_run else None,
        )

    async def reactivate_entries(
        self,
        entry_ids: list[str],
        updated_by: str | None = None,
    ) -> list[dict[str, Any]]:
        """Tell the Registry these entities were revived: their released
        synonyms are claimed again where free. A synonym another entity took
        meanwhile stays with it — the item's `warnings` and `not_reclaimed`
        name it. Returns the per-item results; raises
        RegistryUnavailableError when the Registry does not answer, and
        RegistryError when it refuses the request.
        """
        return await self._entry_lifecycle("reactivate", entry_ids, updated_by, None)

    async def _entry_lifecycle(
        self,
        verb: str,
        entry_ids: list[str],
        updated_by: str | None,
        params: dict[str, str] | None,
    ) -> list[dict[str, Any]]:
        """POST the entries in batches. A Registry that does not answer — a
        transport error, a timeout, a 5xx or a 429 — raises
        RegistryUnavailableError; any other non-200 is the Registry's definite
        refusal and raises RegistryError."""
        operation = f"entries {verb}"
        results: list[dict[str, Any]] = []
        try:
            async with self._make_client() as client:
                for start in range(0, len(entry_ids), _LIFECYCLE_BATCH):
                    batch = entry_ids[start:start + _LIFECYCLE_BATCH]
                    response = await client.post(
                        f"{self.base_url}/api/registry/entries/{verb}",
                        headers=self._get_headers(),
                        params=params,
                        json=[{"entry_id": eid, "updated_by": updated_by} for eid in batch],
                    )
                    if response.status_code >= 500 or response.status_code == 429:
                        raise registry_unavailable_from(operation, response)
                    if response.status_code != 200:
                        raise RegistryError(
                            f"Failed to {verb} {len(batch)} entries: "
                            f"{response.status_code} - {response.text}"
                        )
                    results.extend(response.json().get("results") or [])
        except httpx.HTTPError as e:
            raise registry_unavailable_from(operation, error=e) from e
        return results

    async def merge_entries(
        self,
        preferred_id: str,
        deprecated_id: str,
        updated_by: str | None = None,
        owner_merge: bool = False,
    ) -> None:
        """Merge `deprecated_id` into `preferred_id` (its id and synonyms then
        resolve to the preferred entry). Raises RegistryError unless the
        Registry reports the item merged — the endpoint is bulk-first, so the
        item's status decides, not the HTTP code.

        owner_merge: set by the service that owns the objects, merging them
        as part of its own merge operation (required for term entries;
        honored only for privileged callers — see MergeItem).
        """
        async with self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/synonyms/merge",
                headers=self._get_headers(),
                json=[{
                    "preferred_id": preferred_id,
                    "deprecated_id": deprecated_id,
                    "updated_by": updated_by,
                    # sent only when set (see hard_delete_entry)
                    **({"owner_merge": True} if owner_merge else {}),
                }],
            )
            if response.status_code != 200:
                raise RegistryError(
                    f"Failed to merge {deprecated_id} into {preferred_id}: "
                    f"{response.status_code} - {response.text}"
                )
            results = response.json().get("results") or [{}]
            if results[0].get("status") != "merged":
                raise RegistryError(
                    f"Registry refused to merge {deprecated_id} into {preferred_id}: "
                    f"{results[0].get('error') or results[0].get('status')}"
                )

    async def get_namespace_deletion_mode(self, namespace: str) -> str:
        """Fetch namespace deletion_mode from Registry. Returns 'retain' or 'full'.

        Raises RegistryUnavailableError when the Registry does not answer:
        a hard delete refused for "retain" must be refused because the
        namespace is in retain mode, never because the lookup failed.
        """
        try:
            async with self._make_client() as client:
                response = await client.get(
                    f"{self.base_url}/api/registry/namespaces/{namespace}",
                    headers=self._get_headers(),
                )
        except httpx.HTTPError as e:
            raise registry_unavailable_from("namespace deletion mode", error=e) from e
        if response.status_code == 404:
            # A definite answer: no such namespace, so nothing opted it into "full".
            return "retain"
        if response.status_code != 200:
            raise registry_unavailable_from("namespace deletion mode", response)
        return cast(str, response.json().get("deletion_mode", "retain"))

    async def get_namespace(self, namespace: str) -> dict[str, Any] | None:
        """The namespace's Registry record, or None when it does not exist (404).

        Any other answer raises, so a caller that acts on "this namespace is
        gone" never concludes it from a failed lookup. A Registry that did not
        answer (a transport failure, a 5xx, a 429, a 200 whose body is not a
        record) raises RegistryUnavailableError; any other status is its
        refusal and raises RegistryError.
        """
        operation = "namespace lookup"
        try:
            async with self._make_client() as client:
                response = await client.get(
                    f"{self.base_url}/api/registry/namespaces/{namespace}",
                    headers=self._get_headers(),
                )
        except httpx.HTTPError as e:
            raise registry_unavailable_from(operation, error=e) from e
        if response.status_code == 404:
            return None
        if response.status_code >= 500 or response.status_code == 429:
            raise registry_unavailable_from(operation, response)
        if response.status_code != 200:
            raise RegistryError(
                f"Failed to fetch namespace {namespace}: "
                f"{response.status_code} - {response.text}"
            )
        try:
            record = response.json()
        except ValueError as e:
            raise registry_unavailable_from(operation, error=e) from e
        if not isinstance(record, dict):
            raise registry_unavailable_from(operation, error=ValueError("not a namespace record"))
        return cast(dict[str, Any], record)

    async def health_check(self) -> bool:
        """Check if the Registry service is healthy."""
        try:
            async with self._make_client(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/health")
                return response.status_code == 200
        except Exception:
            return False


__all__ = [
    "AddSynonymResponse",
    "AddSynonymResult",
    "RegisterEntryResponse",
    "RegisterEntryResult",
    "RegistryClientBase",
    "RegistryError",
    "clear_registry_transport",
    "set_registry_transport",
]
