"""Registry entry management API endpoints."""

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, cast

from beanie.odm.utils.encoder import Encoder
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pymongo import UpdateOne
from pymongo.errors import BulkWriteError

from wip_auth import PRIVILEGED_GROUPS, UserIdentity
from wip_auth.composite_key import entry_key_hash

from ..models.api_models import (
    ActivateBulkResponse,
    ActivateItem,
    ActivateItemResponse,
    ActivateSynonym,
    AdvanceCountersBulkResponse,
    AdvanceCountersItem,
    AdvanceCountersItemResponse,
    BrowseEntriesResponse,
    BrowseEntryItem,
    BulkDeleteResponse,
    BulkEntryLifecycleResponse,
    BulkLookupCandidatesResponse,
    BulkResolveResponse,
    BulkUpdateResponse,
    DeleteItem,
    DeleteResponse,
    EntryDetailResponse,
    EntryLifecycleItem,
    EntryLifecycleResponse,
    ExportEntriesRequest,
    ExportEntriesResponse,
    ExportEntryItem,
    LookupBulkResponse,
    LookupByIdItem,
    LookupByKeyItem,
    LookupCandidate,
    LookupCandidatesItem,
    LookupCandidatesResponse,
    LookupResponse,
    ProvisionedId,
    ProvisionRequest,
    ProvisionResponse,
    RegisterBulkResponse,
    RegisterKeyItem,
    RegisterKeyResponse,
    RekeyIdentityBulkResponse,
    RekeyIdentityItem,
    RekeyIdentityResponse,
    ReplaceIdentitySynonymBulkResponse,
    ReplaceIdentitySynonymItem,
    ReplaceIdentitySynonymResponse,
    ReserveBulkResponse,
    ReserveItem,
    ReserveItemResponse,
    ResolveItem,
    ResolveResponse,
    UnifiedSearchResponse,
    UnifiedSearchResultItem,
    UpdateEntryItem,
    UpdateEntryResponse,
)
from ..models.composite_key_claim import CompositeKeyClaim
from ..models.entry import RegistryEntry, Synonym
from ..models.id_algorithm import VALID_ENTITY_TYPES, IdAlgorithmConfig, IdFormatValidator
from ..models.namespace import Namespace
from ..services.auth import require_api_key, require_privileged_key
from ..services.bare_identity import (
    bare_identity_refusal,
    identity_fields_or_unreadable,
)
from ..services.claims import (
    ClaimKey,
    claim_entries_keys_pending,
    claim_keys_pending_bulk,
    confirm_entries_keys,
    confirm_keys_bulk,
    new_claim_token,
    release_entries_keys,
    release_keys_bulk,
    retire_entry_synonyms,
    revive_entry_synonyms,
)
from ..services.entry_actor import STAMP_FIELDS, EntryActor, entry_actor
from ..services.entry_writes import (
    REVISION_INC,
    UNCHANGED,
    EntryWriteConflict,
    apply_to_entry,
    revision_filter,
)
from ..services.errors import error_fields, invalid_entity_type_fields
from ..services.event_bus import entries_changed
from ..services.hash import HashService
from ..services.id_generator import IdGeneratorService
from ..services.identity_synonym import replace_identity_synonym
from ..services.key_scope import key_scope_refusal, named_namespace
from ..services.merge import follow_merges
from ..services.rekey_merged import rekey_merged_away
from .grants import NamespaceAccess, resolve_accessible_namespaces

logger = logging.getLogger("registry.entries")

# Candidates listed when a key or value resolves to several entries.
_RESOLVE_CANDIDATE_LIMIT = 10

router = APIRouter()


def _insert_failure(e: Exception) -> dict[str, Any]:
    """Error fields for a failed batch insert of new entries.

    The database's own error carries other entries' keys, hashes and ids, so
    it goes to the log; the caller is told what failed. A taken entry_id is
    named, since it is the caller's (or a counter's) to correct.
    """
    logger.error("Registry batch insert failed: %s", e)
    if isinstance(e, BulkWriteError):
        for err in e.details.get("writeErrors", []):
            if err.get("code") == 11000 and "entry_id_unique_idx" in str(err.get("errmsg", "")):
                taken = (err.get("keyValue") or {}).get("entry_id")
                return {
                    "error": f"Batch insert failed: entry_id '{taken}' already exists",
                    "error_code": "already_exists",
                    "details": {"rule": "entry_id_taken", "entry_id": taken},
                }
    return {
        "error": f"Batch insert failed ({type(e).__name__}); see the Registry log",
        "error_code": "internal_error",
    }


def _unwritten_failure(
    pos: int, written: int | None, failure: dict[str, Any], failed_index: int | None,
) -> dict[str, Any]:
    """Error fields for the unwritten item at ``pos`` of an ordered batch
    insert that wrote the first ``written`` entries: the insert's failure for
    the entry it failed on, and "not attempted" for those after it, whose own
    IDs and keys may be free (the insert stops at its first failure). When how
    far it got is unknown, every unwritten item carries the failure."""
    if written is None or pos == written:
        return failure
    return {
        "error": (
            "Not written: the batch insert stopped at an earlier item "
            f"(index {failed_index}); this item was not attempted, so retry it"
        ),
        "error_code": "internal_error",
        "details": {"rule": "batch_stopped", "failed_index": failed_index},
    }


def _failed_index(indices: list[int], written: int | None) -> int | None:
    """The request index of the item an ordered insert failed on."""
    return indices[written] if written is not None and written < len(indices) else None


async def _written_prefix(entries: list[RegistryEntry]) -> int | None:
    """How many of an ordered batch's entries are in the collection, read
    back after an insert that failed without saying where: the leading ones
    that exist. None when the read fails as well."""
    try:
        found = {
            e.entry_id
            async for e in RegistryEntry.find(
                {"entry_id": {"$in": [e.entry_id for e in entries]}}
            )
        }
    except Exception:
        logger.exception("Could not read back a failed entry insert")
        return None
    written = 0
    for entry in entries:
        if entry.entry_id not in found:
            break
        written += 1
    return written


async def _insert_claimed_entries(
    entries: list[RegistryEntry], token: str, laps: "_Laps | None" = None,
) -> tuple[int | None, Exception | None]:
    """Insert entries whose keys this request claimed pending (under
    ``token``), then settle those claims. Returns (how many entries were
    written, the insert error or None).

    The batch insert is ordered and has no transaction: when it fails, the
    entries before the failing one are written and the rest are not. The
    written ones keep their claims, confirmed; the others lose the claims
    this request took for them. When the error does not say how far the
    insert got, the entries are read back to find out (a prefix of the batch
    is written). Only when that read fails too is the count None and nothing
    released — every claim stays pending, and the pending reconcile settles
    each one by whether its entry exists.
    """
    lap = laps.lap if laps is not None else (lambda _phase: None)
    try:
        await RegistryEntry.insert_many(entries)
    except Exception as e:
        lap("4_insert_entries")
        written: int | None = None
        if isinstance(e, BulkWriteError):
            failing = [err["index"] for err in e.details.get("writeErrors", [])]
            if failing:
                written = min(failing)
        if written is None:
            written = await _written_prefix(entries)
        if written is not None:
            await confirm_entries_keys(entries[:written])
            await release_entries_keys(entries[written:], token)
        lap("4b_confirm_keys")
        return written, e
    lap("4_insert_entries")
    await confirm_entries_keys(entries)
    lap("4b_confirm_keys")
    return len(entries), None


def build_lookup_response(
    index: int,
    entry: RegistryEntry | None,
    status: str = "found",
    matched_namespace: str | None = None,
    matched_entity_type: str | None = None,
    matched_composite_key: dict | None = None,
    matched_via: str | None = None,
    error: str | None = None
) -> LookupResponse:
    """Build a standardized lookup response."""
    if entry is None:
        return LookupResponse(
            index=index,
            status=status,
            error=error
        )

    return LookupResponse(
        index=index,
        status=status,
        entry_id=entry.entry_id,
        namespace=entry.namespace,
        entity_type=entry.entity_type,
        matched_namespace=matched_namespace or entry.namespace,
        matched_entity_type=matched_entity_type or entry.entity_type,
        matched_composite_key=matched_composite_key or entry.primary_composite_key,
        matched_via=matched_via,
        synonyms=entry.synonyms,
        source_info=entry.source_info,
        error=error
    )


# The statuses an entry can hold. A free-text filter would answer an unknown
# value (a typo) with an empty page, indistinguishable from "no such entries".
EntryStatusFilter = Literal["active", "reserved", "inactive"]


def _require_valid_entity_type(entity_type: str | None) -> None:
    """Refuse an unknown entity_type filter: it would list nothing, silently."""
    invalid = invalid_entity_type_fields(entity_type)
    if invalid:
        raise HTTPException(status_code=400, detail=invalid["error"])


@router.get(
    "",
    response_model=BrowseEntriesResponse,
    summary="Browse registry entries"
)
async def browse_entries(
    namespace: str | None = Query(None, description="Filter by namespace"),
    entity_type: str | None = Query(None, description="Filter by entity type"),
    status: EntryStatusFilter | None = Query(None, description="Filter by status (active, reserved, inactive)"),
    q: str | None = Query(None, description="Search across entry IDs and composite key values"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Page size (max 1000)"),
    identity: UserIdentity = Depends(require_api_key)
) -> BrowseEntriesResponse:
    """Browse registry entries with pagination and optional filters."""
    _require_valid_entity_type(entity_type)
    query: dict = {}

    # Scope the listing to namespaces the caller may read. Enumeration is
    # grant-gated, as resolution is: a key must not list a namespace's entry
    # inventory without a grant on it. An explicit foreign namespace returns an empty page rather
    # than 404, preserving pagination shape while leaking nothing.
    accessible = await resolve_accessible_namespaces(identity)
    if namespace:
        if namespace not in accessible:
            return BrowseEntriesResponse(
                items=[], total=0, page=page, page_size=page_size, pages=0
            )
        query["namespace"] = namespace
    else:
        query["namespace"] = {"$in": accessible}

    if entity_type:
        query["entity_type"] = entity_type
    if status:
        query["status"] = status

    if q:
        # CASE-568: q is a literal search string, not a regex — escape it
        # (same as unified_search below).
        escaped_q = re.escape(q.strip())
        query["$or"] = [
            {"entry_id": {"$regex": escaped_q, "$options": "i"}},
            {"search_values": {"$regex": escaped_q, "$options": "i"}},
        ]

    total = await RegistryEntry.find(query).count()
    skip = (page - 1) * page_size
    entries = await RegistryEntry.find(query).sort("-created_at").skip(skip).limit(page_size).to_list()

    items = [
        BrowseEntryItem(
            entry_id=e.entry_id,
            namespace=e.namespace,
            entity_type=e.entity_type,
            primary_composite_key=e.primary_composite_key,
            synonyms_count=len(e.synonyms),
            status=e.status,
            created_at=e.created_at,
            created_by=e.created_by,
            updated_at=e.updated_at,
        )
        for e in entries
    ]

    return BrowseEntriesResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=math.ceil(total / page_size) if total > 0 else 0,
    )


@router.get(
    "/search",
    response_model=UnifiedSearchResponse,
    summary="Unified search across entry IDs, composite keys, and synonyms"
)
async def unified_search(
    q: str = Query(..., min_length=1, description="Search query string"),
    namespace: str | None = Query(None, description="Filter by namespace"),
    entity_type: str | None = Query(None, description="Filter by entity type"),
    status: EntryStatusFilter | None = Query(None, description="Filter by status (active, reserved, inactive)"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Page size (max 1000)"),
    identity: UserIdentity = Depends(require_api_key)
) -> UnifiedSearchResponse:
    """
    Unified search across entry IDs and all composite key values
    (primary + synonyms). Returns rich results with match context and resolution paths.
    """
    _require_valid_entity_type(entity_type)
    q_stripped = q.strip()
    escaped_q = re.escape(q_stripped)

    # Build the search query — search across entry_id and search_values
    or_conditions = [
        {"entry_id": {"$regex": escaped_q, "$options": "i"}},
        {"search_values": {"$regex": escaped_q, "$options": "i"}},
    ]

    query: dict = {"$or": or_conditions}

    # Same namespace-scoping as browse_entries: this is enumeration, so it is
    # grant-gated. Resolution (lookup_by_ids / _keys, resolve_synonyms) is
    # grant-gated too, per item.
    accessible = await resolve_accessible_namespaces(identity)
    if namespace:
        if namespace not in accessible:
            return UnifiedSearchResponse(
                query=q_stripped,
                items=[],
                total=0,
                page=page,
                page_size=page_size,
            )
        query["namespace"] = namespace
    else:
        query["namespace"] = {"$in": accessible}

    if entity_type:
        query["entity_type"] = entity_type
    if status:
        query["status"] = status

    total = await RegistryEntry.find(query).count()
    skip = (page - 1) * page_size
    entries = await RegistryEntry.find(query).sort("-created_at").skip(skip).limit(page_size).to_list()

    items = []
    q_lower = q_stripped.lower()

    for entry in entries:
        matched_via = "composite_key_value"
        matched_value = ""
        resolution_path = ""

        # Determine how the match occurred
        if q_lower in entry.entry_id.lower():
            matched_via = "entry_id"
            matched_value = entry.entry_id
            resolution_path = f"{entry.entry_id} ({entry.namespace}/{entry.entity_type})"
        else:
            # Check primary composite key values
            primary_match = False
            for v in entry.primary_composite_key.values():
                if isinstance(v, str) and q_lower in v.lower():
                    matched_value = v
                    resolution_path = (
                        f"{v} → primary key → "
                        f"{entry.entry_id} ({entry.namespace}/{entry.entity_type})"
                    )
                    primary_match = True
                    break

            if not primary_match:
                # Check synonym composite key values
                for syn in entry.active_synonyms():
                    for v in syn.composite_key.values():
                        if isinstance(v, str) and q_lower in v.lower():
                            matched_via = "synonym_key_value"
                            matched_value = v
                            resolution_path = (
                                f"{v} → synonym ({syn.namespace}/{syn.entity_type}) → "
                                f"{entry.entry_id} ({entry.namespace}/{entry.entity_type})"
                            )
                            break
                    if matched_value:
                        break

                # Fallback if no specific match found
                if not matched_value:
                    matched_value = q_stripped
                    resolution_path = f"{entry.entry_id} ({entry.namespace}/{entry.entity_type})"

        items.append(UnifiedSearchResultItem(
            entry_id=entry.entry_id,
            namespace=entry.namespace,
            entity_type=entry.entity_type,
            status=entry.status,
            primary_composite_key=entry.primary_composite_key,
            synonyms=entry.synonyms,
            source_info=entry.source_info,
            metadata=entry.metadata,
            created_at=entry.created_at,
            created_by=entry.created_by,
            updated_at=entry.updated_at,
            updated_by=entry.updated_by,
            actor_note=entry.actor_note,
            matched_via=matched_via,
            matched_value=matched_value,
            resolution_path=resolution_path,
        ))

    return UnifiedSearchResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        query=q_stripped,
    )


