"""Apply a rendered tree against the target platform.

Compose target (`apply_compose`):

  1. Write the FileTree under the install directory.
  2. Run `compose up -d` (podman-compose, or docker compose — the install's
     recorded runtime, see wip_deploy.runtime).
  3. Optionally wait for every service with a healthcheck to report
     `healthy` via `compose ps`.
  4. Run post-install hooks via `compose exec`.

K8s target (`apply_k8s`):

  1. Clean stale render output under the install directory (without
     touching the secrets backend dir if it shares the path).
  2. Write the FileTree under the install directory.
  3. `kubectl apply -f <namespace.yaml>` (no prune — Namespace is cluster-
     scoped and pruning could affect peer WIP namespaces).
  4. `kubectl apply -R -f . --prune --selector=app.kubernetes.io/part-of=wip`
     with an explicit allowlist of pruneable kinds (Deployments, Services,
     ConfigMaps, Secrets, StatefulSets, Ingresses). Prune removes
     resources from the previous install that aren't in the current render.
     Volume claims are deliberately not pruneable: no apply deletes a volume,
     and the claims the render no longer names are printed with the command
     that removes one.
  5. Optionally wait for every workload's rollout to finish via
     `kubectl rollout status`.
  6. Run post-install hooks via `kubectl exec` against a ready pod.

Errors surface as ApplyError with a human-readable message; the CLI
translates to a non-zero exit code.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from wip_deploy import runtime as container_runtime
from wip_deploy.config_gen.garage import (
    GARAGE_BUCKETS,
    GARAGE_KEY_NAME,
    SECRET_KEY_ID,
    SECRET_KEY_SECRET,
    garage_component,
)
from wip_deploy.kube import kubectl
from wip_deploy.naming import container_name
from wip_deploy.renderers.base import FileTree
from wip_deploy.renderers.k8s import PUBLIC_CADDY_NAME
from wip_deploy.spec import Deployment
from wip_deploy.spec.activation import is_component_active
from wip_deploy.spec.app import App
from wip_deploy.spec.component import Component, PostInstallHook

# ────────────────────────────────────────────────────────────────────


class ApplyError(Exception):
    """Anything that went wrong during apply.

    `mutated` is True when the failure happened AFTER the apply started
    changing the running deployment — from that point on, the previously
    persisted deployer-state no longer describes reality, and callers must
    persist the new spec even though the apply failed (CASE-455: a
    health-timeout after a full container recreate left state saying
    `compose` while the running stack was `dev`; every state-reading verb
    then reasoned from fiction).
    Pre-mutation failures (render errors, missing binaries, build
    failures) keep `mutated=False` — there the old state is still the
    truthful last-known-good.
    Neither half of the line is a position any more: each apply step decides
    its own failures by evidence, as the two paragraphs below describe.

    On compose, a failure raised by `compose up` itself is decided by evidence
    rather than by position (CASE-1228 item 5b): the install's containers are
    compared with how they stood before the wipe, so a pull that never
    resolved — which creates nothing and stops nothing — is not reported as a
    change. Everything past the up step (a proxy reload, a post-install hook, a
    health timeout) changes the install in ways container identity cannot see and
    keeps the blanket stamp, as does every case where the runtime could not be
    asked; the flag is True there.

    On k8s, a failure raised by the `kubectl apply` step itself is decided the
    same way, by evidence — kubectl's own output (CASE-1413): the step counts
    as a change only when that output names an object created, configured,
    pruned or server-side applied. A step refused before landing anything (a
    manifest over quota, one holding an immutable field, one an admission
    webhook rejects) leaves the cluster as the previous spec describes it, and
    the old state stays truthful. Everything past the apply step — a rollout
    that never completed, a post-install hook — keeps the blanket stamp.
    """

    def __init__(self, message: str, *, mutated: bool = False):
        super().__init__(message)
        self.mutated = mutated


@dataclass
class ApplyResult:
    install_dir: Path
    services_up: int
    healthy: bool
    # Post-install hooks declare `after: healthy`; when health was never
    # established (--no-wait) the hooks are skipped rather than run against a not-ready target. Each
    # entry is a "<hook> on <owner>" label the CLI surfaces so the skip is
    # visible, not silent (CASE-426).
    post_install_skipped: list[str] = field(default_factory=list)
    # False when the apply did not wait (--no-wait): `healthy` is then not a
    # finding, only its default.
    health_checked: bool = True


# ────────────────────────────────────────────────────────────────────
# Public entry
# ────────────────────────────────────────────────────────────────────


# CASE-443: proxies whose mounted config a mutation may change. Both mount
# their rendered Caddyfile at /etc/caddy/Caddyfile (ro), and their compose
# service definitions are static, so `up -d` never recreates them for a
# routing change — config changes need an explicit graceful reload.
_PROXY_CONFIG_FILES: dict[str, str] = {
    "caddy": "config/caddy/Caddyfile",
    "router": "config/router/Caddyfile",
}

# The digest of the Caddyfile each proxy is known to serve, kept in the
# install directory. A digest is recorded only when the config reached the
# proxy: a reload that succeeded, or a container this apply started on the
# file. The render is compared with it, not with the file the render
# overwrote, so a config that reached disk but not the proxy (the apply
# stopped before the reload, or the reload failed) still differs on the next
# apply, which reloads it then.
_PROXY_DELIVERED_FILE = ".proxy-config-delivered.json"


def apply_compose(
    *,
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
    tree: FileTree,
    install_dir: Path,
    services_scope: list[str] | None = None,
) -> ApplyResult:
    """Materialize the tree and bring the install up (see _apply_compose).

    The render is written before any step that can fail. A failure that
    leaves the running deployment where it was (``ApplyError.mutated``
    False) makes the CLI keep the previous spec as the last-known-good, so
    the install dir gets the previous render back: ``up``, ``rebuild`` and
    ``start`` deploy from those files, and must not deploy what the spec
    refused. A failure that moved the deployment keeps the new render,
    which matches the spec the CLI then persists. Any other way the apply
    ends without returning (an interrupt, an unexpected exception) also
    leaves the previous spec saved, so it restores the previous render too.
    """
    root = Path(install_dir)
    container_runtime.select(deployment.spec.runtime)
    _note_healthcheck_log_level()
    previous = _snapshot_render(root, tree)
    try:
        return _apply_compose(
            deployment=deployment, components=components, apps=apps, tree=tree,
            install_dir=root, services_scope=services_scope,
        )
    except BaseException as e:
        if not (isinstance(e, ApplyError) and e.mutated):
            _restore_render(root, previous)
        raise


def _note_healthcheck_log_level() -> None:
    """Say so, before any container is created, when the podman service would
    give every healthcheck this apply creates log level info (see
    podman_service). Read-only: the level is the host's, not the install's.
    A podman-machine concern: skipped unless the install's runtime is podman."""
    from wip_deploy import podman_service

    if container_runtime.current() != "podman":
        return
    note = podman_service.healthcheck_log_note()
    if note:
        print(note, file=sys.stderr)


def _snapshot_render(root: Path, tree: FileTree) -> dict[Path, tuple[bytes, int] | None]:
    """What each path the tree writes or removes holds now: its bytes and
    mode, or None when it does not exist."""
    snapshot: dict[Path, tuple[bytes, int] | None] = {}
    for rel in set(tree.files) | set(tree.obsolete):
        path = root / rel
        snapshot[rel] = (
            (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) if path.is_file() else None
        )
    return snapshot


def _restore_render(root: Path, snapshot: dict[Path, tuple[bytes, int] | None]) -> None:
    """Put back what _snapshot_render recorded: old content and mode, and
    remove what did not exist before."""
    import contextlib

    for rel, held in snapshot.items():
        path = root / rel
        if held is None:
            path.unlink(missing_ok=True)
            continue
        content, mode = held
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        with contextlib.suppress(NotImplementedError, OSError):
            path.chmod(mode)


