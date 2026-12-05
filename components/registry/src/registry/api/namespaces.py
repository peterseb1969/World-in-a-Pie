"""Namespace management API endpoints.

This module handles user-facing namespaces (e.g., "wip", "dev", "prod").
Each namespace has configurable ID algorithms per entity type.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from pymongo.errors import DuplicateKeyError

from wip_auth import UserIdentity, get_auth_config, get_identity_string, is_superadmin

from ..models.api_models import (
    NamespaceCreate,
    NamespaceResponse,
    NamespaceStatsResponse,
    NamespaceUpdate,
)
from ..models.entry import RegistryEntry
from ..models.grant import NamespaceGrant
from ..models.id_algorithm import VALID_ENTITY_TYPES, validate_id_config_write
from ..models.namespace import (
    LOCKED_DETAIL,
    WIP_NAMESPACE,
    Namespace,
    id_config_view,
    prefix_error,
    set_unless_locked,
    unwritten_answer,
)
from ..services.auth import require_admin_key, require_api_key
from ..services.event_bus import access_changed
from ..services.id_prefixes import (
    IdPrefixError,
    claim_for_write,
    collision_error,
    is_prefix_collision,
)
from ..services.namespace_deletion import unfinished_deletion
from ..services.namespace_identity import (
    NamespaceIdentityConflict,
    activate_orphans,
    adopt_on_reservation,
    id_for_create,
    new_namespace_id,
)
from ..services.reservation_store import find_reservation
from ..services.reservations import (
    SETTING_DEFAULTS,
    SETTING_FIELDS,
    ReservationsUnavailable,
)
from .grants import _resolve_permission, reservation_owner

router = APIRouter()
logger = logging.getLogger("registry.namespaces")


@contextmanager
def _id_prefix_errors(namespace: str) -> Iterator[None]:
    """Turn a refused id_config prefix into its HTTP error.

    Covers the race too: a prefix claimed by another namespace between the
    check and the write surfaces as a duplicate key on the id_prefixes index.
    """
    try:
        yield
    except IdPrefixError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
    except DuplicateKeyError as e:
        if not is_prefix_collision(e):
            raise
        err = collision_error(namespace)
        raise HTTPException(status_code=err.status_code, detail=err.detail) from e


async def _create_or_lost_race(ns: Namespace) -> Namespace | None:
    """Insert ``ns``; when a concurrent create of the same prefix won, the
    namespace it stored, else None (the insert succeeded).

    A losing insert reports a duplicate key on whichever unique index MongoDB
    checks first — the prefix, or the namespace_id two creates of a reserved
    name share — so the race is told by re-reading the prefix, not by the
    index name. Any other duplicate key propagates (an id prefix held by
    another namespace is mapped by _id_prefix_errors).

    A created namespace is announced as an access change: an administrator
    reads every namespace but a locked one, and the services' cached lists
    of those must take in the new one at once, not when they expire.
    """
    try:
        await ns.create()
    except DuplicateKeyError:
        winner = await Namespace.find_one({"prefix": ns.prefix})
        if winner is None:
            raise
        return winner
    await access_changed(keys=False)
    return None


def namespace_to_response(ns: Namespace) -> NamespaceResponse:
    """Convert a Namespace document to a response model."""
    id_config = id_config_view(ns)

    return NamespaceResponse(
        prefix=ns.prefix,
        namespace_id=ns.namespace_id,
        description=ns.description,
        isolation_mode=ns.isolation_mode,
        allowed_external_refs=ns.allowed_external_refs,
        inbound_references=ns.inbound_references,
        id_config=id_config,
        deletion_mode=ns.deletion_mode,
        status=ns.status,
        created_at=ns.created_at,
        created_by=ns.created_by,
        updated_at=ns.updated_at,
        updated_by=ns.updated_by,
        actor_note=ns.actor_note,
    )


async def _reserved_settings(
    prefix: str, stored_id_config: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """The settings the reservation of `prefix` approves (from the install's
    file or a runtime reservation), with its id_config validated as any
    namespace write's is, against the existing namespace's stored id_config
    when there is one; None when not reserved.

    An unusable reservations file is a 503; an invalid reservation is a 409.
    Each names the cause: the
    operator's declaration is wrong, and neither refusing the app nor
    creating the namespace at other settings is a safe guess.
    """
    try:
        reservation = await find_reservation(prefix)
    except ReservationsUnavailable as e:
        logger.critical("Namespace reservations unavailable: %s", e)
        raise HTTPException(
            status_code=503, detail=f"Namespace reservations are unavailable: {e}"
        ) from e
    if reservation is None:
        return None
    settings = reservation.effective_settings()
    try:
        settings["id_config"] = validate_id_config_write(
            settings["id_config"], stored_id_config
        )
    except ValidationError as e:
        raise HTTPException(
            status_code=409,
            detail=(
                f"The reservation of namespace '{prefix}' (app '{reservation.app}') "
                f"has an invalid id_config: {e.errors()}"
            ),
        ) from e
    return settings


async def _restore_owner_grant(prefix: str, owner: str) -> None:
    """After the reservation's owner created the namespace: make sure the
    owner holds a grant on it, as key creation gave it. A missing grant is
    created as `admin`; an existing one keeps its permission and, if a
    system restore left it orphaned, becomes effective, since it is the
    owner's own."""
    grant = await NamespaceGrant.find_one({
        "namespace": prefix, "subject": owner, "subject_type": "api_key",
    })
    if grant is None:
        await NamespaceGrant(
            namespace=prefix, subject=owner, subject_type="api_key",
            permission="admin", granted_by=f"reservation:{prefix}",
        ).create()
        logger.info("Namespace '%s' created by its reservation's owner: granted '%s' admin", prefix, owner)
    elif grant.orphaned:
        await grant.set({"orphaned": False, "orphaned_at": None, "namespace_id": None})