@router.get(
    "/{entry_id}",
    response_model=EntryDetailResponse,
    summary="Get a single registry entry by ID"
)
async def get_entry_detail(
    entry_id: str,
    identity: UserIdentity = Depends(require_api_key)
) -> EntryDetailResponse:
    """Get full details for a single registry entry by its entry_id.

    An entry in a namespace the caller cannot read answers the same 404 as
    a missing one, so the namespace's contents are not leaked.
    """
    entry = await RegistryEntry.find_one({"entry_id": entry_id})

    if not entry or not await NamespaceAccess(identity).allows(entry.namespace, "read"):
        raise HTTPException(status_code=404, detail=f"Entry not found: {entry_id}")

    return EntryDetailResponse(
        entry_id=entry.entry_id,
        namespace=entry.namespace,
        entity_type=entry.entity_type,
        primary_composite_key=entry.primary_composite_key,
        primary_composite_key_hash=entry.primary_composite_key_hash,
        synonyms=entry.synonyms,
        source_info=entry.source_info,
        search_values=entry.search_values,
        metadata=entry.metadata,
        status=entry.status,
        created_at=entry.created_at,
        created_by=entry.created_by,
        updated_at=entry.updated_at,
        updated_by=entry.updated_by,
        actor_note=entry.actor_note,
    )


@router.post(
    "/register",
    response_model=RegisterBulkResponse,
    summary="Register composite keys (bulk, reserve+activate)"
)
async def register_keys(
    items: list[RegisterKeyItem] = Body(...),
    identity: UserIdentity = Depends(require_privileged_key)
) -> RegisterBulkResponse:
    """
    Register one or more composite keys. This is sugar for reserve + immediate activate.

    All items in a batch must share the same namespace; a mixed-namespace batch is
    rejected up front with a whole-call 422 (not a per-item error).

    For each key:
    - If the key already exists, returns the existing registry ID
    - If new, generates an ID (or uses client-provided one) and creates an active entry
    """
    if not items:
        return RegisterBulkResponse(results=[], total=0, created=0, already_exists=0, errors=0)

    laps = _Laps()
    results: list[RegisterKeyResponse | None] = [None] * len(items)

    # Phase 0: one namespace per batch, and it must exist.
    namespace_docs, invalid_namespaces = await _register_namespaces(items)
    laps.lap("0_namespace")

    # Phase 1: the key hashes (identity_values feed an identity_hash first).
    hashes, identity_hashes = _register_hashes(items)
    laps.lap("1_hashes")

    # Phase 2: what already exists, by key hash and by provided entry_id.
    existing_by_hash, existing_by_entry_id = await _existing_for_register(items, hashes)
    laps.lap("2_find_existing")

    # Phase 2.5: IDs the caller sets (a document created with its own id, a
    # term or file registered under its existing id) raise
    # their prefix's counter first, so nothing minted below — in this batch or
    # later — repeats one of them.
    await IdGeneratorService.advance_for_ids(
        [item.entry_id for item in items if item.entry_id]
    )

    # Phase 3: build the entries to insert; refusals and keys that exist are
    # answered at once, a key repeated in the batch is answered later from
    # its first item.
    plan = _RegisterPlan(
        namespace_docs=namespace_docs,
        invalid_namespaces=invalid_namespaces,
        existing_by_hash=existing_by_hash,
        existing_by_entry_id=existing_by_entry_id,
        identity_fields=await identity_fields_or_unreadable(
            (item.entity_type, item.composite_key)
            for item in items if item.synonym_values
        ),
        creator=identity.identity_string,
    )
    for i, (item, key_hash, id_hash) in enumerate(zip(items, hashes, identity_hashes, strict=False)):
        try:
            results[i] = _plan_register_item(i, item, key_hash, id_hash, plan)
        except Exception as e:
            results[i] = RegisterKeyResponse(index=i, status="error", **error_fields(e))

    # New ids are minted for the whole batch: one counter round trip per
    # prefix, and an item refused above takes no number.
    minted = await IdGeneratorService.generate_many([config for _, config in plan.to_mint])
    for (pos, _), new_id in zip(plan.to_mint, minted, strict=True):
        plan.entries[pos].entry_id = new_id

    # Phase 3.5: claim-first gate. Every key pair is claimed pending BEFORE
    # the insert (fail-fast on conflict; the item drops out of the batch).
    # An entry without a claim is thereby unrepresentable by ordering. An
    # item whose own key another request registered meanwhile is answered
    # with that request's entry.
    laps.lap("3_build_entries")
    token = new_claim_token()
    gated_entries, gated_indices = await _gate_on_claims(
        plan.entries, plan.indices, identity_hashes, results, token,
    )
    laps.lap("3b_claim_keys")

    # Phase 4: batch insert, then confirm the pending claims.
    if gated_entries:
        await _insert_and_answer(
            gated_entries, gated_indices, identity_hashes, results, token, laps,
        )

    _answer_duplicates(results, plan.duplicates)
    return _register_response(results, laps)


class _Laps:
    """Per-phase wall time of a register call, in milliseconds."""

    def __init__(self) -> None:
        self.timing: dict[str, float] = {}
        self.started = self._mark = time.perf_counter()

    def lap(self, phase: str) -> None:
        now = time.perf_counter()
        self.timing[phase] = round((now - self._mark) * 1000, 1)
        self._mark = now

    def total(self) -> dict[str, float]:
        self.timing["total"] = round((time.perf_counter() - self.started) * 1000, 1)
        return self.timing


@dataclass
class _RegisterPlan:
    """What a register batch knows before it plans its items, and the plan
    they build: the entries to insert (with their item indices), the items
    that repeat an earlier item's key, and the entries whose ids are minted."""

    namespace_docs: dict[str, Namespace]
    invalid_namespaces: set[str]
    existing_by_hash: dict[tuple[str, str, str], RegistryEntry]
    existing_by_entry_id: dict[str, RegistryEntry]
    # The identity fields of the templates the batch's documents name.
    identity_fields: dict[str, frozenset[str]] = field(default_factory=dict)
    # The authenticated caller: every entry and synonym the batch creates
    # names it as created_by.
    creator: str | None = None
    entries: list[RegistryEntry] = field(default_factory=list)
    indices: list[int] = field(default_factory=list)
    # CASE-567: keyed by (namespace, entity_type, key_hash) — the same key
    # under two entity types is two entities (namespace_entity_keyhash_
    # unique_idx). The namespace element is defense-in-depth: Phase 0
    # already rejects mixed-namespace batches. The value is the index of the
    # first item with the key; a later one is answered from what became of
    # it once the batch is written (duplicates).
    seen: dict[tuple[str, str, str], int] = field(default_factory=dict)
    duplicates: list[tuple[int, int, str | None]] = field(default_factory=list)
    to_mint: list[tuple[int, IdAlgorithmConfig]] = field(default_factory=list)


async def _register_namespaces(
    items: list[RegisterKeyItem],
) -> tuple[dict[str, Namespace], set[str]]:
    """The batch's namespace documents and the namespaces that do not exist
    or are not active. A batch naming several namespaces is a whole-call 422."""
    unique_namespaces = {item.namespace for item in items}
    if len(unique_namespaces) > 1:
        raise HTTPException(
            status_code=422,
            detail=f"All items in a register batch must share the same namespace. Got: {sorted(unique_namespaces)}"
        )
    existing_ns_docs = await Namespace.find(
        {"prefix": {"$in": list(unique_namespaces)}, "status": "active"}
    ).to_list()
    # New ids are generated from this config: reading the namespace again
    # per item cost one database round trip per new entry.
    namespace_docs = {ns.prefix: ns for ns in existing_ns_docs}
    return namespace_docs, unique_namespaces - set(namespace_docs)


def _register_hashes(items: list[RegisterKeyItem]) -> tuple[list[str], list[str | None]]:
    """Each item's key hash ("" for no composite key: no dedup) and identity
    hash. When identity_values is provided its hash is computed and injected
    into the composite key before the full key is hashed for dedup."""
    hashes: list[str] = []
    identity_hashes: list[str | None] = []
    for item in items:
        if item.identity_values:
            computed_hash = HashService.compute_composite_key_hash(item.identity_values)
            identity_hashes.append(computed_hash)
            item.composite_key["identity_hash"] = computed_hash
            hashes.append(HashService.compute_composite_key_hash(item.composite_key))
        elif item.composite_key:
            identity_hashes.append(None)
            hashes.append(HashService.compute_composite_key_hash(item.composite_key))
        else:
            identity_hashes.append(None)
            hashes.append("")
    return hashes, identity_hashes


async def _existing_for_register(
    items: list[RegisterKeyItem], hashes: list[str],
) -> tuple[dict[tuple[str, str, str], RegistryEntry], dict[str, RegistryEntry]]:
    """The entries the batch's keys already name, and the entries holding the
    entry_ids the batch provides (restore/migration).

    CASE-567: the key map is keyed by (namespace, entity_type, key_hash) — a
    synonym owns its key under the synonym's OWN namespace/entity_type
    (which may differ from its parent entry's), exactly as lookup_by_keys'
    $elemMatch treats it. Flattening by hash alone let a cross-namespace
    synonym slip past dedup and mint a second live owner for its key.
    """
    dedup_hashes = [h for h in hashes if h]
    existing_by_hash: dict[tuple[str, str, str], RegistryEntry] = {}
    if dedup_hashes:
        existing_entries = await RegistryEntry.find({
            "$or": [
                {"primary_composite_key_hash": {"$in": dedup_hashes}},
                {"synonyms.composite_key_hash": {"$in": dedup_hashes}}
            ]
        }).to_list()
        for entry in existing_entries:
            existing_by_hash[
                (entry.namespace, entry.entity_type, entry.primary_composite_key_hash)
            ] = entry
            for syn in entry.active_synonyms():
                existing_by_hash[
                    (syn.namespace, syn.entity_type, syn.composite_key_hash)
                ] = entry

    provided_ids = [item.entry_id for item in items if item.entry_id]
    existing_by_entry_id: dict[str, RegistryEntry] = {}
    if provided_ids:
        for entry in await RegistryEntry.find({"entry_id": {"$in": provided_ids}}).to_list():
            existing_by_entry_id[entry.entry_id] = entry
    return existing_by_hash, existing_by_entry_id


def _register_refusal(
    i: int, item: RegisterKeyItem, plan: _RegisterPlan,
) -> RegisterKeyResponse | None:
    """The error an item is refused with before its key is looked at: an
    unknown entity type, a namespace that does not exist, a key (or its
    synonym values) scoped to another namespace, synonym values that are a
    document's identity fields without "@template" (bare_identity), or a
    provided entry_id that already exists."""
    if item.entity_type not in VALID_ENTITY_TYPES:
        return RegisterKeyResponse(
            index=i,
            status="error",
            error=f"Invalid entity_type: {item.entity_type}",
            error_code="invalid_request", details={"rule": "invalid_entity_type"},
        )
    if item.namespace in plan.invalid_namespaces:
        return RegisterKeyResponse(
            index=i,
            status="error",
            error=f"Namespace '{item.namespace}' does not exist or is not active",
            error_code="not_found", details={"rule": "namespace"},
        )
    refusal = key_scope_refusal(item.composite_key, item.namespace) or (
        key_scope_refusal(
            item.synonym_values, item.namespace, rule="synonym_scope_mismatch",
        ) or bare_identity_refusal(
            item.entity_type, item.composite_key, item.synonym_values, plan.identity_fields,
        )
        if item.synonym_values and not item.skip_identity_value_synonym
        else None
    )
    if refusal:
        return RegisterKeyResponse(index=i, status="error", **refusal)
    # A provided entry_id that already exists (collision detection).
    existing = plan.existing_by_entry_id.get(item.entry_id) if item.entry_id else None
    if existing is not None:
        return RegisterKeyResponse(
            index=i,
            status="error",
            error=(
                f"entry_id '{item.entry_id}' already exists "
                f"(namespace='{existing.namespace}', entity_type='{existing.entity_type}'). "
                f"Restore mode requires a clean target — delete existing data first."
            ),
            error_code="already_exists",
        )
    return None


