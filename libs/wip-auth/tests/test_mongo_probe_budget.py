"""A MongoDB probe answers inside the orchestrator's probe budget.

mongo_ping is bounded by PING_TIMEOUT_S, a probe's one read after it by
PROBE_READ_TIMEOUT_S, and server selection by SERVER_SELECTION_TIMEOUT_MS,
so that a health or readiness probe fails inside its budget (the
health-check spec's timeout_seconds) rather than being killed by it. Nothing
else ties these numbers together: the probe tests override the constants to
stay fast. So this pins the real values against the deployer's default and
against every component manifest whose healthcheck asks an endpoint, with
the timeout it sets or the default when it sets none.
"""

import re
from pathlib import Path

from wip_auth import mongo

REPO = Path(__file__).resolve().parents[3]
COMPONENT_SPEC = REPO / "deployer" / "src" / "wip_deploy" / "spec" / "component.py"
MANIFESTS = sorted((REPO / "components").glob("*/wip-component.yaml"))


def _probe_budget_seconds() -> int:
    text = COMPONENT_SPEC.read_text()
    spec = text[text.index("class HealthcheckSpec"):]
    match = re.search(r"timeout_seconds: int = Field\(default=(\d+)", spec)
    assert match, "HealthcheckSpec.timeout_seconds not found — update this test"
    return int(match.group(1))


def _endpoint_budgets() -> dict[str, int]:
    """Each component whose healthcheck asks an endpoint, with its budget:
    the healthcheck's own timeout_seconds, else the deployer's default.
    Read with a regex over the manifest's healthcheck block (the lines
    indented under it), as the spec is read above."""
    default = _probe_budget_seconds()
    budgets = {}
    for manifest in MANIFESTS:
        block = re.search(r"^( *)healthcheck:\n((?:\1 +.*\n| *\n)*)",
                          manifest.read_text(), re.M)
        if not block or not re.search(r"^\s+endpoint:", block.group(2), re.M):
            continue
        timeout = re.search(r"^\s+timeout_seconds:\s*(\d+)", block.group(2), re.M)
        budgets[manifest.parent.name] = int(timeout.group(1)) if timeout else default
    return budgets


def _fits(budget: int) -> bool:
    return (
        budget > mongo.PING_TIMEOUT_S + mongo.PROBE_READ_TIMEOUT_S
        and budget > mongo.SERVER_SELECTION_TIMEOUT_MS / 1000
        and budget > mongo.CONNECT_TIMEOUT_MS / 1000
    )


def test_the_ping_and_server_selection_fit_the_probe_budget():
    assert _fits(_probe_budget_seconds())


def test_every_endpoint_probe_budget_fits():
    budgets = _endpoint_budgets()
    # The services that ping MongoDB in a probe are among them.
    assert {"registry", "def-store", "template-store", "document-store"} <= set(budgets)
    too_small = {name: b for name, b in budgets.items() if not _fits(b)}
    assert not too_small, f"probe budgets the MongoDB bounds do not fit: {too_small}"


def test_a_ping_waits_the_real_bound_by_default(monkeypatch):
    # mongo_ping uses PING_TIMEOUT_S when no timeout is passed.
    import asyncio

    seen = {}

    async def fake_wait_for(coro, timeout):
        seen["timeout"] = timeout
        coro.close()

    class Admin:
        async def command(self, name):  # pragma: no cover - never awaited
            return {"ok": 1}

    class Client:
        admin = Admin()

    monkeypatch.setattr(asyncio, "wait_for", fake_wait_for)
    asyncio.run(mongo.mongo_ping(Client()))
    assert seen["timeout"] == mongo.PING_TIMEOUT_S