def _upsert_refusal(prefix: str) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail=(
            f"Upserting namespace '{prefix}' requires a platform admin key, or "
            "admin on a namespace the install reserves for the caller's app"
        ),
    )


async def _upsert_standing(identity: UserIdentity, prefix: str) -> str | None:
    """Decide whether a caller outside the platform admin groups may upsert
    at all, before anything about the body or the reservation is read: it
    must own a runtime reservation of the prefix or hold admin on it, else
    403 — the same 403, whatever the prefix and whatever it sent. Returns
    the reservation's owner (None when standing comes from admin).

    The key and reservation import is brought current first, so standing is
    decided on the grants and reservations the files hold now. A broken
    reservations file is not this caller's business here: it is reported
    once standing is settled, when the reservation is read."""
    from ..services.key_import import ensure_current

    with suppress(ReservationsUnavailable):
        await ensure_current()
    owner = await reservation_owner(identity, prefix)
    if owner is None and await _resolve_permission(identity, prefix) != "admin":
        raise _upsert_refusal(prefix)
    return owner


async def _check_reserved_upsert(
    identity: UserIdentity,
    prefix: str,
    ns: Namespace | None,
    update_data: dict[str, Any],
    owner: str | None = None,
) -> dict[str, Any]:
    """Admit a caller outside the platform admin groups to the upsert, or 403;
    returns the reservation's settings.

    Such a caller needs a reservation of the prefix and either to own it
    (`owner`, a runtime reservation made by this key) or to hold `admin` on
    it, and may only send settings equal to the reservation's and, when the
    namespace exists, to its live values. The description is the exception:
    it governs nothing, so a create stores the one sent and an existing
    namespace ignores it. A reservation changed after the namespace was
    created is never applied through this path.

    Standing is decided before this (``_upsert_standing``), so a caller
    without standing learns neither whether the prefix is reserved nor by
    which app.
    """
    refused = _upsert_refusal(prefix)
    reserved = await _reserved_settings(prefix, ns.id_config if ns is not None else None)
    if reserved is None:
        raise refused
    for field in SETTING_FIELDS:
        value = update_data.get(field)
        if value is None or field == "description":
            continue
        if value != reserved[field]:
            raise _differs_from_reservation(prefix, field, value, reserved[field], ns)
        if ns is not None and value != getattr(ns, field):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Namespace '{prefix}': {field} is {getattr(ns, field)!r}, "
                    f"its reservation says {value!r}; only a platform admin "
                    "changes an existing namespace's settings"
                ),
            )
    return reserved