def _plan_register_item(
    i: int, item: RegisterKeyItem, key_hash: str, id_hash: str | None, plan: _RegisterPlan,
) -> RegisterKeyResponse | None:
    """Answer an item at once (refused, or its key exists), or add it to the
    plan: as a duplicate of an earlier item with its key, or as an entry to
    insert. None when it is answered later."""
    refusal = _register_refusal(i, item, plan)
    if refusal is not None:
        return refusal

    if key_hash:
        # Exists by composite key hash (dedup) — scoped to namespace+
        # entity_type via the map key (CASE-567): a synonym match hits under
        # the synonym's own namespace, not its parent entry's.
        batch_key = (item.namespace, item.entity_type, key_hash)
        existing = plan.existing_by_hash.get(batch_key)
        if existing:
            return RegisterKeyResponse(
                index=i,
                status="already_exists",
                registry_id=existing.entry_id,
                namespace=existing.namespace,
                entity_type=existing.entity_type,
                identity_hash=id_hash,
            )
        # Intra-batch dedup: a later item with the same key in the same
        # namespace+entity_type is answered from the first one.
        if batch_key in plan.seen:
            plan.duplicates.append((i, plan.seen[batch_key], id_hash))
            return None

    # Use the provided ID, or mint one with the batch.
    mint_config = None
    if not item.entry_id:
        mint_config = plan.namespace_docs[item.namespace].get_id_algorithm(item.entity_type)
        IdGeneratorService.check_config(mint_config, item.namespace, item.entity_type)

    entry = RegistryEntry(
        entry_id=item.entry_id or "",
        namespace=item.namespace,
        entity_type=item.entity_type,
        primary_composite_key=item.composite_key,
        primary_composite_key_hash=key_hash,
        synonyms=_identity_value_synonyms(item, id_hash, plan.creator),
        source_info=item.source_info,
        status="active",
        created_by=plan.creator,
        actor_note=item.created_by,
        metadata=item.metadata,
    )
    entry.rebuild_search_values()
    if mint_config is not None:
        plan.to_mint.append((len(plan.entries), mint_config))
    plan.entries.append(entry)
    plan.indices.append(i)
    if key_hash:
        plan.seen[(item.namespace, item.entity_type, key_hash)] = i
    return None


def _identity_value_synonyms(
    item: RegisterKeyItem, id_hash: str | None, creator: str | None,
) -> list[Synonym]:
    """The synonym a new entry gets from its identity values, if any.

    CASE-430: relationship/edge types set skip_identity_value_synonym so the
    bare {source_ref, target_ref} synonym (which omits the template and
    collides across edge types between the same pair) is not created.
    identity_hash is still computed and injected, so the primary key and edge
    dedup/versioning are unaffected.

    The synonym is minted from synonym_values, the caller's qualified form of
    the hash feed (document-store adds the template under "@template"; a term
    or reference identity field holds its resolved canonical ID). There is
    deliberately no fallback to identity_values: an unqualified synonym claims
    the bare values for every template in the namespace.
    """
    if not (
        item.identity_values and id_hash and item.synonym_values
        and not item.skip_identity_value_synonym
    ):
        return []
    return [Synonym(
        namespace=item.namespace,
        entity_type=item.entity_type,
        composite_key=item.synonym_values,
        composite_key_hash=HashService.compute_composite_key_hash(item.synonym_values),
        created_by=creator,
    )]


async def _insert_and_answer(
    gated_entries: list[RegistryEntry],
    gated_indices: list[int],
    identity_hashes: list[str | None],
    results: list[RegisterKeyResponse | None],
    token: str,
    laps: "_Laps | None" = None,
) -> None:
    """Insert the claimed entries and answer each of their items: created
    for each entry written, the insert's failure for the rest."""
    written, insert_error = await _insert_claimed_entries(gated_entries, token, laps)
    failure = _insert_failure(insert_error) if insert_error is not None else {}
    for pos, idx in enumerate(gated_indices):
        entry = gated_entries[pos]
        if written is not None and pos < written:
            results[idx] = RegisterKeyResponse(
                index=idx,
                status="created",
                registry_id=entry.entry_id,
                namespace=entry.namespace,
                entity_type=entry.entity_type,
                identity_hash=identity_hashes[idx],
            )
        else:
            results[idx] = RegisterKeyResponse(index=idx, status="error", **_unwritten_failure(
                pos, written, failure, _failed_index(gated_indices, written),
            ))


def _register_response(
    results: list[RegisterKeyResponse | None], laps: _Laps,
) -> RegisterBulkResponse:
    """The batch's response, its counts taken from the per-item statuses."""
    answered = cast(list[RegisterKeyResponse], results)
    statuses = [r.status for r in answered]
    return RegisterBulkResponse(
        results=answered,
        total=len(answered),
        created=statuses.count("created"),
        already_exists=statuses.count("already_exists"),
        errors=statuses.count("error"),
        timing=laps.total(),
    )


#: How long register waits for the request that holds an item's key to write
#: its entry: attempts times pause (seconds). The holder writes right after
#: claiming, so this only bridges that gap. It is a wall clock, not a promise:
#: a holder slower than the bound is reported as a claimed key, and the retry
#: answers from the entry it wrote by then.
_HOLDER_WAIT_ATTEMPTS = 10
_HOLDER_WAIT_PAUSE = 0.02


async def _holder_of_own_key(entry: RegistryEntry, token: str) -> RegistryEntry | None:
    """The existing entry that holds ``entry``'s own primary key, or None.

    Only the item's own key makes it the same entity as the holder: a key
    held as one of the item's synonyms is a conflict with a different
    entity. The holder may be another request that claimed the key and is
    about to write its entry; it is given a moment to do so.

    A claim carrying this request's ``token`` is no such request: it is one
    this batch took for another of its own items, and that entry is written
    only after the gate. Nothing is in flight to wait for, so the key is
    reported as claimed at once.
    """
    if not entry.primary_composite_key_hash:
        return None
    claim = await CompositeKeyClaim.find_existing(
        entry.namespace, entry.entity_type, entry.primary_composite_key_hash,
    )
    if claim is None or claim.owner_entry_id == entry.entry_id:
        return None
    if claim.claim_token == token:
        return None
    for attempt in range(_HOLDER_WAIT_ATTEMPTS):
        holder = await RegistryEntry.find_one({"entry_id": claim.owner_entry_id, "status": "active"})
        if holder is not None:
            return holder if _carries_key(holder, entry) else None
        if attempt + 1 < _HOLDER_WAIT_ATTEMPTS:
            await asyncio.sleep(_HOLDER_WAIT_PAUSE)
    return None


def _carries_key(holder: RegistryEntry, entry: RegistryEntry) -> bool:
    scope = (entry.namespace, entry.entity_type, entry.primary_composite_key_hash)
    if (holder.namespace, holder.entity_type, holder.primary_composite_key_hash) == scope:
        return True
    return any(
        (s.namespace, s.entity_type, s.composite_key_hash) == scope
        for s in holder.active_synonyms()
    )


async def _gate_on_claims(
    entries: list[RegistryEntry], indices: list[int], identity_hashes: list[str | None],
    results: list[RegisterKeyResponse | None], token: str,
) -> tuple[list[RegistryEntry], list[int]]:
    """Claim every entry's keys pending; answer the items that cannot have
    them. An item whose own key another request registered meanwhile is
    answered already_exists with that request's entry; any other conflict is
    a key_claimed error — including one against another item of this batch,
    whose entry is not written yet. Returns (entries to insert, their item
    indices); the response counts statuses from the answers."""
    gated: list[RegistryEntry] = []
    gated_indices: list[int] = []
    conflicts = await claim_entries_keys_pending(entries, token)
    for entry, idx, conflict in zip(entries, indices, conflicts, strict=True):
        if conflict is None:
            gated.append(entry)
            gated_indices.append(idx)
            continue
        holder = await _holder_of_own_key(entry, token)
        if holder is not None:
            results[idx] = RegisterKeyResponse(
                index=idx, status="already_exists", registry_id=holder.entry_id,
                namespace=holder.namespace, entity_type=holder.entity_type,
                identity_hash=identity_hashes[idx],
            )
        else:
            results[idx] = RegisterKeyResponse(
                index=idx, status="error", error=conflict,
                error_code="already_exists", details={"rule": "key_claimed"},
            )
    return gated, gated_indices


def _answer_duplicates(
    results: list[RegisterKeyResponse | None], duplicates: list[tuple[int, int, str | None]],
) -> None:
    """Answer each later item of a batch that repeats an earlier item's key
    from what became of the earlier one: already_exists with its entry when
    it was created or found, its error otherwise."""
    for i, first, id_hash in duplicates:
        answer = cast(RegisterKeyResponse, results[first])
        if answer.status in ("created", "already_exists"):
            results[i] = RegisterKeyResponse(
                index=i, status="already_exists", registry_id=answer.registry_id,
                namespace=answer.namespace, entity_type=answer.entity_type,
                identity_hash=id_hash,
            )
        else:
            results[i] = answer.model_copy(update={"index": i})


@router.post(
    "/rekey-identity",
    response_model=RekeyIdentityBulkResponse,
    summary="Re-key document entries to new identity hashes (migration)"
)
async def rekey_identity(
    items: list[RekeyIdentityItem] = Body(...),
    identity: UserIdentity = Depends(require_api_key)
) -> RekeyIdentityBulkResponse:
    """Rewrite document entries' primary composite keys to new identity hashes.

    The sanctioned Registry leg of an identity-hash representation change
    (the resolved-referent feed migration): the entity and its synonyms stay,
    only the composite key's identity_hash member and the derived key hash
    move. This is NOT an identity change — identity-changing moves are forks
    and stay rejected elsewhere. Privileged: wip-admins / wip-services only.
    A target key already held by a different entry is a per-item conflict
    (two formerly-forked documents converging — curation, not migration).
    An entry that was merged into another claims nothing: its recorded key
    moves and its own hash stays empty. When its survivor (followed through
    its merges) holds a copy of that identity, the copy moves to the new key
    with its claim. When no survivor is found (a broken chain, e.g. a
    hard-deleted survivor) or the survivor holds no copy, only the recorded
    key moves, and the item still answers rekeyed. A survivor retired while
    the call runs leaves everything in place and answers not_found.
    """
    if not identity.has_any_group(PRIVILEGED_GROUPS):
        raise HTTPException(
            status_code=403,
            detail="Identity re-keying is restricted to wip-admins / wip-services",
        )

    results: list[RekeyIdentityResponse] = []
    rekeyed = 0
    failed = 0

    for i, item in enumerate(items):
        try:
            entry = await RegistryEntry.find_one({
                "entry_id": item.entry_id,
                "entity_type": "documents",
            })
            if not entry:
                results.append(RekeyIdentityResponse(
                    index=i, entry_id=item.entry_id, status="not_found",
                ))
                failed += 1
                continue

            current_key = dict(entry.primary_composite_key or {})
            if "identity_hash" not in current_key:
                results.append(RekeyIdentityResponse(
                    index=i, entry_id=item.entry_id, status="error",
                    error="entry has no identity-bearing composite key (append-only document)",
                    error_code="invalid_state", details={"rule": "no_identity"},
                ))
                failed += 1
                continue
            if entry.merged_into:
                # Merged away: it claims nothing; its recorded key follows,
                # hash empty, and the survivor's copy moves with it when the
                # survivor holds one.
                answer = await _rekey_merged_away_item(i, entry, current_key, item, identity)
                results.append(answer)
                if answer.status in ("rekeyed", "unchanged"):
                    rekeyed += 1
                else:
                    failed += 1
                continue
            if current_key.get("identity_hash") == item.identity_hash:
                results.append(RekeyIdentityResponse(
                    index=i, entry_id=item.entry_id, status="unchanged",
                ))
                rekeyed += 1
                continue

            new_key = {**current_key, "identity_hash": item.identity_hash}
            new_hash = HashService.compute_composite_key_hash(new_key)
            old_hash = entry.primary_composite_key_hash

            # The key moves with its claim, in the two-phase order: claim the
            # new key pending, write the entry, confirm, then release the old
            # key. The claim is the uniqueness gate, so it also refuses a key
            # another entry holds as a synonym or is claiming right now.
            holder = await RegistryEntry.find_one({
                "namespace": entry.namespace,
                "entity_type": entry.entity_type,
                "primary_composite_key_hash": new_hash,
                "entry_id": {"$ne": entry.entry_id},
            })
            new_claim = (entry.namespace, entry.entity_type, new_hash, entry.entry_id, "primary")
            token = new_claim_token()
            blocker = (
                holder.entry_id if holder
                else (await claim_keys_pending_bulk([[new_claim]], token))[0]
            )
            if blocker is not None:
                results.append(RekeyIdentityResponse(
                    index=i, entry_id=item.entry_id, status="conflict",
                    error=(
                        f"target key is held by entry '{blocker}' — "
                        "two documents converge on one identity; curate "
                        "before migrating"
                    ),
                ))
                failed += 1
                continue

            now = datetime.now(UTC)

            def rekey(fresh: RegistryEntry, new_key=new_key, new_hash=new_hash,
                      old_hash=old_hash, now=now) -> Any:
                if fresh.primary_composite_key_hash == new_hash:
                    return UNCHANGED
                if fresh.primary_composite_key_hash != old_hash or fresh.merged_into:
                    raise EntryWriteConflict(
                        f"Entry {fresh.entry_id} was re-keyed or merged by another "
                        "request meanwhile"
                    )
                fresh.primary_composite_key = new_key
                fresh.primary_composite_key_hash = entry_key_hash(
                    fresh.merged_into, fresh.primary_composite_key_hash, new_key,
                )
                fresh.rebuild_search_values()
                entry_actor(identity).stamp(fresh, now)
                return None

            try:
                written, outcome = await apply_to_entry(
                    entry.entry_id, rekey,
                    ("primary_composite_key", "primary_composite_key_hash", "search_values",
                     *STAMP_FIELDS),
                    first=entry,
                )
            except Exception:
                await release_keys_bulk([new_claim], token)
                raise
            answer = await _settle_rekey(
                i, entry, written is not None, outcome, new_claim, token, old_hash, now,
            )
            results.append(answer)
            if answer.status == "not_found":
                failed += 1
            else:
                rekeyed += 1
        except Exception as e:
            logger.error("Re-key failed for %s: %s", item.entry_id, e)
            results.append(RekeyIdentityResponse(
                index=i, entry_id=item.entry_id, status="error", **error_fields(e),
            ))
            failed += 1

    return RekeyIdentityBulkResponse(
        results=results, total=len(items), succeeded=rekeyed, failed=failed,
    )


