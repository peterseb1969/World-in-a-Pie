"""The container runtime — one decision for the whole install.

The install's saved spec records its runtime (`podman` or `docker`); the
verb that acts on an install selects it before the first container call,
and every helper asks this module for the compose command and the CLI
instead of choosing on its own. A host with both runtimes installed never
mixes them within one install: the install's record decides, and a
recorded runtime whose tool is not on PATH fails the verb rather than
reaching for another one.

The selection is process-wide, like `kube.select`: one CLI process acts on
one install, so one selection serves every helper it reaches.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from wip_deploy.spec.deployment import Runtime

# The persisted install spec, plus its pre-rename name (nuke.STATE_FILENAMES).
_STATE_FILENAMES = ("deployment.deployer-state", "deployment.json")

# podman-compose otherwise runs every podman call of a step at once — a dev
# install's dozen image builds open a dozen connections together. On macOS
# each is an SSH session into the podman machine, whose sshd refuses new
# sessions beyond its MaxStartups limit (10 by default): the surplus builds
# fail with "ssh: handshake failed: EOF".
PODMAN_COMPOSE_PARALLEL = 4


class ContainerRuntimeError(Exception):
    """The runtime cannot be driven: its compose tool is not on PATH, or
    nothing selected a runtime for this process."""


_selected: Runtime | None = None


def resolve(value: str) -> Runtime:
    """A runtime name as the `--runtime` flag and the spec take it."""
    if value not in ("podman", "docker"):
        raise ContainerRuntimeError(
            f"unknown runtime {value!r}: choose podman or docker"
        )
    return value  # type: ignore[return-value]


def select(runtime: Runtime) -> None:
    """Make `runtime` the container runtime every later container call in
    this process drives. Idempotent."""
    global _selected
    _selected = runtime


def current() -> Runtime:
    """The runtime this process selected (see `select`)."""
    if _selected is None:
        raise ContainerRuntimeError(
            "internal error: a container call before the install's runtime "
            "was selected (runtime.select)"
        )
    return _selected


def compose_cmd(runtime: Runtime | None = None) -> list[str]:
    """The compose command every deployer path that drives compose runs:
    podman-compose, or docker compose (v2). Raises ContainerRuntimeError
    when the runtime's compose tool is not on PATH."""
    runtime = runtime if runtime is not None else current()
    if runtime == "podman":
        if shutil.which("podman-compose") is None:
            raise ContainerRuntimeError(
                "podman-compose is required — install podman and podman-compose"
            )
        return ["podman-compose", "--parallel", str(PODMAN_COMPOSE_PARALLEL)]
    if shutil.which("docker") is None:
        raise ContainerRuntimeError(
            "docker compose is required — install Docker with the compose v2 "
            "plugin"
        )
    return ["docker", "compose"]


def compose_tool(runtime: Runtime | None = None) -> str:
    """The compose tool's name as an operator reads it in a message:
    podman-compose, or docker compose."""
    runtime = runtime if runtime is not None else current()
    return "podman-compose" if runtime == "podman" else "docker compose"


def cli(runtime: Runtime | None = None) -> str | None:
    """The container runtime CLI on PATH: podman or docker, per `runtime`
    (default: the selected one). None when that runtime's CLI is not
    installed — the defensive callers skip their check, and the driving
    paths fail through `compose_cmd`."""
    runtime = runtime if runtime is not None else current()
    return runtime if shutil.which(runtime) else None


def for_install(install_dir: Path) -> Runtime:
    """The runtime an install's saved state records. Podman when the state
    is absent or unreadable, or carries no runtime field or one this
    deployer does not know: podman is the default an existing install had,
    and the only runtime it could have been made with."""
    state = next(
        (install_dir / name for name in _STATE_FILENAMES if (install_dir / name).is_file()),
        None,
    )
    if state is None:
        return "podman"
    try:
        payload = json.loads(state.read_text())
        value = payload["deployment"]["spec"].get("runtime", "podman")
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return "podman"
    return value if value in ("podman", "docker") else "podman"


def reset_for_tests() -> None:
    global _selected
    _selected = None