@router.get(
    "",
    response_model=list[NamespaceResponse],
    summary="List namespaces"
)
async def list_namespaces(
    include_archived: bool = Query(False, description="Include archived namespaces"),
    identity: UserIdentity = Depends(require_api_key)
) -> list[NamespaceResponse]:
    """List namespaces the caller can read. An archived namespace is listed
    only when ``include_archived`` is set; a namespace locked for deletion
    only for a platform administrator, marked ``locked``."""
    # For include_archived, the $ne guards against legacy soft-deleted
    # records (a retired write path — deletion is physical removal today),
    # not a current lifecycle state. See the status field on the Namespace
    # model.
    query: dict[str, Any] = (
        {"status": {"$ne": "deleted"}} if include_archived
        else {"status": {"$in": ["active", "locked"]}}
    )

    namespaces = await Namespace.find(query).to_list()

    # Filter to accessible namespaces. A namespace locked for deletion grants
    # no access to anyone; platform admins see it listed (status 'locked'),
    # so a stuck deletion is visible and can be resumed.
    superadmin = is_superadmin(identity)
    accessible = []
    for ns in namespaces:
        if ns.status == "locked":
            if superadmin:
                accessible.append(namespace_to_response(ns))
            continue
        perm = await _resolve_permission(identity, ns.prefix)
        if perm != "none":
            accessible.append(namespace_to_response(ns))
    return accessible


@router.get(
    "/{prefix}",
    response_model=NamespaceResponse,
    summary="Get namespace by prefix"
)
async def get_namespace(
    prefix: str,
    identity: UserIdentity = Depends(require_api_key)
) -> NamespaceResponse:
    """Get a specific namespace by its prefix."""
    ns = await Namespace.find_one({"prefix": prefix})
    if not ns:
        raise HTTPException(status_code=404, detail=f"Namespace not found: {prefix}")

    # A locked namespace (deletion in progress) is shown to platform admins
    # only, as status 'locked'; it grants no access to anyone.
    if ns.status == "locked" and is_superadmin(identity):
        return namespace_to_response(ns)
    perm = await _resolve_permission(identity, prefix)
    if perm == "none":
        raise HTTPException(status_code=404, detail=f"Namespace not found: {prefix}")

    return namespace_to_response(ns)


@router.get(
    "/{prefix}/stats",
    response_model=NamespaceStatsResponse,
    summary="Get namespace statistics"
)
async def get_namespace_stats(
    prefix: str,
    identity: UserIdentity = Depends(require_api_key)
) -> NamespaceStatsResponse:
    """Get entity counts for each entity type in the namespace."""
    ns = await Namespace.find_one({"prefix": prefix})
    if not ns:
        raise HTTPException(status_code=404, detail=f"Namespace not found: {prefix}")

    perm = await _resolve_permission(identity, prefix)
    if perm == "none":
        raise HTTPException(status_code=404, detail=f"Namespace not found: {prefix}")

    entity_counts = {}
    for entity_type in VALID_ENTITY_TYPES:
        count = await RegistryEntry.find({
            "namespace": prefix,
            "entity_type": entity_type,
            "status": "active"
        }).count()
        entity_counts[entity_type] = count

    return NamespaceStatsResponse(
        prefix=ns.prefix,
        description=ns.description,
        isolation_mode=ns.isolation_mode,
        inbound_references=ns.inbound_references,
        deletion_mode=ns.deletion_mode,
        status=ns.status,
        entity_counts=entity_counts,
    )


@router.get(
    "/{prefix}/id-config",
    summary="Get namespace ID config"
)
async def get_namespace_id_config(
    prefix: str,
    identity: UserIdentity = Depends(require_api_key)
) -> dict[str, Any]:
    """Get ID algorithm configuration for a namespace. Services cache this at startup."""
    ns = await Namespace.find_one({"prefix": prefix, "status": "active"})
    if not ns:
        raise HTTPException(status_code=404, detail=f"Namespace not found: {prefix}")

    perm = await _resolve_permission(identity, prefix)
    if perm == "none":
        raise HTTPException(status_code=404, detail=f"Namespace not found: {prefix}")

    return id_config_view(ns)


