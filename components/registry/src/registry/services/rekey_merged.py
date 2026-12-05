"""Re-keying the identity of an entry that was merged into another.

A merge leaves the merged-away entry D inactive with ``merged_into`` set and
an empty key hash: it claims nothing. Its key lives on as a synonym of the
survivor P, marked ``merged_from = D``, so a write of D's identity resolves to
P. When an identity re-key (the identity migration's Registry leg) changes
how D's ``identity_hash`` is computed:

- D's recorded key follows (a merge plan matches D on it), and its hash stays
  empty, so D still claims nothing;
- when P holds a copy of that identity, the copy moves to the new key, with
  its claim, in the two-phase order every key move uses (claim the new key
  pending, write the entry, confirm, release the old key), so the identity P
  absorbed stays claimed by P. Left on the old key, the next write of D's
  identity would hash to a key nothing claims and create a new document
  instead of resolving to P.
- when no survivor is found (a broken chain) or P holds no copy, only D's
  recorded key moves.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from wip_auth.composite_key import compute_composite_key_hash, entry_key_hash

from ..models.entry import RegistryEntry, Synonym
from .claims import (
    claim_keys_pending_bulk,
    confirm_keys_bulk,
    new_claim_token,
    release_keys_bulk,
)
from .entry_actor import STAMP_FIELDS, EntryActor
from .entry_writes import UNCHANGED, EntryWriteConflict, apply_to_entry
from .merge import follow_merges

RekeyOutcome = Literal["rekeyed", "unchanged", "conflict", "not_found"]


def _absorbed_copy(
    survivor: RegistryEntry | None, entry_id: str, keys: tuple[dict[str, Any], ...],
) -> Synonym | None:
    """The survivor's active synonym holding the identity key of ``entry_id``,
    which was merged into it: the one carrying one of ``keys`` (its recorded
    key, or the new one when a re-run finds it moved). A merge also gives the
    survivor a synonym for the merged-away entry's id; that one is not it."""
    if survivor is None:
        return None
    return next(
        (s for s in survivor.active_synonyms()
         if s.merged_from == entry_id and s.composite_key in keys),
        None,
    )


async def rekey_merged_away(
    entry: RegistryEntry, new_key: dict[str, Any], actor: EntryActor, now: datetime,
) -> tuple[RekeyOutcome, str | None]:
    """Move a merged-away entry's identity to ``new_key``: when the survivor
    holds a copy of it, the copy moves first with its claim, then the entry's
    recorded key, its hash kept empty. Returns the outcome and, for a
    conflict, the entry holding the new key. Idempotent: a re-run after a
    partial failure finishes the move."""
    survivor = await follow_merges(entry)
    copy = _absorbed_copy(
        survivor, entry.entry_id, (dict(entry.primary_composite_key or {}), new_key),
    )
    moved_copy = False
    if survivor is not None and copy is not None and copy.composite_key != new_key:
        outcome, holder = await _move_copy(survivor, copy, new_key, actor, now)
        if outcome != "rekeyed":
            return outcome, holder
        moved_copy = True

    def record(fresh: RegistryEntry) -> Any:
        if fresh.primary_composite_key == new_key:
            return UNCHANGED
        fresh.primary_composite_key = new_key
        fresh.primary_composite_key_hash = entry_key_hash(
            fresh.merged_into, fresh.primary_composite_key_hash, new_key,
        )
        fresh.rebuild_search_values()
        actor.stamp(fresh, now)
        return None

    written, outcome = await apply_to_entry(
        entry.entry_id, record,
        ("primary_composite_key", "primary_composite_key_hash", "search_values", *STAMP_FIELDS),
        first=entry,
    )
    if written is None:
        return "not_found", None
    return ("unchanged" if outcome is UNCHANGED and not moved_copy else "rekeyed"), None


async def _move_copy(
    survivor: RegistryEntry, copy: Synonym, new_key: dict[str, Any],
    actor: EntryActor, now: datetime,
) -> tuple[RekeyOutcome, str | None]:
    """Move the survivor's copy of an absorbed key to ``new_key`` with its claim."""
    old_hash = copy.composite_key_hash
    new_hash = compute_composite_key_hash(new_key)
    new_claim = (copy.namespace, copy.entity_type, new_hash, survivor.entry_id, "synonym")
    token = new_claim_token()
    blocker = (await claim_keys_pending_bulk([[new_claim]], token))[0]
    if blocker is not None:
        return "conflict", blocker

    def move(fresh: RegistryEntry) -> Any:
        held = next(
            (s for s in fresh.synonyms
             if s.merged_from == copy.merged_from and s.composite_key_hash == old_hash),
            None,
        )
        if held is None:
            raise EntryWriteConflict(
                f"Entry {fresh.entry_id}'s copy of {copy.merged_from}'s key changed meanwhile"
            )
        held.composite_key = new_key
        held.composite_key_hash = new_hash
        fresh.rebuild_search_values()
        actor.stamp(fresh, now)
        return None

    # Covers a survivor retired after follow_merges read it: retiring bumps the
    # revision, so this write misses, the filtered re-read finds no entry, the
    # pending claim goes back and the re-key reports not_found instead of
    # claiming the new key for an entry nothing resolves to. A survivor retired
    # before this call read it is written anyway: the first attempt uses that
    # copy, and retirement leaves its primary key and absorbed copies claimed.
    try:
        written, _ = await apply_to_entry(
            survivor.entry_id, move, ("synonyms", "search_values", *STAMP_FIELDS),
            first=survivor, read_filter={"status": "active"},
        )
    except BaseException:
        await release_keys_bulk([new_claim], token)
        raise
    if written is None:
        await release_keys_bulk([new_claim], token)
        return "not_found", None
    await confirm_keys_bulk([new_claim])
    await release_keys_bulk(
        [(copy.namespace, copy.entity_type, old_hash, survivor.entry_id, "synonym")],
        dated_before=now,
    )
    return "rekeyed", None
