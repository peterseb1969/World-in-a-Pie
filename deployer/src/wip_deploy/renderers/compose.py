"""Compose renderer — produces `docker-compose.yaml` + `.env` + `config/`.

Turns the declarative spec + component manifests + resolved env +
secrets into a compose file that `podman-compose up -d` (or
`docker compose up -d`) can directly consume.

Output tree (the main files; `render_compose` is the full list):
    docker-compose.yaml
    .env
    config/caddy/Caddyfile     (always: the front door)
    config/router/Caddyfile    (when the router is active)
    config/dex/config.yaml     (when Dex is active)
    config/nats/nats.conf      (when NATS is active)
    config/garage/garage.toml  (when Garage is active)
    config/mongodb/entrypoint.sh, and the key, reservation and attach-policy
    JSON files the Registry and the app edge read

Design decisions:
  - Literals go inline in compose `environment:`; secret refs go via
    `${VAR}` interpolation from `.env`. Both .env and compose are
    written to the install dir with 0600/0644 respectively. `.env` is
    the interpolation source only — no service gets it as `env_file`,
    so a container sees just the secrets its manifest declares.
  - Each component with storage gets a named volume
    `wip-<component>-<storage>` (the engine prefixes it with the compose
    project, which the render pins to the install name).
  - Config files bound read-only from the install dir.
  - A service's `command:` is its manifest's, when it pins one; otherwise
    the image's own CMD runs, except for Dex, whose `dex serve` command and
    config path the renderer supplies (`_command_for`).
  - Never `depends_on`. Ordering is not the start path's job: every service
    retries its own real dependencies (Mongo/Postgres via init_beanie_with_retry
    and asyncpg pool retries, NATS via nats-py's reconnect plus retry_async,
    cross-service HTTP through background tasks), so containers come up in
    parallel — which cuts cold-boot time and matches k8s. A manifest's
    `depends_on` is declarative documentation about what a service needs, not
    an emit instruction.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from wip_deploy.config_gen import (
    ResolvedEnv,
    SecretRef,
    generate_caddy_config,
    make_spec_context,
    resolve_all_env,
)
from wip_deploy.config_gen.api_keys import (
    API_KEYS_CONTAINER_DIR,
    API_KEYS_RENDER_DIR,
    API_KEYS_RENDER_PATH,
    FEDERATED_GROUPS_RENDER_PATH,
    KEY_FILE_CONTAINER_DIR,
    KEY_FILE_RENDER_DIR,
    LEGACY_API_KEYS_RENDER_PATH,
    declares_api_keys_file,
    generate_api_keys_json,
    mounts_auth_config_dir,
)
from wip_deploy.config_gen.attach_policy import ATTACH_POLICY_RENDER_PATH, attach_policy_json
from wip_deploy.config_gen.caddy import PUBLIC_CADDY_IMAGE
from wip_deploy.config_gen.config_hash import CONFIG_HASH_KEY, config_hash
from wip_deploy.config_gen.env import (
    Literal,
)
from wip_deploy.config_gen.garage import garage_component, render_garage_toml
from wip_deploy.config_gen.images import image_ref as _image_ref
from wip_deploy.config_gen.mongodb import (
    ENTRYPOINT_CONTAINER_PATH as MONGO_ENTRYPOINT_CONTAINER_PATH,
)
from wip_deploy.config_gen.mongodb import (
    ENTRYPOINT_RENDER_PATH as MONGO_ENTRYPOINT_RENDER_PATH,
)
from wip_deploy.config_gen.mongodb import (
    MONGODB_COMPONENT,
    mongodb_config_hash,
    render_mongodb_entrypoint,
)
from wip_deploy.config_gen.namespaces import (
    RESERVATIONS_RENDER_PATH,
    namespace_reservations_json,
)
from wip_deploy.config_gen.nats import (
    NATS_COMPONENT,
    NATS_CONFIG_CONTAINER_PATH,
    NATS_CONFIG_RENDER_PATH,
    nats_config_hash,
    render_nats_conf,
)
from wip_deploy.config_gen.router import generate_router_config
from wip_deploy.config_gen.secret_files import (
    compose_binds,
    declared_secret_file_paths,
    file_only_secrets,
    rendered_secret_files,
)
from wip_deploy.config_gen.spec_context import federated_groups_policy
from wip_deploy.naming import (
    compose_project_name,
    container_name,
    network_block,
    service_networks,
)
from wip_deploy.renderers.base import FileTree
from wip_deploy.renderers.compose_caddy import render_caddyfile
from wip_deploy.renderers.compose_dex import (
    DEX_COMPONENT,
    dex_config_hash,
    render_dex_conf,
)
from wip_deploy.renderers.router_caddy import render_router_caddyfile
from wip_deploy.renderers.upstreams import check_caddy_upstreams
from wip_deploy.secrets_backend import ResolvedSecrets
from wip_deploy.spec import Deployment
from wip_deploy.spec.activation import is_component_active
from wip_deploy.spec.app import App
from wip_deploy.spec.component import Component

# ────────────────────────────────────────────────────────────────────
# Main entry point
# ────────────────────────────────────────────────────────────────────


def conditional_config_paths() -> tuple[str, ...]:
    """The config files compose and dev render only while their component is
    active. A render that leaves one out marks it obsolete, so a component
    switched off does not leave its file — Garage's and Dex's carry secrets —
    in the install directory."""
    return (
        "config/dex/config.yaml",
        "config/garage/garage.toml",
        MONGO_ENTRYPOINT_RENDER_PATH,
        NATS_CONFIG_RENDER_PATH,
        "config/router/Caddyfile",
    )


def mark_unrendered_obsolete(tree: FileTree) -> None:
    """Add every conditional config file this render did not write to
    `tree.obsolete`."""
    tree.obsolete.update(Path(p) for p in conditional_config_paths())


def render_compose(
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
    secrets: ResolvedSecrets,
) -> FileTree:
    """Render the complete compose deployment to an in-memory FileTree."""
    if deployment.spec.target != "compose":
        raise ValueError(
            f"render_compose requires target=compose, got {deployment.spec.target!r}"
        )

    ctx = make_spec_context(deployment, components, apps)
    # Passing the set of collected secret names enables activation-skip
    # of optional `from_secret` refs whose secret wasn't generated — for
    # example, an optional object-store credential when the store itself is
    # inactive. Without this, the render would emit `${VAR}` which
    # compose then interpolates to empty string.
    resolved_env = resolve_all_env(
        deployment, components, apps, ctx,
        collected_secrets=set(secrets.values.keys()),
    )

    tree = FileTree()

    # Operator secrets taken as files (secret_files.py): rendered below, and
    # left out of `.env` when no container reads them as an env value.
    secret_files = rendered_secret_files(
        [*components, *apps],
        {name: set(env.merged()) for name, env in resolved_env.items()},
        secrets.values,
    )
    dotenv_omit = file_only_secrets(secret_files, {
        v.name for env in resolved_env.values() for v in env.merged().values()
        if isinstance(v, SecretRef)
    })

    # docker-compose.yaml
    tree.add(
        "docker-compose.yaml",
        _render_compose_yaml(deployment, components, apps, resolved_env, secrets),
    )

    # .env (secrets + any interpolation the compose file refers to)
    tree.add(
        ".env",
        _render_dotenv(secrets, dotenv_omit),
        mode=0o600,
    )

    # Caddyfile — always emitted for compose (Caddy is the ingress)
    caddy_cfg = generate_caddy_config(deployment, components, apps)
    tree.add("config/caddy/Caddyfile", render_caddyfile(caddy_cfg))

    # Dex config — only when Dex is active
    dex_conf = render_dex_conf(deployment, components, apps, secrets)
    if dex_conf is not None:
        tree.add("config/dex/config.yaml", dex_conf)

    # Garage config — only when Garage is active. Carries the rpc secret
    # and admin token, so 0600 (same posture as .env).
    if garage_component(deployment, components) is not None:
        tree.add(
            "config/garage/garage.toml",
            render_garage_toml(secrets),
            mode=0o600,
        )

    # MongoDB start script — holds no secrets (passwords are env references).
    mongo_entrypoint = render_mongodb_entrypoint(deployment, components, apps)
    if mongo_entrypoint is not None:
        tree.add(MONGO_ENTRYPOINT_RENDER_PATH, mongo_entrypoint)

    # NATS config — only when NATS is active. Holds no secrets (passwords
    # are env references), so the default 0644.
    nats_conf = render_nats_conf(deployment, components, apps)
    if nats_conf is not None:
        tree.add(NATS_CONFIG_RENDER_PATH, nats_conf)

    # Config-file API keys (the spec's plus the canary), mounted into components whose
    # manifest declares WIP_AUTH_API_KEYS_FILE. It carries plaintext, but
    # registry and mcp-server read it as a non-root user, so it is 0644
    # inside the 0700 install directory (see FileEntry).
    tree.add(API_KEYS_RENDER_PATH, generate_api_keys_json(deployment, secrets, apps), atomic=True)
    # Operator secrets taken as files, for the containers that declare them;
    # a declared file no container mounts any more is removed.
    tree.obsolete.update(Path(p) for p in declared_secret_file_paths([*components, *apps]))
    for path, content in secret_files.items():
        tree.add(path, content, atomic=True)
    tree.obsolete.add(Path(LEGACY_API_KEYS_RENDER_PATH))
    tree.add(FEDERATED_GROUPS_RENDER_PATH, federated_groups_policy(deployment), atomic=True)
    tree.add(RESERVATIONS_RENDER_PATH, namespace_reservations_json(deployment, apps), atomic=True)
    tree.add(ATTACH_POLICY_RENDER_PATH, attach_policy_json(deployment, components, apps), atomic=True)

    # wip-router Caddyfile — emitted whenever the router component is
    # active (it's infrastructure, so effectively always).
    router_active = any(
        c.metadata.name == "router" and is_component_active(c, deployment)
        for c in components
    )
    if router_active:
        router_cfg = generate_router_config(deployment, components, apps)
        tree.add(
            "config/router/Caddyfile",
            render_router_caddyfile(router_cfg),
        )

    mark_unrendered_obsolete(tree)
    check_caddy_upstreams(tree)
    return tree


# ────────────────────────────────────────────────────────────────────
# docker-compose.yaml
# ────────────────────────────────────────────────────────────────────


def _render_compose_yaml(
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
    resolved_env: dict[str, ResolvedEnv],
    secrets: ResolvedSecrets,
) -> str:
    services: dict[str, Any] = {}
    volumes: dict[str, Any] = {}

    enabled_app_names = {a.name for a in deployment.spec.apps if a.enabled}

    for c in components:
        if not is_component_active(c, deployment):
            continue
        services[c.metadata.name] = _service_block(
            c,
            deployment,
            resolved_env[c.metadata.name],
            is_app=False,
            workload_hash=_workload_hash(
                c, deployment, components, apps, resolved_env, secrets
            ),
        )
        _collect_volumes(c, volumes)

    for a in apps:
        if a.metadata.name not in enabled_app_names:
            continue
        services[a.metadata.name] = _service_block(
            a,
            deployment,
            resolved_env[a.metadata.name],
            is_app=True,
            workload_hash=config_hash(
                a, deployment, resolved_env[a.metadata.name], secrets
            ),
        )
        _collect_volumes(a, volumes)

    # Always emit the caddy service when OIDC is on or apps/components
    # have routes — which is basically every deployment.
    services["caddy"] = _caddy_service_block(deployment)

    top: dict[str, Any] = {
        "name": compose_project_name(deployment.metadata.name),
        "services": services,
        "networks": network_block(deployment.metadata.name),
    }
    if volumes:
        top["volumes"] = volumes

    rendered: str = yaml.safe_dump(top, sort_keys=False, default_flow_style=False)
    return rendered


def _workload_hash(
    c: Component,
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
    resolved_env: dict[str, ResolvedEnv],
    secrets: ResolvedSecrets,
) -> str | None:
    """The config-hash label value for component `c`. NATS, MongoDB and Dex
    are storage components (no config_hash), but their bind-mounted config
    must still recreate them when it changes, so they carry the config's
    hash."""
    if c.metadata.name == NATS_COMPONENT:
        conf = render_nats_conf(deployment, components, apps)
        return nats_config_hash(conf) if conf is not None else None
    if c.metadata.name == MONGODB_COMPONENT:
        script = render_mongodb_entrypoint(deployment, components, apps)
        return mongodb_config_hash(script) if script is not None else None
    if c.metadata.name == DEX_COMPONENT:
        dex_conf = render_dex_conf(deployment, components, apps, secrets)
        return dex_config_hash(dex_conf) if dex_conf is not None else None
    return config_hash(c, deployment, resolved_env[c.metadata.name], secrets)


def _service_block(
    owner: Component | App,
    deployment: Deployment,
    env: ResolvedEnv,
    *,
    is_app: bool,
    workload_hash: str | None = None,
) -> dict[str, Any]:
    block: dict[str, Any] = {
        "container_name": container_name(deployment.metadata.name, owner.metadata.name),
        "image": _image_ref(owner, deployment),
    }
    # `compose up -d` recreates only services whose definition changed; the
    # label makes a changed secret or bind-mounted key file such a change
    # (config_hash). The Caddy proxies are reloaded by the apply instead.
    if workload_hash is not None:
        block["labels"] = {CONFIG_HASH_KEY: workload_hash}

    # Build context, if applicable (local-build mode: no registry set).
    build = _build_block(owner, deployment)
    if build is not None:
        block["build"] = build

    if owner.spec.ports:
        # Infrastructure and internal services expose no host ports; only
        # Caddy maps to the host (handled separately in _caddy_service_block).
        pass

    environment = _environment_block(env)
    if environment:
        block["environment"] = environment

    # No `env_file:` — compose interpolates `${VAR}` from the project's .env
    # on its own (apply passes --env-file .env), while `env_file` would also
    # inject EVERY install secret into the container. A service gets only the
    # secrets its manifest declares, the same set k8s gives it.

    command = _command_for(owner)
    if command:
        # Compose `command:` only overrides CMD (not ENTRYPOINT), so a full
        # argv like [/nats-server, -js, -m, "8222"] would be executed as
        # `<ENTRYPOINT> /nats-server -js -m 8222` and fail (NATS logs
        # "unrecognized command: /nats-server"). Split into entrypoint + args
        # so the full argv replaces the image's ENTRYPOINT, matching k8s
        # `command:` semantics exactly.
        block["entrypoint"] = [command[0]]
        block["command"] = command[1:]

    volumes = _volumes_for(owner)
    if mounts_auth_config_dir(owner):
        volumes.append(f"./{API_KEYS_RENDER_DIR}:{API_KEYS_CONTAINER_DIR}:ro")
    # The key file's own directory, for the manifests that read it (the
    # Registry): no other container holds the plaintext.
    if declares_api_keys_file(owner):
        volumes.append(f"./{KEY_FILE_RENDER_DIR}:{KEY_FILE_CONTAINER_DIR}:ro")
    volumes.extend(compose_binds(owner, set(env.merged())))
    if volumes:
        block["volumes"] = volumes

    block["networks"] = service_networks(owner.metadata.name)
    block["restart"] = "unless-stopped"

    hc = _healthcheck_block(owner)
    if hc is not None:
        block["healthcheck"] = hc
    if needs_init(owner):
        block["init"] = True

    return block


def needs_init(owner: Component | App) -> bool:
    """Whether the service runs under an init that reaps orphaned processes.

    A command healthcheck runs under `timeout` (see _healthcheck_block).
    busybox's `timeout` runs the command in the parent and its watchdog in a
    forked child; when the command exits, the watchdog is re-parented to the
    container's PID 1. A service that is PID 1 itself (caddy, nats-server)
    never waits on it, so every check run left a zombie, until the VM's
    task limit refused every fork. podman's init (catatonit, `--init`) is
    PID 1 instead and reaps them. Which `timeout` an image ships is not
    known at render time, so every command check gets the init.
    """
    hc = owner.spec.healthcheck
    return hc is not None and hc.command is not None


def _caddy_service_block(deployment: Deployment) -> dict[str, Any]:
    """Caddy is implicit — every compose deployment gets it as the
    single host-exposed ingress."""
    net = deployment.spec.network
    return {
        "container_name": container_name(deployment.metadata.name, "caddy"),
        "image": PUBLIC_CADDY_IMAGE,
        "ports": [f"{net.https_port}:{net.https_port}"],
        "volumes": [
            "./config/caddy/Caddyfile:/etc/caddy/Caddyfile:ro",
            "wip-caddy-data:/data",
            "wip-caddy-config:/config",
        ],
        "networks": service_networks("caddy"),
        "restart": "unless-stopped",
    }


# ────────────────────────────────────────────────────────────────────
# Per-field builders
# ────────────────────────────────────────────────────────────────────


def _build_block(
    owner: Component | App, deployment: Deployment
) -> dict[str, Any] | None:
    """Emit a `build:` block when local build is intended.

    In v2 initial, compose local-build is deliberately unsupported. The
    recommended flows are:

      - Registry-pull: pass `--registry <host>` pointing at a host with
        pre-built images; `spec.images.registry` is set and the bare
        image name is prefixed.
      - Dev loop: use the dev renderer (dev_simple) which handles
        source mounts + incremental build natively.

    When neither is in play (no registry, no dev), we emit no build:
    block. Users must `podman build` / `podman load` the images before
    `install` runs. This keeps the compose renderer small; complex
    build-context resolution lives only in the dev renderer.
    """
    return None


def _environment_block(env: ResolvedEnv) -> dict[str, str]:
    """Flatten resolved env to a name → string mapping.

    Literals go inline. SecretRef values reference `${VAR}` which is
    supplied by the .env file written alongside.
    """
    out: dict[str, str] = {}
    for name, value in env.merged().items():
        if isinstance(value, Literal):
            out[name] = value.value
        elif isinstance(value, SecretRef):
            out[name] = f"${{{_secret_to_env_var(value.name)}}}"
        else:  # pragma: no cover — exhaustive via types
            raise AssertionError(f"unknown EnvValue: {value!r}")
    return out


def _command_for(owner: Component | App) -> list[str] | None:
    """Resolve the container command.

    Priority:
      1. Explicit `spec.command` in the manifest — highest authority.
         Every Python-service component manifest specifies its own
         uvicorn invocation; mcp-server pins `python -m wip_mcp --http`;
         apps rely on the image's default CMD.
      2. An image-specific override for Dex — its upstream image needs
         a custom CMD that isn't naturally a manifest concern (the
         config-file path).
      3. None — use the image's default CMD.

    This is deliberately thin. The old uvicorn heuristic
    (`uvicorn {name}.main:app`) was removed because (a) the module name
    doesn't always equal the component name (mcp-server → wip_mcp), and
    (b) a renderer should not guess entry points.
    """
    if owner.spec.command is not None:
        return list(owner.spec.command)

    # Apps always use their image CMD.
    if isinstance(owner, App):
        return None

    name = owner.metadata.name

    # One image-level convention that lives here for pragmatic reasons:
    # Dex's config path.
    if name == "dex":
        return ["dex", "serve", "/etc/dex/config.yaml"]
    # Everything else relies on the image's default CMD.
    return None


def _volumes_for(owner: Component | App) -> list[str]:
    volumes: list[str] = []

    # Named volumes from storage declarations.
    for storage in owner.spec.storage:
        volume_name = f"wip-{owner.metadata.name}-{storage.name}"
        volumes.append(f"{volume_name}:{storage.mount_path}")

    # Config-file bind mounts for known components. This is a known
    # special-case pattern; generalizing via `config_files` on the
    # Component spec is a follow-up (see intent-audit memo).
    if owner.metadata.name == "dex":
        volumes.append("./config/dex/config.yaml:/etc/dex/config.yaml:ro")
    elif owner.metadata.name == "garage":
        volumes.append("./config/garage/garage.toml:/etc/garage.toml:ro")
    elif owner.metadata.name == NATS_COMPONENT:
        volumes.append(f"./{NATS_CONFIG_RENDER_PATH}:{NATS_CONFIG_CONTAINER_PATH}:ro")
    elif owner.metadata.name == MONGODB_COMPONENT:
        volumes.append(f"./{MONGO_ENTRYPOINT_RENDER_PATH}:{MONGO_ENTRYPOINT_CONTAINER_PATH}:ro")
    elif owner.metadata.name == "router":
        volumes.append("./config/router/Caddyfile:/etc/caddy/Caddyfile:ro")

    return volumes


def _collect_volumes(owner: Component | App, volumes: dict[str, Any]) -> None:
    """Register top-level named volumes for this component's storage."""
    for storage in owner.spec.storage:
        volumes[f"wip-{owner.metadata.name}-{storage.name}"] = {}

    # Caddy's data/config volumes (always present).
    volumes["wip-caddy-data"] = {}
    volumes["wip-caddy-config"] = {}


