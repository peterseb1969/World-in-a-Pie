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

from collections.abc import Callable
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
from .merge import follow_merges

IDENTITY_QUALIFIER = "@template"


def _own_identity_synonym(
    new_key: dict[str, Any], resolved_keys: set[str],
) -> Callable[[Synonym], bool]:
    """Whether a synonym is the entry's own identity-values synonym that the
    new one replaces: the key set of the new one, and the same value at every
    key that is not a resolved referent. A merge copies the merged-away
    entry's synonyms onto the survivor; a copy carrying another document's
    values (another name) is not this entry's and stays. A copy that differs
    only in how it spelled a referent names the same identity and is folded
    into the new one."""
    keys = set(new_key)
    plain = keys - resolved_keys

    def own(syn: Synonym) -> bool:
        key = syn.composite_key
        return (
            not syn.merged_from
            and IDENTITY_QUALIFIER in key
            and set(key) == keys
            and all(key[k] == new_key[k] for k in plain)
        )

    return own


def _answer(i: int, entry_id: str, status: str, **error: Any) -> ReplaceIdentitySynonymResponse:
    return ReplaceIdentitySynonymResponse(index=i, entry_id=entry_id, status=status, **error)


def _refusal(
    i: int, item: ReplaceIdentitySynonymItem, entry: RegistryEntry | None,
) -> ReplaceIdentitySynonymResponse | None:
    """The answer for an item that changes nothing, or None to go on."""
    if entry is None:
        return _answer(i, item.entry_id, "not_found")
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
    exactly that synonym), skipped (merged away, and its survivor holds no
    copy to replace), not_found, conflict (another entry holds the new key) or
    error. For a merged-away entry the copy on its survivor is replaced."""
    entry = await RegistryEntry.find_one({"entry_id": item.entry_id, "entity_type": "documents"})
    refusal = _refusal(i, item, entry)
    if refusal is not None:
        return refusal
    assert entry is not None
    entry, own = await _holder(entry, item)
    if entry is None:
        return _answer(i, item.entry_id, "skipped", details={"rule": "merged"})
    replacement = _replacement(entry, item.synonym_values, own, identity)
    if _holds_only(entry, own, replacement):
        return _answer(i, item.entry_id, "unchanged")
    active = replacement.status == "active"
    claim: ClaimKey = (
        entry.namespace, entry.entity_type, replacement.composite_key_hash,
        entry.entry_id, "synonym",
    )
    token = new_claim_token()
    conflict = await _claim(i, item.entry_id, claim, token) if active else None
    if conflict is not None:
        return conflict
    now = datetime.now(UTC)
    try:
        written, outcome = await apply_to_entry(
            entry.entry_id, _replace_write(replacement, own, identity, now),
            ("synonyms", "search_values", *STAMP_FIELDS), first=entry,
        )
    except Exception:
        if active:
            await release_keys_bulk([claim], token)
        raise
    answer = await _settle(i, entry, written is not None, outcome, claim, token, active, now)
    return answer.model_copy(update={"entry_id": item.entry_id})


def _holds_only(entry: RegistryEntry, own: Callable[[Synonym], bool], replacement: Synonym) -> bool:
    """Whether the synonym to replace is already exactly the replacement."""
    return [s.composite_key_hash for s in entry.synonyms if own(s)] == [replacement.composite_key_hash]


async def _claim(
    i: int, entry_id: str, claim: ClaimKey, token: str,
) -> ReplaceIdentitySynonymResponse | None:
    """Claim the new key pending; the conflict answer when another entry
    holds it, else None."""
    blocker = (await claim_keys_pending_bulk([[claim]], token))[0]
    if blocker is None:
        return None
    return _answer(
        i, entry_id, "conflict",
        error=f"the new synonym's key is held by entry '{blocker}'",
        error_code="already_exists", details={"rule": "synonym_taken", "holder": blocker},
    )


async def _holder(
    entry: RegistryEntry, item: ReplaceIdentitySynonymItem,
) -> tuple[RegistryEntry | None, Callable[[Synonym], bool]]:
    """The entry whose synonym is replaced, and how to recognise it there.

    An entry that was not merged holds its own. A merged-away entry's
    synonyms were copied onto its survivor (followed through any chain of
    merges), which holds them unmarked; the merged-away entry still records
    them, so the copy is the survivor's synonym with one of those keys, or
    the replacement an earlier run put there. None when the survivor is not
    found or holds neither: there is nothing to replace."""
    matches = _own_identity_synonym(item.synonym_values, set(item.resolved_keys))
    if not entry.merged_into:
        return entry, matches
    copied = {s.composite_key_hash for s in entry.synonyms}
    copied.add(HashService.compute_composite_key_hash(item.synonym_values))

    def copy(syn: Synonym) -> bool:
        return syn.composite_key_hash in copied and matches(syn)

    survivor = await follow_merges(entry)
    if survivor is None or not any(copy(s) for s in survivor.synonyms):
        return None, copy
    return survivor, copy


def _replacement(
    entry: RegistryEntry, new_key: dict[str, Any], own: Callable[[Synonym], bool],
    identity: UserIdentity,
) -> Synonym:
    """The new synonym, in the old one's state: active when the old one was
    (or, with none, when the entry is), inactive for a retired document."""
    old = [s for s in entry.synonyms if own(s)]
    active = any(s.status != "inactive" for s in old) if old else entry.status == "active"
    return Synonym(
        namespace=entry.namespace, entity_type=entry.entity_type,
        composite_key=new_key,
        composite_key_hash=HashService.compute_composite_key_hash(new_key),
        created_by=identity.identity_string,
        status="active" if active else "inactive",
    )


def _replace_write(
    replacement: Synonym, own: Callable[[Synonym], bool], identity: UserIdentity, now: datetime,
):
    """The change, applied to the entry as written: its own identity-values
    synonyms give way to ``replacement``. Returns the ones replaced, or
    UNCHANGED when the entry holds exactly the replacement already."""

    def replace(fresh: RegistryEntry) -> Any:
        olds = [s for s in fresh.synonyms if own(s)]
        if [s.composite_key_hash for s in olds] == [replacement.composite_key_hash]:
            return UNCHANGED
        fresh.synonyms = [
            s for s in fresh.synonyms if not own(s)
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