@router.post(
    "/replace-identity-synonym",
    response_model=ReplaceIdentitySynonymBulkResponse,
    summary="Replace document entries' identity-values synonyms (migration)"
)
async def replace_identity_synonyms(
    items: list[ReplaceIdentitySynonymItem] = Body(...),
    identity: UserIdentity = Depends(require_api_key)
) -> ReplaceIdentitySynonymBulkResponse:
    """Replace each document entry's own identity-values synonym, the one
    keyed '@template' plus its identity fields whose values other than the
    resolved_keys are the given synonym's, with the given one. A synonym a
    merge copied from another document stays; for a merged-away entry, that
    copy on its survivor is the one replaced.

    The Registry leg of the identity-synonym migration: a term or reference
    identity field's value in that synonym is the resolved canonical id, and
    an entry written before holds the submitted spelling. The entity, its
    other synonyms and its primary key stay. The new synonym is active when
    the old one was (it claims its key) and inactive when the document is
    retired. A merged-away entry whose survivor holds no copy of its synonym
    is skipped; a new key another entry holds is a per-item conflict.
    Privileged: wip-admins / wip-services only.
    """
    if not identity.has_any_group(PRIVILEGED_GROUPS):
        raise HTTPException(
            status_code=403,
            detail="Identity-synonym replacement is restricted to wip-admins / wip-services",
        )
    results: list[ReplaceIdentitySynonymResponse] = []
    for i, item in enumerate(items):
        try:
            results.append(await replace_identity_synonym(i, item, identity))
        except Exception as e:
            logger.error("Identity-synonym replacement failed for %s: %s", item.entry_id, e)
            results.append(ReplaceIdentitySynonymResponse(
                index=i, entry_id=item.entry_id, status="error", **error_fields(e),
            ))
    await entries_changed(r.entry_id for r in results if r.status == "replaced")
    ok = sum(1 for r in results if r.status in ("replaced", "unchanged", "skipped"))
    return ReplaceIdentitySynonymBulkResponse(
        results=results, total=len(items), succeeded=ok, failed=len(items) - ok,
    )


async def _rekey_merged_away_item(
    i: int, entry: RegistryEntry, current_key: dict[str, Any],
    item: RekeyIdentityItem, identity: UserIdentity,
) -> RekeyIdentityResponse:
    """/rekey-identity's answer for an entry merged into another
    (services/rekey_merged.py)."""
    new_key = {**current_key, "identity_hash": item.identity_hash}
    outcome, holder = await rekey_merged_away(
        entry, new_key, entry_actor(identity), datetime.now(UTC),
    )
    if outcome == "conflict":
        return RekeyIdentityResponse(
            index=i, entry_id=entry.entry_id, status="conflict",
            error=(
                f"target key is held by entry '{holder}' — the identity this entry "
                "was merged with converges on another; curate before migrating"
            ),
        )
    return RekeyIdentityResponse(index=i, entry_id=entry.entry_id, status=outcome)


async def _settle_rekey(
    i: int, entry: RegistryEntry, landed: bool, outcome: Any, new_claim: ClaimKey,
    token: str, old_hash: str, now: datetime,
) -> RekeyIdentityResponse:
    """The claims and the answer of a re-key after its write: confirm the new
    key and release the one it moved off, answered rekeyed (unchanged when
    another request moved the entry to this key first). When the entry went
    between the read and the write nothing was re-keyed: the new key's claim
    is given back and the item is not_found. The old key is released dated
    before the write, so a request that took its claim over since keeps it."""
    if not landed:
        await release_keys_bulk([new_claim], token)
        return RekeyIdentityResponse(index=i, entry_id=entry.entry_id, status="not_found")
    await confirm_keys_bulk([new_claim])
    if old_hash and not any(
        s.composite_key_hash == old_hash for s in entry.active_synonyms()
    ):
        await release_keys_bulk(
            [(entry.namespace, entry.entity_type, old_hash, entry.entry_id, "primary")],
            dated_before=now,
        )
    return RekeyIdentityResponse(
        index=i, entry_id=entry.entry_id,
        status="unchanged" if outcome is UNCHANGED else "rekeyed",
    )


def _retirement_answer(
    i: int, entry_id: str, released: list[Synonym] | None,
) -> EntryLifecycleResponse:
    """A retirement's answer: deactivated with what it released, unchanged
    when nothing was left to release, not_found when the entry went between
    the read and the write (None)."""
    if released is None:
        return EntryLifecycleResponse(index=i, status="not_found", registry_id=entry_id)
    return EntryLifecycleResponse(
        index=i,
        status="deactivated" if released else "unchanged",
        registry_id=entry_id,
        released=[s.composite_key for s in released],
    )


@router.post(
    "/provision",
    response_model=ProvisionResponse,
    summary="Provision IDs (registry generates)"
)
async def provision_ids(
    request: ProvisionRequest,
    identity: UserIdentity = Depends(require_privileged_key)
) -> ProvisionResponse:
    """
    Provision (generate + reserve) IDs per namespace config.

    Registry generates IDs according to the namespace's configured algorithm.
    Returns reserved entries that must be activated after entity creation.
    """
    if request.entity_type not in VALID_ENTITY_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid entity_type: {request.entity_type}")

    ns = await Namespace.find_one({"prefix": request.namespace, "status": "active"})
    if not ns:
        raise HTTPException(status_code=404, detail=f"Namespace not found: {request.namespace}")

    for composite_key in request.composite_keys or []:
        refusal = key_scope_refusal(composite_key, request.namespace)
        if refusal:
            raise HTTPException(status_code=422, detail=refusal["error"])

    config = ns.get_id_algorithm(request.entity_type)
    try:
        IdGeneratorService.check_config(config, request.namespace, request.entity_type)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    minted = await IdGeneratorService.generate_many([config] * request.count)
    ids = []
    entries = []

    for i, entry_id in enumerate(minted):
        # Deferred-claim reservation mints the id with an EMPTY key: the final
        # key is set and claimed at activation. Empty is required, not just
        # convenient — the entry-level unique index on
        # (namespace, entity_type, primary_composite_key_hash) is partial to
        # non-empty hashes, so two reservations sharing a to-be key must both
        # carry the empty hash to coexist until activation resolves them.
        composite_key = {}
        if not request.defer_claim and request.composite_keys:
            composite_key = request.composite_keys[i]

        key_hash = HashService.compute_composite_key_hash(composite_key) if composite_key else ""

        entry = RegistryEntry(
            entry_id=entry_id,
            namespace=request.namespace,
            entity_type=request.entity_type,
            primary_composite_key=composite_key,
            primary_composite_key_hash=key_hash,
            status="reserved",
            created_by=identity.identity_string,
            actor_note=request.created_by,
        )
        entry.rebuild_search_values()
        entries.append(entry)
        ids.append(ProvisionedId(entry_id=entry_id, status="reserved"))

    if entries and request.defer_claim:
        # Deferred-claim reservation: mint the ids but DON'T claim their keys.
        # The claim is committed at activation with the final key (a fresh
        # restore doesn't know an id-valued-identity document's final hash until
        # every referenced id is minted). Reserved entries are not resolvable,
        # so an unclaimed reserved key leaks nothing.
        await RegistryEntry.insert_many(entries)
    elif entries:
        # Claim-first (pending) for reserved entries too; a conflict on a
        # provisioned composite key fails the whole provision loudly rather
        # than reserving an entry whose key resolves elsewhere.
        token = new_claim_token()
        conflicts = await claim_entries_keys_pending(entries, token)
        conflict = next((c for c in conflicts if c is not None), None)
        if conflict is not None:
            await release_entries_keys(entries, token)
            raise HTTPException(status_code=409, detail=conflict)
        _written, insert_error = await _insert_claimed_entries(entries, token)
        if insert_error is not None:
            raise insert_error

    return ProvisionResponse(
        namespace=request.namespace,
        entity_type=request.entity_type,
        ids=ids,
        total=len(ids),
    )


@router.post(
    "/advance-counters",
    response_model=AdvanceCountersBulkResponse,
    summary="Raise prefix counters past IDs written without the Registry",
)
async def advance_counters(
    items: list[AdvanceCountersItem] = Body(...),
    identity: UserIdentity = Depends(require_privileged_key),
) -> AdvanceCountersBulkResponse:
    """Raise each prefixed sequence's counter to at least the highest of these
    IDs it numbers, so the Registry never mints one of them again.

    For a service that writes Registry entries straight to the database (a
    restore or a merge writes the entries an archive carries): register and
    reserve do this for the IDs they are given, and this route does it for
    IDs written otherwise. Call it before writing the entries: raising a
    counter too far only skips numbers. Every prefix with a sequence is
    considered (one a namespace configures, or one with a counter), and a
    number above the range a counter mints is skipped, since no mint reaches
    it. Idempotent.
    """
    numbered = await IdGeneratorService.advance_for_ids([item.entry_id for item in items])
    results: list[AdvanceCountersItemResponse] = []
    for i, item in enumerate(items):
        if item.entry_id not in numbered:
            result = AdvanceCountersItemResponse(
                index=i, status="skipped", entry_id=item.entry_id, rule="not_prefixed",
            )
        elif numbered[item.entry_id] is None:
            result = AdvanceCountersItemResponse(
                index=i, status="skipped", entry_id=item.entry_id, rule="beyond_sequence_range",
            )
        else:
            result = AdvanceCountersItemResponse(
                index=i, status="advanced", entry_id=item.entry_id,
                prefix=numbered[item.entry_id],
            )
        results.append(result)
    advanced = sum(1 for r in results if r.status == "advanced")
    return AdvanceCountersBulkResponse(
        results=results, total=len(results), advanced=advanced,
        skipped=len(results) - advanced,
    )


@router.post(
    "/reserve",
    response_model=ReserveBulkResponse,
    summary="Reserve client-provided IDs"
)
async def reserve_ids(
    items: list[ReserveItem] = Body(...),
    identity: UserIdentity = Depends(require_privileged_key)
) -> ReserveBulkResponse:
    """
    Validate and store client-provided IDs as reserved.

    Validates each ID against the namespace's configured format.
    """
    results: list[ReserveItemResponse | None] = []
    # The caller sets these IDs: their prefixes' counters must not mint them.
    await IdGeneratorService.advance_for_ids([item.entry_id for item in items])
    reserved_count = 0
    error_count = 0
    entries_to_insert = []
    insert_indices = []

    for i, item in enumerate(items):
        try:
            if item.entity_type not in VALID_ENTITY_TYPES:
                results.append(ReserveItemResponse(
                    index=i, status="error",
                    error=f"Invalid entity_type: {item.entity_type}",
                    error_code="invalid_request", details={"rule": "invalid_entity_type"},
                ))
                error_count += 1
                continue

            # Check if ID already exists
            existing = await RegistryEntry.find_one({"entry_id": item.entry_id})
            if existing:
                results.append(ReserveItemResponse(
                    index=i, status="already_exists", entry_id=item.entry_id
                ))
                error_count += 1
                continue

            # Validate namespace exists
            ns = await Namespace.find_one({"prefix": item.namespace, "status": "active"})
            if not ns:
                results.append(ReserveItemResponse(
                    index=i, status="error", entry_id=item.entry_id,
                    error=f"Namespace '{item.namespace}' does not exist or is not active",
                    error_code="not_found", details={"rule": "namespace"},
                ))
                error_count += 1
                continue

            # Validate format against namespace config
            config = ns.get_id_algorithm(item.entity_type)
            if not IdFormatValidator.validate(item.entry_id, config):
                results.append(ReserveItemResponse(
                    index=i, status="invalid_format", entry_id=item.entry_id,
                    error=f"ID does not match configured format for {item.entity_type}"
                ))
                error_count += 1
                continue

            composite_key = item.composite_key or {}
            refusal = key_scope_refusal(composite_key, item.namespace)
            if refusal:
                results.append(ReserveItemResponse(
                    index=i, status="error", entry_id=item.entry_id, **refusal,
                ))
                error_count += 1
                continue
            key_hash = HashService.compute_composite_key_hash(composite_key) if composite_key else ""

            entry = RegistryEntry(
                entry_id=item.entry_id,
                namespace=item.namespace,
                entity_type=item.entity_type,
                primary_composite_key=composite_key,
                primary_composite_key_hash=key_hash,
                status="reserved",
                created_by=identity.identity_string,
                actor_note=item.created_by,
            )
            entry.rebuild_search_values()
            entries_to_insert.append(entry)
            insert_indices.append(i)
            results.append(None)  # placeholder

        except Exception as e:
            results.append(ReserveItemResponse(
                index=i, status="error", **error_fields(e)
            ))
            error_count += 1

    # Claim-first gate (pending before insert, fail-fast per item), then
    # insert and confirm — same two-phase shape as the register path.
    gated_entries = []
    gated_indices = []
    token = new_claim_token()
    conflicts = await claim_entries_keys_pending(entries_to_insert, token)
    for pos, idx in enumerate(insert_indices):
        entry = entries_to_insert[pos]
        conflict = conflicts[pos]
        if conflict is not None:
            results[idx] = ReserveItemResponse(
                index=idx, status="error", error=conflict,
                error_code="already_exists", details={"rule": "key_claimed"},
            )
            error_count += 1
            continue
        gated_entries.append(entry)
        gated_indices.append(idx)

    if gated_entries:
        written, insert_error = await _insert_claimed_entries(gated_entries, token)
        failure = _insert_failure(insert_error) if insert_error is not None else {}
        for pos, idx in enumerate(gated_indices):
            entry = gated_entries[pos]
            if written is not None and pos < written:
                results[idx] = ReserveItemResponse(
                    index=idx, status="reserved", entry_id=entry.entry_id
                )
                reserved_count += 1
            else:
                results[idx] = ReserveItemResponse(index=idx, status="error", **_unwritten_failure(
                    pos, written, failure, _failed_index(gated_indices, written),
                ))
                error_count += 1

    return ReserveBulkResponse(
        results=[r for r in results if r is not None],
        total=len(items),
        reserved=reserved_count,
        errors=error_count,
    )