def _apply_compose(
    *,
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
    tree: FileTree,
    install_dir: Path,
    services_scope: list[str] | None = None,
) -> ApplyResult:
    """Materialize the tree and run `compose up -d` for the selected runtime.

    Honors `deployment.spec.apply` — wait and timeout; a wait that runs out
    raises ApplyError.

    `services_scope` (CASE-443): None — full-stack up (install semantics:
    the dev target first removes every container of the install). A list —
    incremental mutation: `up -d` only the named compose services (empty
    list = config-only change, nothing to up), skip the dev-target
    stale-container wipe, and scope the health wait to the named services.
    This is what makes `add-app`/`remove-app` honor their "preserves the
    rest untouched" contract on compose.

    Either way, a proxy whose rendered Caddyfile is not the one it is known
    to serve is reloaded (see `_deliver_proxy_configs`): `compose up -d`
    never recreates a proxy for a routing change, scoped or not, so
    re-running `install` to add an app would otherwise leave its route
    unserved. A proxy container this apply started already runs the new
    file and is not reloaded — on a full dev apply, that is every proxy.
    """
    install_dir = Path(install_dir)

    # A full dev apply removes and recreates every container, so each proxy
    # starts on the new file; every other apply may leave a proxy running on
    # its old config and reloads it.
    reload_changed_proxies = services_scope is not None or deployment.spec.target != "dev"

    tree.write(install_dir)

    compose_cmd = _detect_compose_cmd()
    # Dev target uses local build contexts — always rebuild + recreate
    # so Dockerfile edits and libs/wip-auth changes take effect on every
    # install. Without --build, the compose tool reuses the cached image
    # tag; without --force-recreate, it keeps the existing container
    # even if the image was rebuilt. Both are footguns in dev mode.
    force_build = deployment.spec.target == "dev"

    # Build before anything is torn down. A build that fails (a broken
    # Dockerfile, a dropped connection to the container engine) must leave
    # the running stack as it was — after the wipe below it would leave no
    # containers at all. The up then only recreates onto the fresh images.
    # A scoped build names only the scoped services that have a build
    # section: an image-only one (dex, mongodb, …) has nothing to build, and
    # whether the engine tolerates being asked is its own business. Nothing
    # left to build skips the step — `build` with no names builds everything.
    build_scope = (
        None
        if services_scope is None
        else [
            s for s in services_scope
            if _service_has_build(install_dir / "docker-compose.yaml", s)
        ]
    )
    if force_build and build_scope != []:
        _run_build(install_dir, compose_cmd, services=build_scope)

    # Before a full up, this install's containers that the render does not
    # name are removed: containers of a removed service, and those still
    # carrying the fixed names every install used before per-install
    # naming (they hold the old network and the edge port). A dev install
    # removes all of its containers, so every service ends up on the
    # freshly built image: `--force-recreate` alone left a mix of fresh and
    # stale containers (CASE-282). Only this install's containers, found
    # by their compose project label, are touched; another install on the
    # host never is. Never on a scoped mutation (CASE-443): it would take
    # down the containers the scope promises to leave untouched.
    compose_file = install_dir / "docker-compose.yaml"
    # This install's container identity, taken before the first step that can
    # destroy a container — the evidence for whether the up below moved the
    # running deployment. None when the runtime's CLI cannot be asked.
    runtime_cli = container_runtime.cli()
    containers_before = (
        _project_container_state(runtime_cli, deployment.metadata.name)
        if runtime_cli is not None
        else None
    )
    if services_scope is None:
        _clear_for_full_up(deployment, compose_file)

    # CASE-455: everything from `compose up` onward changes the running
    # deployment — any ApplyError beyond this point is stamped mutated=True
    # so the CLI persists the new spec instead of keeping a stale
    # "last-known-good" that no longer describes reality. The stamp is
    # evidence-checked at the one step where beginning is not yet changing; see
    # the except below (CASE-1228 item 5b).
    up_step_done = False
    try:
        if services_scope is None:
            _run_up(install_dir, compose_cmd, force_recreate=force_build)
        elif services_scope:
            _run_up(
                install_dir,
                compose_cmd,
                force_recreate=force_build,
                services=services_scope,
            )
        # else: empty scope — config-only mutation (e.g. remove-app, whose
        # container the CLI removes once the spec is saved); nothing to bring
        # up. NB: an empty
        # list must NOT reach _run_up — `up -d` with no service args is the
        # full-stack up this scoping exists to prevent.
        #
        # Set for the empty-scope branch too, deliberately. The evidence below
        # reads container identity, and the steps after this point change the
        # install in ways identity cannot see: a proxy reload rewrites routing
        # with no container touched, and post-install hooks and garage
        # provisioning write state. Only a failure raised *by* the up is
        # something the snapshot can speak to; everything past it keeps the
        # blanket stamp. A service the up left without a container is the
        # up's own failure (a compose tool can exit 0 over a refused create),
        # so that check runs before the step counts as done.
        _check_containers_created(
            deployment.metadata.name, compose_file, services=services_scope
        )
        up_step_done = True

        # The up never recreates a proxy for a routing change (its service
        # definition is unchanged — only the mounted file moved), so reload
        # each one that does not yet serve its rendered config.
        _deliver_proxy_configs(
            install_dir,
            deployment.metadata.name,
            started=_started_containers(
                runtime_cli, deployment.metadata.name, containers_before
            ),
            reload=reload_changed_proxies,
        )

        # Count the services in our rendered file to report a summary.
        up_count = (
            len(services_scope) if services_scope is not None else _count_services(tree)
        )

        if services_scope is not None:
            # Narrow the wait, the post-install hooks, Garage provisioning and
            # the skipped-hook labels to the scoped services, as apply_k8s
            # does: a scoped apply must not exec into services it neither
            # started nor waited for. An empty scope runs no hook.
            scoped_names = set(services_scope)
            components = [c for c in components if c.metadata.name in scoped_names]
            apps = [a for a in apps if a.metadata.name in scoped_names]

        healthy = True
        not_healthy: list[str] = []
        post_install_skipped: list[str] = []
        if deployment.spec.apply.wait:
            not_healthy = _wait_healthy(
                install_dir=install_dir,
                compose_cmd=compose_cmd,
                components=components,
                apps=apps,
                deployment=deployment,
                only=(
                    {container_name(deployment.metadata.name, s) for s in services_scope}
                    if services_scope is not None
                    else None
                ),
            )
            healthy = not not_healthy

        if deployment.spec.apply.wait and not healthy:
            raise ApplyError(
                _health_timeout_message(not_healthy, deployment.spec.apply.timeout_seconds)
            )

        # Post-install hooks declare `after: healthy`; only run them once
        # health is confirmed; --no-wait (health never established) skips
        # them — running against a not-ready container is the CASE-426 race. The skip is surfaced, not
        # silent: see ApplyResult.post_install_skipped.
        if deployment.spec.apply.wait and healthy:
            _run_post_install(install_dir, compose_cmd, components, apps, deployment)
            _provision_garage_if_active(
                deployment, components,
                exec_prefix=[
                    *compose_cmd, "-f", "docker-compose.yaml",
                    "exec", "-T", "garage",
                ],
                cwd=install_dir,
            )
        else:
            post_install_skipped = _skipped_post_install_labels(
                components, apps, deployment
            )
    except ApplyError as e:
        # CASE-1228 item 5b narrows that blanket stamp where it can be wrong
        # before anything moves: `compose up` pulls first, and a pull that never
        # resolved creates no container and stops none. Persisting the new spec
        # there pins an image that never ran — the stale override CASE-1228 item
        # 5a refuses at the verb, arriving by the back door. So a failure raised
        # by the up itself is decided by evidence: if this install's containers
        # are exactly what they stood as before the wipe, the running deployment
        # did not move and the old spec is still the truthful last-known-good.
        # Past the up step the blanket stamp applies — a proxy reload, a
        # post-install hook or a health timeout all change the install in ways
        # container identity cannot see — and so it applies whenever the runtime
        # could not be asked: an unasked question is not evidence that nothing
        # changed.
        e.mutated = True
        if (
            not up_step_done
            and containers_before is not None
            and runtime_cli is not None
            and _project_container_state(
                runtime_cli, deployment.metadata.name
            ) == containers_before
        ):
            e.mutated = False
        raise

    return ApplyResult(
        install_dir=install_dir,
        services_up=up_count,
        healthy=healthy,
        post_install_skipped=post_install_skipped,
        health_checked=deployment.spec.apply.wait,
    )


# ────────────────────────────────────────────────────────────────────
# Compose command
# ────────────────────────────────────────────────────────────────────


def _detect_compose_cmd() -> list[str]:
    """The compose command every deployer path that drives compose runs, for
    the selected runtime (container_runtime.select): podman-compose, or
    docker compose (v2). An ApplyError when the runtime's compose tool is
    not on PATH."""
    try:
        return container_runtime.compose_cmd()
    except container_runtime.ContainerRuntimeError as e:
        raise ApplyError(str(e)) from e


# ────────────────────────────────────────────────────────────────────
# Stale-container wipe (CASE-282 — dev target)
# ────────────────────────────────────────────────────────────────────


def _project_containers(cli: str, install: str) -> list[str] | None:
    """The containers of ``install``'s compose project, by the project label
    the compose tool sets; None when the runtime could not list them."""
    listing = subprocess.run(
        [cli, "ps", "-a", "--filter", f"label=com.docker.compose.project={install}",
         "--format", "{{.Names}}"],
        capture_output=True, text=True,
    )
    if listing.returncode != 0:
        return None
    return [n.strip() for n in listing.stdout.splitlines() if n.strip()]


# The row _project_container_state reads: `ID` is the field name podman and
# docker share (podman refuses `{{.Id}}` as soon as it has a row to format).
_CONTAINER_ROW_FORMAT = "{{.ID}} {{.Names}}"


def _project_container_state(cli: str, install: str) -> frozenset[tuple[str, str]] | None:
    """This install's containers as ``(name, id)`` pairs; None when the runtime
    could not be asked.

    The id is what turns this into a change detector: a recreate keeps the
    container name and moves the id, so two equal snapshots mean no container of
    this install was created, removed or recreated in between — while a
    name-only comparison would call a full recreate "unchanged".
    """
    listing = subprocess.run(
        [cli, "ps", "-a", "--filter", f"label=com.docker.compose.project={install}",
         "--format", _CONTAINER_ROW_FORMAT],
        capture_output=True, text=True,
    )
    if listing.returncode != 0:
        return None
    # Container names match [a-zA-Z0-9_.-], so the first space separates the two
    # fields and nothing after it can belong to the name.
    rows = {
        (name, cid)
        for line in listing.stdout.splitlines()
        if line.strip()
        for cid, _, name in [line.strip().partition(" ")]
    }
    return frozenset(rows)


def _clear_for_full_up(deployment: Deployment, compose_file: Path) -> None:
    """Remove this install's containers before a full up: all of them on
    the dev target, so every service ends up on the freshly built image
    (`--force-recreate` alone left a mix of fresh and stale containers,
    CASE-282); on compose, those the render does not name (a removed
    service, or the fixed names every install used before per-install
    naming, which still hold the old network and the edge port). Only this
    install's containers are touched; another install's never are."""
    if deployment.spec.target == "dev":
        _remove_install_containers(deployment.metadata.name, keep=None)
    elif compose_file.is_file():
        keep = set(_container_names_by_service(compose_file).values())
        _remove_install_containers(deployment.metadata.name, keep=keep)


def _check_containers_created(
    install: str, compose_file: Path, *, services: list[str] | None
) -> None:
    """Raise ApplyError when `compose up` left a rendered service without a
    container.

    A compose tool exits 0 when the runtime refuses to create one of the
    containers (a name already taken, for instance), leaving the stack half
    created behind a successful-looking up. The rendered file says what must
    exist; this install's containers (its compose project label) say what
    does. Skipped for an empty scope (nothing was brought up), when the file
    is absent, or when the runtime's CLI cannot be asked.
    """
    if services == [] or not compose_file.is_file():
        return
    cli = container_runtime.cli()
    present = _project_containers(cli, install) if cli else None
    if present is None:
        return
    expected = _container_names_by_service(compose_file)
    missing = sorted(
        name for svc, name in expected.items()
        if (services is None or svc in services) and name not in present
    )
    if missing:
        raise ApplyError(
            "compose up left these services without a container: "
            + ", ".join(missing)
            + f". `{cli} ps -a` and the compose output say why (often a name "
            "another container already holds)."
        )


def _remove_install_containers(install: str, *, keep: set[str] | None) -> None:
    """Stop and remove the containers of ``install``'s compose project,
    except those named in ``keep`` (None removes them all).

    The project label is the install's name, so containers of another
    install on the host are never matched, whatever their names.

    Best-effort: without the runtime's CLI on PATH, or when the listing
    fails, nothing is removed and ``compose up`` surfaces the real error.
    """
    cli = container_runtime.cli()
    if cli is None:
        return
    names = [n for n in _project_containers(cli, install) or [] if keep is None or n not in keep]
    if names:
        # `rm -f` stops + removes in one call. Best-effort: a failure here
        # shouldn't block the install; `compose up` hits its own error if
        # the leftover blocks it.
        subprocess.run([cli, "rm", "-f", *names], capture_output=True)


# ────────────────────────────────────────────────────────────────────
# compose up
# ────────────────────────────────────────────────────────────────────


def _run_build(
    install_dir: Path,
    compose_cmd: list[str],
    *,
    services: list[str] | None = None,
) -> None:
    cmd = [
        *compose_cmd,
        "--env-file", ".env",
        "-f", "docker-compose.yaml",
        "build",
        *(services or []),
    ]
    try:
        subprocess.run(cmd, cwd=install_dir, check=True)
    except subprocess.CalledProcessError as e:
        raise ApplyError(
            f"{container_runtime.compose_tool()} build failed (exit {e.returncode}) — the "
            "running containers were left untouched"
        ) from e


