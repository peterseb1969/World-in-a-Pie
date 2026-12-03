"""A restore keeps a merged-away entry claiming nothing, and moves the
survivor's copy of its identity with the rehash.

The rule that an entry merged into another claims nothing now lives in one
place (wip_auth.composite_key: entry_key_hash for every rewrite of the hash,
claims_primary_key for every claim derived from it), keyed on merged_into
rather than on the hash alone. When a restore rehashes a merged-away
document, the survivor's synonym holding that document's key (merged_from)
moves to the new identity hash, so the restore claims the absorbed identity
for the survivor under the key the next write of it computes.
"""

from __future__ import annotations

from datetime import UTC, datetime

from document_store.services.backup_engine import (
    DirectRestoreEngine,
    _IdentityRehash,
    _rehashed,
)
from wip_auth.composite_key import compute_composite_key_hash

OLD = {"ns": "acme", "template_id": "TPL-1", "identity_hash": "old"}
NEW = {**OLD, "identity_hash": "new"}
ID_KEY = {"entry_id": "D"}


def _rehash(new_hashes: dict[str, str]) -> _IdentityRehash:
    rehash = _IdentityRehash.__new__(_IdentityRehash)
    rehash.new_hash = dict(new_hashes)
    rehash.unrehashable = 0
    return rehash


def _survivor() -> dict:
    """P, holding D's id and D's identity key as synonyms after a merge."""
    return {
        "entry_id": "P", "namespace": "acme", "entity_type": "documents",
        "primary_composite_key": {**OLD, "identity_hash": "p-own"},
        "primary_composite_key_hash": compute_composite_key_hash({**OLD, "identity_hash": "p-own"}),
        "status": "active",
        "synonyms": [
            {"namespace": "acme", "entity_type": "documents", "composite_key": ID_KEY,
             "composite_key_hash": compute_composite_key_hash(ID_KEY), "merged_from": "D",
             "status": "active"},
            {"namespace": "acme", "entity_type": "documents", "composite_key": dict(OLD),
             "composite_key_hash": compute_composite_key_hash(OLD), "merged_from": "D",
             "status": "active"},
        ],
    }


def test_the_survivors_copy_follows_the_merged_away_documents_rehash():
    rekeyed = _rehash({"D": "new"}).rekey(_survivor())

    by_key = {s["composite_key"].get("identity_hash", "id"): s for s in rekeyed["synonyms"]}
    assert by_key["new"]["composite_key"] == NEW
    assert by_key["new"]["composite_key_hash"] == compute_composite_key_hash(NEW)
    assert by_key["id"]["composite_key"] == ID_KEY  # the id synonym is not an identity
    claims = DirectRestoreEngine._claim_rows_for([rekeyed], datetime.now(UTC))
    assert compute_composite_key_hash(NEW) in {c["composite_key_hash"] for c in claims}
    assert {c["owner_entry_id"] for c in claims} == {"P"}


def test_a_copy_is_left_alone_when_its_document_was_not_rehashed():
    survivor = _survivor()
    assert _rehash({"other": "new"}).rekey(survivor)["synonyms"] == survivor["synonyms"]


def test_a_merged_away_entry_whose_hash_was_restamped_claims_nothing():
    """Old data: a past rewrite stamped D's hash back. Claims key on the
    merge, so the restore still gives D no claim."""
    restamped = {
        "entry_id": "D", "namespace": "acme", "entity_type": "documents",
        "primary_composite_key": dict(OLD), "primary_composite_key_hash": compute_composite_key_hash(OLD),
        "merged_into": "P", "status": "inactive", "synonyms": [],
    }
    assert DirectRestoreEngine._claim_rows_for([restamped], datetime.now(UTC)) == []


def test_a_rewrite_never_gives_a_merged_away_entry_a_hash():
    restamped = {"merged_into": "P", "primary_composite_key_hash": "stale"}
    assert _rehashed(restamped, NEW) == ""
    assert _rehashed({"primary_composite_key_hash": "live"}, NEW) == compute_composite_key_hash(NEW)
