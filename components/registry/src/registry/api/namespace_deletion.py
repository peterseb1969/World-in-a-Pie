"""Namespace deletion API endpoints.

Provides dry-run, delete, resume, and status endpoints for
crash-safe namespace deletion with persistent journals.
"""

from datetime import UTC, datetime
from typing import Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query

from wip_auth import UserIdentity, get_auth_config, get_identity_string

from ..models.namespace import Namespace, set_unless_locked, unwritten_answer
from ..services.auth import require_admin_key, require_api_key
from ..services.namespace_deletion import (
    DeletionAlreadyRunning,
    DeletionNotStarted,
    DeletionRefused,
    NamespaceDeletionService,
    deletion_refusals,
    is_file_storage_step,
    step_storage_keys,
)

router = APIRouter()

_deletion_service = NamespaceDeletionService()


def get_deletion_service() -> NamespaceDeletionService:
    """Get the singleton deletion service (enables startup recovery)."""
    return _deletion_service


async def _start_deletion(prefix: str, force: bool, deleted_by: str | None):
    """Start the deletion, its refusals answered as HTTP errors."""
    try:
        return await _deletion_service.start_deletion(
            prefix=prefix,
            force=force,
            requested_by=get_identity_string(),
            requested_note=deleted_by,
        )
    except DeletionNotStarted as e:
        raise HTTPException(503, str(e)) from None
    except DeletionRefused as e:
        # Each refusal answers with its own status (a namespace deleted
        # meanwhile is 404, one locked meanwhile 409), as the checks above.
        raise HTTPException(e.status, str(e)) from None
    except DeletionAlreadyRunning as e:
        # Another run deletes this namespace (or took this run's journal
        # over): 409, as resume-delete answers it.
        raise HTTPException(409, str(e)) from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.delete(
    "/{prefix}",
    summary="Delete namespace (with journal)",
    responses={
        400: {"description": "Refused: inbound references need force, or the namespace may not be deleted"},
        404: {"description": "No such namespace"},
        409: {"description": "A deletion of the namespace is in progress (it is locked, "
              "or another run holds or took over its deletion), or a deletion of it "
              "stopped on a failed step and must be finished with resume-delete first "
              "(the namespace stays locked for that one), or the deletion that held "
              "the name finished while this one was being stored"},
        503: {"description": "The deletion could not be started (its journal or its steps "
              "could not be stored); nothing was deleted. The detail says what the "
              "namespace was left as: not locked at all, given its prior status back, "
              "or, when its lock could not be released, still locked until its deletion "
              "is finished by the recovery loop or by resume-delete"},
    },
)
async def delete_namespace(
    prefix: str,
    dry_run: bool = Query(False, description="Return impact report without making changes"),
    force: bool = Query(False, description="Proceed despite inbound references"),
    deleted_by: str = Query(
        None,
        description=(
            "A free-text note on who asked for the deletion, recorded in the "
            "journal as requested_note. The journal's requested_by is always "
            "the authenticated caller."
        ),
    ),
    api_key: str = Depends(require_admin_key),
):
    """Delete a namespace and all its data.

    Requires deletion_mode='full' on the namespace. Creates a persistent
    journal for crash-safe execution across MongoDB, the object store, and PostgreSQL.

    - dry_run=true: Returns impact report (entity counts, inbound references).
      ``safe_to_delete`` answers what the delete would: false when
      ``refusals`` ([{rule, message}]: default_namespace, deletion_mode,
      locked) is not empty, or when ``requires_force`` (inbound references).
    - force=true: Proceeds even if other namespaces reference this one
    """
    ns = await Namespace.find_one({"prefix": prefix})
    if not ns:
        raise HTTPException(404, f"Namespace not found: {prefix}")

    if dry_run:
        report = await _deletion_service.dry_run(prefix)
        return report

    # The refusals the dry run reports, in the same order.
    if refusals := deletion_refusals(ns):
        _rule, message, status = refusals[0]
        raise HTTPException(status, message)

    journal = await _start_deletion(prefix, force, deleted_by)

    # Both terminal-success states carry the summary; completed_with_warnings
    # additionally means a best-effort object-store/PostgreSQL step degraded — the
    # per-step errors are in the deletion-status journal view.
    if journal.status in ("completed", "completed_with_warnings"):
        return {
            "status": journal.status,
            "namespace": prefix,
            "summary": journal.summary,
        }
    else:
        return {
            "status": journal.status,
            "namespace": prefix,
            "steps_completed": sum(1 for s in journal.steps if s.status == "completed"),
            "steps_total": len(journal.steps),
        }