def _healthcheck_block(owner: Component | App) -> dict[str, Any] | None:
    """Emit a compose healthcheck block.

    Uses CMD-SHELL form rather than CMD. podman-compose flattens CMD
    arrays through a shell anyway, breaking commands whose arguments
    contain shell metacharacters (e.g. `db.runCommand('ping').ok`).
    CMD-SHELL + shlex.join keeps everything quoted correctly regardless.

    A `command` check runs under `timeout <timeout_seconds>`, as the HTTP
    probe bounds itself: compose's `timeout` field only marks a run
    unhealthy and does not stop it, so an unbounded check against a service
    that hangs would leave one more process every interval. Every image that
    declares a command check carries `timeout` (coreutils or busybox). The
    bound is not the whole story: busybox's `timeout` leaves its watchdog to
    the container's PID 1, and a service that is PID 1 itself never reaps it,
    so it is `needs_init`, not this wrapper, that keeps one check run from
    leaving one process behind.
    """
    import shlex as _shlex

    hc = owner.spec.healthcheck
    if hc is None:
        return None

    if hc.command is not None:
        shell_cmd = _shlex.join(["timeout", str(hc.timeout_seconds), *hc.command])
    else:
        port = _resolve_check_port(owner, hc.port)
        assert hc.endpoint is not None  # enforced by HealthcheckSpec validator
        url = f"http://localhost:{port}{hc.endpoint}"
        shell_cmd = _http_probe_cmd(hc.probe, url, hc.timeout_seconds)

    return {
        "test": ["CMD-SHELL", shell_cmd],
        "interval": f"{hc.interval_seconds}s",
        "timeout": f"{hc.timeout_seconds}s",
        "retries": hc.retries,
        "start_period": f"{hc.start_period_seconds}s",
    }


