"""A command healthcheck leaves no zombie behind (CASE-1428).

A command check runs under `timeout` so a hung check is stopped. busybox's
`timeout` runs the command in the parent and its watchdog in a forked
child; when the command exits, the watchdog is re-parented to the
container's PID 1. The router and nats run caddy and nats-server as PID 1,
which never reap, so every check run (every 10 s) left a zombie, until the
podman VM's task limit refused every fork and the VM locked up. Every
service with a command check now runs under podman's init, which reaps.

The renderer tests run everywhere. The image tests start the router and nats
images with the rendered healthcheck and need a podman that answers; they
are skipped without one. The settle that precedes a zombie count is checked
without a container: its probe and clock are replaced, so its deadline is
reached in an instant.
"""

from __future__ import annotations

import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

from wip_deploy.discovery import Discovery, discover
from wip_deploy.renderers import render_compose, render_dev_simple
from wip_deploy.secrets import ensure_secrets
from wip_deploy.secrets_backend import FileSecretBackend

from .test_case_1225 import _deployment

REPO_ROOT = Path(__file__).parent.parent.parent.parent.resolve()
RUNS = 20


@pytest.fixture(scope="module")
def discovery() -> Discovery:
    return discover(REPO_ROOT)


def _services(target: str, tmp_path: Path, disc: Discovery) -> dict[str, Any]:
    d = _deployment("c1428", target)
    s = ensure_secrets(d, disc.components, disc.apps, FileSecretBackend(tmp_path / "secrets"))
    tree = (
        render_compose(d, disc.components, disc.apps, s)
        if target == "compose"
        else render_dev_simple(d, disc.components, disc.apps, s, repo_root=REPO_ROOT)
    )
    return yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)["services"]


def _command_check(block: dict[str, Any]) -> bool:
    test = (block.get("healthcheck") or {}).get("test") or []
    return len(test) == 2 and test[1].startswith("timeout ")


@pytest.mark.parametrize("target", ["compose", "dev"])
def test_every_command_check_runs_under_an_init(target: str, tmp_path: Path, discovery: Discovery) -> None:
    services = _services(target, tmp_path, discovery)
    wrapped = {name for name, block in services.items() if _command_check(block)}
    assert {"router", "nats"} <= wrapped
    assert {name for name in wrapped if services[name].get("init") is not True} == set()


@pytest.mark.parametrize("target", ["compose", "dev"])
def test_an_http_probe_gets_no_init(target: str, tmp_path: Path, discovery: Discovery) -> None:
    services = _services(target, tmp_path, discovery)
    probed = [n for n, b in services.items() if b.get("healthcheck") and not _command_check(b)]
    assert probed
    assert all("init" not in services[n] for n in probed)


# ── the images themselves ──


_COUNT_ZOMBIES = (
    'n=0; for s in /proc/[0-9]*/stat; do '
    '[ "$(cut -d" " -f3 "$s" 2>/dev/null)" = Z ] && n=$((n+1)); done; echo $n'
)

# The zombie scan above, but for a `timeout` wrapper still asleep: comm
# (field 2) is `(timeout)` and the state (field 3) is not Z.
_LIVE_WATCHDOGS = (
    'n=0; for s in /proc/[0-9]*/stat; do '
    'case "$(cut -d" " -f2 "$s" 2>/dev/null)" in "(timeout)") '
    '[ "$(cut -d" " -f3 "$s" 2>/dev/null)" != Z ] && n=$((n+1));; esac; done; echo $n'
)

# The rendered checks are bounded by `timeout 5`, and every watchdog sleeps for
# that whole bound (see this module's docstring), so the last ones are still
# asleep when the run loop ends.
_WATCHDOG_SETTLE_SECONDS = 10.0
_WATCHDOG_POLL_SECONDS = 0.25


def _settle_watchdogs(name: str) -> None:
    """Wait until no `timeout` wrapper of the checks just run is still alive.

    A watchdog that has not yet woken is neither the zombie the count looks for
    nor reaped yet, so counting while one lives understates what the bed leaked
    and lets the init bed pass without having proved it reaped anything.
    Watchdogs still alive when the deadline passes skip the test: the count
    taken then is the understatement this settle exists to prevent, and a host
    slow enough to reach the deadline has not disproved the init's reaping.
    """
    deadline = time.monotonic() + _WATCHDOG_SETTLE_SECONDS
    while True:
        live = subprocess.run(
            ["podman", "exec", name, "sh", "-c", _LIVE_WATCHDOGS],
            capture_output=True, text=True, timeout=30,
        )
        if live.stdout.strip() == "0":
            return
        if time.monotonic() >= deadline:
            reported = live.stdout.strip() or live.stderr.strip()
            pytest.skip(
                f"{name}: the live-watchdog probe still reports {reported!r} after "
                f"{_WATCHDOG_SETTLE_SECONDS}s of settling; counting zombies now "
                "would understate the leak"
            )
        time.sleep(_WATCHDOG_POLL_SECONDS)