@router.get(
    "/{prefix}/deletion-status",
    summary="Check deletion status",
)
async def deletion_status(
    prefix: str,
    identity: UserIdentity = Depends(require_api_key),
):
    """Get the current journal state for an in-progress or completed deletion.

    Platform admins only — the callers who can start a deletion. Anyone else
    gets 404, as for a namespace with no journal: the journal lists where the
    namespace's data lived and what other namespaces referenced in it. Admin
    on the namespace is not enough, and during the deletion it could not be:
    the namespace is locked, which closes it to everyone. Afterwards a grant
    can exist again — a completed journal does not hold the prefix, so the
    name can be created and administered — and that admin is not admitted
    either: the journal describes a namespace that held the name before, which
    a later namespace of that name need not be.
    """
    not_found = HTTPException(404, f"No deletion journal found for namespace '{prefix}'")
    if not identity.has_any_group(get_auth_config().admin_groups):
        raise not_found
    journal = await _deletion_service.get_deletion_status(prefix)
    if not journal:
        raise not_found

    return {
        # The journal's own id: a storage-delete request names it, so keys are
        # only ever deleted for the deletion that recorded them.
        "journal_id": str(journal.id),
        "namespace": journal.namespace,
        "status": journal.status,
        "requested_by": journal.requested_by,
        "requested_note": journal.requested_note,
        "requested_at": journal.requested_at.isoformat() if journal.requested_at else None,
        "completed_at": journal.completed_at.isoformat() if journal.completed_at else None,
        "force": journal.force,
        "broken_references": [r.model_dump() for r in journal.broken_references],
        "broken_references_counts": [c.model_dump() for c in journal.broken_references_counts],
        "broken_references_truncated": journal.broken_references_truncated,
        "steps": [s.model_dump() for s in journal.steps],
        "summary": journal.summary,
    }


@router.get(
    "/{prefix}/deletion-steps/{order}/keys",
    summary="Stored-object keys a deletion step recorded",
    responses={
        404: {"description": "No deletion journal for this namespace, or its most recent "
              "journal has no file-storage step with this order"},
    },
)
async def deletion_step_keys(
    prefix: str,
    order: int,
    identity: UserIdentity = Depends(require_api_key),
):
    """The stored-object keys the namespace's most recent deletion journal recorded
    for one of its file-storage steps.

    Platform admins only, as for deletion-status: the answer names the objects a
    deletion removes. document-store checks a storage-delete request's keys
    against it, so a deletion removes only the keys its own journal recorded —
    not a list from elsewhere, nor one replayed against a later deletion.

    keys_available is false when the step's key set can no longer be read — its
    batch is dropped once the step has completed. The answer then names no keys,
    and nothing may be deleted on that step's behalf.
    """
    not_found = HTTPException(404, f"No deletion journal found for namespace '{prefix}'")
    if not identity.has_any_group(get_auth_config().admin_groups):
        raise not_found
    journal = await _deletion_service.get_deletion_status(prefix)
    if not journal:
        raise not_found

    step = next((s for s in journal.steps if s.order == order), None)
    if step is None or not is_file_storage_step(step):
        raise HTTPException(
            404, f"Namespace '{prefix}' has no file-storage deletion step {order}"
        )

    body = {
        "namespace": journal.namespace,
        "journal_id": str(journal.id),
        "step_order": order,
    }
    try:
        body["keys"] = await step_storage_keys(step)
        body["keys_available"] = True
        body["reason"] = None
    except ValueError as e:
        # The batch document is gone: what the step was to delete is unknown,
        # so the reader is told so rather than handed an empty set that would
        # read as "nothing to check".
        body.update(keys=[], keys_available=False, reason=str(e))
    return body