@router.post(
    "",
    response_model=NamespaceResponse,
    summary="Create namespace"
)
async def create_namespace(
    request: NamespaceCreate,
    api_key: str = Depends(require_admin_key)
) -> NamespaceResponse:
    """
    Create a new namespace with optional ID algorithm configuration.

    If id_config is not provided, defaults to UUID7 for all entity types.
    409 while the deletion of an earlier namespace of the same name is in
    progress or stopped on a failed step: resume that deletion first.
    """
    existing = await Namespace.find_one({"prefix": request.prefix})
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Namespace already exists: {request.prefix}"
        )
    if error := prefix_error(request.prefix):
        raise HTTPException(status_code=400, detail=error)
    await _refuse_while_deleting(request.prefix)

    id_config = request.model_dump(exclude_unset=True).get("id_config") or {}
    namespace_id, _ = await id_for_create(request.prefix)
    with _id_prefix_errors(request.prefix):
        id_prefixes = await claim_for_write(request.prefix, id_config)
        ns = Namespace(
            prefix=request.prefix,
            namespace_id=namespace_id,
            description=request.description,
            isolation_mode=request.isolation_mode,
            allowed_external_refs=request.allowed_external_refs,
            inbound_references=request.inbound_references,
            id_config=id_config,
            id_prefixes=id_prefixes or [],
            deletion_mode=request.deletion_mode,
            created_by=get_identity_string(),
            actor_note=request.created_by,
        )
        if await _create_or_lost_race(ns) is not None:
            # The same refusal the existence check above gives.
            raise HTTPException(
                status_code=409,
                detail=f"Namespace already exists: {request.prefix}",
            )

    await adopt_on_reservation(ns.prefix, namespace_id)
    response = namespace_to_response(ns)
    response.activated_orphan_grants = await activate_orphans(ns, get_identity_string())
    return response


@router.put(
    "/{prefix}",
    response_model=NamespaceResponse,
    summary="Upsert namespace (create-or-update)"
)
async def upsert_namespace(
    prefix: str,
    request: NamespaceUpdate,
    identity: UserIdentity = Depends(require_api_key),
    dry_run: bool = Query(
        False,
        description=(
            "Run every check the upsert makes — who may create or change the "
            "namespace, the reservation's settings, the deletion and inbound "
            "guards, the id prefix rule and its availability — and answer "
            "with the namespace as it would be stored, without writing "
            "anything. A refusal is the same refusal the real call gives."
        ),
    ),
) -> NamespaceResponse:
    """
    Upsert a namespace's configuration.

    If the namespace exists, update the fields supplied in the body
    (only fields explicitly provided are touched). If the namespace
    does not exist, create it with the supplied fields; anything omitted
    comes from the namespace's reservation when the install reserves the
    prefix for an app, else from the defaults (`isolation_mode='open'`,
    `inbound_references='closed'`,
    `deletion_mode='retain'`, `description=''`, `allowed_external_refs=[]`,
    `id_config={}`).

    This makes app bootstrap scripts idempotent — a single self-healing
    call replaces the `GET → 404 → POST` dance.

    Callers: a platform admin key, or a key holding `admin` on a namespace
    the install reserves for an app. The latter may create the namespace
    and re-run the upsert, but every setting it sends must equal the
    reservation's (403 naming the field otherwise) and, once the namespace
    exists, its live value: an app's key never changes a namespace's
    settings. The description alone is free: a create stores the one sent,
    and an existing namespace keeps its own. Send no settings to create the
    namespace as reserved.

    Safety guards on `deletion_mode` mirror the narrow PATCH route:
    the `wip` default namespace cannot be flipped to `full`, and
    flipping an existing namespace from `retain` to `full` requires
    `confirm_enable_deletion=true` in the body. The `wip` namespace
    cannot be closed to inbound references either.

    A create answers 409 while the deletion of an earlier namespace of the
    same name is in progress or stopped on a failed step: resume that
    deletion first (`POST /namespaces/{prefix}/resume-delete`).

    With `dry_run=true` nothing is written: the answer is the namespace as
    the call would store it, and every refusal is the real call's.
    """
    ns = await Namespace.find_one({"prefix": prefix})
    is_admin = identity.has_any_group(get_auth_config().admin_groups)
    owner: str | None = None
    if not is_admin:
        owner = await _upsert_standing(identity, prefix)
    update_data = _validated_upsert_data(request, ns, is_admin)
    archived_id = _archived_namespace_id(update_data, is_admin)
    reserved: dict[str, Any] | None = None
    if not is_admin:
        reserved = await _check_reserved_upsert(identity, prefix, ns, update_data, owner)
        if ns is not None:
            # A namespace mid-deletion answers 409 to every caller, this
            # one too, though it would write nothing.
            if ns.status == "locked":
                raise HTTPException(status_code=409, detail=LOCKED_DETAIL.format(prefix=prefix))
            # Every supplied setting equals the live value: nothing to write.
            return namespace_to_response(ns)
    elif ns is None:
        # Only a create applies a reservation's settings; an update never
        # reads them, so a broken reservations file does not fail it.
        reserved = await _reserved_settings(prefix)

    _guard_upsert_settings(prefix, ns, update_data)
    if ns is None:
        return await _create_namespace(
            prefix, request, identity, dry_run, update_data,
            reserved=reserved, archived_id=archived_id, owner=owner,
        )
    # The authenticated caller acted; what it says about who acted is a note.
    return await _update_namespace(
        prefix, ns, update_data, identity.identity_string, request.updated_by, dry_run,
    )