def _attach_activation_synonyms(
    entry: RegistryEntry, synonyms: list[ActivateSynonym],
    identity_fields: dict[str, frozenset[str]], creator: str,
) -> dict | None:
    """Give an entry the synonyms its activation item carries, in memory.

    The same rules as /synonyms/add: a synonym takes the entry's namespace
    and entity type (anything else is synonym_scope_mismatch), a document's
    identity fields without "@template" are refused (bare_identity), one equal to
    the primary key or already held is not added twice, and an inactive
    copy of the same key is replaced. The caller's claim covers them, since
    an entry's claims are its primary key plus its active synonyms. Returns
    the refusal fields, or None.
    """
    for item in synonyms:
        invalid = invalid_entity_type_fields(item.synonym_entity_type)
        if invalid:
            return invalid
        if item.synonym_namespace not in (None, entry.namespace) or (
            item.synonym_entity_type not in (None, entry.entity_type)
        ):
            return {
                "error": (
                    f"A synonym takes its entry's scope: namespace '{entry.namespace}', "
                    f"entity_type '{entry.entity_type}' (got namespace "
                    f"'{item.synonym_namespace}', entity_type '{item.synonym_entity_type}')"
                ),
                "error_code": "invalid_request",
                "details": {"rule": "synonym_scope_mismatch"},
            }
        refusal = key_scope_refusal(
            item.synonym_composite_key, entry.namespace, rule="synonym_scope_mismatch",
        ) or bare_identity_refusal(
            entry.entity_type, entry.primary_composite_key, item.synonym_composite_key,
            identity_fields,
        )
        if refusal:
            return refusal
    for item in synonyms:
        key_hash = HashService.compute_composite_key_hash(item.synonym_composite_key)
        if key_hash == entry.primary_composite_key_hash:
            continue
        recorded = entry.find_synonym_by_hash(key_hash)
        if recorded is not None and recorded.status != "inactive":
            continue
        if recorded is not None:
            entry.synonyms.remove(recorded)
        entry.synonyms.append(Synonym(
            namespace=entry.namespace,
            entity_type=entry.entity_type,
            composite_key=item.synonym_composite_key,
            composite_key_hash=key_hash,
            source_info=item.synonym_source_info,
            created_by=creator,
        ))
    return None


async def _activate_keyed(
    items: list[ActivateItem],
    keyed: list[int],
    results: list[ActivateItemResponse | None],
    creator: str,
) -> None:
    """Activate the keyed items of a request in bulk; fills ``results`` at
    their indices.

    A keyed item finalises a deferred-claim reservation: the entry gets its
    final key, the key is claimed (a collision fails the item, never
    duplicating an identity), and the entry flips to active. For the whole
    request that is one read of the entries, one claim insert, one guarded
    write and one confirm, instead of a read, a claim, a full save and a
    confirm per item. A repeated entry_id is answered as taking the items
    in order would: the first activates, the rest find it active.
    """
    first_index, repeats = _first_and_repeats(items, keyed)
    try:
        loaded = {
            e.entry_id: e
            async for e in RegistryEntry.find({"entry_id": {"$in": list(first_index)}})
        }
        # A template-store read that fails refuses, per item, each synonym
        # the bare-identity rule would judge (with its rule); other items go
        # through, as at /entries/register and /synonyms/add.
        identity_fields = await identity_fields_or_unreadable(
            (loaded[eid].entity_type, items[i].composite_key)
            for eid, i in first_index.items() if eid in loaded and items[i].synonyms
        )
    except Exception as e:
        # A failed read of the entries decides nothing: every keyed item is an
        # error of its own, never a whole-request 500 (bulk-first, like the
        # keyless path).
        for i in keyed:
            results[i] = ActivateItemResponse(
                index=i, status="error", entry_id=items[i].entry_id, **error_fields(e))
        return

    # The key each entry holds now: a reservation made with a key claimed it,
    # and activation under another key must give that claim back.
    previous_hash = {eid: e.primary_composite_key_hash for eid, e in loaded.items()}
    candidates = _keyed_candidates(first_index, loaded, items, identity_fields, creator, results)

    # Two-phase claim, as provision does it: pending before the write,
    # confirmed after it.
    token = new_claim_token()
    to_write = await _claim_for_activation(candidates, results, token)
    if to_write:
        written_from = datetime.now(UTC)
        await _write_activations(items, keyed, to_write, results, token, creator)
        await _release_left_keys(to_write, previous_hash, results, written_from)

    _answer_activation_repeats(items, repeats, first_index, results)


def _keyed_candidates(
    first_index: dict[str, int],
    loaded: dict[str, RegistryEntry],
    items: list[ActivateItem],
    identity_fields: dict[str, frozenset[str]],
    creator: str,
    results: list[ActivateItemResponse | None],
) -> list[tuple[int, RegistryEntry]]:
    """The keyed items whose entries can take their final key (given it),
    with their indices; every other item is answered in ``results``."""
    candidates: list[tuple[int, RegistryEntry]] = []
    for eid, i in first_index.items():
        entry = loaded.get(eid)
        answer = _prepare_keyed_activation(i, eid, entry, items[i], identity_fields, creator)
        if answer is not None:
            results[i] = answer
        else:
            candidates.append((i, cast(RegistryEntry, entry)))
    return candidates


async def _release_left_keys(
    written: list[tuple[int, RegistryEntry]],
    previous_hash: dict[str, str],
    results: list[ActivateItemResponse | None],
    written_from: datetime,
) -> None:
    """Release the claim on the key an activated entry left: a reservation
    made with a key claimed it, and activation moved the entry to its final
    key. Owner-scoped and untokened, as /rekey-identity releases a key it
    moves off, and dated before the activation's write (``written_from``):
    a claim another request of the entry took over since stays. A key the
    entry still carries as a synonym stays claimed."""
    left = []
    for i, entry in written:
        old = previous_hash.get(entry.entry_id) or ""
        result = results[i]
        if (
            old and old != entry.primary_composite_key_hash
            and result is not None and result.status == "activated"
            and not any(s.composite_key_hash == old for s in entry.active_synonyms())
        ):
            left.append((entry.namespace, entry.entity_type, old, entry.entry_id, "primary"))
    if left:
        await release_keys_bulk(left, dated_before=written_from)


def _first_and_repeats(
    items: list[ActivateItem], keyed: list[int],
) -> tuple[dict[str, int], list[int]]:
    """Each keyed entry_id's first item index, and the indices of the items
    that repeat an earlier one's entry_id."""
    first_index: dict[str, int] = {}
    repeats: list[int] = []
    for i in keyed:
        eid = items[i].entry_id
        if eid in first_index:
            repeats.append(i)
        else:
            first_index[eid] = i
    return first_index, repeats


def _prepare_keyed_activation(
    i: int, eid: str, entry: RegistryEntry | None, item: ActivateItem,
    identity_fields: dict[str, frozenset[str]], creator: str,
) -> ActivateItemResponse | None:
    """Answer an item whose entry cannot take its key (missing, active
    already, not reserved, a key or synonym scoped elsewhere), or give the
    entry its final key and synonyms and return None: a candidate to claim
    and write."""
    if entry is None:
        return ActivateItemResponse(index=i, status="not_found", entry_id=eid)
    if entry.status == "active":
        return ActivateItemResponse(index=i, status="already_active", entry_id=eid)
    if entry.status != "reserved":
        return ActivateItemResponse(
            index=i, status="error", entry_id=eid,
            error=f"Cannot activate entry with status '{entry.status}'",
            error_code="invalid_state", details={"rule": "not_reserved"},
        )
    key = item.composite_key or {}
    refusal = key_scope_refusal(key, entry.namespace)
    if refusal is not None:
        return ActivateItemResponse(index=i, status="error", entry_id=eid, **refusal)
    entry.primary_composite_key = key
    entry.primary_composite_key_hash = HashService.compute_composite_key_hash(key) if key else ""
    refusal = _attach_activation_synonyms(entry, item.synonyms or [], identity_fields, creator)
    if refusal is not None:
        return ActivateItemResponse(index=i, status="error", entry_id=eid, **refusal)
    entry.rebuild_search_values()
    return None


async def _claim_for_activation(
    candidates: list[tuple[int, RegistryEntry]],
    results: list[ActivateItemResponse | None],
    token: str,
) -> list[tuple[int, RegistryEntry]]:
    """Claim the candidates' keys pending; answer each one whose claim
    failed or collided, and return the rest, to write."""
    claim_error: dict | None = None
    try:
        conflicts = await claim_entries_keys_pending([entry for _, entry in candidates], token)
    except Exception as e:
        # Claims this call inserted stay pending; startup's pending-claim
        # reconcile settles them against the entries, which stay reserved.
        claim_error = error_fields(e)
        conflicts = [None] * len(candidates)
    to_write: list[tuple[int, RegistryEntry]] = []
    for (i, entry), conflict in zip(candidates, conflicts, strict=True):
        if claim_error is not None:
            results[i] = ActivateItemResponse(
                index=i, status="error", entry_id=entry.entry_id, **claim_error)
        elif conflict is not None:
            results[i] = ActivateItemResponse(
                index=i, status="error", entry_id=entry.entry_id, error=conflict,
                error_code="already_exists", details={"rule": "key_claimed"},
            )
        else:
            to_write.append((i, entry))
    return to_write


async def _write_activations(
    items: list[ActivateItem],
    keyed: list[int],
    to_write: list[tuple[int, RegistryEntry]],
    results: list[ActivateItemResponse | None],
    token: str,
    by: str,
) -> None:
    """Write the claimed entries active with one guarded bulk write, then
    answer each by what it now holds, and confirm or release its claims."""
    entries_coll = RegistryEntry.get_motor_collection()
    with_synonyms = {items[i].entry_id for i in keyed if items[i].synonyms}
    failed = await _bulk_activate(entries_coll, to_write, with_synonyms, by)

    # An entry is activated only if it now holds the key this request
    # wrote. Anything else (a write error, or a status that changed
    # between the read and the guarded write) is re-read to tell.
    try:
        written = {
            d["entry_id"]: d
            async for d in entries_coll.find(
                {"entry_id": {"$in": [entry.entry_id for _, entry in to_write]}},
                {"entry_id": 1, "status": 1, "primary_composite_key_hash": 1, "_id": 0},
            )
        }
    except Exception as e:
        # Outcome unknown and unconfirmable: report each item as an error.
        # Its claim stays pending for startup's reconcile, which settles
        # it by what the entry holds; a retry finds it active or reserved.
        for i, entry in to_write:
            results[i] = ActivateItemResponse(
                index=i, status="error", entry_id=entry.entry_id, **error_fields(e))
        to_write, written = [], {}

    confirmed, released = _answer_written(to_write, written, failed, results)
    try:
        # Token-scoped: a losing request releases only the claims it
        # inserted, never one the entry held already or one the request
        # that won took over.
        await release_entries_keys(released, token)
        await confirm_entries_keys(confirmed)
    except Exception:
        # The entries' states are already decided and reported; a claim
        # left pending here is settled by startup's pending-claim reconcile.
        logger.exception("activate: confirming or releasing key claims failed")


def _activation_stamp(by: str, now: datetime) -> dict[str, Any]:
    """The stamp fields of an activation: it changes the entry (status, and
    its key), so it names the authenticated caller as every entry change
    does (entry_actor). An activation item carries no text of its own, so
    the note is cleared, as for any write that names nobody: the note
    beside updated_by is always the one sent with that write."""
    stamp = EntryActor(by)
    return {"updated_at": now, "updated_by": stamp.by, "actor_note": stamp.note}


async def _bulk_activate(
    entries_coll: Any,
    to_write: list[tuple[int, RegistryEntry]],
    with_synonyms: set[str],
    by: str,
) -> dict[int, dict]:
    """The guarded write that flips each entry from reserved to active with
    its key (and synonyms, when the item carried them), stamped with the
    caller ``by`` as every entry change is (entry_actor). The fields are
    written from the entry as read, so the write lands only while the entry
    still has the revision read, as every read-modify-write does
    (entry_writes): a synonym added meanwhile is never overwritten, the item
    is answered concurrency_conflict instead. Returns the error fields of
    each position in ``to_write`` the write failed or may have failed."""
    now = datetime.now(UTC)
    ops = []
    for _, entry in to_write:
        fields: dict = {
            "primary_composite_key": entry.primary_composite_key,
            "primary_composite_key_hash": entry.primary_composite_key_hash,
            "search_values": entry.search_values,
            "status": "active",
            **_activation_stamp(by, now),
        }
        if entry.entry_id in with_synonyms:
            fields["synonyms"] = Encoder().encode(entry)["synonyms"]
        ops.append(UpdateOne(
            {**revision_filter(entry.entry_id, entry.revision), "status": "reserved"},
            {"$set": fields, "$inc": dict(REVISION_INC)},
        ))
    failed: dict[int, dict] = {}  # position in to_write -> error fields
    try:
        await entries_coll.bulk_write(ops, ordered=False)
    except BulkWriteError as e:
        for err in e.details.get("writeErrors", []):
            failed[err["index"]] = error_fields(Exception(err.get("errmsg", "write failed")))
    except Exception as e:
        # Outcome unknown: the re-read decides per entry.
        for pos in range(len(to_write)):
            failed[pos] = error_fields(e)
    return failed