def _http_probe_cmd(probe: str, url: str, timeout_seconds: int) -> str:
    """Build the shell-embedded HTTP probe for a healthcheck.

    `auto` emits a chained `curl || wget` so the same manifest works
    against images that ship either tool (v1.1.x app images ship wget
    only; most WIP service images ship curl). `-f` / `-q -O -` make
    the probe silent and exit non-zero on non-2xx.

    The probe bounds its own run time with `timeout_seconds`. The compose
    `timeout` field only marks a run unhealthy; it does not stop the probe
    process. Against a service that accepts connections but never answers,
    an unbounded curl stays alive and one more is started every interval,
    so the container fills with hung probes.
    """
    import shlex as _shlex

    q = _shlex.quote(url)
    t = int(timeout_seconds)
    if probe == "curl":
        return f"curl -fsS --max-time {t} {q}"
    if probe == "wget":
        return f"wget -qO- -T {t} {q}"
    # auto: prefer curl, fall back to wget — works on any image that has
    # either. Images with neither simply shouldn't declare an HTTP check.
    return (
        f"sh -c 'command -v curl >/dev/null 2>&1 && curl -fsS --max-time {t} {q}"
        f" || wget -qO- -T {t} {q}'"
    )


def _resolve_check_port(owner: Component | App, explicit: str | None) -> int:
    by_name = {p.name: p for p in owner.spec.ports}
    if explicit is not None:
        if explicit not in by_name:
            raise ValueError(
                f"{owner.metadata.name}: healthcheck.port={explicit!r} "
                f"not declared in ports"
            )
        return by_name[explicit].container_port
    if "http" in by_name:
        return by_name["http"].container_port
    if owner.spec.ports:
        return owner.spec.ports[0].container_port
    raise ValueError(
        f"{owner.metadata.name} has an HTTP healthcheck but no ports declared"
    )


# ────────────────────────────────────────────────────────────────────
# .env
# ────────────────────────────────────────────────────────────────────


def _render_dotenv(secrets: ResolvedSecrets, omit: set[str] | None = None) -> str:
    """Emit a key=value file. Each secret appears as
    `<UPPER_SNAKE_CASE>=<value>` so compose's `${VAR}` interpolation
    finds it. `omit` names secrets no `${VAR}` refers to (those delivered
    only as files), which are left out."""
    lines = [
        "# Generated by wip-deploy — do not edit. Regenerate via `wip-deploy install`.",
        "# Secrets have mode 0600. Keep this file out of version control.",
        "",
    ]
    for name in sorted(set(secrets.values) - (omit or set())):
        lines.append(f"{_secret_to_env_var(name)}={secrets.values[name]}")
    return "\n".join(lines) + "\n"


def _secret_to_env_var(name: str) -> str:
    """Translate a secret name into a shell env var name."""
    return name.upper().replace("-", "_")