def _differs_from_reservation(
    prefix: str, field: str, value: Any, reserved: Any, ns: Namespace | None,
) -> HTTPException:
    """The 403 for a setting that differs from the reservation. An existing
    namespace's id_config is quoted as the namespace stores it — and the
    message says so — only when the reservation mints the same ids as the
    stored config, so the quoted config is the stored one; a reservation
    changed to mint different ids is quoted as itself, with no such claim."""
    stored = (
        " as this namespace stores it"
        if ns is not None and field == "id_config" and reserved == ns.id_config
        else ""
    )
    return HTTPException(
        status_code=403,
        detail=(
            f"Namespace '{prefix}': {field} {value!r} differs from its "
            f"reservation{stored} ({reserved!r}); omit it to use the reserved value"
        ),
    )


def _validated_upsert_data(
    request: NamespaceUpdate, ns: Namespace | None, is_admin: bool
) -> dict[str, Any]:
    """The fields the body sets, with a sent id_config validated against the
    stored one (a 422 locating the error in the body otherwise).

    A platform admin's create whose body carries namespace_id (null included,
    for an archive older than namespace ids) re-creates a namespace from an
    archive, and its id_config is the archive's stored value: accepted as
    stored, like a namespace's own. Any other caller's create is validated.
    """
    update_data = request.model_dump(exclude_unset=True)
    if update_data.get("id_config") is not None:
        if ns is not None:
            stored = ns.id_config
        elif is_admin and "namespace_id" in update_data:
            stored = update_data["id_config"]
        else:
            stored = None
        try:
            update_data["id_config"] = validate_id_config_write(update_data["id_config"], stored)
        except ValidationError as e:
            raise RequestValidationError(
                [{**err, "loc": ("body", "id_config", *err["loc"])} for err in e.errors()]
            ) from e
    return update_data


def _archived_namespace_id(update_data: dict[str, Any], is_admin: bool) -> str | None:
    """Take the namespace_id a body sends out of the update; only a platform
    admin may send one."""
    archived_id: str | None = update_data.pop("namespace_id", None)
    if archived_id is not None and not is_admin:
        raise HTTPException(
            status_code=403,
            detail=(
                "Only a platform admin may send namespace_id: it decides which "
                "namespace's orphaned grants a create activates"
            ),
        )
    return archived_id


def _guard_upsert_settings(prefix: str, ns: Namespace | None, update_data: dict[str, Any]) -> None:
    """The settings guards: the 'wip' namespace stays open to inbound
    references and never enables deletion, and flipping an existing
    namespace from retain to full needs confirm_enable_deletion."""
    if prefix == WIP_NAMESPACE and update_data.get("inbound_references") == "closed":
        raise HTTPException(
            status_code=400,
            detail=(
                "The 'wip' namespace holds the shared vocabularies every "
                "namespace references; it cannot be closed to inbound references"
            ),
        )
    if update_data.get("deletion_mode") != "full":
        return
    if prefix == "wip":
        raise HTTPException(
            status_code=400,
            detail="Cannot enable deletion on the default 'wip' namespace",
        )
    if (
        ns is not None
        and ns.deletion_mode == "retain"
        and not update_data.get("confirm_enable_deletion")
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Set confirm_enable_deletion=true in the body to flip "
                "deletion_mode from 'retain' to 'full'"
            ),
        )