def _answer_written(
    to_write: list[tuple[int, RegistryEntry]],
    written: dict[str, dict],
    failed: dict[int, dict],
    results: list[ActivateItemResponse | None],
) -> tuple[list[RegistryEntry], list[RegistryEntry]]:
    """Answer each written item by what its entry now holds: activated when
    it is active with this request's key; otherwise its write error, or a
    concurrency conflict. Returns (claims to confirm, claims to release)."""
    confirmed: list[RegistryEntry] = []
    released: list[RegistryEntry] = []
    for pos, (i, entry) in enumerate(to_write):
        doc = written.get(entry.entry_id) or {}
        ours = (
            doc.get("status") == "active"
            and doc.get("primary_composite_key_hash") == entry.primary_composite_key_hash
        )
        if ours:
            confirmed.append(entry)
            results[i] = ActivateItemResponse(index=i, status="activated", entry_id=entry.entry_id)
            continue
        released.append(entry)
        fields = failed.get(pos) or {
            "error": "Entry changed concurrently; not activated",
            "error_code": "concurrency_conflict",
        }
        results[i] = ActivateItemResponse(index=i, status="error", entry_id=entry.entry_id, **fields)
    return confirmed, released


def _answer_activation_repeats(
    items: list[ActivateItem],
    repeats: list[int],
    first_index: dict[str, int],
    results: list[ActivateItemResponse | None],
) -> None:
    """Answer each repeated entry_id as taking the items in order would: the
    first activates, the rest find it active; a failed first's answer is
    theirs too."""
    for i in repeats:
        first = results[first_index[items[i].entry_id]]
        assert first is not None
        if first.status in ("activated", "already_active"):
            results[i] = ActivateItemResponse(
                index=i, status="already_active", entry_id=items[i].entry_id)
        else:
            results[i] = first.model_copy(update={"index": i})


@router.post(
    "/activate",
    response_model=ActivateBulkResponse,
    summary="Activate reserved entries"
)
async def activate_entries(
    items: list[ActivateItem] = Body(...),
    identity: UserIdentity = Depends(require_privileged_key)
) -> ActivateBulkResponse:
    """Activate reserved entries, making them resolvable.

    Bulk-shaped internally: one classify read plus one guarded update_many,
    instead of a find_one + full-document save per item. A restore activates
    hundreds of thousands of identities in one job, and two sequential round
    trips per identity made this flip the largest single chunk of restore
    wall time (~50% measured at 235k identities, ~775µs each). The per-item
    status contract (activated / already_active / not_found / error) is
    preserved — it is composed from the classify read rather than from
    per-item lookups.

    The keyless write's filter re-asserts status == "reserved", so an entry
    whose status changes between the read and the write is not matched.
    When the write falls short, a re-read decides each entry: one now active
    is answered activated (another request may have flipped it), one still
    reserved or moved to another status is a concurrency conflict. If the
    re-read fails twice, which entries the write activated is unknown: each
    is an internal_error saying so, and activating it again answers
    already_active if it is live.
    """
    results: list[ActivateItemResponse | None] = [None] * len(items)
    # Acquired before either path writes: a request whose keyed half has
    # written must not then fail as a whole on the keyless half.
    entries_coll = RegistryEntry.get_motor_collection()
    # A keyed item (composite_key present) is a deferred-claim reservation
    # being finalized: set the FINAL key on the entry, claim it here (a
    # collision fails the item loudly, never duplicating an identity), then
    # flip to active (_activate_keyed). Keyless items take the bulk fast
    # path, one classify read and one guarded write (_activate_keyless).
    keyed = [i for i, it in enumerate(items) if it.composite_key is not None]
    keyless = [i for i, it in enumerate(items) if it.composite_key is None]
    if keyed:
        await _activate_keyed(items, keyed, results, identity.identity_string)
    if keyless:
        await _activate_keyless(entries_coll, items, keyless, results, identity.identity_string)
    return _activation_response(results, len(items))


async def _activate_keyless(
    entries_coll: Any,
    items: list[ActivateItem],
    keyless: list[int],
    results: list[ActivateItemResponse | None],
    by: str,
) -> None:
    """Activate the keyless items with one classify read and one guarded
    update_many; fills ``results`` at their indices. A repeated entry_id is
    answered as the keyed path answers it: the first activates, the rest
    find it active."""
    requested_ids = [items[i].entry_id for i in keyless]
    status_by_id: dict[str, str] = {}
    try:
        # Projected to id + status: activation touches hundreds of thousands
        # of entries per restore, and pulling full documents (synonyms
        # included) just to read status would spend the bulk win on payload.
        async for doc in entries_coll.find(
            {"entry_id": {"$in": requested_ids}},
            {"entry_id": 1, "status": 1, "_id": 0},
        ):
            status_by_id[doc["entry_id"]] = doc["status"]
    except Exception as e:
        for i in keyless:
            results[i] = ActivateItemResponse(
                index=i, status="error", entry_id=items[i].entry_id, **error_fields(e))
        return

    # Deduplicate: a repeated entry_id must not skew the modified-count
    # cross-check (update_many matches each document once).
    reserved_ids = [
        eid for eid in dict.fromkeys(requested_ids)
        if status_by_id.get(eid) == "reserved"
    ]
    flipped_ids, update_error = await _flip_reserved(entries_coll, reserved_ids, by)
    first_index, repeats = _first_and_repeats(items, keyless)
    for eid, i in first_index.items():
        results[i] = _keyless_answer(i, eid, status_by_id, flipped_ids, update_error)
    _answer_activation_repeats(items, repeats, first_index, results)


async def _flip_reserved(
    entries_coll: Any, reserved_ids: list[str], by: str,
) -> tuple[set[str], dict | None]:
    """Flip the reserved entries active with one guarded write, stamped with
    the caller ``by`` (entry_actor). Returns the
    ids now active, and the error fields that answer every id not among
    them.

    When the write modifies fewer entries than it was given, the status of
    some changed between the classify read and the write, and a re-read
    decides: an id it finds active counts as activated, whichever request
    flipped it (the entry is live either way); one still reserved or moved
    to another status (retired, say) is a conflict.
    """
    if not reserved_ids:
        return set(), None
    try:
        update_result = await entries_coll.update_many(
            {"entry_id": {"$in": reserved_ids}, "status": "reserved"},
            {"$set": {
                "status": "active",
                **_activation_stamp(by, datetime.now(UTC)),
            }, "$inc": dict(REVISION_INC)},
        )
    except Exception as e:
        # The write failed: its items are errors; the classify read already
        # answered the rest (not_found, already_active, ...).
        return set(), error_fields(e)
    if update_result.modified_count == len(reserved_ids):
        return set(reserved_ids), None
    return await _reread_active(entries_coll, reserved_ids, update_result.modified_count)


async def _reread_active(
    entries_coll: Any, reserved_ids: list[str], modified: int,
) -> tuple[set[str], dict | None]:
    """The ids among ``reserved_ids`` that are active now, read with one
    retry. When both reads fail, which entries the write activated is
    unknown: every id is answered with an error that says the write landed
    for ``modified`` of them, never as a failed write."""
    last: Exception | None = None
    for _ in range(2):
        try:
            return {
                doc["entry_id"]
                async for doc in entries_coll.find(
                    {"entry_id": {"$in": reserved_ids}, "status": "active"},
                    {"entry_id": 1, "_id": 0},
                )
            }, None
        except Exception as e:
            last = e
    return set(), {
        "error": (
            f"The activation wrote {modified} of {len(reserved_ids)} entries, but reading "
            f"which ones failed ({last}); this entry's outcome is unknown. Activating it "
            "again answers already_active if it is live."
        ),
        "error_code": "internal_error",
    }


def _keyless_answer(
    i: int,
    entry_id: str,
    status_by_id: dict[str, str],
    flipped_ids: set[str],
    update_error: dict | None,
) -> ActivateItemResponse:
    """A keyless item's answer, from the status the classify read found and
    what the write did."""
    known_status = status_by_id.get(entry_id)
    if known_status is None:
        return ActivateItemResponse(index=i, status="not_found", entry_id=entry_id)
    if known_status == "active":
        return ActivateItemResponse(index=i, status="already_active", entry_id=entry_id)
    if known_status != "reserved":
        return ActivateItemResponse(
            index=i, status="error", entry_id=entry_id,
            error=f"Cannot activate entry with status '{known_status}'",
            error_code="invalid_state", details={"rule": "not_reserved"},
        )
    if entry_id in flipped_ids:
        return ActivateItemResponse(index=i, status="activated", entry_id=entry_id)
    if update_error is not None:
        return ActivateItemResponse(index=i, status="error", entry_id=entry_id, **update_error)
    return ActivateItemResponse(
        index=i, status="error", entry_id=entry_id,
        error="Entry status changed concurrently; not activated",
        error_code="concurrency_conflict",
    )


def _activation_response(
    results: list[ActivateItemResponse | None], total: int,
) -> ActivateBulkResponse:
    """The response, its counts taken from the statuses: activated, and an
    error or a missing entry as an error (already_active is neither)."""
    answered = [r for r in results if r is not None]
    statuses = [r.status for r in answered]
    return ActivateBulkResponse(
        results=answered,
        total=total,
        activated=statuses.count("activated"),
        errors=statuses.count("error") + statuses.count("not_found"),
    )


@router.post(
    "/export",
    response_model=ExportEntriesResponse,
    summary="Export raw registry entries by id (bulk, admin-gated)"
)
async def export_entries(
    request: ExportEntriesRequest,
    identity: UserIdentity = Depends(require_api_key)
) -> ExportEntriesResponse:
    """Full raw entry rows for backup/export tooling.

    Unlike the browse and lookup surfaces (trimmed projections for humans
    and resolvers), this returns the row as stored — composite-key hash,
    complete synonyms, search_values, source_info, timestamps, status —
    because an archive that carries anything less cannot restore identity
    byte-faithfully. Entries are returned regardless of status (an archive
    records the instance as it is, inactive rows included).

    Admin-gated per entry namespace, matching the backup/restore surfaces
    (archive download requires admin on every namespace it spans). An id in
    a namespace the caller can read but does not administer comes back
    per-item `forbidden`, never a whole-call 403 (bulk-first), so an export
    key short of admin fails loudly. An id in a namespace the caller cannot
    read is `not_found`, exactly like a missing id: as on /lookup/by-id, this
    route does not confirm that an entry exists to a caller who cannot read
    its namespace. A locked namespace (one being deleted) is readable by no
    one, platform administrators included.
    """
    from .grants import _resolve_permission

    entries_by_id: dict[str, RegistryEntry] = {}
    found_rows = await RegistryEntry.find(
        {"entry_id": {"$in": request.entry_ids}}
    ).to_list()
    for row in found_rows:
        entries_by_id[row.entry_id] = row

    permission_by_namespace: dict[str, str] = {}

    async def _permission_on(namespace: str) -> str:
        # Through the one permission rule, superadmins included: a locked
        # namespace is "none" to everyone, so its entries read as not_found.
        if namespace not in permission_by_namespace:
            permission_by_namespace[namespace] = await _resolve_permission(
                identity, namespace
            )
        return permission_by_namespace[namespace]

    results: list[ExportEntryItem] = []
    found = not_found = forbidden = 0
    for i, entry_id in enumerate(request.entry_ids):
        entry = entries_by_id.get(entry_id)
        permission = await _permission_on(entry.namespace) if entry else "none"
        if entry is None or permission == "none":
            results.append(ExportEntryItem(
                index=i, entry_id=entry_id, status="not_found"
            ))
            not_found += 1
            continue
        if permission != "admin":
            results.append(ExportEntryItem(
                index=i, entry_id=entry_id, status="forbidden"
            ))
            forbidden += 1
            continue
        results.append(ExportEntryItem(
            index=i, entry_id=entry_id, status="found",
            entry=entry.model_dump(mode="json", exclude={"id"}),
        ))
        found += 1

    return ExportEntriesResponse(
        results=results, total=len(request.entry_ids),
        found=found, not_found=not_found, forbidden=forbidden,
    )


@router.post(
    "/lookup/by-id",
    response_model=LookupBulkResponse,
    summary="Lookup entries by ID (bulk)"
)
async def lookup_by_ids(
    items: list[LookupByIdItem] = Body(...),
    identity: UserIdentity = Depends(require_api_key)
) -> LookupBulkResponse:
    """Look up registry entries by their IDs. Only active entries are resolvable.

    An entry in a namespace the caller cannot read is reported not_found.
    A value that is no entry ID is matched against the values of entries'
    keys; when several entries the caller can read carry it, the item is
    ambiguous with the candidates (/lookup/candidates lists them all).
    """
    access = NamespaceAccess(identity)
    results: list[LookupResponse] = []
    for i, item in enumerate(items):
        try:
            results.append(await _lookup_one(i, item, access, identity))
        except Exception as e:
            results.append(LookupResponse(index=i, status="error", **error_fields(e)))
    statuses = [r.status for r in results]
    return LookupBulkResponse(
        results=results, total=len(items),
        found=statuses.count("found"), not_found=statuses.count("not_found"),
        ambiguous=statuses.count("ambiguous"), errors=statuses.count("error"),
    )


async def _lookup_one(
    i: int,
    item: LookupByIdItem,
    access: NamespaceAccess,
    identity: UserIdentity,
) -> LookupResponse:
    """Look one item up: by entry_id, else by the values of entries' keys."""
    invalid = invalid_entity_type_fields(item.entity_type)
    if invalid:
        return LookupResponse(index=i, status="error", **invalid)

    entry = await _lookup_by_entry_id(item, access)
    matched_via = "entry_id" if entry else None
    if not entry:
        found = await _lookup_by_key_value(i, item, access, identity)
        if isinstance(found, LookupResponse):
            return found
        entry = found
        if entry:
            matched_via = "composite_key_value"
    if not entry:
        return LookupResponse(index=i, status="not_found")

    return build_lookup_response(index=i, entry=entry, matched_via=matched_via)


