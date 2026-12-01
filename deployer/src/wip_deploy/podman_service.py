"""Whether this host's podman runs container healthchecks at log level info.

Podman runs every container healthcheck as a transient systemd unit that
copies the global flags of the podman process that created the container,
`--log-level` included. Where that process is the podman API service (a
podman machine on macOS, whose distro unit sets `LOGGING="--log-level=info"`),
each check writes four info lines to the host journal, every interval, for
every container: thousands of lines per 10 minutes for one stack. A
podman-compose on Linux runs a local podman, whose default level is warning,
so its containers are quiet.

No flag an install passes reaches the service: a client's `--log-level` is
not the creating process's. The level is a host-wide setting that other
installs and non-WIP containers share, so an install does not change it; it
reads it and says so, and `scripts/podman-machine-tune.sh` sets it.
"""

from __future__ import annotations

import json
import re
import subprocess

TUNE_SCRIPT = "scripts/podman-machine-tune.sh"
_QUIET = {"warn", "warning", "error", "fatal", "panic"}
_LEVEL = re.compile(r"--log-level[= ]\"?([a-z]+)")


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def service_is_remote() -> bool | None:
    """Whether podman talks to an API service (True), runs locally (False),
    or could not be asked (None)."""
    answer = _run(["podman", "info", "--format", "json"], timeout=30)
    if answer is None or answer.returncode != 0:
        return None
    try:
        return bool(json.loads(answer.stdout)["host"]["serviceIsRemote"])
    except (ValueError, KeyError, TypeError):
        return None


def machine_service_log_level() -> str | None:
    """The log level the podman machine's API service runs at, from its user
    unit's environment; None when it could not be read."""
    answer = _run(
        ["podman", "machine", "ssh", "--", "systemctl --user show -p Environment podman.service"],
        timeout=30,
    )
    if answer is None or answer.returncode != 0:
        return None
    found = _LEVEL.search(answer.stdout)
    # The unit runs `podman $LOGGING system service`: no LOGGING is podman's
    # own default, warning.
    return found.group(1) if found else "warning"


def healthcheck_log_note() -> str | None:
    """A line for the operator when the containers this install creates will
    run their healthchecks at info, or when that could not be checked; None
    when they will be quiet (or podman is not the runtime)."""
    if service_is_remote() is not True:
        return None
    level = machine_service_log_level()
    if level in _QUIET:
        return None
    if level is None:
        return (
            "note: could not read the podman service's log level. If it is info, every "
            "container healthcheck writes four lines to the host journal per run; "
            f"{TUNE_SCRIPT} sets it to warn (once per podman machine)."
        )
    return (
        f"note: the podman service runs at log level {level}, so every container "
        "healthcheck writes four lines to the host journal per run (thousands per "
        f"10 minutes). Run {TUNE_SCRIPT} once on this podman machine, then recreate "
        "the containers it lists; the install does not change this host-wide setting."
    )