@router.post(
    "/{prefix}/resume-delete",
    summary="Resume incomplete deletion",
    responses={
        400: {"description": "A namespace locked with no journal has inbound references "
              "that need force"},
        404: {"description": "No unfinished deletion of this namespace"},
        409: {"description": "The deletion is running already; or a namespace holds the "
              "prefix again and cannot be told from the one that deletion was to remove "
              "(an ID-preserving restore, or an id missing on either side); or the "
              "namespace's lock names another deletion's journal"},
        503: {"description": "The journal of a namespace locked with no journal could not "
              "be built; nothing was deleted, and it stays locked"},
    },
)
async def resume_deletion(
    prefix: str,
    force: bool = Query(
        False,
        description="A namespace locked with no journal gets one built now: proceed "
        "despite inbound references, as for a deletion",
    ),
    api_key: str = Depends(require_admin_key),
):
    """Resume an unfinished deletion from where it left off.

    Picks up the namespace's deletion that is still in progress, stopped on a
    failed step, or completed with degraded best-effort steps (stored files,
    reporting rows), and runs every step not completed. A namespace locked
    with no journal gets one, requested by the caller; its inbound references
    need force as they do for a deletion. 409 while the deletion is running
    already, while a namespace holds the prefix again and cannot be told from
    the one that deletion was to remove (an ID-preserving restore reproduces
    its namespace id), or while the namespace's lock names another deletion's
    journal: every step deletes by namespace name, and none of them may run
    against the namespace that holds it now.
    There is no abandon: a partly deleted namespace is finished, not undone.
    """
    try:
        journal = await _deletion_service.resume_deletion(
            prefix, force=force, requested_by=get_identity_string(),
        )
    except DeletionAlreadyRunning as e:
        raise HTTPException(409, str(e)) from None
    except DeletionRefused as e:
        raise HTTPException(e.status, str(e)) from None
    except DeletionNotStarted as e:
        raise HTTPException(503, str(e)) from None
    except ValueError as e:
        raise HTTPException(404, str(e)) from None

    return {
        "status": journal.status,
        "namespace": prefix,
        "summary": journal.summary,
    }


@router.patch(
    "/{prefix}",
    summary="Update namespace deletion mode",
)
async def update_deletion_mode(
    prefix: str,
    deletion_mode: str = Query(..., description="New deletion mode: 'retain' or 'full'"),
    confirm_enable_deletion: bool = Query(
        False,
        description="Required when changing from 'retain' to 'full'"
    ),
    updated_by: str = Query(
        None, description="A free-text note on who made the change, kept as actor_note; updated_by is the authenticated caller",
    ),
    api_key: str = Depends(require_admin_key),
):
    """Update a namespace's deletion_mode.

    Changing retain -> full requires confirm_enable_deletion=true.
    The 'wip' namespace is always retain and cannot be changed.
    """
    if deletion_mode not in ("retain", "full"):
        raise HTTPException(400, "deletion_mode must be 'retain' or 'full'")

    ns = await Namespace.find_one({"prefix": prefix})
    if not ns:
        raise HTTPException(404, f"Namespace not found: {prefix}")

    if prefix == "wip" and deletion_mode == "full":
        raise HTTPException(400, "Cannot enable deletion on the default 'wip' namespace")

    if ns.deletion_mode == "retain" and deletion_mode == "full" and not confirm_enable_deletion:
        raise HTTPException(
            400,
            "Changing from 'retain' to 'full' requires the query parameter "
            "confirm_enable_deletion=true (this route takes deletion_mode and "
            "confirm_enable_deletion as query parameters, not in the body)"
        )

    # A namespace mid-deletion keeps the mode it is being deleted under.
    if not await set_unless_locked(ns, {
        "deletion_mode": cast(Literal["retain", "full"], deletion_mode),
        "updated_at": datetime.now(UTC), "updated_by": get_identity_string(),
        "actor_note": updated_by,
    }):
        raise HTTPException(*await unwritten_answer(ns, prefix))

    return {
        "prefix": prefix,
        "deletion_mode": ns.deletion_mode,
        "status": ns.status,
    }
