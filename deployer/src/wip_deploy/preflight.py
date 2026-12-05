"""Pre-install checks: catch predictable problems before `apply_*` runs.

Port bindings and stale containers are the two most common sources of
"why did compose up error-halt on recipe line 3?" confusion. This module
surfaces them with clear messages before any work happens.

Kept intentionally narrow — this is a safety net, not a linter. A missing
compose tool surfaces from `_detect_compose_cmd` at apply time;
duplicating that check here would only add noise.
"""

from __future__ import annotations

import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

from wip_deploy import runtime as container_runtime
from wip_deploy.naming import container_prefix
from wip_deploy.spec.deployment import Runtime

# ────────────────────────────────────────────────────────────────────


class PreflightError(Exception):
    """A pre-install check failed — abort before any work happens."""


@dataclass(frozen=True)
class PreflightWarning:
    """Non-fatal issue the user should see but can acknowledge through."""

    message: str


# ────────────────────────────────────────────────────────────────────
# Port binding
# ────────────────────────────────────────────────────────────────────


def check_port_free(port: int, *, host: str = "0.0.0.0") -> None:  # nosec B104  # probes the address the real listener will bind
    """Raise PreflightError if a TCP listener is already bound to `port`.

    Uses SO_REUSEADDR when probing so we don't leave TIME_WAIT sockets
    behind on repeated runs. If bind() succeeds, the port is free; we
    close the probe socket immediately.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as e:
        raise PreflightError(
            f"port {port} is already in use on {host}. Free it and try "
            f"again: stop the other service, or, if another WIP install "
            f"holds it, stop that install with `wip-deploy stop --name "
            f"<install>` or remove it with `wip-deploy nuke --name <install>` "
            f"(each install is a directory under ~/.wip-deploy/; a bare "
            f"`nuke` means the install named 'default'). Or give this "
            f"install other ports."
        ) from e
    finally:
        sock.close()


def check_ports_free(
    ports: list[int],
    *,
    host: str = "0.0.0.0",  # nosec B104  # probes the address the real listener will bind
    install_dir: Path | None = None,
) -> None:
    """Probe every port. Raises on the first conflict — if there are
    multiple conflicts the user fixes one and retries.

    Reconcile mode: when ``install_dir`` is supplied and contains a
    rendered ``docker-compose.yaml``, the install-dir is treated as a
    pre-existing deployment we're updating in place. Port collisions
    with our own running containers (typically caddy on 8443/8080)
    are expected in that case — re-installing the same name should
    not require nuking just to free our own ports. So we skip the
    port check entirely when reconcile mode is active.

    The trade-off: a foreign process holding our port wouldn't get
    caught by this check during a reconcile. That's acceptable
    because compose itself will surface the conflict at apply time
    (with a clearer error than our pre-flight could give for a
    "we own this port but it looks taken" case).
    """
    if install_dir is not None:
        compose_yaml = install_dir / "docker-compose.yaml"
        if compose_yaml.is_file():
            return  # reconcile path — let compose handle port reuse

    for p in ports:
        check_port_free(p, host=host)


# ────────────────────────────────────────────────────────────────────
# Stale containers
# ────────────────────────────────────────────────────────────────────


def check_no_stale_containers(
    install_dir: Path, runtime: Runtime | None = None,
) -> list[PreflightWarning]:
    """Warn if containers named for this install exist on the host but
    `install_dir` has no compose file yet.

    Interpretation: the user is starting fresh, but a previous install of
    the same name left containers that will fight with this one for names
    like `<install>_wip-caddy`. `compose up` would fail opaquely.
    Containers of other installs carry other names and are no concern.

    `runtime` is the runtime this install would be made with (the caller's
    deployment); None reads the install dir's saved state, which a fresh
    install has none of — podman then, the default.

    Not fatal — some users deliberately import leftover state. Emit a
    warning so they see it; let them decide.
    """
    warnings: list[PreflightWarning] = []
    compose_yaml = install_dir / "docker-compose.yaml"
    if compose_yaml.exists():
        return warnings  # reinstall path — containers should exist

    runtime = runtime if runtime is not None else container_runtime.for_install(install_dir)
    cli = container_runtime.cli(runtime)
    if cli is None:
        return warnings  # can't check without the runtime's CLI
    prefix = container_prefix(install_dir.name)

    try:
        result = subprocess.run(
            # Unanchored: docker matches the filter against the name with a
            # leading "/", so "^<prefix>" finds nothing there. The prefix is
            # checked on the answer below, on both runtimes.
            [cli, "ps", "-a", "--filter", f"name={prefix}", "--format", "{{.Names}}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return warnings  # runtime error — fall through to apply which will surface it

    names = [
        ln.strip() for ln in result.stdout.splitlines()
        if ln.strip().startswith(prefix)
    ]
    if names:
        n = len(names)
        sample = ", ".join(sorted(names)[:5])
        more = f" (and {n - 5} more)" if n > 5 else ""
        warnings.append(PreflightWarning(
            f"found {n} stray {prefix}* container(s) from a prior install: "
            f"{sample}{more}. Remove them with `{cli} rm -f "
            f"{' '.join(sorted(names))}`, or reuse the prior state with "
            f"`wip-deploy install --install-dir <existing-dir>`. (`wip-deploy "
            f"nuke --name {install_dir.name}` cannot: there is no rendered "
            f"compose file to tear down. `nuke --purge-all` removes every "
            f"install on this host.)"
        ))
    return warnings
