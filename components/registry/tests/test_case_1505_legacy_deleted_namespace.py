"""A namespace record bearing the legacy ``deleted`` marker grants nothing.

``_unlocked_namespaces`` — the allow-list behind every accessible-namespace
answer — reads active and archived, so it already leaves such a record out: the
retired soft-delete path that set it physically removes records today (see the
status field on the Namespace model). The per-namespace answer disagreed: it
refused only ``locked``, so a record left ``deleted`` stayed admin-readable by
name while naming no namespace in any listing. It now refuses both, at the
grant doors and at the Registry's own entry doors.

Provenance: CASE-1505 (G19-3, from the 97b5b0e4 review), applying the agreed
sweep decision with the owner's answer "A".
"""

import uuid

import pytest

from registry.api.grants import NamespaceAccess, _resolve_permission
from registry.models.namespace import Namespace
from wip_auth import UserIdentity

NS = "/api/registry/namespaces"


def _identity(group: str) -> UserIdentity:
    return UserIdentity(user_id=f"u-{group}", username=group, groups=[group], auth_method="api_key")


async def _namespace(client, headers) -> str:
    prefix = f"l1505-{uuid.uuid4().hex[:8]}"
    r = await client.put(f"{NS}/{prefix}", json={"deletion_mode": "full"}, headers=headers)
    assert r.status_code == 200, r.text
    return prefix


async def _mark_deleted(prefix: str) -> None:
    """Put the record in the state no current write path produces, the way the
    retired path left it."""
    await Namespace.get_motor_collection().update_one(
        {"prefix": prefix}, {"$set": {"status": "deleted"}}
    )


@pytest.mark.asyncio
async def test_an_administrator_gets_none_on_a_legacy_deleted_namespace(client, auth_headers):
    prefix = await _namespace(client, auth_headers)
    admin = _identity("wip-admins")
    assert await _resolve_permission(admin, prefix) == "admin"
    await _mark_deleted(prefix)
    assert await _resolve_permission(admin, prefix) == "none"


@pytest.mark.asyncio
@pytest.mark.parametrize("group", ["wip-admins", "wip-services"])
async def test_privileged_callers_are_refused_a_legacy_deleted_namespace(client, auth_headers, group):
    live = await _namespace(client, auth_headers)
    closed = await _namespace(client, auth_headers)
    await _mark_deleted(closed)
    access = NamespaceAccess(_identity(group))
    assert access.unrestricted
    assert await access.allows(live, "read")
    assert not await access.allows(closed, "read")


@pytest.mark.asyncio
async def test_a_legacy_deleted_namespace_is_not_found_by_name(client, auth_headers):
    prefix = await _namespace(client, auth_headers)
    assert (await client.get(f"{NS}/{prefix}", headers=auth_headers)).status_code == 200
    await _mark_deleted(prefix)
    r = await client.get(f"{NS}/{prefix}", headers=auth_headers)
    assert r.status_code == 404, r.text
