"""A proxied identity is logged at INFO once per process and then once an hour,
not on every request: the gateway puts X-WIP-User on everything it forwards, and
the services log at INFO, so one line per request buries the rest of the log."""

from __future__ import annotations

import logging
import re

import pytest
from starlette.requests import Request

from wip_auth import APIKeyProvider, APIKeyRecord, TrustedHeaderProvider, hash_api_key
from wip_auth.providers import trusted_header as trusted_header_module

LOGGER = "wip_auth.trusted_header"
_USER = re.compile(r"user=(\S+)")


def _request(user: str) -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/api/x",
        "headers": [
            (b"x-wip-user", user.encode()),
            (b"x-api-key", b"proxy_secret"),
            (b"x-wip-groups", b"wip-users"),
        ],
    })


def _users_logged(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    """The users named by this provider's log records at `level`."""
    return [
        _USER.search(r.getMessage()).group(1)  # type: ignore[union-attr]
        for r in caplog.records
        if r.name == LOGGER and r.levelno == level and _USER.search(r.getMessage())
    ]


@pytest.mark.asyncio
async def test_info_once_per_user_then_once_an_hour(monkeypatch, caplog) -> None:
    now = [1000.0]
    monkeypatch.setattr(trusted_header_module, "_monotonic", lambda: now[0])
    provider = TrustedHeaderProvider(APIKeyProvider([
        APIKeyRecord(
            name="proxy", key_hash=hash_api_key("proxy_secret"),
            owner="system:proxy", groups=["wip-admins"],
        ),
    ]))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        for _ in range(3):
            assert await provider.authenticate(_request("a@wip.local")) is not None
        assert await provider.authenticate(_request("b@wip.local")) is not None
        assert _users_logged(caplog, logging.INFO) == ["a@wip.local", "b@wip.local"]
        # Every use is still there at DEBUG.
        assert _users_logged(caplog, logging.DEBUG) == ["a@wip.local"] * 2

        caplog.clear()
        now[0] += 3599
        await provider.authenticate(_request("a@wip.local"))
        assert _users_logged(caplog, logging.INFO) == []

        now[0] += 1
        await provider.authenticate(_request("a@wip.local"))
        assert _users_logged(caplog, logging.INFO) == ["a@wip.local"]