async def _create_namespace(
    prefix: str,
    request: NamespaceUpdate,
    identity: UserIdentity,
    dry_run: bool,
    update_data: dict[str, Any],
    *,
    reserved: dict[str, Any] | None,
    archived_id: str | None,
    owner: str | None,
) -> NamespaceResponse:
    """Create the namespace from the provided fields, then the reservation's,
    then the defaults."""
    if error := prefix_error(prefix):
        raise HTTPException(status_code=400, detail=error)
    await _refuse_while_deleting(prefix)
    settings = _create_settings(update_data, reserved)
    id_config = settings["id_config"]
    try:
        namespace_id, identity_warning = await id_for_create(prefix, archived_id)
    except NamespaceIdentityConflict as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
    with _id_prefix_errors(prefix):
        id_prefixes = await claim_for_write(prefix, id_config)
        ns = Namespace(
            prefix=prefix,
            namespace_id=namespace_id,
            description=settings["description"],
            isolation_mode=settings["isolation_mode"],
            allowed_external_refs=settings["allowed_external_refs"],
            inbound_references=settings["inbound_references"],
            id_config=id_config,
            id_prefixes=id_prefixes or [],
            deletion_mode=settings["deletion_mode"],
            created_by=identity.identity_string,
            actor_note=request.updated_by,
        )
        response = namespace_to_response(ns)
        if identity_warning:
            response.warnings.append(identity_warning)
        if dry_run:
            return response
        if await _create_or_lost_race(ns) is not None:
            # A concurrent upsert created it first. This request is now an
            # update of that namespace, and runs as one from the top —
            # its settings are applied under the update path's guards,
            # never dropped and never written past them.
            return await upsert_namespace(prefix, request, identity, dry_run)
    if identity_warning:
        logger.warning("Namespace '%s': %s", prefix, identity_warning)
    await _after_create(ns, namespace_id, response, identity, owner)
    return response


async def _refuse_while_deleting(prefix: str) -> None:
    """409 while a deletion of an earlier namespace of this name has steps
    left to run: they tell the namespace they delete from a new one by its
    id, so once the name exists again they keep what they were to remove."""
    if detail := await unfinished_deletion(prefix):
        raise HTTPException(status_code=409, detail=detail)


def _create_settings(update_data: dict[str, Any], reserved: dict[str, Any] | None) -> dict[str, Any]:
    """A created namespace's settings: the provided fields, then the
    reservation's, then the defaults."""
    provided = {k: update_data[k] for k in SETTING_FIELDS if update_data.get(k) is not None}
    return {**(reserved or SETTING_DEFAULTS), **provided}


async def _after_create(
    ns: Namespace,
    namespace_id: str,
    response: NamespaceResponse,
    identity: UserIdentity,
    owner: str | None,
) -> None:
    """What follows a create: the reservation adopts the namespace's id, the
    orphaned grants made for that id are activated (whoever creates it: the
    id, not the creator, says they are its own), and a reservation owner's
    admin grant is restored."""
    await adopt_on_reservation(ns.prefix, namespace_id)
    response.activated_orphan_grants = await activate_orphans(ns, identity.identity_string)
    if owner is not None:
        await _restore_owner_grant(ns.prefix, owner)