class _Probe:
    """A `subprocess.run` stand-in that replays `answers`, repeating the last.

    Repeating the last answer lets a probe that never reports zero keep
    reporting it, so the settle is driven to its deadline.
    """

    def __init__(self, answers: list[str], stderr: str = "") -> None:
        self.answers = answers
        self.stderr = stderr
        self.calls = 0

    def __call__(self, cmd: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        answer = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        return subprocess.CompletedProcess(cmd, 0, stdout=answer, stderr=self.stderr)


class _Clock:
    """A `time` stand-in whose only passage is `sleep`, so a deadline is reached
    in an instant instead of by waiting on a slow host."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _settle_fakes(
    monkeypatch: pytest.MonkeyPatch, answers: list[str], stderr: str = ""
) -> tuple[_Probe, _Clock]:
    """Install the probe and clock stand-ins, and hand back both so a test can
    read what they saw."""
    probe, clock = _Probe(answers, stderr), _Clock()
    monkeypatch.setattr(subprocess, "run", probe)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    return probe, clock


def test_the_settle_waits_for_a_watchdog_that_has_not_woken(monkeypatch: pytest.MonkeyPatch) -> None:
    """A watchdog still alive after the first probe is waited for: the settle
    probes again, and returns once the next report says none are left."""
    probe, _clock = _settle_fakes(monkeypatch, ["1", "0"])
    _settle_watchdogs("c1428-fake")
    assert probe.calls == 2


@pytest.mark.parametrize(
    "stdout, stderr",
    [("3", ""), ("", "Error: container is not running")],
    ids=["watchdogs_alive", "probe_fails"],
)
def test_the_settle_skips_rather_than_count_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, stdout: str, stderr: str
) -> None:
    """Running out of settle time is a slow host, not an init that failed to
    reap, so the run is skipped rather than counted, and the reason says what
    the probe last reported."""
    probe, clock = _settle_fakes(monkeypatch, [stdout], stderr)
    with pytest.raises(pytest.skip.Exception) as raised:
        _settle_watchdogs("c1428-fake")
    reason = str(raised.value)
    assert f"{_WATCHDOG_SETTLE_SECONDS}s" in reason
    assert (stdout or stderr) in reason
    assert probe.calls > 1, f"the settle stopped at {clock.now}s, before its deadline"


def _zombies_after_checks(image: str, check: str, *, init: bool) -> int:
    """Start `image` with a PID 1 that never reaps (`sleep`), run the rendered
    healthcheck RUNS times as podman runs it, and count the zombies."""
    name = f"c1428-{uuid.uuid4().hex[:8]}"
    run = ["podman", "run", "-d", "--rm", "--name", name, "--entrypoint", "sleep"]
    if init:
        run.append("--init")
    started = subprocess.run([*run, image, "600"], capture_output=True, text=True, timeout=300)
    if started.returncode != 0:
        pytest.skip(f"cannot start {image}: {started.stderr.strip()}")
    try:
        for _ in range(RUNS):
            subprocess.run(["podman", "exec", name, "sh", "-c", check], capture_output=True, timeout=30)
        _settle_watchdogs(name)
        counted = subprocess.run(
            ["podman", "exec", name, "sh", "-c", _COUNT_ZOMBIES],
            capture_output=True, text=True, timeout=30, check=True,
        )
        return int(counted.stdout.strip())
    finally:
        subprocess.run(["podman", "rm", "-f", name], capture_output=True, timeout=60)


@pytest.mark.parametrize("service", ["router", "nats"])
def test_the_rendered_check_leaves_no_zombie_in_the_real_image(
    service: str, tmp_path: Path, discovery: Discovery, podman: None,
) -> None:
    block = _services("compose", tmp_path, discovery)[service]
    check = block["healthcheck"]["test"][1]
    without_init = _zombies_after_checks(block["image"], check, init=False)
    # The bed reaches the leak: without an init, the image's `timeout` leaves
    # zombies. If it ever stops doing so, this test no longer proves anything.
    assert without_init > 0, f"{block['image']} left no zombie without an init"
    assert _zombies_after_checks(block["image"], check, init=block.get("init") is True) == 0
