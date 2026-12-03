"""An entry merged into another claims nothing, through every path that writes
or derives from its key hash; and its identity moves with the survivor.

A merge leaves the merged-away entry D inactive with ``merged_into`` set and
an empty key hash, and gives the survivor P a synonym holding D's key
(``merged_from = D``). The rule that D claims nothing lived only in the empty
hash, so each path that recomputed it had to remember to keep it empty; one
that did not (``/rekey-identity``) let D claim a key, and the claim backfill,
which claims primaries first, would then strip P's own copy as a duplicate.
The claim derivers now key on ``merged_into``, and ``/rekey-identity`` moves a
merged-away identity on the survivor's copy, keeping D's hash empty.
"""

import pytest

from registry.models.composite_key_claim import CompositeKeyClaim
from registry.models.entry import RegistryEntry
from registry.services import rekey_merged as rekey_service
from registry.services.claims import backfill_claims, merged_away_hashes, reconcile_orphan_claims
from registry.services.hash import HashService


async def _post(client, auth_headers, path, body) -> dict:
    r = await client.post(f"/api/registry{path}", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _register_doc(client, auth_headers, name: str) -> tuple[str, dict]:
    data = await _post(client, auth_headers, "/entries/register", [{
        "namespace": "default", "entity_type": "documents",
        "composite_key": {"ns": "default", "template_id": "TPL-1416"},
        "identity_values": {"name": name},
    }])
    entry_id = data["results"][0]["registry_id"]
    entry = await RegistryEntry.find_one(RegistryEntry.entry_id == entry_id)
    return entry_id, dict(entry.primary_composite_key)


async def _claim_owner(key_hash: str) -> str | None:
    doc = await CompositeKeyClaim.get_motor_collection().find_one(
        {"namespace": "default", "entity_type": "documents", "composite_key_hash": key_hash}
    )
    return doc["owner_entry_id"] if doc else None


async def _merged(client, auth_headers) -> tuple[str, str, dict]:
    """P (kept) and D (merged into P); D's key."""
    p, _ = await _register_doc(client, auth_headers, "survivor-1416")
    d, d_key = await _register_doc(client, auth_headers, "absorbed-1416")
    out = await _post(client, auth_headers, "/synonyms/merge", [
        {"preferred_id": p, "deprecated_id": d},
    ])
    assert out["results"][0]["status"] == "merged", out
    return p, d, d_key


def _copy_of(entry: RegistryEntry, d: str):
    """P's copy of D's identity key (a merge also gives P a synonym for D's
    id, which carries no identity_hash)."""
    return next(
        s for s in entry.synonyms
        if s.merged_from == d and "identity_hash" in s.composite_key
    )


@pytest.mark.asyncio
async def test_rekey_moves_the_survivors_copy_and_keeps_the_merged_away_hash_empty(
    client, auth_headers,
):
    p, d, d_key = await _merged(client, auth_headers)
    old_hash = HashService.compute_composite_key_hash(d_key)
    new_key = {**d_key, "identity_hash": "migrated-1416"}
    new_hash = HashService.compute_composite_key_hash(new_key)

    data = await _post(client, auth_headers, "/entries/rekey-identity", [
        {"entry_id": d, "identity_hash": "migrated-1416"},
    ])
    assert data["results"][0]["status"] == "rekeyed", data

    dead = await RegistryEntry.find_one(RegistryEntry.entry_id == d)
    assert dead.primary_composite_key == new_key  # the merge plan matches on it
    assert dead.primary_composite_key_hash == ""  # and it claims nothing
    survivor = await RegistryEntry.find_one(RegistryEntry.entry_id == p)
    copy = _copy_of(survivor, d)
    assert (copy.composite_key, copy.composite_key_hash) == (new_key, new_hash)
    # the absorbed identity is claimed by P under its new key, not by D
    assert await _claim_owner(new_hash) == p
    assert await _claim_owner(old_hash) is None

    again = await _post(client, auth_headers, "/entries/rekey-identity", [
        {"entry_id": d, "identity_hash": "migrated-1416"},
    ])
    assert again["results"][0]["status"] == "unchanged", again


@pytest.mark.asyncio
async def test_a_rekey_whose_survivor_is_retired_meanwhile_claims_nothing(
    client, auth_headers, monkeypatch,
):
    """P was retired between the re-key's read of it and its write. The copy
    must not move onto a retired survivor, which would claim D's new key for an
    entry nothing resolves to: the re-key reports not_found, D keeps its
    recorded key and the pending claim on the new key goes back."""
    p, d, d_key = await _merged(client, auth_headers)
    old_hash = HashService.compute_composite_key_hash(d_key)
    new_key = {**d_key, "identity_hash": "retired-survivor-1416"}
    new_hash = HashService.compute_composite_key_hash(new_key)
    real = rekey_service.apply_to_entry

    async def survivor_retired(entry_id, *args, **kwargs):
        if entry_id == p:
            await RegistryEntry.get_motor_collection().update_one(
                {"entry_id": p}, {"$set": {"status": "inactive"}, "$inc": {"revision": 1}},
            )
        return await real(entry_id, *args, **kwargs)

    monkeypatch.setattr(rekey_service, "apply_to_entry", survivor_retired)
    data = await _post(client, auth_headers, "/entries/rekey-identity", [
        {"entry_id": d, "identity_hash": "retired-survivor-1416"},
    ])
    assert data["results"][0]["status"] == "not_found", data

    survivor = await RegistryEntry.find_one(RegistryEntry.entry_id == p)
    copy = _copy_of(survivor, d)
    assert (copy.composite_key, copy.composite_key_hash) == (d_key, old_hash)
    assert await _claim_owner(new_hash) is None
    dead = await RegistryEntry.find_one(RegistryEntry.entry_id == d)
    assert dead.primary_composite_key == d_key  # the recorded key did not follow
    assert dead.primary_composite_key_hash == ""


@pytest.mark.asyncio
async def test_a_restamped_merged_away_entry_claims_nothing_on_backfill(client, auth_headers):
    """Old data: D's hash was stamped back by a past rewrite. The backfill
    must not give D the key, or it strips P's copy as the losing duplicate."""
    p, d, d_key = await _merged(client, auth_headers)
    d_hash = HashService.compute_composite_key_hash(d_key)
    await RegistryEntry.get_motor_collection().update_one(
        {"entry_id": d}, {"$set": {"primary_composite_key_hash": d_hash}},
    )
    await CompositeKeyClaim.get_motor_collection().delete_many({})

    await backfill_claims()

    assert await _claim_owner(d_hash) == p
    survivor = await RegistryEntry.find_one(RegistryEntry.entry_id == p)
    assert _copy_of(survivor, d).composite_key_hash == d_hash  # not stripped


@pytest.mark.asyncio
async def test_a_claim_held_for_a_merged_away_primary_is_an_orphan(client, auth_headers):
    """The reconcile does not count a merged-away entry's (restamped) hash as
    backing a primary claim."""
    _p, d, d_key = await _merged(client, auth_headers)
    d_hash = HashService.compute_composite_key_hash({**d_key, "identity_hash": "stray-1416"})
    await RegistryEntry.get_motor_collection().update_one(
        {"entry_id": d},
        {"$set": {"primary_composite_key_hash": d_hash,
                  "primary_composite_key": {**d_key, "identity_hash": "stray-1416"}}},
    )
    await CompositeKeyClaim.claim("default", "documents", d_hash, d, "primary")

    await reconcile_orphan_claims()

    assert await _claim_owner(d_hash) is None


@pytest.mark.asyncio
async def test_the_check_finds_a_restamped_merged_away_hash_and_repair_clears_it(
    client, auth_headers,
):
    _p, d, d_key = await _merged(client, auth_headers)
    assert (await merged_away_hashes())["found"] == 0
    await RegistryEntry.get_motor_collection().update_one(
        {"entry_id": d},
        {"$set": {"primary_composite_key_hash": HashService.compute_composite_key_hash(d_key)}},
    )

    assert await merged_away_hashes() == {"found": 1, "cleared": 0}  # read-only by default
    assert await merged_away_hashes(repair=True) == {"found": 1, "cleared": 1}
    dead = await RegistryEntry.find_one(RegistryEntry.entry_id == d)
    assert dead.primary_composite_key_hash == ""
    assert (await merged_away_hashes())["found"] == 0