async def _lookup_by_entry_id(item: LookupByIdItem, access: NamespaceAccess) -> RegistryEntry | None:
    """The active entry with this id (in the item's namespace and entity
    type, when given), if the caller can read it."""
    query: dict = {"entry_id": item.entry_id, "status": "active"}
    if item.namespace:
        query["namespace"] = item.namespace
    if item.entity_type:
        query["entity_type"] = item.entity_type
    entry = await RegistryEntry.find_one(query)
    if entry and not await access.allows(entry.namespace, "read"):
        return None
    return entry


async def _lookup_by_key_value(
    i: int, item: LookupByIdItem, access: NamespaceAccess, identity: UserIdentity,
) -> RegistryEntry | LookupResponse | None:
    """The one readable active entry carrying the value among its keys'
    values (which covers merged IDs via search_values), None, or the
    ambiguous answer when several carry it — never whichever the database
    returns first."""
    query: dict = {"search_values": item.entry_id, "status": "active"}
    if item.namespace:
        query["namespace"] = item.namespace
    elif not access.unrestricted:
        query["namespace"] = {"$in": await resolve_accessible_namespaces(identity) or []}
    if item.entity_type:
        query["entity_type"] = item.entity_type
    fetched = await RegistryEntry.find(query).sort("+created_at").limit(
        _RESOLVE_CANDIDATE_LIMIT + 1,
    ).to_list()
    matches = [m for m in fetched if await access.allows(m.namespace, "read")]
    if len(matches) > 1:
        return _ambiguous_lookup(i, item, fetched, matches)
    return matches[0] if matches else None


def _ambiguous_lookup(
    i: int, item: LookupByIdItem, fetched: list[RegistryEntry], matches: list[RegistryEntry],
) -> LookupResponse:
    """The answer for a value several readable entries carry."""
    count, truncated = _match_count(fetched, matches)
    return LookupResponse(
        index=i, status="ambiguous",
        error=(
            f"'{item.entry_id}' is carried by {count} entries; "
            "qualify it (namespace, entity_type) or use a canonical ID."
        ),
        error_code="ambiguous",
        details={"truncated": True} if truncated else None,
        candidates=[_candidate(m, item.entry_id) for m in matches[:_RESOLVE_CANDIDATE_LIMIT]],
    )


def _match_count(fetched: list[RegistryEntry], readable: list[RegistryEntry]) -> tuple[str, bool]:
    """How many entries an ambiguous answer says match, and whether more may
    match than it lists. The query stops one past the candidate limit, so a
    full fetch says only that there are more."""
    if len(readable) > _RESOLVE_CANDIDATE_LIMIT:
        return f"more than {_RESOLVE_CANDIDATE_LIMIT}", True
    if len(fetched) > _RESOLVE_CANDIDATE_LIMIT:
        return f"{len(readable)} or more", True
    return str(len(readable)), False


def _candidate(entry: RegistryEntry, value: str) -> LookupCandidate:
    """The candidate for an entry that a value matched, naming the key that
    carried the value: the primary key, or the first active synonym."""
    if value in entry.primary_composite_key.values():
        via, key = "primary_key", entry.primary_composite_key
    else:
        via, key = "synonym", None
        for syn in entry.active_synonyms():
            if value in syn.composite_key.values():
                key = syn.composite_key
                break
    return LookupCandidate(
        entry_id=entry.entry_id, namespace=entry.namespace,
        entity_type=entry.entity_type, matched_via=via, matched_composite_key=key,
    )


@router.post(
    "/lookup/candidates",
    response_model=BulkLookupCandidatesResponse,
    summary="List every entry a value resolves to (bulk)"
)
async def lookup_candidates(
    items: list[LookupCandidatesItem] = Body(...),
    identity: UserIdentity = Depends(require_api_key)
) -> BulkLookupCandidatesResponse:
    """Every active entry a value resolves to, each with the key that carried
    the value — so a caller sees ambiguity instead of receiving one match
    picked arbitrarily.

    An exact entry ID is the only candidate. Otherwise the value is matched
    against the values of each entry's primary key and active synonyms
    (inactive synonyms belong to retired entities and resolve nothing), in
    creation order. `total` counts every match in the namespaces the caller
    may read; `truncated` says more exist than `limit` returned. With
    `template_ids`, only entries whose primary key names one of them match,
    so `total` and the limit apply among those. A caller that needs one
    entity qualifies the value (a composite-key lookup, a canonical ID) or
    narrows the candidates.
    """
    results: list[LookupCandidatesResponse] = []
    access = NamespaceAccess(identity)
    for i, item in enumerate(items):
        try:
            invalid = invalid_entity_type_fields(item.entity_type)
            if invalid:
                results.append(LookupCandidatesResponse(index=i, status="error", **invalid))
                continue

            query: dict = {"status": "active"}
            if item.entity_type:
                query["entity_type"] = item.entity_type
            if item.namespace:
                if not await access.allows(item.namespace, "read"):
                    results.append(LookupCandidatesResponse(index=i, status="not_found"))
                    continue
                query["namespace"] = item.namespace
            else:
                # Scoped to the namespaces the caller may read (read once for
                # the request): for a non-privileged caller its accessible
                # namespaces, for a privileged one every namespace except a
                # locked one, so `total` never counts a locked one's entries.
                query["namespace"] = {"$in": list(await access.readable_namespaces())}

            exact = await RegistryEntry.find_one({**query, "entry_id": item.value})
            if exact and not await access.allows(exact.namespace, "read"):
                exact = None  # locked since the list was read
            if exact:
                results.append(LookupCandidatesResponse(
                    index=i, status="found", total=1,
                    candidates=[LookupCandidate(
                        entry_id=exact.entry_id, namespace=exact.namespace,
                        entity_type=exact.entity_type, matched_via="entry_id",
                    )],
                ))
                continue

            by_value = {**query, "search_values": item.value}
            if item.template_ids is not None:
                by_value["primary_composite_key.template_id"] = {"$in": item.template_ids}
            if not item.namespace:
                # A named namespace was decided above, and allows() answers
                # it from the same per-request record: asking again could
                # only repeat that answer, at the cost of a query per item.
                await _drop_unreadable(by_value, access)
            total = await RegistryEntry.find(by_value).count()
            entries = await RegistryEntry.find(by_value).sort("+created_at").limit(item.limit).to_list()
            results.append(LookupCandidatesResponse(
                index=i,
                status="found" if entries else "not_found",
                total=total,
                truncated=total > len(entries),
                candidates=[_candidate(e, item.value) for e in entries],
            ))
        except Exception as e:
            results.append(LookupCandidatesResponse(index=i, status="error", **error_fields(e)))

    return BulkLookupCandidatesResponse(
        results=results, total=len(items),
        found=sum(1 for r in results if r.status == "found"),
        not_found=sum(1 for r in results if r.status == "not_found"),
        errors=sum(1 for r in results if r.status == "error"),
    )


async def _drop_unreadable(by_value: dict, access: NamespaceAccess) -> None:
    """Narrow ``by_value``, scoped to the caller's readable list
    (``{"$in": [...]}``), to the namespaces of its matches the caller may
    still read. The list was read before the query: a namespace locked since
    then is asked again (allows() reads it at decision time, once per
    request) and dropped, so neither the candidates nor `total` include it."""
    found = await RegistryEntry.get_motor_collection().distinct("namespace", by_value)
    closed = [ns for ns in found if not await access.allows(ns, "read")]
    if closed:
        scope = by_value["namespace"]["$in"]
        by_value["namespace"] = {"$in": [ns for ns in scope if ns not in closed]}


@router.post(
    "/lookup/by-key",
    response_model=LookupBulkResponse,
    summary="Lookup entries by composite key (bulk)"
)
async def lookup_by_keys(
    items: list[LookupByKeyItem] = Body(...),
    identity: UserIdentity = Depends(require_api_key)
) -> LookupBulkResponse:
    """Look up registry entries by their composite keys.

    A key looked up in a namespace the caller cannot read, or matching an
    entry that lives in one, is reported not_found. An unknown entity_type is
    an error, not not_found: no key can exist under it.
    """
    results = []
    found_count = 0
    not_found_count = 0
    error_count = 0
    access = NamespaceAccess(identity)

    for i, item in enumerate(items):
        try:
            invalid = invalid_entity_type_fields(item.entity_type)
            if invalid:
                results.append(LookupResponse(index=i, status="error", **invalid))
                error_count += 1
                continue

            if not await access.allows(item.namespace, "read"):
                results.append(LookupResponse(index=i, status="not_found"))
                not_found_count += 1
                continue

            key_hash = HashService.compute_composite_key_hash(item.composite_key)

            if item.search_synonyms:
                query = {
                    "$or": [
                        {
                            "namespace": item.namespace,
                            "entity_type": item.entity_type,
                            "primary_composite_key_hash": key_hash
                        },
                        {
                            "synonyms": {
                                "$elemMatch": {
                                    "namespace": item.namespace,
                                    "entity_type": item.entity_type,
                                    "composite_key_hash": key_hash,
                                    "status": {"$ne": "inactive"},
                                }
                            }
                        }
                    ],
                    "status": "active"
                }
            else:
                query = {
                    "namespace": item.namespace,
                    "entity_type": item.entity_type,
                    "primary_composite_key_hash": key_hash,
                    "status": "active"
                }

            # CASE-427 defensive guard: fetch up to 2 matches in one query
            # so we can detect (and loudly log) the invariant violation of a
            # composite key resolving to more than one entry — which the
            # claim gate + migration make impossible. No client-facing change;
            # [0] is the deterministic pick exactly as find_one returned.
            matches = await RegistryEntry.find(query).limit(2).to_list()
            if len(matches) > 1:
                logger.error(
                    "CASE-427 INVARIANT VIOLATION: composite key %s (%s/%s) "
                    "resolved to multiple entries %s — uniqueness gate breached.",
                    key_hash, item.namespace, item.entity_type,
                    [e.entry_id for e in matches],
                )
            entry = matches[0] if matches else None

            # A synonym takes its entry's namespace and type (enforced on
            # add), so a key looked up in one namespace/type can only name
            # an entry of that namespace/type. One stored before that rule
            # would hand back another namespace's or type's entity: refuse
            # it loudly rather than answer with the wrong thing.
            if entry and (entry.namespace, entry.entity_type) != (item.namespace, item.entity_type):
                logger.error(
                    "Synonym scope violation: key %s looked up as %s/%s matched "
                    "entry %s, which is %s/%s — not returned.",
                    key_hash, item.namespace, item.entity_type,
                    entry.entry_id, entry.namespace, entry.entity_type,
                )
                entry = None

            if not entry or not await access.allows(entry.namespace, "read"):
                results.append(LookupResponse(index=i, status="not_found"))
                not_found_count += 1
                continue

            matched_namespace = item.namespace
            matched_entity_type = item.entity_type
            matched_composite_key = item.composite_key
            if entry.primary_composite_key_hash != key_hash:
                for syn in entry.active_synonyms():
                    if syn.composite_key_hash == key_hash:
                        matched_namespace = syn.namespace
                        matched_entity_type = syn.entity_type
                        matched_composite_key = syn.composite_key
                        break

            results.append(build_lookup_response(
                index=i, entry=entry,
                matched_namespace=matched_namespace,
                matched_entity_type=matched_entity_type,
                matched_composite_key=matched_composite_key,
            ))
            found_count += 1

        except Exception as e:
            results.append(LookupResponse(index=i, status="error", **error_fields(e)))
            error_count += 1

    return LookupBulkResponse(
        results=results, total=len(items),
        found=found_count, not_found=not_found_count, errors=error_count,
    )


@router.put(
    "",
    response_model=BulkUpdateResponse,
    summary="Update entries (bulk)"
)
async def update_entries(
    items: list[UpdateEntryItem] = Body(...),
    identity: UserIdentity = Depends(require_privileged_key)
) -> BulkUpdateResponse:
    """Update one or more registry entries."""
    results = []

    for i, item in enumerate(items):
        try:
            now = datetime.now(UTC)

            actor = entry_actor(identity, item.updated_by)

            def update(entry: RegistryEntry, item=item, now=now, actor=actor) -> None:
                if item.source_info is not None:
                    entry.source_info = item.source_info
                if item.metadata is not None:
                    entry.metadata.update(item.metadata)
                actor.stamp(entry, now)

            # Only the fields an update changes, and only over the revision it
            # read: a concurrent synonym change or soft delete is kept.
            entry, _ = await apply_to_entry(
                item.entry_id, update,
                ("source_info", "metadata", *STAMP_FIELDS),
                read_filter={"status": "active"},
            )
            if not entry:
                results.append(UpdateEntryResponse(
                    index=i, status="not_found", registry_id=item.entry_id,
                ))
                continue

            results.append(UpdateEntryResponse(
                index=i, status="updated", registry_id=item.entry_id,
            ))

        except Exception as e:
            results.append(UpdateEntryResponse(
                index=i, status="error", registry_id=item.entry_id, **error_fields(e)
            ))

    return BulkUpdateResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status == "updated"),
        failed=sum(1 for r in results if r.status in ("not_found", "error")),
    )


async def _soft_delete_entry(index: int, entry: RegistryEntry, actor: EntryActor) -> DeleteResponse:
    """Set an entry inactive — only those fields, over the revision read
    (entry_writes), so a concurrent change to the entry is kept."""
    now = datetime.now(UTC)

    def deactivate(fresh: RegistryEntry) -> None:
        fresh.status = "inactive"
        actor.stamp(fresh, now)

    gone, _ = await apply_to_entry(
        entry.entry_id, deactivate, ("status", *STAMP_FIELDS), first=entry,
    )
    status = "not_found" if gone is None else "deactivated"
    return DeleteResponse(index=index, status=status, registry_id=entry.entry_id)


