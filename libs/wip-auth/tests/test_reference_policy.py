"""Who may reference an entity in another namespace (wip_auth.reference_policy).

Two gates: the source namespace's isolation_mode (outbound) and the target
namespace's inbound_references (inbound, decided by the writer's read). The
Registry is a fake that answers the way the real one answers these keys: a
namespace locked for deletion ("locked" here) is none for everyone, wip-admins
is admin everywhere else, and any other key — a wip-services key included —
gets its grants, else read on its scope, else none.
"""

from unittest.mock import AsyncMock, patch

import pytest

from wip_auth.identity import reset_current_identity, set_current_identity
from wip_auth.models import UserIdentity
from wip_auth.permissions import PERMISSION_UNAVAILABLE
from wip_auth.reference_policy import (
    PermissionUnavailableError,
    caller_can_read,
    check_reference,
    inbound_open,
    outbound_allows,
)


@pytest.fixture(autouse=True)
def _registry():
    async def answer(identity: UserIdentity, namespace: str) -> str:
        if namespace == "locked":
            return "none"
        if identity.has_any_group(["wip-admins"]):
            return "admin"
        claims = identity.raw_claims or {}
        declared = (claims.get("grants") or {}).get(namespace)
        if declared:
            return declared
        return "read" if namespace in (claims.get("namespaces") or []) else "none"

    from wip_auth.permissions import clear_permission_cache
    clear_permission_cache()
    with patch("wip_auth.permissions._fetch_permission_from_registry", side_effect=answer):
        yield
    clear_permission_cache()


OPEN = {"isolation_mode": "open", "allowed_external_refs": []}


async def CLOSED(_ns: str) -> dict:
    return {"inbound_references": "closed"}


async def OPENED(_ns: str) -> dict:
    return {"inbound_references": "open"}


def _key(namespaces: list[str], grants: dict[str, str] | None = None, groups=None) -> UserIdentity:
    return UserIdentity(
        user_id="apikey:app",
        username="app",
        auth_method="api_key",
        groups=groups or [],
        raw_claims={"namespaces": namespaces, "grants": grants or {}},
    )


class TestOutbound:
    def test_open_references_any_namespace(self):
        assert outbound_allows("app", OPEN, "other")

    def test_strict_references_only_its_allowlist(self):
        strict = {"isolation_mode": "strict", "allowed_external_refs": ["lib"]}
        assert outbound_allows("app", strict, "lib")
        assert not outbound_allows("app", strict, "other")

    def test_strict_gets_no_implicit_wip(self):
        assert not outbound_allows("app", {"isolation_mode": "strict"}, "wip")

    def test_own_namespace_always(self):
        assert outbound_allows("app", {"isolation_mode": "strict"}, "app")


class TestInbound:
    def test_closed_is_the_default(self):
        assert not inbound_open("lib", {})

    def test_open_accepts_any_writer(self):
        assert inbound_open("lib", {"inbound_references": "open"})

    def test_wip_is_always_open(self):
        assert inbound_open("wip", {"inbound_references": "closed"})


class TestCheckReference:
    async def test_writer_who_reads_the_target_may_reference_it(self):
        writer = _key(["app", "lib"], {"app": "write"})
        assert await check_reference("app", OPEN, "lib", CLOSED, writer) == "ok"

    async def test_writer_who_cannot_read_a_closed_target_is_refused(self):
        writer = _key(["app"], {"app": "write"})
        assert await check_reference("app", OPEN, "lib", CLOSED, writer) == "inbound"

    async def test_open_target_needs_no_read(self):
        writer = _key(["app"], {"app": "write"})
        assert await check_reference("app", OPEN, "lib", OPENED, writer) == "ok"

    async def test_outbound_is_checked_before_inbound(self):
        writer = _key(["app", "lib"], {"app": "write"})
        strict = {"isolation_mode": "strict", "allowed_external_refs": []}
        assert await check_reference("app", strict, "lib", CLOSED, writer) == "outbound"

    async def test_an_admin_key_passes_the_inbound_gate_without_a_grant(self):
        admin = _key([], groups=["wip-admins"])
        assert await check_reference("app", OPEN, "lib", CLOSED, admin) == "ok"

    async def test_a_service_key_without_a_grant_is_refused_at_the_inbound_gate(self):
        """wip-services widens the Registry's own doors, not this one: at a
        store's per-namespace read the key gets no further than its grants."""
        service = _key([], groups=["wip-services"])
        assert await check_reference("app", OPEN, "lib", CLOSED, service) == "inbound"

    async def test_a_service_key_with_a_read_grant_passes_the_inbound_gate(self):
        service = _key(["app", "lib"], {"app": "write", "lib": "read"}, groups=["wip-services"])
        assert await check_reference("app", OPEN, "lib", CLOSED, service) == "ok"

    @pytest.mark.parametrize("group", ["wip-admins", "wip-services"])
    async def test_a_namespace_locked_for_deletion_refuses_even_a_privileged_key(self, group):
        """The Registry closes a namespace being deleted to everyone; a
        reference written into it would outlive the namespace."""
        privileged = _key([], groups=[group])
        assert await check_reference("app", OPEN, "locked", CLOSED, privileged) == "inbound"

    async def test_same_namespace_is_never_checked(self):
        assert await check_reference("app", {"isolation_mode": "strict"}, "app", CLOSED, None) == "ok"

    async def test_request_identity_is_used_when_none_is_passed(self):
        token = set_current_identity(_key(["app", "lib"], {"app": "write"}))
        try:
            assert await check_reference("app", OPEN, "lib", CLOSED) == "ok"
        finally:
            reset_current_identity(token)

    async def test_no_identity_is_refused(self):
        assert await check_reference("app", OPEN, "lib", CLOSED) == "inbound"


async def test_unreadable_permission_refuses_rather_than_passes():
    jwt_user = UserIdentity(
        user_id="u@x", username="u", auth_method="jwt", groups=[], raw_claims={},
    )
    with (
        patch(
            "wip_auth.reference_policy.resolve_permission",
            new=AsyncMock(return_value=PERMISSION_UNAVAILABLE),
        ),
        pytest.raises(PermissionUnavailableError),
    ):
        await caller_can_read("lib", jwt_user)


def test_a_namespace_locked_for_deletion_is_not_open_to_references():
    """An open namespace being deleted accepts no new reference from anyone:
    its inbound setting is not read while it is locked."""
    from wip_auth.reference_policy import inbound_open

    assert inbound_open("ns-x", {"inbound_references": "open", "status": "active"}) is True
    assert inbound_open("ns-x", {"inbound_references": "open", "status": "locked"}) is False
