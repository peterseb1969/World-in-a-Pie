"""System backups are version 2: every read a key has is a grant in the
archive, so a restore writes no read a key's namespaces list names without a
grant. A version 1 archive is refused.
"""

import uuid

import pytest

from registry.main import providers as _app_providers
from registry.models.api_key import StoredAPIKey
from registry.models.grant import NamespaceGrant
from registry.models.reservation import RuntimeReservation
from wip_auth import APIKeyProvider

BASE = "/api/registry"
BACKUP = f"{BASE}/system-backup"
RESTORE = f"{BASE}/system-restore"


def _p(tag: str) -> str:
    return f"c1147r-{tag}-{uuid.uuid4().hex[:8]}"


def _provider() -> APIKeyProvider:
    return next(p for p in _app_providers if isinstance(p, APIKeyProvider))


async def _wipe() -> None:
    provider = _provider()
    for doc in await StoredAPIKey.find_all().to_list():
        provider.remove_key(doc.key_hash)
    await StoredAPIKey.delete_all()
    await NamespaceGrant.delete_all()
    await RuntimeReservation.delete_all()


async def _namespace(client, headers, prefix) -> None:
    r = await client.put(f"{BASE}/namespaces/{prefix}", headers=headers, json={})
    assert r.status_code == 200, r.text


async def _key(client, headers, namespaces, **body) -> tuple[str, str]:
    name = _p("key")
    r = await client.post(f"{BASE}/api-keys", headers=headers, json={
        "name": name, "groups": [], "namespaces": namespaces, **body,
    })
    assert r.status_code == 201, r.text
    return name, r.json()["plaintext_key"]


async def _backup(client, headers) -> dict:
    r = await client.post(BACKUP, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _restore(client, headers, archive, **params) -> dict:
    query = {k: str(v).lower() for k, v in params.items()}
    r = await client.post(RESTORE, json=archive, params=query, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _permission(client, plaintext, prefix) -> str:
    r = await client.get(
        f"{BASE}/my/namespaces/{prefix}/permission", headers={"X-API-Key": plaintext},
    )
    if r.status_code == 404:
        return "none"
    assert r.status_code == 200, r.text
    return r.json()["permission"]


@pytest.mark.asyncio
async def test_backups_are_version_2(client, auth_headers):
    assert (await _backup(client, auth_headers))["version"] == 2


@pytest.mark.asyncio
async def test_a_version_1_archive_is_refused(client, auth_headers):
    archive = await _backup(client, auth_headers)
    archive["version"] = 1
    r = await client.post(RESTORE, json=archive, headers=auth_headers)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_version_2_archive_gives_no_read_the_source_ended(client, auth_headers):
    prefix = _p("v2")
    await _namespace(client, auth_headers, prefix)
    name, plaintext = await _key(client, auth_headers, [prefix])
    archive = await _backup(client, auth_headers)
    archive["grants"] = [g for g in archive["grants"] if g["subject"] != name]  # revoked
    await _wipe()

    await _restore(client, auth_headers, archive, dry_run=False)
    assert await NamespaceGrant.find_one({"namespace": prefix, "subject": name}) is None
    assert await _permission(client, plaintext, prefix) == "none"