@router.delete(
    "",
    response_model=BulkDeleteResponse,
    summary="Delete entries (bulk, soft or hard delete)"
)
async def delete_entries(
    items: list[DeleteItem] = Body(...),
    identity: UserIdentity = Depends(require_privileged_key)
) -> BulkDeleteResponse:
    """Deactivate or hard-delete one or more registry entries.

    Hard-delete (hard_delete=True) permanently removes the entry from MongoDB.
    Requires the entry's namespace to have deletion_mode='full'.
    """
    results = []

    for i, item in enumerate(items):
        try:
            entry = await RegistryEntry.find_one({"entry_id": item.entry_id})

            if not entry:
                results.append(DeleteResponse(
                    index=i, status="not_found", registry_id=item.entry_id,
                ))
                continue

            if item.hard_delete or item.rollback_uncommitted or item.owner_hard_deleted:
                # CASE-436: rollback_uncommitted bypasses the deletion_mode gate
                # — it aborts a just-allocated entry whose backing object was
                # never committed (a document create that failed on synonym
                # registration), which is a trusted write-rollback, not
                # user-data deletion. Only privileged callers reach this route
                # (require_privileged_key), so the flag needs no further check.
                privileged_rollback = item.rollback_uncommitted
                # The owning service already removed the backing object under a
                # deletion_mode exemption (mutable-terminology terms): the entry
                # follows, or its synonyms resolve to nothing.
                privileged_owner_delete = item.owner_hard_deleted
                if privileged_rollback or privileged_owner_delete:
                    logger.info(
                        "%s hard-delete of entry %s (ns=%s) by %s — bypassing "
                        "deletion_mode gate.",
                        "rollback_uncommitted" if privileged_rollback else "owner_hard_deleted",
                        item.entry_id, entry.namespace, identity.user_id,
                    )
                else:
                    # Verify namespace allows hard-delete
                    namespace = await Namespace.find_one({"prefix": entry.namespace})
                    if not namespace or namespace.deletion_mode != "full":
                        mode = namespace.deletion_mode if namespace else "unknown"
                        results.append(DeleteResponse(
                            index=i, status="error", registry_id=item.entry_id,
                            error=f"Hard-delete requires namespace deletion_mode='full' (currently '{mode}')",
                            error_code="invalid_state", details={"rule": "deletion_mode_retain"},
                        ))
                        continue

                # Permanently remove from MongoDB
                await entry.delete()
                # CASE-427: release all claims owned by this entry (hard delete
                # only — soft-delete keeps the entry and its key ownership).
                await CompositeKeyClaim.release_for_owner(entry.entry_id)
                results.append(DeleteResponse(
                    index=i, status="deleted", registry_id=item.entry_id,
                ))
            else:
                results.append(await _soft_delete_entry(
                    i, entry, entry_actor(identity, item.updated_by),
                ))

        except Exception as e:
            results.append(DeleteResponse(
                index=i, status="error", registry_id=item.entry_id, **error_fields(e)
            ))

    # Deleted or deactivated entries stop resolving; other services drop
    # what they cached for them.
    await entries_changed(
        r.registry_id for r in results
        if r.status in ("deactivated", "deleted") and r.registry_id
    )
    return BulkDeleteResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status in ("deactivated", "deleted")),
        failed=sum(1 for r in results if r.status in ("not_found", "error")),
    )


@router.post(
    "/deactivate",
    response_model=BulkEntryLifecycleResponse,
    summary="Retire entries' synonyms when their entities are retired (bulk)"
)
async def deactivate_entries(
    items: list[EntryLifecycleItem] = Body(...),
    dry_run: bool = Query(False, description="Report what would be released, change nothing"),
    identity: UserIdentity = Depends(require_privileged_key)
) -> BulkEntryLifecycleResponse:
    """Called by the owning service when it retires an entity (soft delete,
    deprecation, deactivation).

    The entity's synonyms are released: each becomes inactive, stays recorded
    on the entry, and neither blocks another entity from claiming its key nor
    resolves. The entry itself stays active — its canonical ID and primary key
    keep resolving, because a retired entity is retired, not gone. The
    auto-synonym (the entity's own {ns, type, …} address) stays claimed too,
    so the entity remains addressable by value. Idempotent: an entry with
    nothing left to release reports unchanged.
    """
    results: list[EntryLifecycleResponse] = []
    for i, item in enumerate(items):
        try:
            entry = await RegistryEntry.find_one({"entry_id": item.entry_id})
            if not entry:
                results.append(EntryLifecycleResponse(
                    index=i, status="not_found", registry_id=item.entry_id,
                ))
                continue
            released = await retire_entry_synonyms(
                entry, entry_actor(identity, item.updated_by), dry_run=dry_run,
            )
            results.append(_retirement_answer(i, item.entry_id, released))
        except Exception as e:
            results.append(EntryLifecycleResponse(
                index=i, status="error", registry_id=item.entry_id, **error_fields(e),
            ))

    if not dry_run:
        # Released synonyms stop resolving to these entries.
        await entries_changed(
            r.registry_id for r in results if r.status == "deactivated" and r.registry_id
        )
    return BulkEntryLifecycleResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status in ("deactivated", "unchanged")),
        failed=sum(1 for r in results if r.status in ("not_found", "error")),
        dry_run=dry_run,
    )


@router.post(
    "/reactivate",
    response_model=BulkEntryLifecycleResponse,
    summary="Reclaim entries' synonyms when their entities are revived (bulk)"
)
async def reactivate_entries(
    items: list[EntryLifecycleItem] = Body(...),
    identity: UserIdentity = Depends(require_privileged_key)
) -> BulkEntryLifecycleResponse:
    """Called by the owning service when it revives a retired entity.

    Synonym-level only, like /deactivate: the entry's own status is not
    touched (a retired entity's entry stays active throughout). Each inactive
    synonym is claimed again where its key is free. A key another entity took
    while this one was retired stays with that entity: that synonym stays
    inactive and a warning names it and its holder. The status is
    reactivated when a synonym was claimed again, else unchanged, so a
    repeated call reports unchanged, with a warning for each synonym a holder
    still keeps.
    """
    results: list[EntryLifecycleResponse] = []
    for i, item in enumerate(items):
        try:
            entry = await RegistryEntry.find_one({"entry_id": item.entry_id})
            if not entry:
                results.append(EntryLifecycleResponse(
                    index=i, status="not_found", registry_id=item.entry_id,
                ))
                continue
            reclaimed, taken = await revive_entry_synonyms(entry, entry_actor(identity, item.updated_by))
            results.append(EntryLifecycleResponse(
                index=i,
                status="reactivated" if reclaimed else "unchanged",
                registry_id=entry.entry_id,
                reclaimed=[s.composite_key for s in reclaimed],
                not_reclaimed=[
                    {"composite_key": s.composite_key, "held_by": holder}
                    for s, holder in taken
                ],
                warnings=[
                    f"Synonym {s.composite_key} is now held by entry {holder}"
                    + ("; the other synonyms were reclaimed without it" if reclaimed else "")
                    for s, holder in taken
                ],
            ))
        except Exception as e:
            results.append(EntryLifecycleResponse(
                index=i, status="error", registry_id=item.entry_id, **error_fields(e),
            ))

    return BulkEntryLifecycleResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status in ("reactivated", "unchanged")),
        failed=sum(1 for r in results if r.status in ("not_found", "error")),
    )


async def _resolve_entry_id(
    entry_id: str, entity_type: str | None, status_filter: Any,
) -> RegistryEntry | None:
    """The entry a canonical id names, following merges: a merged-away
    entry's id answers the entry it was merged into, whose status the filter
    then judges."""
    query: dict[str, Any] = {"entry_id": entry_id}
    if entity_type:
        query["entity_type"] = entity_type
    found = await RegistryEntry.find_one({**query, "$or": [
        {"status": status_filter}, {"merged_into": {"$nin": [None, ""]}},
    ]})
    found = await follow_merges(found)
    if found is None:
        return None
    wanted = status_filter["$in"] if isinstance(status_filter, dict) else [status_filter]
    return found if found.status in wanted else None


@router.post(
    "/resolve",
    response_model=BulkResolveResponse,
    summary="Resolve synonym composite keys to entry IDs (bulk)"
)
async def resolve_synonyms(
    items: list[ResolveItem] = Body(...),
    identity: UserIdentity = Depends(require_api_key)
) -> BulkResolveResponse:
    """
    Resolve synonyms or verify canonical IDs.

    Each item may provide ``entry_id`` (canonical ID verification),
    ``composite_key`` (synonym resolution), or both.  When both are
    given, ``entry_id`` is tried first.

    Returns entry_id for each found item, "not_found" otherwise — including
    for an entry in a namespace the caller cannot read.

    A composite key is looked up in ``namespace`` when given, else in the
    namespace the key itself names (its ``ns`` member), else in every
    namespace the caller can read. When more than one entry the caller can
    read holds the key, the item is ``ambiguous`` with the candidates —
    never one of them picked.
    """
    access = NamespaceAccess(identity)
    results: list[ResolveResponse] = []
    for i, item in enumerate(items):
        try:
            results.append(await _resolve_one(i, item, access, identity))
        except Exception as e:
            results.append(ResolveResponse(index=i, status="error", **error_fields(e)))
    statuses = [r.status for r in results]
    return BulkResolveResponse(
        results=results, total=len(items),
        found=statuses.count("found"), not_found=statuses.count("not_found"),
        ambiguous=statuses.count("ambiguous"), errors=statuses.count("error"),
    )


async def _resolve_one(
    i: int, item: ResolveItem, access: NamespaceAccess, identity: UserIdentity,
) -> ResolveResponse:
    """Resolve one item: by canonical id, else by composite key.

    Canonical ID verification: with entity_type given, an id resolves only
    as its own type (a template's id is not a terminology). A miss falls
    through to the composite key, so a value equal to another type's id
    still finds its own entry. The id query carries no namespace (canonical
    ids are namespace-free), but an entry it finds in a namespace the caller
    cannot read is dropped, and the item falls through to the composite key.
    The id of an entry merged into another resolves to that entry.
    """
    refused = _resolve_request_error(i, item)
    if refused is not None:
        return refused
    status_filter: Any = {"$in": item.include_statuses} if item.include_statuses else "active"
    entry = None
    if item.entry_id:
        entry = await _resolve_entry_id(item.entry_id, item.entity_type, status_filter)
    if entry and not await access.allows(entry.namespace, "read"):
        entry = None
    if not entry and item.composite_key:
        found = await _resolve_composite_key(i, item, status_filter, access, identity)
        if isinstance(found, ResolveResponse):
            return found
        entry = found
    if entry:
        return ResolveResponse(
            index=i, status="found", composite_key=item.composite_key, entry_id=entry.entry_id,
        )
    return ResolveResponse(
        index=i, status="not_found", composite_key=item.composite_key, entry_id=item.entry_id,
    )


def _resolve_request_error(i: int, item: ResolveItem) -> ResolveResponse | None:
    """An item that cannot be resolved as asked: an invalid entity type, or
    neither an entry_id nor a composite key."""
    invalid = invalid_entity_type_fields(item.entity_type)
    if invalid:
        return ResolveResponse(index=i, status="error", **invalid)
    if not item.entry_id and not item.composite_key:
        return ResolveResponse(
            index=i, status="error",
            error="Provide either entry_id or composite_key", error_code="invalid_request",
        )
    return None


async def _resolve_composite_key(
    i: int,
    item: ResolveItem,
    status_filter: Any,
    access: NamespaceAccess,
    identity: UserIdentity,
) -> RegistryEntry | ResolveResponse | None:
    """The one readable entry holding the item's composite key (its primary
    key or an active synonym), None, or the ambiguous answer.

    Scoped to the namespace asked for, else the one the key names (its
    'ns'): key claims are unique per namespace, so a key that names its
    namespace has one possible holder there. Only entries the caller can
    read take part, and more than one match is refused as ambiguous, never
    answered with one of them.
    """
    composite_key = cast(dict[str, Any], item.composite_key)
    key_hash = HashService.compute_composite_key_hash(composite_key)
    query: dict[str, Any] = {
        "$or": [
            {"primary_composite_key_hash": key_hash},
            {"synonyms": {"$elemMatch": {
                "composite_key_hash": key_hash,
                "status": {"$ne": "inactive"},
            }}},
        ],
        "status": status_filter,
    }
    scope = item.namespace or named_namespace(composite_key)
    if scope:
        query["namespace"] = scope
    elif not access.unrestricted:
        query["namespace"] = {"$in": await resolve_accessible_namespaces(identity) or []}
    if item.entity_type:
        query["entity_type"] = item.entity_type
    fetched = await RegistryEntry.find(query).sort("+created_at").limit(
        _RESOLVE_CANDIDATE_LIMIT + 1,
    ).to_list()
    matches = [m for m in fetched if await access.allows(m.namespace, "read")]
    if len(matches) > 1:
        return _ambiguous_resolution(i, composite_key, key_hash, matches, fetched)
    return matches[0] if matches else None


def _ambiguous_resolution(
    i: int, composite_key: dict[str, Any], key_hash: str, matches: list[RegistryEntry],
    fetched: list[RegistryEntry],
) -> ResolveResponse:
    """The answer for a key several readable entries hold: ambiguous, with
    each candidate and whether it matched by primary key or synonym."""
    count, truncated = _match_count(fetched, matches)
    logger.warning(
        "Composite key %s resolves to %s entries %s: answered ambiguous.",
        key_hash, count, [e.entry_id for e in matches],
    )
    return ResolveResponse(
        index=i,
        status="ambiguous",
        composite_key=composite_key,
        error=(
            f"The key resolves to {count} entries; qualify it "
            "(namespace, a canonical ID) to name one."
        ),
        error_code="ambiguous",
        details={"truncated": True} if truncated else None,
        candidates=[
            LookupCandidate(
                entry_id=m.entry_id, namespace=m.namespace,
                entity_type=m.entity_type, matched_via=(
                    "primary_key" if m.primary_composite_key_hash == key_hash else "synonym"
                ),
                matched_composite_key=composite_key,
            )
            for m in matches[:_RESOLVE_CANDIDATE_LIMIT]
        ],
    )
