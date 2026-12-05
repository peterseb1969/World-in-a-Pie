"""A key-import pass in flight keeps the last finished pass's verdict.

The salt-freshness check reads the key-file state to decide whether a system
restore may adopt another salt. A pass writes "failed" only once it has
actually raised, so a check that runs while a pass is mid-import still sees
the previous verdict and answers as it did before the pass — it is not
refused by a transient "failed" the pass's own success would clear. A pass
that does raise, even after a good one, ends reporting "failed".
"""

from __future__ import annotations

import asyncio

import pytest

from registry.services import key_import, system_backup
from registry.services.system_backup import SystemArchive
from tests.test_case_1033_key_import import _app_entry, _key_file, _p


def _archive() -> SystemArchive:
    return SystemArchive.model_validate({
        "created_at": "2026-11-01T00:00:00Z",
        "source": {
            "salt": "other-stack-salt",
            "salt_fingerprint": system_backup.salt_fingerprint("other-stack-salt"),
        },
    })


async def _imported_pass(client, monkeypatch, tmp_path) -> str:
    name = _p("midpass")
    _key_file(monkeypatch, tmp_path, _app_entry(name, f"pt-{name}", ["wip"], None))
    await key_import.run_pass()
    assert key_import.key_file_state() == "imported"
    return name


async def test_a_pass_in_flight_keeps_the_previous_verdict(client, monkeypatch, tmp_path):
    await _imported_pass(client, monkeypatch, tmp_path)
    before = await system_backup._non_fresh_causes(None, _archive(), frozenset())

    holding, release = asyncio.Event(), asyncio.Event()

    async def held(*args, **kwargs):
        holding.set()
        await release.wait()

    monkeypatch.setattr(key_import, "_import_keys", held)
    task = asyncio.create_task(key_import.run_pass())
    try:
        await holding.wait()
        # The pass is mid-import: the last finished verdict still stands, and the
        # freshness check answers as it did before the pass.
        assert key_import.key_file_state() == "imported"
        assert await system_backup._non_fresh_causes(None, _archive(), frozenset()) == before
    finally:
        release.set()
    await task
    assert key_import.key_file_state() == "imported"


async def test_a_pass_that_raises_after_a_good_one_reports_failed(client, monkeypatch, tmp_path):
    await _imported_pass(client, monkeypatch, tmp_path)

    holding, release = asyncio.Event(), asyncio.Event()

    async def held_then_raise(*args, **kwargs):
        holding.set()
        await release.wait()
        raise RuntimeError("document save failed")

    monkeypatch.setattr(key_import, "_import_keys", held_then_raise)
    task = asyncio.create_task(key_import.run_pass())
    try:
        await holding.wait()
        # Mid-pass it still shows the last finished verdict, not a transient "failed".
        assert key_import.key_file_state() == "imported"
    finally:
        release.set()
    with pytest.raises(RuntimeError):
        await task
    assert key_import.key_file_state() == "failed"
