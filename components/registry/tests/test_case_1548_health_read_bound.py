"""/health answers within its probe budget when MongoDB stops answering
after the ping.

Provenance: CASE-1548 (bfb48bf4 R2). /health pings MongoDB (bounded) and
then reads the stored keys for scoped_privileged_keys. That read had no
bound, so a store that accepted the ping and then went silent held the
probe until the orchestrator killed it. It is bounded by
PROBE_READ_TIMEOUT_S, and a read past it is the same 503 as a failed ping.
"""

import asyncio
import time

import pytest

from registry import main
from registry.services import key_import


@pytest.mark.asyncio
async def test_a_read_that_does_not_answer_is_a_503_within_the_bound(client, monkeypatch):
    async def never_answers():
        await asyncio.sleep(10)
        return []

    monkeypatch.setattr(key_import, "scoped_privileged_keys", never_answers)
    monkeypatch.setattr(main, "PROBE_READ_TIMEOUT_S", 0.2)

    started = time.monotonic()
    response = await client.get("/health")
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["status"] == "unhealthy"
    assert time.monotonic() - started < 5


@pytest.mark.asyncio
async def test_a_read_that_answers_is_healthy(client, monkeypatch):
    async def answers():
        return []

    monkeypatch.setattr(key_import, "scoped_privileged_keys", answers)
    response = await client.get("/health")
    assert response.status_code == 200, response.text
    assert response.json()["scoped_privileged_keys"] == []
