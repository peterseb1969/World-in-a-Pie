"""Trusted header authentication provider.

Accepts user identity from gateway/proxy headers (X-WIP-User, X-WIP-Groups).
Requires a privileged X-API-Key alongside the identity headers: the key proves
the request came through a trusted proxy, not a direct client. Only keys in a
privileged group (the gateway's and services' platform key) may assert an
identity. A namespace-scoped key is any app or agent's credential, not a
proxy's, and the groups an asserted identity carries are taken as given — so
accepting it would let its holder claim any group, wip-admins included.
"""

import logging
import time

from fastapi import HTTPException, Request

from ..groups import PRIVILEGED_GROUPS
from ..models import APIKeyRecord, UserIdentity
from .api_key import APIKeyProvider, KeyCheckOverloaded, KeysUnverifiable

logger = logging.getLogger("wip_auth.trusted_header")

# A proxied identity is logged at INFO the first time a process sees a user and
# then at most once per this interval, as an API key's use is (api_key.py): the
# gateway puts these headers on every request it forwards, so at INFO this line
# would be one per request in every service log. Every use is still at DEBUG.
_USAGE_LOG_INTERVAL_SECONDS = 3600.0


def _monotonic() -> float:
    """The clock the usage-log interval is measured on (patched in tests)."""
    return time.monotonic()

# Groups whose keys may assert a user identity on a request. Deliberately
# its own name, though today it is exactly the privileged set: a key in it
# can claim any user and any group, so widening PRIVILEGED_GROUPS widens
# who may impersonate. Change that set knowing this follows it.
PROXY_KEY_GROUPS = PRIVILEGED_GROUPS


class TrustedHeaderProvider:
    """Accept user identity from trusted gateway/proxy headers.

    This provider checks for X-WIP-User AND validates X-API-Key in one step.
    Both must be present and valid for authentication to succeed. This prevents
    clients from spoofing identity headers without a valid service key.

    Headers:
        X-WIP-User: User email (e.g., "admin@wip.local")
        X-WIP-Groups: Comma-separated group list (e.g., "wip-admins,wip-editors")
        X-API-Key: Valid service API key (proves request came through trusted proxy)

    The key is matched through ``key_provider``, the service's API-key
    provider: its config and synced runtime keys, each under its own salt,
    its caches, and its bounded off-loop bcrypt. There is no second key list
    here: one would be frozen at construction, miss every runtime key and
    every key sync, and check bcrypt with neither caches nor a cap.

    A key the bounded checks had no room for is refused with 503 rather than
    passed on: the next provider holds the same key, and where it can answer it
    the request is served as the key with the asserted identity dropped. A key
    that answers and is merely not privileged does fall through, and
    authenticates as itself.
    """

    def __init__(
        self,
        key_provider: APIKeyProvider,
        header_name: str = "X-API-Key",
        default_groups: list[str] | None = None,
    ):
        self._key_provider = key_provider
        self.header_name = header_name
        self.default_groups = default_groups or ["wip-users"]
        # User id -> when its identity was last logged at INFO (monotonic
        # seconds). Grows with the number of distinct users a process serves.
        self._usage_logged: dict[str, float] = {}

    async def _proxy_key(self, api_key: str) -> APIKeyRecord | None:
        """The matching, unexpired key record if it may assert identities.

        A value no cache knows is checked with bcrypt against every stored
        key, so the check runs off the event loop: a request carrying
        X-WIP-User and a fresh random key would otherwise hold the whole
        service for N x ~170 ms.

        Raises KeysUnverifiable when the key cannot be verified now (the
        Registry has not confirmed the runtime keys, or the checks already
        under way fill the bounded queue): the service declined to answer, which
        is not the same as a key that may not assert identities."""
        record = await self._key_provider.lookup_async(api_key, raise_unverifiable=True)
        if record is None or not PROXY_KEY_GROUPS.intersection(record.groups):
            return None
        return record

    def _identity_from_headers(self, user: str, groups_header: str) -> UserIdentity:
        """The asserted identity: the user, and the groups the request claims for
        them — this provider's defaults when the header names none."""
        groups = [g.strip() for g in groups_header.split(",") if g.strip()]
        return UserIdentity(
            user_id=user,
            username=user.split("@")[0] if "@" in user else user,
            email=user if "@" in user else None,
            groups=groups or self.default_groups,
            auth_method="gateway_oidc",
            provider="trusted_header",
        )

    async def authenticate(self, request: Request) -> UserIdentity | None:
        """Authenticate via trusted proxy headers + API key.

        Returns UserIdentity if X-WIP-User and valid X-API-Key are both present.
        Returns None otherwise (falls through to next provider), except when the
        key checks are saturated: that request is refused with 503, because the
        next provider holds the same key and, where it can answer it, the request
        would go forward as the key with the asserted identity dropped.
        """
        user = request.headers.get("x-wip-user")
        if not user:
            return None

        # X-WIP-User is present — require a privileged key to trust it. Any
        # other key falls through and authenticates as itself.
        api_key = request.headers.get(self.header_name.lower())
        try:
            proxy_key = await self._proxy_key(api_key) if api_key else None
        except KeyCheckOverloaded as exc:
            # Refuse here; do not fall through. The next provider holds the same
            # X-API-Key and judges the queue on its own call, so a value declined
            # a moment ago can verify there — serving the request as the privileged
            # key itself, with the asserted identity silently dropped. Being full
            # is no verdict on the key, so this is the retryable 503 for it.
            logger.warning(
                "X-WIP-User header present, but the key checks are saturated — "
                "refusing the request rather than answering it as the key"
            )
            raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "1"}) from exc
        except KeysUnverifiable:
            # The runtime keys are unconfirmed for every key at once, so the
            # API-key provider refuses this request too, and nothing here can
            # vouch for or against the asserted identity. Outages of that kind
            # are not an attack, and are not logged as one.
            logger.warning(
                "X-WIP-User header present, but API keys cannot be verified "
                "right now — ignoring identity headers"
            )
            return None
        if proxy_key is None:
            logger.warning(
                "X-WIP-User header present without a privileged API key — "
                "ignoring identity headers (possible spoofing attempt)"
            )
            return None

        identity = self._identity_from_headers(user, request.headers.get("x-wip-groups", ""))
        self._log_identity(identity)
        return identity

    def _log_identity(self, identity: UserIdentity) -> None:
        """Which users are served through the proxy, for deciding whether an
        identity header is in use: logged at INFO the first time this process
        sees a user, then at most once per _USAGE_LOG_INTERVAL_SECONDS. Every
        use is logged at DEBUG."""
        now = _monotonic()
        last = self._usage_logged.get(identity.user_id)
        level = logging.DEBUG
        if last is None or now - last >= _USAGE_LOG_INTERVAL_SECONDS:
            self._usage_logged[identity.user_id] = now
            level = logging.INFO
        logger.log(
            level,
            "Trusted header auth: user=%s groups=%s",
            identity.user_id,
            ",".join(identity.groups),
        )