def _run_up(
    install_dir: Path,
    compose_cmd: list[str],
    *,
    force_build: bool = False,
    force_recreate: bool = False,
    services: list[str] | None = None,
) -> None:
    cmd = [
        *compose_cmd,
        "--env-file", ".env",
        "-f", "docker-compose.yaml",
        "up", "-d",
    ]
    if force_build:
        cmd.append("--build")
    if force_build or force_recreate:
        cmd.append("--force-recreate")
    if services:
        cmd.extend(services)
    try:
        subprocess.run(
            cmd,
            cwd=install_dir,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise ApplyError(
            f"{container_runtime.compose_tool()} up failed (exit {e.returncode})"
        ) from e


# ────────────────────────────────────────────────────────────────────
# Per-service rebuild
# ────────────────────────────────────────────────────────────────────


def rebuild_compose_services(
    *,
    install_dir: Path,
    services: list[str],
    wait: bool = True,
    timeout_seconds: int = 120,
) -> None:
    """Rebuild + recreate one or more services in an existing compose install.

    Reads ``<install_dir>/docker-compose.yaml`` (no spec, no render — the
    install must already exist) and runs ``compose up -d --build
    --force-recreate <svc>...`` for the requested services. Optionally
    polls ``compose ps`` until each service with a healthcheck reports
    healthy.

    This is the per-service equivalent of ``apply_compose``'s ``_run_up``
    — useful when you've changed a single component's source/Dockerfile
    and want to rebuild that container without re-running the full
    install over every service.

    Raises ApplyError if the install directory or compose file is
    missing, if any requested service is not in the compose, or if
    ``compose up`` fails.
    """
    install_dir = Path(install_dir)
    container_runtime.select(container_runtime.for_install(install_dir))
    compose_file = install_dir / "docker-compose.yaml"
    if not compose_file.is_file():
        raise ApplyError(
            f"no docker-compose.yaml under {install_dir}; run "
            f"`wip-deploy install` first"
        )

    available = _services_in_compose(compose_file)
    unknown = [s for s in services if s not in available]
    if unknown:
        raise ApplyError(
            "unknown service(s): "
            + ", ".join(unknown)
            + ". Available: "
            + ", ".join(sorted(available))
        )

    compose_cmd = _detect_compose_cmd()
    _run_up(install_dir, compose_cmd, force_build=True, services=services)
    _check_containers_created(
        _compose_project(compose_file), compose_file, services=services
    )

    if not wait:
        return

    names = _container_names_by_service(compose_file)
    expected = {names[s] for s in services if _service_has_healthcheck(compose_file, s)}
    not_healthy = _await_healthy(install_dir, compose_cmd, expected, timeout_seconds)
    if not_healthy:
        raise ApplyError(_health_timeout_message(not_healthy, timeout_seconds))


def restart_compose_services(
    *,
    install_dir: Path,
    services: list[str],
) -> None:
    """Restart one or more services in an existing compose install.

    The lightweight counterpart to ``rebuild_compose_services`` — does
    not rebuild the image or recreate the container, just stops + starts
    the existing process. Useful for picking up env-var changes that
    don't propagate through bind-mounted source, or just bouncing a
    process that's gone sideways.

    For Dockerfile / requirements.txt edits, use ``rebuild_compose_services``
    so the image actually picks up the new content.

    Raises ApplyError if the install directory or compose file is
    missing, if any requested service is not in the compose, or if
    ``compose restart`` fails.
    """
    install_dir = Path(install_dir)
    container_runtime.select(container_runtime.for_install(install_dir))
    compose_file = install_dir / "docker-compose.yaml"
    if not compose_file.is_file():
        raise ApplyError(
            f"no docker-compose.yaml under {install_dir}; run "
            f"`wip-deploy install` first"
        )

    available = _services_in_compose(compose_file)
    unknown = [s for s in services if s not in available]
    if unknown:
        raise ApplyError(
            "unknown service(s): "
            + ", ".join(unknown)
            + ". Available: "
            + ", ".join(sorted(available))
        )

    compose_cmd = _detect_compose_cmd()
    cmd = [
        *compose_cmd,
        "--env-file", ".env",
        "-f", "docker-compose.yaml",
        "restart",
        *services,
    ]
    try:
        subprocess.run(
            cmd,
            cwd=install_dir,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise ApplyError(
            f"{container_runtime.compose_tool()} restart failed (exit {e.returncode})"
        ) from e


# ────────────────────────────────────────────────────────────────────
# Reversible run-state: stop / start (CASE-475)
#
# A zero-delete halt-and-resume pair. Run-state only — no render, no
# rebuild, no spec recompute (the same class as `up`/`restart`). The
# missing primitive before this: the only k8s teardown was `nuke`, which
# deletes the whole namespace (PVCs included; only Retain-policy PVs
# survive), and `up` is compose-only — so "shut it down, change nothing,
# bring it back" forced a `nuke` + re-`install` round trip or a drop to
# raw kubectl.
# ────────────────────────────────────────────────────────────────────


def _compose_run_state(install_dir: Path, verb: str) -> None:
    """Run `compose <verb>` (stop|start) against a rendered install.

    Keeps the containers in place — `stop` is NOT `down`, `start`
    revives the stopped containers without recreating them. Raises
    ApplyError if the compose file is missing or the command fails.
    """
    install_dir = Path(install_dir)
    container_runtime.select(container_runtime.for_install(install_dir))
    compose_file = install_dir / "docker-compose.yaml"
    if not compose_file.is_file():
        raise ApplyError(
            f"no docker-compose.yaml under {install_dir}; run "
            f"`wip-deploy install` first"
        )

    compose_cmd = _detect_compose_cmd()
    cmd = [
        *compose_cmd,
        "--env-file", ".env",
        "-f", "docker-compose.yaml",
        verb,
    ]
    try:
        subprocess.run(cmd, cwd=install_dir, check=True)
    except subprocess.CalledProcessError as e:
        raise ApplyError(
            f"{container_runtime.compose_tool()} {verb} failed (exit {e.returncode})"
        ) from e


def _k8s_scale_all(namespace: str, replicas: int) -> None:
    """Scale every wip-managed Deployment AND StatefulSet in `namespace`
    to `replicas`, in one call.

    Covering both workload kinds is the load-bearing detail: the renderer
    stamps `app.kubernetes.io/part-of=wip` on each workload it writes
    (renderers/k8s.py) and selects StatefulSet vs Deployment from
    `owner.spec.storage`. A bare `kubectl scale deployment --all` would
    halt the stateless service tier but silently leave the storage-bearing
    StatefulSets (mongodb/postgres/garage/nats/dex) running — the exact
    silent half-stop CASE-475 documents. The label selector also scopes
    the scale to wip workloads, so a shared namespace is untouched. A
    selector that matches nothing is a no-op (kubectl exits 0).

    Restoring to `replicas=1` matches the renderer's hardcoded
    `replicas: 1` (renderers/k8s.py); if a configurable replica field is
    ever added to the spec, `start` must read each workload's desired
    count instead of assuming 1.
    """
    _kubectl_run([
        "-n", namespace,
        "scale", "deployment,statefulset",
        "--selector=app.kubernetes.io/part-of=wip",
        f"--replicas={replicas}",
    ])


def stop_install(
    *,
    install_dir: Path,
    target: str,
    namespace: str | None = None,
) -> None:
    """Halt a running install without deleting anything (CASE-475).

    Run-state only — no render, no rebuild, no spec recompute. Reverse
    with `start_install`.

    - compose/dev: `compose stop` — stops the containers, keeps them.
    - k8s: scale every wip Deployment AND StatefulSet to 0 replicas;
      PVCs, Services, Ingress, and secrets are left intact.

    Raises ApplyError if a k8s stop is requested without a namespace,
    or if the underlying command fails.
    """
    if target == "k8s":
        if not namespace:
            raise ApplyError(
                "k8s stop requires a namespace (none found in the saved "
                "deployer-state); pass --namespace explicitly"
            )
        _k8s_scale_all(namespace, 0)
    else:
        _compose_run_state(Path(install_dir), "stop")


def start_install(
    *,
    install_dir: Path,
    target: str,
    namespace: str | None = None,
) -> None:
    """Bring a stopped install back to running without re-render (CASE-475).

    The reciprocal of `stop_install` — run-state only, no spec recompute.

    - compose/dev: `compose start` — revives the stopped containers.
    - k8s: scale every wip Deployment AND StatefulSet back to 1 replica
      (the renderer's hardcoded count — see `_k8s_scale_all`).

    Raises ApplyError if a k8s start is requested without a namespace,
    or if the underlying command fails.
    """
    if target == "k8s":
        if not namespace:
            raise ApplyError(
                "k8s start requires a namespace (none found in the saved "
                "deployer-state); pass --namespace explicitly"
            )
        _k8s_scale_all(namespace, 1)
    else:
        _compose_run_state(Path(install_dir), "start")


def _started_containers(
    cli: str | None, install: str, before: frozenset[tuple[str, str]] | None
) -> set[str]:
    """Names of this install's containers created or recreated since the
    `before` snapshot; empty when either snapshot cannot be taken."""
    if cli is None or before is None:
        return set()
    after = _project_container_state(cli, install)
    if after is None:
        return set()
    return {name for name, _ in after - before}


def _read_delivered(install_dir: Path) -> dict[str, str]:
    """The proxy digests recorded as delivered; {} when none are (a first
    apply, or a file that cannot be read — the proxies are then reloaded)."""
    try:
        data = json.loads((install_dir / _PROXY_DELIVERED_FILE).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def _deliver_proxy_configs(
    install_dir: Path, install: str, *, started: set[str], reload: bool
) -> None:
    """Bring each proxy onto its rendered Caddyfile and record what it serves.

    A proxy whose rendered file has the digest recorded as delivered is left
    alone. One whose container is in `started` began on the file, as does
    every proxy when `reload` is False (a full dev apply recreates them all),
    so its digest is recorded without a reload. Any other is reloaded, and its
    digest is recorded only when the reload worked; a failed one is reported
    and tried again by the next apply.
    """
    delivered = _read_delivered(install_dir)
    recorded = dict(delivered)
    for ctr, rel in _PROXY_CONFIG_FILES.items():
        path = install_dir / rel
        if not path.is_file():
            delivered.pop(ctr, None)
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if delivered.get(ctr) == digest:
            continue
        container = container_name(install, ctr)
        if not reload or container in started or _reload_proxy(container):
            delivered[ctr] = digest
        else:
            cli = runtime_cli()
            why = (
                f"`{cli} logs {container}` says why." if cli
                else "No container runtime is on PATH."
            )
            print(
                f"  warning: {container} did not take its new Caddyfile: "
                "`caddy reload` failed (a config Caddy refuses, a stopped "
                "container, or no container runtime on PATH). It was not "
                "restarted: if it is running, it still serves its previous "
                f"config. The next apply tries again. {why}",
                file=sys.stderr,
            )
    if delivered != recorded:
        (install_dir / _PROXY_DELIVERED_FILE).write_text(
            json.dumps(delivered, indent=2, sort_keys=True) + "\n"
        )


def _reload_proxy(container: str) -> bool:
    """Gracefully reload a Caddy proxy whose mounted config changed (CASE-443).

    `compose up` never recreates the proxies for a routing change — their
    service definitions are unchanged, only the mounted Caddyfile content
    moved. `caddy reload` applies the new config with zero downtime. Returns
    whether it worked. A failed reload is not followed by a restart: Caddy
    refuses a config it cannot load and keeps serving the old one, while a
    restart would boot it on the refused file and leave the proxy down. The
    failure does not fail the apply either — the caller reports it and the
    next apply retries; a route to a new app failing to materialize is
    visible and recoverable, killing the whole mutation over it is not
    proportionate.
    """
    cli = runtime_cli()
    if cli is None:
        return False
    result = subprocess.run(
        [
            cli, "exec", container,
            "caddy", "reload",
            "--config", "/etc/caddy/Caddyfile",
            "--adapter", "caddyfile",
        ],
        capture_output=True,
    )
    return result.returncode == 0


def stop_and_remove_container(install: str, name: str) -> None:
    """Force-stop and remove one install's `<install>_wip-<name>` container.

    Used by `wip-deploy remove-app` / `remove-module` (CASE-313) so a
    spec mutation that drops a component doesn't leave an orphan
    container running until the next `nuke`. Silent if the container
    doesn't exist — idempotent.

    Not a `compose` operation: when the rendered docker-compose.yaml
    no longer contains the service, compose can't address it. We go
    directly to `<runtime> rm -f <container>`, the runtime's own CLI.
    """
    container = container_name(install, name)
    cli = container_runtime.cli()
    if cli is None:
        return  # The runtime's CLI is not installed — caller likely not running locally.
    subprocess.run(
        [cli, "rm", "-f", container],
        check=False,
        capture_output=True,
    )


def up_compose_install(
    *,
    install_dir: Path,
    wait: bool = True,
    timeout_seconds: int = 120,
) -> None:
    """Bring up every service declared in the rendered docker-compose.yaml.

    Counterpart to `restart_compose_services` and `rebuild_compose_services`
    that operates on the WHOLE install — runs `compose up -d` without
    rebuilding images or re-rendering the spec. Picks up containers
    left in `exited` after a host reboot or a container-runtime restart
    and bounces them back to running. No state recomputation: the on-disk
    docker-compose.yaml is the source of truth (CASE-331 Fix A).

    Raises ApplyError if the install directory or compose file is
    missing, if `compose up` fails or leaves a rendered service without a
    container, or if a service with a healthcheck is not healthy within
    ``timeout_seconds`` (unless ``wait`` is False).
    """
    install_dir = Path(install_dir)
    container_runtime.select(container_runtime.for_install(install_dir))
    compose_file = install_dir / "docker-compose.yaml"
    if not compose_file.is_file():
        raise ApplyError(
            f"no docker-compose.yaml under {install_dir}; run "
            f"`wip-deploy install` first"
        )

    compose_cmd = _detect_compose_cmd()
    _run_up(install_dir, compose_cmd, force_build=False)
    _check_containers_created(_compose_project(compose_file), compose_file, services=None)

    if not wait:
        return

    expected = _healthcheck_container_names_from_compose(compose_file)
    not_healthy = _await_healthy(install_dir, compose_cmd, expected, timeout_seconds)
    if not_healthy:
        raise ApplyError(_health_timeout_message(not_healthy, timeout_seconds))


def _compose_project(compose_file: Path) -> str:
    """The compose project a rendered file belongs to: its pinned top-level
    ``name``, else what compose itself derives when none is pinned (the
    directory's basename, for files rendered before the name was pinned).

    The verbs that act on an existing install without loading its spec key
    their container queries on this, as compose labels the containers."""
    import yaml as _yaml

    try:
        data = _yaml.safe_load(compose_file.read_text())
    except (OSError, _yaml.YAMLError) as e:
        raise ApplyError(f"could not parse {compose_file}: {e}") from e
    pinned = data.get("name") if isinstance(data, dict) else None
    project = str(pinned) if pinned else compose_file.resolve().parent.name
    if not project:
        raise ApplyError(
            f"{compose_file} pins no compose project name and its directory has "
            "none to derive one from; re-run `wip-deploy redeploy` to render a "
            "file that pins it"
        )
    return project


def _healthcheck_container_names_from_compose(compose_file: Path) -> set[str]:
    """Container names for compose services that declare a healthcheck.

    Used by `up_compose_install` to derive the wait set without
    re-loading the spec/components/apps (CASE-331 Fix A — the on-disk
    docker-compose.yaml is the source of truth for this path).
    """
    names = _container_names_by_service(compose_file)
    return {
        names[svc] for svc in names
        if _service_has_healthcheck(compose_file, svc)
    }


def _container_names_by_service(compose_file: Path) -> dict[str, str]:
    """Each service's container name, as the rendered compose file sets it.

    The file is the source of truth on the paths that do not re-render the
    spec; a service without ``container_name`` falls back to the install's
    naming (the install's name is its directory's).
    """
    import yaml as _yaml

    try:
        data = _yaml.safe_load(compose_file.read_text())
    except (OSError, _yaml.YAMLError) as e:
        raise ApplyError(f"could not parse {compose_file}: {e}") from e
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return {}
    install = compose_file.resolve().parent.name
    return {
        str(svc): str((block or {}).get("container_name") or container_name(install, str(svc)))
        for svc, block in services.items()
    }


def _services_in_compose(compose_file: Path) -> set[str]:
    """Read the service keys from a rendered docker-compose.yaml."""
    import yaml as _yaml

    try:
        data = _yaml.safe_load(compose_file.read_text())
    except (OSError, _yaml.YAMLError) as e:
        raise ApplyError(f"could not parse {compose_file}: {e}") from e
    if not isinstance(data, dict):
        return set()
    services = data.get("services")
    if not isinstance(services, dict):
        return set()
    return {str(k) for k in services}


def _service_has_build(compose_file: Path, service: str) -> bool:
    """Return True if the named service declares a build section."""
    return _service_block(compose_file, service).get("build") is not None


def _service_block(compose_file: Path, service: str) -> dict[str, Any]:
    """The named service's block in a rendered compose file; {} when the file
    or the service cannot be read."""
    import yaml as _yaml

    try:
        data = _yaml.safe_load(compose_file.read_text())
    except (OSError, _yaml.YAMLError):
        return {}
    services = data.get("services") if isinstance(data, dict) else None
    block = services.get(service) if isinstance(services, dict) else None
    return block if isinstance(block, dict) else {}


def _service_has_healthcheck(compose_file: Path, service: str) -> bool:
    """Return True if the named service declares a healthcheck."""
    import yaml as _yaml

    try:
        data = _yaml.safe_load(compose_file.read_text())
    except (OSError, _yaml.YAMLError):
        return False
    if not isinstance(data, dict):
        return False
    services = data.get("services")
    if not isinstance(services, dict):
        return False
    svc = services.get(service)
    if not isinstance(svc, dict):
        return False
    return "healthcheck" in svc


# ────────────────────────────────────────────────────────────────────
# Health wait
# ────────────────────────────────────────────────────────────────────


def _wait_healthy(
    *,
    install_dir: Path,
    compose_cmd: list[str],
    components: list[Component],
    apps: list[App],
    deployment: Deployment,
    only: set[str] | None = None,
) -> list[str]:
    """Poll `compose ps` until every service with a healthcheck reports
    healthy, or the timeout elapses; return the containers that did not
    (empty when all did).

    `only` (CASE-443): restrict the wait to these container names — a
    scoped mutation must not fail because an unrelated, pre-existing
    container is unhealthy.
    """
    expected = _services_with_healthchecks(components, apps, deployment)
    if only is not None:
        expected = expected & only
    return _await_healthy(
        install_dir, compose_cmd, expected, deployment.spec.apply.timeout_seconds
    )


def _await_healthy(
    install_dir: Path, compose_cmd: list[str], expected: set[str], timeout_seconds: int
) -> list[str]:
    """Poll `compose ps` until every container in ``expected`` reports
    healthy or ``timeout_seconds`` pass. Returns the containers that were
    not healthy at the last poll, sorted. One whose status that poll did not
    observe says so: "(not listed by compose ps)", or "(compose ps failed)"
    when the query itself failed — its health is unknown, not bad."""
    if not expected:
        return []
    deadline = time.time() + timeout_seconds
    while True:
        statuses = _compose_ps(install_dir, compose_cmd)
        if statuses is None:
            not_healthy = [f"{n} (compose ps failed)" for n in sorted(expected)]
        else:
            not_healthy = [
                n if n in statuses else f"{n} (not listed by compose ps)"
                for n in sorted(expected)
                if statuses.get(n) != "healthy"
            ]
        if not not_healthy or time.time() >= deadline:
            return not_healthy
        time.sleep(2)


def _health_timeout_message(not_healthy: list[str], timeout_seconds: int) -> str:
    """The error for a health wait that ran out, naming what was not
    confirmed healthy (an entry carries why when its status was not seen)."""
    return (
        f"health wait timed out after {timeout_seconds} s; not confirmed healthy: "
        f"{', '.join(not_healthy)}. `wip-deploy status` and the containers' logs say why."
    )


def _services_with_healthchecks(
    components: list[Component], apps: list[App], deployment: Deployment
) -> set[str]:
    """Set of container names we expect to turn healthy."""
    names: set[str] = set()
    enabled_app_names = {a.name for a in deployment.spec.apps if a.enabled}

    for c in components:
        if not is_component_active(c, deployment):
            continue
        if c.spec.healthcheck is not None:
            names.add(container_name(deployment.metadata.name, c.metadata.name))

    for a in apps:
        if a.metadata.name not in enabled_app_names:
            continue
        if a.spec.healthcheck is not None:
            names.add(container_name(deployment.metadata.name, a.metadata.name))

    return names


def _compose_ps(install_dir: Path, compose_cmd: list[str]) -> dict[str, str] | None:
    """Return a map of container_name → health status; None when `compose
    ps` itself failed.

    podman-compose and docker compose both support `ps --format json` in
    modern versions, though the JSON shapes differ slightly. We normalize.

    podman-compose ≤1.3.0 does not include a Health field in its JSON
    (only State="running"/"exited"). For those cases we supplement with a
    single `podman inspect` call per running container to fetch
    `State.Health.Status`. Without this, `_wait_healthy` would loop until
    timeout even when every service was actually healthy.
    """
    cmd = [
        *compose_cmd,
        "-f", "docker-compose.yaml",
        "ps", "--format", "json",
    ]
    try:
        result = subprocess.run(
            cmd,
            cwd=install_dir,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError:
        # podman-compose sometimes errors noisily on first call; the outer
        # loop retries. None, not {}: a failed query observed nothing.
        return None

    statuses = _parse_ps_output(result.stdout)
    _supplement_health_from_inspect(statuses)
    return statuses


def _supplement_health_from_inspect(
    statuses: dict[str, str]
) -> None:
    """Fill in missing health info from `<runtime> inspect`.

    If a container's health is already a recognizable state (healthy /
    unhealthy / starting) we leave it alone. Otherwise we query
    `State.Health.Status` via a single batched `inspect` call. Any
    container that has no healthcheck declared inspect returns an empty
    string — we leave those as-is so callers that pass through
    `_services_with_healthchecks` skip them anyway.
    """
    recognized = {"healthy", "unhealthy", "starting"}
    needs_fill = [name for name, health in statuses.items() if health not in recognized]
    if not needs_fill:
        return

    cli = container_runtime.cli()
    if cli is None:
        return

    # Nil-safe template: when a container has no healthcheck
    # (.State.Health is nil), emit an empty status instead of panicking.
    # Without `{{with}}`, the Go-template engine errors out on
    # `.State.Health.Status` over a nil base, which fails the whole
    # batched command — we saw this in practice on Pi where wip-dex
    # and wip-caddy have no healthchecks. podman and docker both render
    # it; docker's `.Name` carries a leading `/`, stripped below.
    template = "{{.Name}}={{with .State.Health}}{{.Status}}{{end}}"

    try:
        result = subprocess.run(
            [cli, "inspect", "--format", template, *needs_fill],
            check=False,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return

    for line in result.stdout.splitlines():
        line = line.strip()
        if "=" not in line:
            continue
        name, health = line.split("=", 1)
        name = name.lstrip("/")
        health = health.strip()
        if health:
            statuses[name] = health


def runtime_cli() -> str | None:
    """The container runtime CLI the apply path drives, for the selected
    runtime (container_runtime.select): podman or docker. None when that
    runtime's CLI is not on PATH."""
    return container_runtime.cli()


def _parse_ps_output(stdout: str) -> dict[str, str]:
    """Parse compose-ps output (JSON array or NDJSON) into a health map.

    Fields we care about:
      - Name / Service: the container name
      - Health: the container's health ('healthy' | 'unhealthy' |
        'starting'), or, for a container without a healthcheck, its state
        ('running', 'exited', 'created', 'restarting', 'paused', 'dead', …).
        Callers treat anything but 'healthy' as not ready.
    """
    stdout = stdout.strip()
    if not stdout:
        return {}

    # Try whole-doc JSON array first (docker compose).
    try:
        items = json.loads(stdout)
        if isinstance(items, dict):
            items = [items]
    except json.JSONDecodeError:
        # NDJSON (podman-compose):
        items = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    out: dict[str, str] = {}
    for item in items:
        name = (
            item.get("Name")
            or item.get("name")
            or item.get("Names")
            or ""
        )
        # podman-compose returns a list in Names sometimes.
        if isinstance(name, list) and name:
            name = name[0]
        if isinstance(name, str) and name.startswith("/"):
            name = name[1:]
        if not name:
            continue

        health = (
            item.get("Health")
            or item.get("health")
            or ""
        )
        state = item.get("State") or item.get("state") or ""
        # Heuristic: if there's no Health field but State is "running",
        # treat as "running" (healthy once probe completes; if no probe
        # exists at all, we shouldn't be polling for it anyway).
        if not health and state:
            health = state

        out[str(name)] = str(health)
    return out


# ────────────────────────────────────────────────────────────────────
# Post-install hooks
# ────────────────────────────────────────────────────────────────────


def _post_install_owners(
    components: list[Component],
    apps: list[App],
    deployment: Deployment,
) -> list[tuple[str, list[PostInstallHook]]]:
    """Active components + enabled apps that declare post-install hooks:
    components in discovery order (directory name), then apps. `depends_on`
    does not order them. Single source of truth for who has hooks, shared by the
    runners and by the skip-accounting path (CASE-426)."""
    enabled_app_names = {a.name for a in deployment.spec.apps if a.enabled}

    owners: list[tuple[str, list[PostInstallHook]]] = []
    for c in components:
        if is_component_active(c, deployment) and c.spec.post_install:
            owners.append((c.metadata.name, c.spec.post_install))
    for a in apps:
        if a.metadata.name in enabled_app_names and a.spec.post_install:
            owners.append((a.metadata.name, a.spec.post_install))
    return owners


def _skipped_post_install_labels(
    components: list[Component],
    apps: list[App],
    deployment: Deployment,
) -> list[str]:
    """`<hook> on <owner>` labels for every post-install hook that will not
    run because health was not established (CASE-426)."""
    return [
        f"{hook.name} on {owner_name}"
        for owner_name, hooks in _post_install_owners(components, apps, deployment)
        for hook in hooks
    ]


def _run_post_install(
    install_dir: Path,
    compose_cmd: list[str],
    components: list[Component],
    apps: list[App],
    deployment: Deployment,
) -> None:
    """Run every active component's post-install hooks. Hooks run inside
    their owning container via `compose exec`."""
    for owner_name, hooks in _post_install_owners(components, apps, deployment):
        for hook in hooks:
            cmd = [
                *compose_cmd,
                "-f", "docker-compose.yaml",
                "exec", "-T", owner_name,
                "sh", "-c", hook.run,
            ]
            _run_hook(
                cmd, cwd=install_dir, label=f"{hook.name!r} on {owner_name!r}",
                timeout_seconds=deployment.spec.apply.timeout_seconds,
            )


def _run_hook(cmd: list[str], *, cwd: Path | None, label: str, timeout_seconds: int) -> None:
    """Run one post-install hook, bounded by `spec.apply.timeout_seconds`: a
    hook that never returns would otherwise hold the CLI forever. Each hook
    gets the whole value from its own start — it is not what the health wait
    left over — so an apply's worst case grows with its number of hooks.

    The bound stops the deployer's wait: the exec client is killed, and
    whether the command inside the container stops with it is up to the
    runtime."""
    try:
        subprocess.run(cmd, cwd=cwd, check=True, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as e:
        raise ApplyError(
            f"post-install hook {label} did not finish within {timeout_seconds} s; "
            "the deployer stopped waiting, and the hook may still be running in "
            "its container"
        ) from e
    except subprocess.CalledProcessError as e:
        raise ApplyError(f"post-install hook {label} failed (exit {e.returncode})") from e


# ────────────────────────────────────────────────────────────────────
# Garage provisioning (CASE-864)
# ────────────────────────────────────────────────────────────────────


# How long provisioning waits for Garage's admin API, and the bound on each
# health probe inside that window.
_GARAGE_READY_SECONDS = 60
_GARAGE_PROBE_SECONDS = 10


def _provision_garage_if_active(
    deployment: Deployment,
    components: list[Component],
    *,
    exec_prefix: list[str],
    cwd: Path | None,
) -> None:
    """One idempotent provisioning pass over a healthy Garage node.

    Garage cannot be provisioned declaratively: a fresh node has no
    cluster layout, no keys and no buckets, and its image is shell-less
    (one /garage binary), so post_install `sh -c` hooks cannot run in
    it. The deployer drives the admin API through `garage json-api`
    instead — secrets travel on STDIN, never on argv.

    Steps, each a no-op when already done:
      1. layout: a fresh single node has an empty role list — assign it
         (the empty node-id prefix matches the only node) and apply the
         next layout version.
      2. key: import the deployer-generated access key; "KeyAlreadyExists"
         is the idempotent re-run answer.
      3. bucket: create the attachments bucket if its global alias does
         not resolve, then grant the key read/write/owner (AllowBucketKey
         is naturally idempotent).
    """
    if garage_component(deployment, components) is None:
        return
    from wip_deploy.secrets_backend import FileSecretBackend

    location = deployment.spec.secrets.location
    if location is None:
        raise ApplyError(
            "garage provisioning needs the install's file secret store, "
            "but the deployment declares no secrets location"
        )
    backend = FileSecretBackend(Path(location))
    key_id = backend.get_or_generate(SECRET_KEY_ID, _refuse_generate(SECRET_KEY_ID))
    key_secret = backend.get_or_generate(
        SECRET_KEY_SECRET, _refuse_generate(SECRET_KEY_SECRET)
    )

    timeout_seconds = deployment.spec.apply.timeout_seconds

    def run(
        args: list[str], *, stdin: str | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [*exec_prefix, "/garage", *args],
                cwd=cwd, input=stdin, capture_output=True, text=True, check=check,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as e:
            raise ApplyError(
                f"garage provisioning (`garage {' '.join(args[:2])}`) did not "
                f"finish within {timeout_seconds} s"
            ) from e

    def api(endpoint: str, payload: str | None = None) -> Any:
        args = ["json-api", endpoint]
        stdin = None
        if payload is not None:
            args.append("-")
            stdin = payload
        proc = run(args, stdin=stdin)
        return json.loads(proc.stdout)

    # Readiness: the component declares no healthcheck (shell-less image,
    # compose healthchecks are CMD-SHELL), so wait for the admin API
    # here before provisioning. Each probe has a short bound of its own: a
    # probe that hangs is one more failed attempt inside the readiness
    # window, not the end of it.
    probe_seconds = min(_GARAGE_PROBE_SECONDS, timeout_seconds)
    deadline = time.monotonic() + _GARAGE_READY_SECONDS
    while True:
        try:
            probe = subprocess.run(
                [*exec_prefix, "/garage", "json-api", "GetClusterHealth"],
                cwd=cwd, capture_output=True, text=True, check=False,
                timeout=probe_seconds,
            )
        except subprocess.TimeoutExpired:
            why = f"the health probe did not answer within {probe_seconds} s"
        else:
            if probe.returncode == 0:
                break
            why = probe.stderr.strip() or probe.stdout.strip()
        if time.monotonic() > deadline:
            raise ApplyError(
                f"garage did not become ready within {_GARAGE_READY_SECONDS}s: {why}"
            )
        time.sleep(2)

    # 1. Cluster layout.
    layout = api("GetClusterLayout")
    if not layout.get("roles"):
        run(["layout", "assign", "-z", "wip", "-c", "1TB", ""])
        run(["layout", "apply", "--version", str(int(layout.get("version", 0)) + 1)])
        print("  garage: single-node layout applied", file=sys.stderr)

    # 2. Access key (idempotent via the explicit already-exists answer).
    import_payload = json.dumps({
        "accessKeyId": key_id,
        "secretAccessKey": key_secret,
        "name": GARAGE_KEY_NAME,
    })
    proc = run(["json-api", "ImportKey", "-"], stdin=import_payload, check=False)
    if proc.returncode != 0 and "KeyAlreadyExists" not in (proc.stderr + proc.stdout):
        raise ApplyError(
            f"garage key import failed (exit {proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )

    # 3. Buckets + grants. The key may not create buckets, so every bucket a
    # service writes to is created here.
    for bucket in GARAGE_BUCKETS:
        lookup = json.dumps({"globalAlias": bucket})
        proc = run(["json-api", "GetBucketInfo", "-"], stdin=lookup, check=False)
        if proc.returncode != 0:
            api("CreateBucket", lookup)
            proc = run(["json-api", "GetBucketInfo", "-"], stdin=lookup)
        bucket_id = json.loads(proc.stdout)["id"]
        api("AllowBucketKey", json.dumps({
            "bucketId": bucket_id,
            "accessKeyId": key_id,
            "permissions": {"read": True, "write": True, "owner": True},
        }))
        print(
            f"  garage: bucket {bucket!r} ready for key {GARAGE_KEY_NAME!r}",
            file=sys.stderr,
        )


def _refuse_generate(name: str):  # type: ignore[no-untyped-def]
    """Provisioning runs after render, so the secret must already exist —
    a missing one means the render/provision contract broke."""
    def _gen() -> str:
        raise ApplyError(
            f"secret {name!r} missing from the install's secret store — "
            "re-render the install (the renderer generates it)"
        )
    return _gen


# ────────────────────────────────────────────────────────────────────
# Misc
# ────────────────────────────────────────────────────────────────────


def _count_services(tree: FileTree) -> int:
    """Count services in the rendered docker-compose.yaml."""
    compose = tree.files.get(Path("docker-compose.yaml"))
    if compose is None:
        return 0
    import yaml as _yaml

    try:
        data = _yaml.safe_load(compose.content)
    except _yaml.YAMLError:
        return 0
    if not isinstance(data, dict):
        return 0
    services = data.get("services")
    if not isinstance(services, dict):
        return 0
    return len(services)


# ════════════════════════════════════════════════════════════════════
# K8s apply
# ════════════════════════════════════════════════════════════════════


def apply_k8s(
    *,
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
    tree: FileTree,
    install_dir: Path,
    services_scope: list[str] | None = None,
) -> ApplyResult:
    """Materialize the tree and run `kubectl apply`.

    No k8s apply prunes a volume claim: PersistentVolumeClaim is off the full
    apply's prune allowlist, so a render that dropped a workload never deletes
    the claim it declared or the data behind it. After a whole-tree apply the
    claims the render no longer names are printed, each with the
    `kubectl delete pvc <name> -n <ns>` command that removes it. A claim
    leaves by that command or by `nuke --remove-data`, which deletes the
    namespace and the volumes bound to its claims.

    Honors `deployment.spec.apply` — wait and timeout. Wait uses
    `kubectl rollout status` per Deployment/StatefulSet. Post-install
    hooks run via `kubectl exec` against a pod selected by the
    component's `app.kubernetes.io/name` label.

    `services_scope` (a list) narrows the apply for single-service
    mutations like an app tag roll; an empty list is a config-only
    mutation (group-map, app-namespace), which applies the shared files
    and the front door alone and waits only for the front door. The full
    tree is
    still rendered and written to disk — the on-disk state stays
    truthful — but kubectl applies only the shared cross-cutting files
    (secrets, configmaps, ingress, network policies; no-ops when
    unchanged) plus the named services' own manifests, and NEVER
    `--prune`. kubectl's incremental apply is not a scope: a full-tree
    apply recreates any unrelated manifest that drifted from live
    (renderer churn between invocations) — a one-app tag roll once
    bounced mongodb this way and flashed every Mongo-backed service
    unhealthy — and prune against a partial apply set would delete
    everything not in it. Rollout wait and post-install hooks narrow to
    the scoped services. Resource DELETION happens only via the full
    apply's prune, so verbs that remove resources must pass None. Two
    exceptions: volume claims, which no apply deletes, and a scoped
    service's workload of the other kind, which the scoped apply deletes
    when the service's storage flips its kind.

    The install dir follows the spec the CLI keeps. A failure the deployer
    counts as no change (``ApplyError.mutated`` False: the TLS pre-flight,
    or an apply step kubectl reports landed no object), an interrupt or an
    unexpected exception keeps the previous spec, so the previous render is
    put back: the dir is what an operator inspects and may apply by hand
    (`kubectl apply -R -f <install dir>`), and must not hold what the spec
    refused. A failure that moved the cluster keeps the new render, which
    matches the spec the CLI then persists.

    Counted as no change is not the same as the cluster being untouched: the
    TLS pre-flight can create the namespace and the TLS Secret and still raise
    with the flag unset. What the flag decides is which spec the CLI keeps,
    and with it which render the install dir ends up holding.
    """
    if not shutil.which("kubectl"):
        raise ApplyError("kubectl not on PATH")

    install_dir = Path(install_dir)
    previous = _snapshot_k8s_render(install_dir, tree)
    try:
        return _apply_k8s(
            deployment=deployment, components=components, apps=apps, tree=tree,
            install_dir=install_dir, services_scope=services_scope,
        )
    except BaseException as e:
        if not (isinstance(e, ApplyError) and e.mutated):
            _restore_render(install_dir, previous)
        raise


def _snapshot_k8s_render(root: Path, tree: FileTree) -> dict[Path, tuple[bytes, int] | None]:
    """_snapshot_render, widened to every file _clean_rendered_tree deletes:
    the k8s apply removes the whole previous render before it writes the new
    one, so a file only the previous render had must come back too."""
    snapshot = _snapshot_render(root, tree)
    if not root.is_dir():
        return snapshot
    owned = [p for p in root.glob("*.yaml") if p.is_file()]
    for name in ("services", "infrastructure"):
        sub = root / name
        if sub.is_dir():
            owned.extend(p for p in sub.rglob("*") if p.is_file())
    for path in owned:
        rel = path.relative_to(root)
        if rel not in snapshot:
            snapshot[rel] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
    return snapshot


def _apply_k8s(
    *,
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
    tree: FileTree,
    install_dir: Path,
    services_scope: list[str] | None = None,
) -> ApplyResult:
    """The k8s apply itself (see apply_k8s)."""
    k8s = deployment.spec.platform.k8s
    if k8s is None:
        raise ApplyError("k8s target requires platform.k8s")
    ns = k8s.namespace

    install_dir = Path(install_dir)
    _clean_rendered_tree(install_dir)
    tree.write(install_dir)

    # CASE-247: tls=self-signed pre-flight — generate cert + Secret if
    # missing, before the Ingress lands and tries to bind to it.
    if deployment.spec.network.tls == "self-signed":
        from wip_deploy.config_gen.ingress import app_origin_hosts

        _ensure_self_signed_tls_secret(
            ns=ns,
            secret_name=k8s.tls_secret_name,
            hostname=deployment.spec.network.hostname,
            extra_names=app_origin_hosts(deployment),
        )

    # A failure of the apply step itself is judged by what kubectl reports it
    # changed (see _KubectlApplies): a refused object — over quota, holding an
    # immutable field, rejected by an admission webhook — changes nothing, and
    # the CLI must keep the previous spec then. Everything after the apply step
    # is post-mutation (CASE-455); it is stamped so the CLI persists the
    # applied spec.
    if services_scope is not None:
        _kubectl_apply_scoped(install_dir, ns, services_scope)
    else:
        _kubectl_apply_tree(install_dir, ns)
    try:
        if services_scope is not None:
            # Narrow the wait / hooks / summary to the scoped services.
            # Filtering the component and app lists here composes through
            # _expected_workloads, _run_post_install_k8s, and
            # _skipped_post_install_labels without signature changes.
            scoped_names = set(services_scope)
            components = [
                c for c in components if c.metadata.name in scoped_names
            ]
            apps = [a for a in apps if a.metadata.name in scoped_names]
            up_count = len(_expected_workloads(components, apps, deployment))
        else:
            # Read the live claims after the apply: it created the namespace a
            # first install had not made yet, and it deleted no claim.
            _report_kept_claims(ns, _claims_left_out(ns, tree))
            up_count = _count_k8s_workloads(tree)

        healthy = True
        not_rolled_out: list[str] = []
        post_install_skipped: list[str] = []
        if deployment.spec.apply.wait:
            not_rolled_out = _wait_k8s_rollout(
                install_dir=install_dir,
                ns=ns,
                components=components,
                apps=apps,
                deployment=deployment,
            )
            healthy = not not_rolled_out

        if deployment.spec.apply.wait and not healthy:
            # Each entry says why in its own words — a kubectl timeout, a
            # refusal, or a workload the budget never reached — so the
            # header claims no time window a refusal never waited out.
            raise ApplyError("rollout did not complete: " + "; ".join(not_rolled_out))

        # Post-install hooks declare `after: healthy`; only run them once a
        # pod is confirmed Running; --no-wait (health never established) skips
        # them — selecting a pod
        # with `--field-selector=status.phase=Running` milliseconds after
        # apply yields empty items and the install dies on the jsonpath. This
        # is the CASE-426 race. The skip is surfaced via post_install_skipped.
        if deployment.spec.apply.wait and healthy:
            _run_post_install_k8s(ns, components, apps, deployment)
            garage_pod = (
                _pod_for_component(ns, "garage")
                if garage_component(deployment, components) is not None
                else None
            )
            if garage_pod is not None:
                _provision_garage_if_active(
                    deployment, components,
                    exec_prefix=[
                        *kubectl(), "exec", "-i", "-n", ns, garage_pod, "--",
                    ],
                    cwd=None,
                )
        else:
            post_install_skipped = _skipped_post_install_labels(
                components, apps, deployment
            )
    except ApplyError as e:
        e.mutated = True
        raise

    return ApplyResult(
        install_dir=install_dir,
        services_up=up_count,
        healthy=healthy,
        post_install_skipped=post_install_skipped,
        health_checked=deployment.spec.apply.wait,
    )


# ────────────────────────────────────────────────────────────────────
# kubectl apply
# ────────────────────────────────────────────────────────────────────


_PRUNE_ALLOWLIST = (
    "core/v1/Secret",
    "core/v1/ConfigMap",
    "core/v1/Service",
    "apps/v1/Deployment",
    "apps/v1/StatefulSet",
    "networking.k8s.io/v1/Ingress",
    "networking.k8s.io/v1/NetworkPolicy",
    # PersistentVolumeClaim is deliberately absent, for every verb: a claim
    # holds the install's data, and whether the bytes survive a prune of it is
    # the storage class's reclaim policy, not the operator's choice. A claim
    # leaves by `kubectl delete pvc` — which every whole-tree apply prints for
    # each claim the render no longer names — or by `nuke --remove-data`.
)


def _clean_rendered_tree(install_dir: Path) -> None:
    """Delete prior render outputs so orphans don't get re-applied.

    Scope: top-level `*.yaml` files and the `services/` + `infrastructure/`
    subdirs — exactly what the k8s renderer writes. Deliberately avoids
    touching anything else (notably a `secrets/` backend directory that
    may share the install_dir).
    """
    if not install_dir.exists():
        return
    for yaml_file in install_dir.glob("*.yaml"):
        yaml_file.unlink()
    for name in ("services", "infrastructure"):
        sub = install_dir / name
        if sub.is_dir():
            shutil.rmtree(sub)


def _kubectl_apply_scoped(
    install_dir: Path, ns: str, services: list[str]
) -> None:
    """Apply the shared cross-cutting files plus the named services'
    manifests — one file at a time, no recursion, NO `--prune`.

    Prune semantics work against the whole apply set; against a partial
    set kubectl would delete every live resource not in it, so a scoped
    apply must never carry the flag. The shared files are included
    because a single-service mutation can legitimately change them
    (adding an app extends the ingress routes and configmaps, adds its
    key to the key file and its namespaces to the reservations); when
    unchanged they are no-ops under kubectl's incremental apply. Other
    services' workload manifests are deliberately NOT applied — that
    exclusion is the scope.

    Every top-level manifest is shared: the renderer puts workloads under
    services/ and infrastructure/, and only cross-cutting files at the
    top. They are found, not listed, so a file the renderer adds later is
    applied too; a fixed list once left the key file behind, and every
    app added on k8s ran with a key no service knew.

    The front door (wip-caddy) is shared too, though it is a workload under
    services/: every app's route lives in its Caddyfile ConfigMap, so adding
    or changing an app changes it. Its Deployment carries the Caddyfile's
    hash, so an unchanged file is a no-op and a changed one rolls the pod.

    A named service's workload kind follows its storage (StatefulSet with,
    Deployment without), so a manifest change can flip it. After applying a
    named service, the workload of the other kind under the same name is
    deleted (`--ignore-not-found`). The delete does not wait for the new
    workload to be ready, so the service may briefly have no ready pod, as on a
    full apply that prunes it. That one named object is what the full
    apply's prune would remove; without the delete both workloads run
    behind the service's Service. Its volume claims stay, as on every apply.
    """
    applies = _KubectlApplies()
    namespace_yaml = install_dir / "namespace.yaml"
    if namespace_yaml.exists():
        applies.run(["apply", "-f", str(namespace_yaml)])

    for shared in sorted(install_dir.glob("*.yaml")):
        if shared.name != "namespace.yaml":
            applies.run(["apply", "-n", ns, "-f", str(shared)])

    front_door = install_dir / "services" / f"{PUBLIC_CADDY_NAME}.yaml"
    if front_door.exists() and PUBLIC_CADDY_NAME not in services:
        applies.run(["apply", "-n", ns, "-f", str(front_door)])

    for svc in services:
        candidates = (
            install_dir / "services" / f"{svc}.yaml",
            install_dir / "infrastructure" / f"{svc}.yaml",
        )
        path = next((p for p in candidates if p.exists()), None)
        if path is None:
            raise ApplyError(
                f"scoped apply: no rendered manifest for {svc!r} "
                f"(looked in services/ and infrastructure/)",
                mutated=applies.changed,
            )
        applies.run(["apply", "-n", ns, "-f", str(path)])
        replaced = _replaced_workload(path)
        if replaced is not None:
            kind, name = replaced
            applies.run(["delete", kind, name, "-n", ns, "--ignore-not-found"])


_OTHER_WORKLOAD_KIND = {"Deployment": "statefulset", "StatefulSet": "deployment"}


def _replaced_workload(manifest: Path) -> tuple[str, str] | None:
    """The (kind, name) of the workload a rendered service manifest replaces:
    the other workload kind under its workload's name, or None when the
    manifest holds no Deployment or StatefulSet."""
    for doc in yaml.safe_load_all(manifest.read_text()):
        if not isinstance(doc, dict):
            continue
        other = _OTHER_WORKLOAD_KIND.get(str(doc.get("kind")))
        name = (doc.get("metadata") or {}).get("name")
        if other and name:
            return other, str(name)
    return None


def _rendered_claims(tree: FileTree) -> set[str]:
    """Names of the PersistentVolumeClaims the render emits."""
    names: set[str] = set()
    for rel, entry in tree.files.items():
        if not str(rel).endswith(".yaml"):
            continue
        try:
            docs = list(yaml.safe_load_all(entry.content))
        except yaml.YAMLError:
            continue
        for doc in docs:
            if isinstance(doc, dict) and doc.get("kind") == "PersistentVolumeClaim":
                name = (doc.get("metadata") or {}).get("name")
                if name:
                    names.add(str(name))
    return names


def _claims_left_out(ns: str, tree: FileTree) -> list[str] | None:
    """This install's live volume claims the render no longer names — a workload
    left the install and its volume stayed; None when the cluster could not be
    asked."""
    listing = subprocess.run(
        [*kubectl(), "get", "pvc", "-n", ns,
         "--selector=app.kubernetes.io/part-of=wip",
         "-o", "jsonpath={.items[*].metadata.name}"],
        capture_output=True, text=True,
    )
    if listing.returncode != 0:
        return None
    rendered = _rendered_claims(tree)
    return sorted(n for n in listing.stdout.split() if n not in rendered)


def _report_kept_claims(ns: str, kept: list[str] | None) -> None:
    """Name the volume claims a whole-tree apply left behind, with the command
    that deletes each."""
    if kept is None:
        print(
            f"  note: the volume claims in namespace {ns!r} could not be listed, "
            "so this apply cannot name the ones the install no longer uses. No "
            f"apply deletes a claim: list them with `kubectl get pvc -n {ns}`.",
            file=sys.stderr,
        )
        return
    for name in kept:
        print(
            f"  kept volume claim {name!r} (and its data): the install no longer "
            f"uses it. Delete it with `kubectl delete pvc {name} -n {ns}` once "
            "the data is not needed.",
            file=sys.stderr,
        )


def _kubectl_apply_tree(install_dir: Path, ns: str) -> None:
    """Apply the rendered tree with prune.

    Namespace applied first without prune (cluster-scoped — pruning could
    delete a peer namespace sharing the same label). Then the full tree
    applied with `--prune --selector=app.kubernetes.io/part-of=wip` scoped
    to an explicit allowlist of kinds. The second apply re-targets the
    namespace too (no-op update), but prune ignores it because Namespace
    is not in the allowlist. Volume claims are not in it either, so no
    apply deletes a volume.
    """
    applies = _KubectlApplies()
    namespace_yaml = install_dir / "namespace.yaml"
    if namespace_yaml.exists():
        applies.run(["apply", "-f", str(namespace_yaml)])

    args = [
        "apply",
        "-n", ns,
        "-R", "-f", str(install_dir),
        "--prune",
        "--selector=app.kubernetes.io/part-of=wip",
    ]
    for kind in _PRUNE_ALLOWLIST:
        args.extend(["--prune-allowlist", kind])
    applies.run(args)


def _kubectl_run(args: list[str]) -> subprocess.CompletedProcess[str]:
    """Shell out to kubectl and raise ApplyError on non-zero exit.

    The error is marked mutated when kubectl's own output says it changed an
    object before it failed (see _kubectl_changed)."""
    try:
        return subprocess.run(
            [*kubectl(), *args],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        raise ApplyError(
            f"kubectl {' '.join(args)} failed (exit {e.returncode}): {stderr}",
            mutated=_kubectl_changed(e.stdout),
        ) from e


# The verbs `kubectl apply` and `kubectl delete` print after an object they
# changed; an object apply left alone is "unchanged".
_KUBECTL_CHANGE = re.compile(r"\s(created|configured|pruned|deleted|serverside-applied)(\s|$)")


def _kubectl_changed(stdout: str | None) -> bool:
    """Whether `kubectl apply` or `kubectl delete` output names an object it
    created, changed, pruned or deleted."""
    return any(_KUBECTL_CHANGE.search(line) for line in (stdout or "").splitlines())


class _KubectlApplies:
    """The `kubectl apply` calls of one apply step, and whether any of them
    changed the cluster. A failing call is marked mutated when it, or a call
    before it in the step, changed an object: a step that failed having
    changed nothing (an unreachable API server, a refused object) leaves the
    cluster as the previous spec describes it."""

    def __init__(self) -> None:
        self.changed = False

    def run(self, args: list[str]) -> None:
        try:
            result = _kubectl_run(args)
        except ApplyError as e:
            e.mutated = e.mutated or self.changed
            raise
        self.changed = self.changed or _kubectl_changed(result.stdout)


# ────────────────────────────────────────────────────────────────────
# Self-signed TLS (CASE-247)
# ────────────────────────────────────────────────────────────────────


def _ensure_self_signed_tls_secret(
    *, ns: str, secret_name: str, hostname: str, extra_names: tuple[str, ...] = (),
) -> None:
    """Idempotently ensure a kubernetes.io/tls Secret exists in `ns`.

    First run: creates the namespace if missing, generates a CN=hostname
    self-signed cert (RSA-4096, 1y validity), creates the Secret.
    Re-run: an existing Secret is kept only when its certificate's SAN
    covers the hostname and every app origin; otherwise (a mismatch, or a
    cert it cannot read) it refuses with ApplyError and says to delete the
    Secret (`kubectl delete secret <name> -n <ns>`) and re-apply.

    Required for tls=self-signed (auto-applied for --target k8s when
    --tls is unspecified or 'internal'). See CASE-247.
    """
    if not shutil.which("openssl"):
        raise ApplyError(
            "openssl not on PATH; required for tls=self-signed cert "
            "generation. Either install openssl or pass --tls external "
            "and pre-create the TLS Secret yourself."
        )

    _ensure_namespace(ns)

    existing = subprocess.run(
        [*kubectl(), "get", "secret", secret_name, "-n", ns],
        capture_output=True, text=True,
    )
    if existing.returncode == 0:
        # CASE-473: the Secret exists, but CASE-247 used to no-op here
        # without checking the cert. A stale SAN (left from a prior
        # --hostname, or a wip-tls reused across a rename) was then served
        # silently and surfaced as a late browser TLS error instead of an
        # actionable pre-flight stop. Verify SAN coverage before trusting it.
        _verify_tls_secret_san(ns=ns, secret_name=secret_name, hostname=hostname)
        for name in extra_names:
            # An app origin's name ("*.<hostname>"): a sample under it must
            # be covered too, or every app origin would fail its handshake.
            _verify_tls_secret_san(
                ns=ns, secret_name=secret_name,
                hostname=name.replace("*", "app", 1) if name.startswith("*.") else name,
            )
        return  # Secret present and SAN covers hostname; idempotent re-install.

    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        crt_path = Path(tmp) / "tls.crt"
        key_path = Path(tmp) / "tls.key"
        try:
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:4096",
                    "-sha256", "-days", "365", "-nodes",
                    "-keyout", str(key_path), "-out", str(crt_path),
                    "-subj", f"/CN={hostname}",
                    "-addext",
                    "subjectAltName=" + ",".join(f"DNS:{n}" for n in (hostname, *extra_names)),
                ],
                check=True, capture_output=True, text=True,
            )
        except subprocess.CalledProcessError as e:
            stderr = (e.stderr or "").strip()
            raise ApplyError(
                f"openssl failed to generate self-signed cert for "
                f"hostname={hostname!r}: {stderr}"
            ) from e

        try:
            subprocess.run(
                [
                    *kubectl(), "create", "secret", "tls", secret_name,
                    "--cert", str(crt_path), "--key", str(key_path),
                    "-n", ns,
                ],
                check=True, capture_output=True, text=True,
            )
        except subprocess.CalledProcessError as e:
            stderr = (e.stderr or "").strip()
            raise ApplyError(
                f"kubectl create secret tls {secret_name} -n {ns} failed "
                f"(exit {e.returncode}): {stderr}"
            ) from e


def _verify_tls_secret_san(
    *, ns: str, secret_name: str, hostname: str,
) -> None:
    """Fail loud if an existing TLS Secret's cert SAN doesn't cover hostname.

    CASE-473: `_ensure_self_signed_tls_secret` used to no-op the moment a
    Secret with the right name existed, never checking the certificate
    actually matched `network.hostname`. A stale `wip-tls` (left from a
    prior `--hostname`, or reused across a rename) was then served with a
    SAN mismatch — surfacing as a late browser TLS error instead of an
    actionable pre-flight stop. This reads the cert from the Secret and
    verifies `hostname` is among its DNS SANs (wildcard-aware). `openssl`
    is already confirmed on PATH by the caller.
    """
    pem = subprocess.run(
        [*kubectl(), "get", "secret", secret_name, "-n", ns,
         "-o", r"jsonpath={.data.tls\.crt}"],
        capture_output=True, text=True,
    )
    cert_b64 = (pem.stdout or "").strip()
    if pem.returncode != 0 or not cert_b64:
        raise ApplyError(
            f"TLS Secret {secret_name!r} in namespace {ns!r} exists but its "
            f"tls.crt could not be read for SAN verification "
            f"(kubectl exit {pem.returncode}): {(pem.stderr or '').strip()}. "
            f"Delete it and re-install to re-mint: "
            f"kubectl delete secret {secret_name} -n {ns}"
        )
    try:
        # binascii.Error subclasses ValueError, so this covers both.
        cert_pem = base64.b64decode(cert_b64, validate=True)
    except ValueError as e:
        raise ApplyError(
            f"TLS Secret {secret_name!r} in namespace {ns!r} has a tls.crt "
            f"that is not valid base64 ({e}). Delete it and re-install to "
            f"re-mint: kubectl delete secret {secret_name} -n {ns}"
        ) from e

    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        crt_path = Path(tmp) / "existing.crt"
        crt_path.write_bytes(cert_pem)
        # `-text`, not `-ext subjectAltName`: macOS ships LibreSSL as
        # /usr/bin/openssl, which has no `-ext`; the failed call read as "no
        # SANs" and refused every k8s apply from such a machine.
        san_proc = subprocess.run(
            ["openssl", "x509", "-in", str(crt_path), "-noout", "-text"],
            capture_output=True, text=True,
        )
    sans = _parse_dns_sans(san_proc.stdout if san_proc.returncode == 0 else "")
    if not _hostname_in_sans(hostname, sans):
        listed = ", ".join(sorted(sans)) if sans else "(none)"
        raise ApplyError(
            f"TLS Secret {secret_name!r} in namespace {ns!r} exists but its "
            f"certificate SAN [{listed}] does not cover hostname "
            f"{hostname!r}. Serving it would cause a browser TLS error. "
            f"If this is a self-signed cert you want wip-deploy to manage, "
            f"delete it and re-install to re-mint:\n"
            f"  kubectl delete secret {secret_name} -n {ns}\n"
            f"If it is operator/CA-managed, re-issue it with a SAN covering "
            f"{hostname!r}."
        )


def _parse_dns_sans(openssl_text: str) -> set[str]:
    """Extract DNS SAN entries from `openssl x509 -noout -text` output.

    OpenSSL and LibreSSL print the extension the same way:
        X509v3 Subject Alternative Name:
            DNS:kb.internal, DNS:*.internal, IP Address:10.0.0.1
    Only the line after that header is read, so a `DNS:` elsewhere in the
    text (name constraints, for instance) never counts. Only DNS entries are
    returned (IP SANs are not hostname-matched here).
    """
    lines = openssl_text.splitlines()
    for i, line in enumerate(lines):
        if "X509v3 Subject Alternative Name" in line and i + 1 < len(lines):
            return {m.lower() for m in re.findall(r"DNS:([^,\s]+)", lines[i + 1])}
    return set()


def _hostname_in_sans(hostname: str, sans: set[str]) -> bool:
    """True if `hostname` is covered by any DNS SAN, with single-label
    wildcard matching (`*.internal` covers `kb.internal`, not `a.b.internal`
    or `internal`)."""
    host = hostname.lower()
    for san in sans:
        if san == host:
            return True
        if san.startswith("*."):
            suffix = san[1:]  # ".internal"
            if host.endswith(suffix) and host.count(".") == san.count("."):
                return True
    return False


def _ensure_namespace(ns: str) -> None:
    """Create the namespace if missing. Idempotent."""
    result = subprocess.run(
        [*kubectl(), "create", "namespace", ns],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        return
    if "already exists" in (result.stderr or ""):
        return
    raise ApplyError(
        f"kubectl create namespace {ns} failed "
        f"(exit {result.returncode}): {(result.stderr or '').strip()}"
    )


# ────────────────────────────────────────────────────────────────────
# Rollout wait
# ────────────────────────────────────────────────────────────────────


def _wait_k8s_rollout(
    *,
    install_dir: Path,
    ns: str,
    components: list[Component],
    apps: list[App],
    deployment: Deployment,
) -> list[str]:
    """Poll every active workload via `kubectl rollout status`.

    Returns what did not roll out (empty when every workload did), one
    "<kind>/<name>: <why>" entry each, the why in kubectl's own words — a
    refused kubectl (RBAC, a kind or workload that does not exist) is not
    reported as a timeout. A workload that fails does not end the wait: the
    rest are still asked. Respects `spec.apply.timeout_seconds` as a
    *total* budget across all workloads, not per-workload; workloads the
    budget never reached are listed as such.
    """
    workloads = _expected_workloads(components, apps, deployment)
    budget = deployment.spec.apply.timeout_seconds
    deadline = time.time() + budget
    failed: list[str] = []
    for i, (kind, name) in enumerate(workloads):
        # Rounded up: truncating gave the first workload of a 1 s budget 0 s,
        # so it was never asked.
        remaining = math.ceil(deadline - time.time())
        if remaining <= 0:
            return failed + [
                f"{k.lower()}/{n}: not checked, the wait's {budget} s were spent"
                for k, n in workloads[i:]
            ]
        try:
            subprocess.run(
                [
                    *kubectl(), "rollout", "status",
                    "-n", ns,
                    f"{kind.lower()}/{name}",
                    f"--timeout={remaining}s",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            why = (e.stderr or e.stdout or "").strip().splitlines()
            failed.append(
                f"{kind.lower()}/{name}: {why[-1] if why else f'exit {e.returncode}'}"
            )
    return failed


def _expected_workloads(
    components: list[Component], apps: list[App], deployment: Deployment
) -> list[tuple[str, str]]:
    """List of `(kind, name)` pairs for every active workload.

    Kind is StatefulSet when the component has storage, else Deployment
    — matches the rendering logic in `renderers/k8s.py`. On k8s it also
    lists wip-caddy, the front door the renderer adds. A scoped apply lists
    it too: it applies wip-caddy (every app's route is in its Caddyfile), so
    a one-app verb is done only once a changed front door has rolled.
    """
    out: list[tuple[str, str]] = []
    enabled_app_names = {a.name for a in deployment.spec.apps if a.enabled}

    for c in components:
        if not is_component_active(c, deployment):
            continue
        kind = "StatefulSet" if c.spec.storage else "Deployment"
        out.append((kind, f"wip-{c.metadata.name}"))

    for a in apps:
        if a.metadata.name not in enabled_app_names:
            continue
        kind = "StatefulSet" if a.spec.storage else "Deployment"
        out.append((kind, f"wip-{a.metadata.name}"))

    # The front door on k8s, rendered by the renderer rather than from a
    # manifest: every request goes through it, so an install is not up
    # until it is.
    if deployment.spec.target == "k8s":
        out.append(("Deployment", "wip-caddy"))

    return out


# ────────────────────────────────────────────────────────────────────
# Post-install hooks (k8s)
# ────────────────────────────────────────────────────────────────────


def _run_post_install_k8s(
    ns: str,
    components: list[Component],
    apps: list[App],
    deployment: Deployment,
) -> None:
    """Run every active component's post-install hooks inside a running
    pod via `kubectl exec`. Pod is selected by the
    `app.kubernetes.io/name` label."""
    for owner_name, hooks in _post_install_owners(components, apps, deployment):
        pod = _pod_for_component(ns, owner_name)
        for hook in hooks:
            _run_hook(
                [*kubectl(), "exec", "-n", ns, pod, "--", "sh", "-c", hook.run],
                cwd=None, label=f"{hook.name!r} on {owner_name!r}",
                timeout_seconds=deployment.spec.apply.timeout_seconds,
            )


def _pod_for_component(ns: str, component_name: str) -> str:
    """Return the name of a Running pod for the given component.

    Selects via the `app.kubernetes.io/name=<component>` label set by
    the k8s renderer. Raises ApplyError if no running pod is found."""
    try:
        result = subprocess.run(
            [
                *kubectl(), "get", "pod",
                "-n", ns,
                "-l", f"app.kubernetes.io/name={component_name}",
                "--field-selector=status.phase=Running",
                "-o", "jsonpath={.items[0].metadata.name}",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        raise ApplyError(
            f"could not find pod for component {component_name!r} in ns "
            f"{ns!r}: {stderr}"
        ) from e

    pod = result.stdout.strip()
    if not pod:
        raise ApplyError(
            f"no running pod found for component {component_name!r} in ns {ns!r}"
        )
    return pod


# ────────────────────────────────────────────────────────────────────
# K8s misc
# ────────────────────────────────────────────────────────────────────


def _count_k8s_workloads(tree: FileTree) -> int:
    """Count Deployments + StatefulSets in the rendered tree.

    Used only for the summary line in the CLI — a rough proxy for "how
    many services did we bring up". Ignores Namespaces/Secrets/etc.
    """
    import yaml as _yaml

    count = 0
    for rel, entry in tree.files.items():
        if rel.name in ("namespace.yaml", "secrets.yaml", "configmaps.yaml", "ingress.yaml"):
            continue
        try:
            for doc in _yaml.safe_load_all(entry.content):
                if isinstance(doc, dict) and doc.get("kind") in ("Deployment", "StatefulSet"):
                    count += 1
        except _yaml.YAMLError:
            continue
    return count


# ────────────────────────────────────────────────────────────────────
# Live secret fingerprints (k8s)
# ────────────────────────────────────────────────────────────────────


class LiveSecretReadUnavailable(RuntimeError):
    """The cluster could not be asked whether the Secret exists.

    Distinct from "the Secret is not there". A caller that treats the two alike
    lets an unreachable API server, a missing RBAC grant or a malformed payload
    read as an install with no live Secret, and the secret-drift guard then
    compares against the host record alone — reporting the install in step with
    a cluster nobody actually looked at.
    """


def read_live_secrets(ns: str) -> dict[str, str] | None:
    """The values of the live `wip-secrets` Secret; None when the namespace
    simply holds no such Secret yet.

    Raises `LiveSecretReadUnavailable` when the answer is unknown — kubectl
    absent, the API server unreachable or refusing, the payload undecodable —
    because "nothing recorded" and "could not look" call for different
    decisions downstream.

    Callers keep only what they need: the drift check reduces them to
    fingerprints at once, `secrets pull` writes them to the store.
    """
    if not shutil.which("kubectl"):
        raise LiveSecretReadUnavailable("kubectl is not on PATH")
    proc = subprocess.run(
        [*kubectl(), "get", "secret", "wip-secrets", "-n", ns, "-o", "json"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip() or f"kubectl exited {proc.returncode}"
        if _is_not_found(detail):
            return None
        raise LiveSecretReadUnavailable(
            f"kubectl could not read secret wip-secrets in namespace {ns!r}: {detail}"
        )
    try:
        data = json.loads(proc.stdout).get("data") or {}
        return {k: base64.b64decode(v).decode() for k, v in data.items()}
    except (ValueError, UnicodeDecodeError) as e:
        raise LiveSecretReadUnavailable(
            f"the live wip-secrets payload in namespace {ns!r} could not be "
            f"decoded: {e}"
        ) from e


def remove_live_secret_value(ns: str, name: str) -> bool:
    """Remove one value from the live `wip-secrets` Secret. Returns whether
    it was there to remove.

    An apply cannot do this itself: the Secret is rendered as stringData,
    and a value the render no longer names stays in the live object. Only
    `name` is removed (a JSON patch on that one key), never the Secret or
    any other value. Raises `LiveSecretReadUnavailable` when the cluster
    could not be read or refused the patch.
    """
    live = read_live_secrets(ns)
    if live is None or name not in live:
        return False
    pointer = "/data/" + name.replace("~", "~0").replace("/", "~1")
    proc = subprocess.run(
        [*kubectl(), "patch", "secret", "wip-secrets", "-n", ns, "--type=json",
         "-p", json.dumps([{"op": "remove", "path": pointer}])],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip() or f"kubectl exited {proc.returncode}"
        raise LiveSecretReadUnavailable(
            f"kubectl could not remove {name} from secret wip-secrets in "
            f"namespace {ns!r}: {detail}"
        )
    return True


def _is_not_found(kubectl_stderr: str) -> bool:
    """Whether kubectl's failure is the API server saying "no such object".

    Matched on the server's marker, not the exit code and not the bare words.
    The exit code cannot separate the cases — kubectl exits 1 for a refusal, an
    unreachable server and a missing object alike — and a genuine miss reads
    `Error from server (NotFound): ...`, confirmed against the live cluster,
    where an absent namespace answers exactly that.

    "not found" on its own is not the server talking. A kubeconfig whose exec
    credential plugin is missing (EKS, AKS, kubelogin) ends with

        Unable to connect to the server: getting credentials: exec:
        executable <plugin> not found

    which never reached the API server: that is "could not ask", and it must
    raise LiveSecretReadUnavailable like the other unaskable cases. Reading it
    as absence lets the drift check run against the host record alone — the
    exact failure this function exists to prevent.
    """
    return "(NotFound)" in kubectl_stderr


# ────────────────────────────────────────────────────────────────────
# Out-of-scope configuration changes
# ────────────────────────────────────────────────────────────────────


def _workload_definitions(files: dict[Path, str], target: str) -> dict[str, str]:
    """Service name -> its rendered definition, canonicalised, read from
    rendered files.

    compose and dev: the service's block in docker-compose.yaml. k8s: the
    pod template of the workload in services/<name>.yaml or
    infrastructure/<name>.yaml — what a rollout restarts on. Either includes
    the config-hash label or annotation, which carries what the definition
    cannot: the values of the secrets the service reads (config_hash).
    """
    out: dict[str, str] = {}
    if target == "k8s":
        for path, content in files.items():
            if path.parent.name not in ("services", "infrastructure"):
                continue
            for doc in yaml.safe_load_all(content):
                if not isinstance(doc, dict) or doc.get("kind") not in (
                    "Deployment", "StatefulSet",
                ):
                    continue
                template = (doc.get("spec") or {}).get("template") or {}
                out[path.stem] = json.dumps(template, sort_keys=True, default=str)
        return out
    compose = files.get(Path("docker-compose.yaml"))
    if compose is None:
        return out
    services = (yaml.safe_load(compose) or {}).get("services") or {}
    for name, block in services.items():
        out[name] = json.dumps(block, sort_keys=True, default=str)
    return out


def changed_outside_scope(
    tree: FileTree, install_dir: Path, target: str, scope: list[str],
) -> list[str]:
    """Services outside `scope` whose configuration this render changes.

    Compares each workload's rendered definition in the previous render,
    still on disk, with the new tree: env (literal values and secret
    references), image, ports, mounts, and the config hash that stands for
    the secret values and mounted files it reads. A scoped apply that
    skipped them would leave them running the old configuration (a switched
    API key, a secret, the router's routes, MongoDB's user set) until
    something else restarts them.

    A service new to this render (an upgrade brought a new component, or a
    module was added) is named too: a scoped apply creates only the services
    it names (`up <svcs>` on compose, the named manifests on k8s), so it
    would never come up. With no previous render on disk nothing is named;
    that is a first apply, not a scoped change.
    """
    new = _workload_definitions(
        {p: e.content for p, e in tree.files.items()}, target,
    )
    old_files: dict[Path, str] = {}
    for path in tree.files:
        on_disk = Path(install_dir) / path
        if on_disk.is_file():
            old_files[path] = on_disk.read_text()
    old = _workload_definitions(old_files, target)
    if not old:
        return []
    in_scope = set(scope)
    return sorted(
        name for name, h in new.items()
        if name not in in_scope and (name not in old or old[name] != h)
    )