async def _update_namespace(
    prefix: str,
    ns: Namespace,
    update_data: dict[str, Any],
    actor: str,
    actor_note: str | None,
    dry_run: bool,
) -> NamespaceResponse:
    """Update only the fields the body provides. ``actor`` is the
    authenticated caller; ``actor_note`` its own words on who acted."""
    # A namespace mid-deletion keeps the settings it was locked with.
    if ns.status == "locked":
        raise HTTPException(status_code=409, detail=LOCKED_DETAIL.format(prefix=prefix))

    # A changed id_config must pass the prefix rule and claim its prefixes;
    # re-sending the stored one (a resume, a same-name restore) never fails.
    new_id_prefixes = None
    if update_data.get("id_config") is not None:
        with _id_prefix_errors(prefix):
            new_id_prefixes = await claim_for_write(
                prefix, update_data["id_config"], ns.id_config
            )

    # confirm_enable_deletion is a safety toggle, not a stored field —
    # consumed by the guard and dropped here.
    changes: dict[str, Any] = {
        field: value for field, value in update_data.items()
        if field not in ("updated_by", "confirm_enable_deletion") and value is not None
    }
    if new_id_prefixes is not None:
        changes["id_prefixes"] = new_id_prefixes
    changes["updated_at"] = datetime.now(UTC)
    changes["updated_by"] = actor
    changes["actor_note"] = actor_note
    if dry_run:
        for field, value in changes.items():
            setattr(ns, field, value)
        return namespace_to_response(ns)
    # Written only while unlocked: a deletion that locked the namespace after
    # the read is not undone by this write.
    with _id_prefix_errors(prefix):
        written = await set_unless_locked(ns, changes)
    if not written:
        status_code, detail = await unwritten_answer(ns, prefix)
        raise HTTPException(status_code=status_code, detail=detail)
    return namespace_to_response(ns)


@router.post(
    "/{prefix}/archive",
    response_model=NamespaceResponse,
    summary="Archive namespace"
)
async def archive_namespace(
    prefix: str,
    archived_by: str = Query(
        None, description="A free-text note on who archived it, kept as actor_note; updated_by is the authenticated caller",
    ),
    api_key: str = Depends(require_admin_key)
) -> NamespaceResponse:
    """Archive a namespace. No new entries can be created."""
    if prefix == "wip":
        raise HTTPException(status_code=400, detail="Cannot archive the default 'wip' namespace")

    ns = await Namespace.find_one({"prefix": prefix})
    if not ns:
        raise HTTPException(status_code=404, detail=f"Namespace not found: {prefix}")

    # Archiving a namespace mid-deletion would remove the lock its deletion
    # relies on: the clean-up would take it for a namespace created again.
    if not await set_unless_locked(ns, {
        "status": "archived", "updated_at": datetime.now(UTC),
        "updated_by": get_identity_string(), "actor_note": archived_by,
    }):
        status_code, detail = await unwritten_answer(ns, prefix)
        raise HTTPException(status_code=status_code, detail=detail)

    return namespace_to_response(ns)


@router.post(
    "/{prefix}/restore",
    response_model=NamespaceResponse,
    summary="Restore archived namespace"
)
async def restore_namespace(
    prefix: str,
    restored_by: str = Query(
        None, description="A free-text note on who restored it, kept as actor_note; updated_by is the authenticated caller",
    ),
    api_key: str = Depends(require_admin_key)
) -> NamespaceResponse:
    """Restore an archived namespace."""
    ns = await Namespace.find_one({"prefix": prefix})
    if not ns:
        raise HTTPException(status_code=404, detail=f"Namespace not found: {prefix}")

    if ns.status != "archived":
        raise HTTPException(status_code=400, detail=f"Namespace is not archived: {prefix}")

    # An archived namespace can be deleted: a deletion that locked it after
    # the read above keeps its lock.
    if not await set_unless_locked(ns, {
        "status": "active", "updated_at": datetime.now(UTC),
        "updated_by": get_identity_string(), "actor_note": restored_by,
    }):
        status_code, detail = await unwritten_answer(ns, prefix)
        raise HTTPException(status_code=status_code, detail=detail)

    return namespace_to_response(ns)


@router.post(
    "/initialize-wip",
    response_model=NamespaceResponse,
    summary="Initialize WIP namespace"
)
async def initialize_wip_namespace(
    api_key: str = Depends(require_admin_key)
) -> NamespaceResponse:
    """Initialize the default 'wip' namespace with UUID7 for all entity types."""
    existing = await Namespace.find_one({"prefix": "wip"})
    if existing:
        return namespace_to_response(existing)

    ns = Namespace(
        prefix="wip",
        namespace_id=new_namespace_id(),
        description="Default World In a Pie namespace",
        isolation_mode="open",
        id_config={},  # Empty = defaults to UUID7 for everything
        created_by=get_identity_string(),
    )
    winner = await _create_or_lost_race(ns)

    return namespace_to_response(winner or ns)
