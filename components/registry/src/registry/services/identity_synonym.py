"""Replace a document entry's identity-values synonym.

Document-store registers a document's identity values as a synonym qualified
by its template, ``{"@template": <template value>, <identity field>: <value>,
…}``. For a term or reference identity field that value is the resolved
canonical id, the value the identity hash is fed. An entry written while the
synonym held the submitted spelling still carries the spelling, which makes
the document one more bearer of its referent's name. The identity migration
(document-store's rehash pass) replaces that synonym through here.

The new synonym takes the old one's state. An active one claims its key the
two-phase way (claim pending, write the entry, confirm, release the old key);
an inactive one, a retired document's, claims nothing, so revival claims it
as it would have claimed the old one.
"""

from datetime import UTC, datetime
from typing import Any

from wip_auth import UserIdentity

from ..models.api_models import ReplaceIdentitySynonymItem, ReplaceIdentitySynonymResponse
from ..models.entry import RegistryEntry, Synonym
from .claims import (
    ClaimKey,
    claim_keys_pending_bulk,
    confirm_keys_bulk,
    new_claim_token,
    release_keys_bulk,
)
from .entry_actor import STAMP_FIELDS, entry_actor
from .entry_writes import UNCHANGED, apply_to_entry
from .hash import HashService

IDENTITY_QUALIFIER = "@template"


def _is_identity_synonym(syn: Synonym, keys: set[str]) -> bool:
    """An identity-values synonym of the entry itself (not a merged-in copy)
    with the key set of the new one."""
    return (
        not syn.merged_from
        and IDENTITY_QUALIFIER in syn.composite_key
        and set(syn.composite_key) == keys
    )


def _answer(i: int, entry_id: str, status: str, **error: Any) -> ReplaceIdentitySynonymResponse:
    return ReplaceIdentitySynonymResponse(index=i, entry_id=entry_id, status=status, **error)


def _refusal(
    i: int, item: ReplaceIdentitySynonymItem, entry: RegistryEntry | None,
) -> ReplaceIdentitySynonymResponse | None:
    """The answer for an item that changes nothing, or None to go on."""
    if entry is None:
        return _answer(i, item.entry_id, "not_found")
    if entry.merged_into:
        # A merged-away entry holds no keys of its own: its survivor holds
        # copies, which are the survivor's to keep.
        return _answer(i, item.entry_id, "skipped", details={"rule": "merged"})
    if IDENTITY_QUALIFIER not in item.synonym_values:
        return _answer(
            i, item.entry_id, "error",
            error="synonym_values must be qualified by '@template'",
            error_code="invalid_request", details={"rule": "not_qualified"},
        )
    return None


async def replace_identity_synonym(
    i: int, item: ReplaceIdentitySynonymItem, identity: UserIdentity,
) -> ReplaceIdentitySynonymResponse:
    """Replace one document entry's identity-values synonym with
    ``item.synonym_values``. Answers replaced, unchanged (it already holds
    exactly that synonym), skipped (merged away), not_found, conflict (another
    entry holds the new key) or error."""
    entry = await RegistryEntry.find_one({"entry_id": item.entry_id, "entity_type": "documents"})
    refusal = _refusal(i, item, entry)
    if refusal is not None:
        return refusal
    assert entry is not None
    replacement = _replacement(entry, item.synonym_values, identity)
    keys = set(replacement.composite_key)
    if _identity_hashes(entry, keys) == [replacement.composite_key_hash]:
        return _answer(i, entry.entry_id, "unchanged")
    active = replacement.status == "active"
    claim: ClaimKey = (
        entry.namespace, entry.entity_type, replacement.composite_key_hash,
        entry.entry_id, "synonym",
    )
    token = new_claim_token()
    blocker = (await claim_keys_pending_bulk([[claim]], token))[0] if active else None
    if blocker is not None:
        return _answer(
            i, entry.entry_id, "conflict",
            error=f"the new synonym's key is held by entry '{blocker}'",
            error_code="already_exists", details={"rule": "synonym_taken", "holder": blocker},
        )
    now = datetime.now(UTC)
    try:
        written, outcome = await apply_to_entry(
            entry.entry_id, _replace_write(replacement, identity, now),
            ("synonyms", "search_values", *STAMP_FIELDS), first=entry,
        )
    except Exception:
        if active:
            await release_keys_bulk([claim], token)
        raise
    return await _settle(i, entry, written is not None, outcome, claim, token, active, now)


def _identity_hashes(entry: RegistryEntry, keys: set[str]) -> list[str]:
    return [s.composite_key_hash for s in entry.synonyms if _is_identity_synonym(s, keys)]


def _replacement(
    entry: RegistryEntry, new_key: dict[str, Any], identity: UserIdentity,
) -> Synonym:
    """The new synonym, in the old one's state: active when the old one was
    (or, with none, when the entry is), inactive for a retired document."""
    old = [s for s in entry.synonyms if _is_identity_synonym(s, set(new_key))]
    active = any(s.status != "inactive" for s in old) if old else entry.status == "active"
    return Synonym(
        namespace=entry.namespace, entity_type=entry.entity_type,
        composite_key=new_key,
        composite_key_hash=HashService.compute_composite_key_hash(new_key),
        created_by=identity.identity_string,
        status="active" if active else "inactive",
    )


def _replace_write(replacement: Synonym, identity: UserIdentity, now: datetime):
    """The change, applied to the entry as written: its identity-values
    synonyms give way to ``replacement``. Returns the ones replaced, or
    UNCHANGED when the entry holds exactly the replacement already."""
    keys = set(replacement.composite_key)

    def replace(fresh: RegistryEntry) -> Any:
        olds = [s for s in fresh.synonyms if _is_identity_synonym(s, keys)]
        if [s.composite_key_hash for s in olds] == [replacement.composite_key_hash]:
            return UNCHANGED
        fresh.synonyms = [
            s for s in fresh.synonyms if not _is_identity_synonym(s, keys)
        ] + [replacement]
        fresh.rebuild_search_values()
        entry_actor(identity).stamp(fresh, now)
        return olds

    return replace


async def _settle(
    i: int, entry: RegistryEntry, landed: bool, outcome: Any, claim: ClaimKey,
    token: str, active: bool, now: datetime,
) -> ReplaceIdentitySynonymResponse:
    """Confirm the new key and release the keys it replaced, dated before the
    write so a request that took one over since keeps it. When the entry went
    between the read and the write, the new key's claim is given back."""
    if not landed:
        if active:
            await release_keys_bulk([claim], token)
        return _answer(i, entry.entry_id, "not_found")
    if active:
        await confirm_keys_bulk([claim])
    if outcome is UNCHANGED:
        return _answer(i, entry.entry_id, "unchanged")
    released = [
        (s.namespace, s.entity_type, s.composite_key_hash, entry.entry_id, "synonym")
        for s in outcome
        if s.status != "inactive" and s.composite_key_hash != claim[2]
    ]
    if released:
        await release_keys_bulk(released, dated_before=now)
    return _answer(i, entry.entry_id, "replaced")
