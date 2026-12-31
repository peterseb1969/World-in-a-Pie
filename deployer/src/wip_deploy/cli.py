"""wip-deploy CLI entrypoint: every verb (`wip-deploy --help` lists them).

There is no `upgrade` verb by design: re-applying a changed spec is
`redeploy` (docs/design/wip-deploy-v2.md).
"""

from __future__ import annotations

import contextlib
import functools
import json
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, NamedTuple

import typer
import yaml
from pydantic import ValidationError

from wip_deploy import __version__, recover_state
from wip_deploy import runtime as container_runtime
from wip_deploy.apply import (
    ApplyError,
    ApplyResult,
    LiveSecretReadUnavailable,
    apply_compose,
    apply_k8s,
    changed_outside_scope,
    read_live_secrets,
    remove_live_secret_value,
)
from wip_deploy.build import (
    DEFAULT_INGRESS_CLASS,
    DEFAULT_INGRESS_CONTROLLER,
    DEFAULT_STORAGE_CLASS,
    BuildInputs,
    build_deployment,
)
from wip_deploy.config_gen.api_keys import (
    DuplicateKeyName,
    app_api_key,
    app_key_secrets,
    effective_api_keys,
    provisioned_api_keys,
    shared_api_key_values,
)
from wip_deploy.config_gen.dex import dex_password_secret
from wip_deploy.config_gen.spec_context import make_spec_context
from wip_deploy.discovery import Discovery, discover, find_repo_root
from wip_deploy.export_ca import (
    TRUST_INSTRUCTIONS,
    ExportCAError,
    export_caddy_internal_ca,
)
from wip_deploy.kube import kubectl
from wip_deploy.module_help import modules_line, with_modules
from wip_deploy.naming import container_name
from wip_deploy.nuke import (
    STATE_FILENAMES,
    NukeError,
    NukeReport,
    nuke_install_dir,
    nuke_purge_all,
    purge_all_secrets,
    state_copy_paths,
)
from wip_deploy.presets import PRESETS
from wip_deploy.recover_state import RENDER_STAMP, render_stamp_text
from wip_deploy.renderers import (
    FileTree,
    render_compose,
    render_dev_simple,
    render_k8s,
)
from wip_deploy.secrets import (
    OperatorSecretMissing,
    SecretDrift,
    bcrypt_secret_name,
    collect_required_secrets,
    ensure_secrets,
    is_bcrypt_hash,
    operator_secret_readers,
    secret_digest,
)
from wip_deploy.secrets_backend import FileSecretBackend, ResolvedSecrets
from wip_deploy.spec import Deployment
from wip_deploy.spec.activation import is_component_active
from wip_deploy.spec.app import App
from wip_deploy.spec.component import Component, NamespaceAccess, NamespaceSettings
from wip_deploy.spec.deployment import (
    ADMIN_GROUP,
    APP_EDGE_MODULE,
    AddedNamespace,
    AppRef,
    AuthSpec,
    DevPlatform,
    DexConnector,
    DexUser,
    GroupMapping,
    K8sCluster,
    Runtime,
    SpecAPIKey,
    email_key,
    username_key,
)
from wip_deploy.spec.validators import validate_all
from wip_deploy.tls_trust import Untrusted, anchor_from_cluster

app = typer.Typer(
    help="WIP declarative deployer (v2).",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
    epilog=(
        "Try 'wip-deploy examples' for common workflows. "
        "Run 'wip-deploy COMMAND --help' for command-specific options."
    ),
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"wip-deploy {__version__}")
        raise typer.Exit()


def _echo_skipped_post_install(result: ApplyResult) -> None:
    """Surface post-install hooks skipped because health was not established
    (--no-wait). Skipping is correct —
    the hooks declare `after: healthy` — but it leaves setup incomplete (e.g.
    bucket / namespace bootstrap), so it must be visible, not silent. Re-run a
    waited `wip-deploy install` to complete them (CASE-426)."""
    if not result.post_install_skipped:
        return
    typer.echo(
        typer.style(
            "⚠ Skipped post-install hooks (health not established; "
            "re-run without --no-wait to complete setup):",
            fg=typer.colors.YELLOW,
        )
    )
    for label in result.post_install_skipped:
        typer.echo(f"    - {label}")


@app.callback()
def _root(
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            help="Show version and exit",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = None,
) -> None:
    pass


# ────────────────────────────────────────────────────────────────────
# Shared option factories (keep verb signatures tight)
# ────────────────────────────────────────────────────────────────────


# Typer Option factories — no defaults inside Option (Annotated-style usage).
# Defaults live in the function signature. Each returns a fresh Option so it
# can be reused across commands without click's "Name defined twice" error.


def _preset_help() -> str:
    """Each preset with the optional modules it turns on, read from the
    preset definitions so the help cannot drift from them."""
    parts = []
    for name in sorted(PRESETS):
        mods = PRESETS[name].get("modules", {}).get("optional", [])
        parts.append(f"{name} ({', '.join(mods) if mods else 'no optional modules'})")
    return "Preset name, with the optional modules it turns on: " + "; ".join(parts) + "."


def _option(*param_decls: str, **kwargs: Any) -> typer.models.OptionInfo:
    """``typer.Option(...)`` as the ``OptionInfo`` it returns. typer types it
    as ``Any`` so a call can stand as a parameter's default; the shared option
    factories below return it, and are typed by what it is."""
    option: typer.models.OptionInfo = typer.Option(*param_decls, **kwargs)
    return option


def _preset_opt() -> typer.models.OptionInfo:
    return _option(
        "--preset", "-p",
        help=_preset_help(),
    )


def _target_opt() -> typer.models.OptionInfo:
    return _option("--target", "-t", help="Deployment target: compose | k8s | dev.")


def _runtime_opt() -> typer.models.OptionInfo:
    return _option(
        "--runtime",
        help=(
            "Container runtime for the compose/dev path: podman (default) or "
            "docker (Docker with the compose v2 plugin). Recorded with the "
            "install; every later verb drives the recorded runtime. Refused "
            "with --target k8s, which drives the cluster, not a local runtime."
        ),
    )


def _variant_opt() -> typer.models.OptionInfo:
    return _option(
        "--variant",
        help=(
            "Security posture: dev | prod. 'prod' injects WIP_VARIANT=prod, "
            "arming the services' production-safety guards (refuse to start "
            "on known-default secrets). Explicit operator intent — never "
            "derived from --target. Persists in the install's state; "
            "redeploy/rebuild keep it."
        ),
    )


def _log_level_opt() -> typer.models.OptionInfo:
    return _option(
        "--log-level",
        help=(
            "Log level for the backend services: DEBUG | INFO | WARNING | "
            "ERROR | CRITICAL. Injects WIP_LOG_LEVEL into the seven services "
            "that configure logging through wip-auth (registry, def-store, "
            "template-store, document-store, reporting-sync, ingest-gateway, "
            "auth-gateway). Unset leaves each service at its own default "
            "(INFO; DEBUG where its debug setting is on). Persists in the "
            "install's state; redeploy/rebuild keep it."
        ),
    )


def _api_key_opt() -> typer.models.OptionInfo:
    return _option(
        "--api-key",
        help=(
            "Spec-declared API key as a JSON object (repeatable). "
            'Example: \'{"name": "web-yac", "namespaces": ["library", "kb"], '
            '"grants": {"kb": "write"}}\'. The plaintext is generated into '
            "the install's secret backend (<name>-api-key) on first apply "
            "and rendered into wip-auth's config-file key mechanism, so "
            "the key + its grants survive MongoDB rebuilds. Persists in "
            "the install's state; redeploy/rebuild keep it."
        ),
    )


def _api_keys_file_opt() -> typer.models.OptionInfo:
    return _option(
        "--api-keys-file",
        help=(
            "Path to a YAML or JSON file declaring spec API keys as a list "
            "under a top-level `keys:` (or a bare list) — each entry "
            "{name, namespaces, grants, owner?, groups?}. A human-friendly "
            "alternative to repeating --api-key JSON; the file entries and "
            "any --api-key values merge. Reviewable, diffable deployer input "
            "rather than shell history."
        ),
    )


def _parse_api_key_options(
    values: list[str] | None, file_path: str | None = None
) -> list[dict[str, Any]]:
    """Merge --api-keys-file (if any) with each --api-key JSON value into a
    list of key dicts. Loud, clean error on malformed input or on a key that
    fails SpecAPIKey validation (e.g. grants outside the read scope)."""
    parsed: list[dict[str, Any]] = []

    if file_path:
        try:
            text = Path(file_path).read_text()
        except OSError as exc:
            typer.echo(f"error: --api-keys-file unreadable: {exc}", err=True)
            raise typer.Exit(1) from exc
        try:
            doc = yaml.safe_load(text)  # YAML is a JSON superset
        except yaml.YAMLError as exc:
            typer.echo(
                f"error: --api-keys-file is not valid YAML/JSON: {exc}", err=True
            )
            raise typer.Exit(1) from exc
        keys = doc.get("keys") if isinstance(doc, dict) else doc
        if not isinstance(keys, list):
            typer.echo(
                "error: --api-keys-file must have a top-level `keys:` list "
                "(or be a bare list of key mappings)",
                err=True,
            )
            raise typer.Exit(1)
        for entry in keys:
            if not isinstance(entry, dict):
                typer.echo(
                    f"error: --api-keys-file entry must be a mapping, got: "
                    f"{entry!r}",
                    err=True,
                )
                raise typer.Exit(1)
            parsed.append(entry)

    for raw in values or []:
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            typer.echo(f"error: --api-key is not valid JSON: {exc}", err=True)
            raise typer.Exit(1) from exc
        if not isinstance(obj, dict):
            typer.echo(
                f"error: --api-key must be a JSON object, got: {raw!r}",
                err=True,
            )
            raise typer.Exit(1)
        parsed.append(obj)

    # Validate each up front so grants-outside-namespaces (and other spec
    # rules) surface as a one-line error here, not a pydantic traceback deep
    # in build. Construction is discarded; the dicts flow on unchanged.
    for entry in parsed:
        try:
            SpecAPIKey(**entry)
        except Exception as exc:
            name = entry.get("name", "?") if isinstance(entry, dict) else "?"
            typer.echo(f"error: invalid api key {name!r}: {exc}", err=True)
            raise typer.Exit(1) from exc

    return parsed


def _hostname_opt() -> typer.models.OptionInfo:
    return _option(
        "--hostname",
        help=(
            "External hostname as seen by browsers. Defaults to "
            "'wip.localhost' when --target dev (every *.localhost resolves to this "
            "machine, and apps get origins under it). `install` "
            "requires it for compose and k8s; validate, show-spec and render "
            "preview with 'wip.local'."
        ),
    )


def _discover_or_exit(root: Path) -> Discovery:
    """Discover the manifests under `root`, or stop naming the cause.

    Every verb that builds or renders a spec goes through here, so a wrong
    root fails the same way everywhere. Zero components AND zero apps is
    never a real WIP checkout: `find_repo_root` falls back to any `.git`, so
    run from another repository it "succeeds" with that repository, and
    without this check validation reports every preset module as an
    unknown component (known: []) — errors that point at the wrong layer.
    """
    discovery = discover(root)
    if not discovery.ok:
        typer.echo("manifest discovery errors:", err=True)
        for err in discovery.errors:
            typer.echo(f"  - {err}", err=True)
        raise typer.Exit(1)
    if not discovery.components and not discovery.apps:
        typer.echo(
            f"error: discovery found no components/apps under {root} — "
            "this is not a World-in-a-Pie checkout. Run from the WIP "
            "repo root, pass --repo-root <path> (or set WIP_REPO_ROOT), "
            "or re-run `wip-deploy install` to stamp the checkout into "
            "the deployer-state.",
            err=True,
        )
        raise typer.Exit(1)
    return discovery


def _resolve_hostname(hostname: str | None, target: str) -> str:
    """Resolve --hostname's default based on target.

    - target=dev defaults to 'wip.localhost': browser-reachable on the
      same machine with no /etc/hosts entry (every *.localhost resolves
      to it), and dotted, so each app gets its origin <app>.wip.localhost.
    - target=compose|k8s defaults to 'wip.local', for the preview verbs
      (validate, show-spec, render) only; `install` refuses to run
      without an explicit --hostname there.

    An explicit --hostname always overrides.
    """
    if hostname is not None:
        return hostname
    if target == "dev":
        return "wip.localhost"
    return "wip.local"


def _tls_opt() -> typer.models.OptionInfo:
    return _option(
        "--tls",
        help=(
            "TLS mode: internal | letsencrypt | external | self-signed. "
            "Default 'internal' is auto-upgraded to 'self-signed' for "
            "--target k8s (deployer generates a cert + Secret pre-install)."
        ),
    )


def _https_port_opt() -> typer.models.OptionInfo:
    return _option("--https-port", help="External HTTPS port (compose).")


def _data_dir_opt() -> typer.models.OptionInfo:
    return _option(
        "--data-dir",
        help=(
            "Not implemented, and refused: no target renders this path. Compose "
            "storage is named volumes — <install>_wip-<component>-<storage>, "
            "under the container engine's volume path. To put one on another "
            "filesystem, create the volume before installing "
            "(docs/deploy/podman/README.md, host prep)."
        ),
    )


def _namespace_opt() -> typer.models.OptionInfo:
    return _option(
        "--namespace",
        help=(
            "K8s namespace. Defaults to 'wip'. Bidirectional with --name "
            "on --target k8s: passing --namespace X (without --name) "
            "auto-derives --name X (install dir → ~/.wip-deploy/X/); "
            "on compose/dev the name stays 'default'. Passing --name X "
            "(without --namespace) for --target k8s auto-derives the "
            "namespace to X. Pass both explicitly to use different values "
            "(e.g., --name prod-instance --namespace prod). (CASE-365)"
        ),
    )


def _storage_class_opt() -> typer.models.OptionInfo:
    return _option("--storage-class", help="K8s StorageClass for PVCs.")


def _ingress_class_opt() -> typer.models.OptionInfo:
    return _option("--ingress-class", help="K8s IngressClass name.")


def _ingress_controller_opt() -> typer.models.OptionInfo:
    return _option(
        "--ingress-controller",
        help="K8s ingress controller in front of the install: nginx (ingress-nginx) "
        "or traefik. It terminates TLS and hands every request to wip-caddy.",
    )


def _ingress_namespace_opt() -> typer.models.OptionInfo:
    return _option(
        "--ingress-namespace",
        help="Namespace the ingress controller runs in (for the NetworkPolicy). "
        "Default: ingress for nginx (MicroK8s), kube-system for traefik (k3s).",
    )


def _cluster_cidr_opt() -> typer.models.OptionInfo:
    return _option(
        "--cluster-cidr",
        help="K8s: one of the cluster's own ranges, as pods=CIDR, services=CIDR or "
        "nodes=CIDR (repeatable). The app edge may not reach them; give the cluster's "
        "own node addresses, not a LAN it shares with other machines.",
    )


def _tls_secret_opt() -> typer.models.OptionInfo:
    return _option("--tls-secret-name", help="K8s TLS Secret name.")


def _dev_mode_opt() -> typer.models.OptionInfo:
    return _option(
        "--dev-mode",
        help="Dev mode: simple (compose + source mounts + --reload). The only mode.",
    )


def _registry_opt() -> typer.models.OptionInfo:
    return _option("--registry", help="Image registry (e.g., ghcr.io/you).")


_TAG_HELP_CORE = (
    "Deployment-wide image tag. Every WIP-built platform image renders at "
    "this tag, overriding component manifest pins. Fully-qualified infra "
    "images (mongo, postgres, dex…) keep their own pins; use --image-tag to "
    "override one of those explicitly. "
)


def _tag_opt(*, redeploy: bool = False) -> typer.models.OptionInfo:
    """`--tag`, as the verb applies it: `redeploy` rolls an existing install
    and moves no app; the verbs that build a spec render each app at its
    manifest pin, and only an app without one at --tag."""
    if redeploy:
        apps = (
            "It moves no app: each enabled app the new tag would move is "
            "pinned to the image it runs now. Move an app with --image-tag "
            "APP=TAG in the same call, or with app-deploy."
        )
    else:
        apps = (
            "An app keeps the tag its manifest pins (apps are tagged in their "
            "own repos); only an app without a pin renders at --tag. Unset → "
            "manifest pins apply, then 'latest'."
        )
    return _option("--tag", help=_TAG_HELP_CORE + apps)


def _image_tag_opt() -> typer.models.OptionInfo:
    return _option(
        "--image-tag",
        help=(
            "Per-service image-tag override. Format: NAME=TAG, where "
            "NAME is a component or app name. Repeatable. Highest "
            "precedence — beats both --tag and manifest pins. The "
            "hotfix path: --tag 20260610a --image-tag registry=20260611-fix. "
            "CASE-438."
        ),
    )


def _parse_image_tags_or_exit(raw: list[str]) -> dict[str, str]:
    """CLI-facing wrapper around `_parse_image_tags` that reports parse
    errors via typer and exits 2 on failure."""
    try:
        return _parse_image_tags(raw)
    except ValueError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e


def _parse_image_tags(raw: list[str]) -> dict[str, str]:
    """Parse `--image-tag NAME=TAG` entries. Raise ValueError on bad input."""
    out: dict[str, str] = {}
    for entry in raw:
        if "=" not in entry:
            raise ValueError(
                f"--image-tag expects NAME=TAG, got {entry!r} (missing '=')"
            )
        name, tag = entry.split("=", 1)
        name = name.strip()
        tag = tag.strip()
        if not name or not tag:
            raise ValueError(
                f"--image-tag expects non-empty NAME and TAG, got {entry!r}"
            )
        out[name] = tag
    return out


def _add_opt() -> typer.models.OptionInfo:
    return _option("--add", help=with_modules("Add an optional module (repeatable)."))


def _remove_opt() -> typer.models.OptionInfo:
    return _option("--remove", help=with_modules("Remove an optional module (repeatable)."))


def _app_opt() -> typer.models.OptionInfo:
    return _option("--app", help="Enable an app by name (repeatable).")


def _app_source_opt() -> typer.models.OptionInfo:
    return _option(
        "--app-source",
        help=(
            "Dev-target only. Mount a local source checkout as the app's "
            "build context instead of pulling the registry image. "
            "Format: NAME=PATH. Repeatable. Example: "
            "--app-source clintrial=/Users/peter/Development/WIP-ClinTrial. "
            "If <PATH>/Dockerfile.dev exists, it's preferred over Dockerfile "
            "so the app can define its own dev-mode command (e.g., `npm run dev`). "
            "Implicitly enables the named app (no separate --app needed). "
            "Ignored for target!=dev."
        ),
    )


def _privileged_app_opt() -> typer.models.OptionInfo:
    return _option(
        "--privileged-app",
        help=(
            "Let the named app hold the install's master key (admin on every "
            "namespace). Required for an app whose manifest declares "
            "privileged_key: true (an admin console such as react-console); "
            "the install refuses such an app without it. Repeatable; the app "
            "must also be enabled (--app)."
        ),
    )


def _app_from_registry_opt() -> typer.models.OptionInfo:
    return _option(
        "--app-from-registry",
        help=(
            "Dev-target only. Explicitly opt the named app into the "
            "registry-image fallback in dev mode. Without "
            "this, an enabled app with no --app-source and no local "
            "build context fails the dev install loudly. The image is "
            "pulled from --registry, which the install then needs. Repeatable. "
            "Example: --app-from-registry clintrial. "
            "Implicitly enables the named app (no separate --app "
            "needed). Ignored for target!=dev."
        ),
    )


def _parse_app_sources_or_exit(raw: list[str]) -> dict[str, Path]:
    """CLI-facing wrapper around `_parse_app_sources` that reports parse
    errors via typer and exits 2 on failure."""
    try:
        return _parse_app_sources(raw)
    except ValueError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e


def _parse_app_sources(raw: list[str]) -> dict[str, Path]:
    """Parse `--app-source NAME=PATH` entries. Raise ValueError on bad input."""
    out: dict[str, Path] = {}
    for entry in raw:
        if "=" not in entry:
            raise ValueError(
                f"--app-source expects NAME=PATH, got {entry!r} (missing '=')"
            )
        name, path_str = entry.split("=", 1)
        name = name.strip()
        path_str = path_str.strip()
        if not name or not path_str:
            raise ValueError(
                f"--app-source expects non-empty NAME and PATH, got {entry!r}"
            )
        path = Path(path_str).expanduser().resolve()
        if not path.is_dir():
            raise ValueError(
                f"--app-source {name!r}: path {path!s} is not a directory"
            )
        out[name] = path
    return out


def _auth_mode_opt() -> typer.models.OptionInfo:
    return _option(
        "--auth-mode",
        help=(
            "Override auth mode: oidc | api-key-only | hybrid. "
            "api-key-only also clears the gateway (the gateway authenticates "
            "Dex sessions and this mode runs no Dex), so a gateway preset "
            "accepts it on its own; naming --auth-gateway with it is a "
            "conflict and is refused."
        ),
    )


def _auth_gateway_opt() -> typer.models.OptionInfo:
    return _option(
        "--auth-gateway/--no-auth-gateway",
        help="Override auth gateway on/off.",
    )


def _secrets_backend_opt() -> typer.models.OptionInfo:
    return _option(
        "--secrets-backend",
        help=(
            "Secret backend. Default: file (all targets, incl. k8s — the k8s "
            "renderer bakes file values into an in-cluster Secret). "
            "Only 'file' is implemented: 'k8s-secret' and 'sops' are "
            "accepted by the spec but every render/install refuses them."
        ),
    )


def _secrets_location_opt() -> typer.models.OptionInfo:
    return _option("--secrets-location", help="Secret backend location.")


def _repo_root_opt() -> typer.models.OptionInfo:
    return _option(
        "--repo-root",
        envvar="WIP_REPO_ROOT",
        help="Repo root (auto-detected from .git if omitted).",
    )


def _name_opt() -> typer.models.OptionInfo:
    return _option(
        "--name",
        help=(
            "Deployment name. Determines the install dir "
            "(~/.wip-deploy/<name>/). When unspecified, defaults to "
            "the --namespace value for --target k8s, and to 'default' "
            "otherwise — so `--namespace wip-kb --target k8s` lands at "
            "~/.wip-deploy/wip-kb/ without needing to pass --name twice. "
            "Reciprocal (CASE-365): `--name wip-kb --target k8s` (without "
            "--namespace) also sets the k8s namespace to wip-kb. Pass both "
            "explicitly to use different values."
        ),
    )


def _resolve_name(
    name: str | None,
    *,
    target: str | None = None,
    namespace: str | None = None,
) -> str:
    """Resolve --name's sentinel to an effective deployment name.

    - User-provided name: use as-is.
    - Unspecified name + k8s target with a namespace: use the namespace
      (so install/render/etc. land at ~/.wip-deploy/<namespace>/).
    - Unspecified name otherwise: 'default' (matches the historical
      behaviour for compose/dev installs).

    Verbs that take neither --target nor --namespace (verify, rebuild,
    restart, up, nuke, …) call this with just `name`, falling through to
    'default' for the unspecified case. status, stop and start pass the
    target they derive and the namespace too.
    """
    if name is not None:
        return name
    if target == "k8s" and namespace:
        return namespace
    return "default"


def _resolve_namespace(
    name: str | None,
    *,
    target: str | None = None,
    namespace: str = "wip",
) -> str:
    """Reciprocal of `_resolve_name`: back-derive `--namespace` from
    `--name` for k8s installs (CASE-365).

    The pre-existing one-directional rule (--namespace X without --name
    → install dir at ~/.wip-deploy/X/) is intact. This adds the missing
    other direction: --name X (without --namespace) for --target k8s
    → k8s namespace becomes X.

    Trigger conditions (all required):
      - target == "k8s"
      - namespace is at the literal default "wip"
      - name is user-provided (not None) and not "wip"

    Edge case: an operator who explicitly passes --namespace wip
    alongside --name <X> will get namespace=X — Typer can't distinguish
    "passed wip explicitly" from "took the default". The case body
    accepts this trade-off; the explicit-wip-with-different-name case
    is vanishingly rare and the loud-failure of "install completes in
    the wrong namespace" today is worse than this corner.
    """
    if (
        target == "k8s"
        and namespace == "wip"
        and name is not None
        and name != "wip"
    ):
        return name
    return namespace


# ────────────────────────────────────────────────────────────────────
# validate
# ────────────────────────────────────────────────────────────────────


@app.command()
def validate(
    preset: Annotated[str, _preset_opt()] = "standard",
    target: Annotated[str, _target_opt()] = "compose",
    runtime: Annotated[str | None, _runtime_opt()] = None,
    variant: Annotated[str, _variant_opt()] = "dev",
    log_level: Annotated[str | None, _log_level_opt()] = None,
    api_key: Annotated[list[str] | None, _api_key_opt()] = None,
    api_keys_file: Annotated[str | None, _api_keys_file_opt()] = None,
    hostname: Annotated[str | None, _hostname_opt()] = None,
    tls: Annotated[str, _tls_opt()] = "internal",
    https_port: Annotated[int | None, _https_port_opt()] = None,
    data_dir: Annotated[Path | None, _data_dir_opt()] = None,
    namespace: Annotated[str, _namespace_opt()] = "wip",
    storage_class: Annotated[str, _storage_class_opt()] = DEFAULT_STORAGE_CLASS,
    ingress_class: Annotated[str, _ingress_class_opt()] = DEFAULT_INGRESS_CLASS,
    ingress_controller: Annotated[str, _ingress_controller_opt()] = DEFAULT_INGRESS_CONTROLLER,
    ingress_namespace: Annotated[str | None, _ingress_namespace_opt()] = None,
    cluster_cidr: Annotated[list[str] | None, _cluster_cidr_opt()] = None,
    tls_secret_name: Annotated[str, _tls_secret_opt()] = "wip-tls",
    dev_mode: Annotated[str, _dev_mode_opt()] = "simple",
    registry: Annotated[str | None, _registry_opt()] = None,
    tag: Annotated[str | None, _tag_opt()] = None,
    image_tag: Annotated[list[str], _image_tag_opt()] = [],
    add: Annotated[list[str], _add_opt()] = [],
    remove: Annotated[list[str], _remove_opt()] = [],
    apps: Annotated[list[str], _app_opt()] = [],
    app_source: Annotated[list[str], _app_source_opt()] = [],
    app_from_registry: Annotated[list[str], _app_from_registry_opt()] = [],
    privileged_app: Annotated[list[str], _privileged_app_opt()] = [],
    auth_mode: Annotated[str | None, _auth_mode_opt()] = None,
    auth_gateway: Annotated[bool | None, _auth_gateway_opt()] = None,
    secrets_backend: Annotated[str | None, _secrets_backend_opt()] = None,
    secrets_location: Annotated[str | None, _secrets_location_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
    name: Annotated[str | None, _name_opt()] = None,
) -> None:
    """Validate a deployment configuration without rendering or applying.

    Builds the Deployment from preset + flags, discovers every
    wip-component.yaml / wip-app.yaml, and runs all cross-cutting
    validators. Exit 0 on success, 1 on failure.

    Examples:

      wip-deploy validate
      wip-deploy validate --preset full --target k8s
      wip-deploy validate --hostname wip.example.com --tls letsencrypt
    """
    hostname = _resolve_hostname(hostname, target)
    namespace = _resolve_namespace(name, target=target, namespace=namespace)
    name = _resolve_name(name, target=target, namespace=namespace)
    deployment, components, apps_list = _assemble(
        preset=preset,
        target=target,
        runtime=runtime,
        variant=variant,
        log_level=log_level,
        api_keys=_parse_api_key_options(api_key, api_keys_file),
        hostname=hostname,
        tls=tls,
        https_port=https_port,
        data_dir=data_dir,
        namespace=namespace,
        storage_class=storage_class,
        ingress_class=ingress_class,
        ingress_controller=ingress_controller,
        ingress_namespace=ingress_namespace,
        cluster_cidrs=cluster_cidr,
        tls_secret_name=tls_secret_name,
        dev_mode=dev_mode,
        registry=registry,
        tag=tag,
        tag_overrides=_parse_image_tags_or_exit(image_tag),
        add=add,
        remove=remove,
        apps=apps,
        app_sources=_parse_app_sources_or_exit(app_source),
        apps_from_registry=list(app_from_registry),
        privileged_apps=list(privileged_app),
        auth_mode=auth_mode,
        auth_gateway=auth_gateway,
        secrets_backend=secrets_backend,
        secrets_location=secrets_location,
        repo_root=repo_root,
        name=name,
    )

    # Summary
    active = sorted(
        c.metadata.name for c in components if is_component_active(c, deployment)
    )
    enabled_apps = sorted(a.name for a in deployment.spec.apps if a.enabled)

    typer.echo(f"Preset:      {preset}")
    typer.echo(f"Target:      {target}")
    typer.echo(f"Hostname:    {hostname}")
    typer.echo(f"Auth:        mode={deployment.spec.auth.mode} gateway={deployment.spec.auth.gateway}")
    typer.echo(
        f"Components:  {len(active):>2} active  —  {', '.join(active) if active else '—'}"
    )
    typer.echo(
        f"Apps:        {len(enabled_apps):>2} enabled —  {', '.join(enabled_apps) if enabled_apps else '—'}"
    )
    typer.echo("")

    # Cross-cutting
    report = validate_all(deployment, components, apps_list)
    if report.ok:
        typer.echo(typer.style("✓ Deployment valid.", fg=typer.colors.GREEN, bold=True))
        raise typer.Exit(0)

    typer.echo(
        typer.style(
            f"✗ Validation failed ({len(report.errors)} error(s)):",
            fg=typer.colors.RED,
            bold=True,
        ),
        err=True,
    )
    for err in report.errors:
        typer.echo(f"  - {err}", err=True)
    raise typer.Exit(1)


# ────────────────────────────────────────────────────────────────────
# show-spec
# ────────────────────────────────────────────────────────────────────


@app.command("show-spec")
def show_spec(
    preset: Annotated[str, _preset_opt()] = "standard",
    target: Annotated[str, _target_opt()] = "compose",
    runtime: Annotated[str | None, _runtime_opt()] = None,
    variant: Annotated[str, _variant_opt()] = "dev",
    log_level: Annotated[str | None, _log_level_opt()] = None,
    api_key: Annotated[list[str] | None, _api_key_opt()] = None,
    api_keys_file: Annotated[str | None, _api_keys_file_opt()] = None,
    hostname: Annotated[str | None, _hostname_opt()] = None,
    tls: Annotated[str, _tls_opt()] = "internal",
    https_port: Annotated[int | None, _https_port_opt()] = None,
    data_dir: Annotated[Path | None, _data_dir_opt()] = None,
    namespace: Annotated[str, _namespace_opt()] = "wip",
    storage_class: Annotated[str, _storage_class_opt()] = DEFAULT_STORAGE_CLASS,
    ingress_class: Annotated[str, _ingress_class_opt()] = DEFAULT_INGRESS_CLASS,
    ingress_controller: Annotated[str, _ingress_controller_opt()] = DEFAULT_INGRESS_CONTROLLER,
    ingress_namespace: Annotated[str | None, _ingress_namespace_opt()] = None,
    cluster_cidr: Annotated[list[str] | None, _cluster_cidr_opt()] = None,
    tls_secret_name: Annotated[str, _tls_secret_opt()] = "wip-tls",
    dev_mode: Annotated[str, _dev_mode_opt()] = "simple",
    registry: Annotated[str | None, _registry_opt()] = None,
    tag: Annotated[str | None, _tag_opt()] = None,
    image_tag: Annotated[list[str], _image_tag_opt()] = [],
    add: Annotated[list[str], _add_opt()] = [],
    remove: Annotated[list[str], _remove_opt()] = [],
    apps: Annotated[list[str], _app_opt()] = [],
    app_source: Annotated[list[str], _app_source_opt()] = [],
    app_from_registry: Annotated[list[str], _app_from_registry_opt()] = [],
    privileged_app: Annotated[list[str], _privileged_app_opt()] = [],
    auth_mode: Annotated[str | None, _auth_mode_opt()] = None,
    auth_gateway: Annotated[bool | None, _auth_gateway_opt()] = None,
    secrets_backend: Annotated[str | None, _secrets_backend_opt()] = None,
    secrets_location: Annotated[str | None, _secrets_location_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
    name: Annotated[str | None, _name_opt()] = None,
    output_format: Annotated[
        str, typer.Option("--format", help="yaml | json")
    ] = "yaml",
) -> None:
    """Build the Deployment from preset + flags and dump it.

    Useful for debugging: "what does --preset standard actually resolve to?"
    No discovery, no validation — just the computed spec.

    Examples:

      wip-deploy show-spec --preset standard
      wip-deploy show-spec --preset full --format json | jq '.spec.apps'
      wip-deploy show-spec --target dev
    """
    hostname = _resolve_hostname(hostname, target)
    namespace = _resolve_namespace(name, target=target, namespace=namespace)
    name = _resolve_name(name, target=target, namespace=namespace)
    deployment, _components, _apps = _assemble(
        preset=preset,
        target=target,
        runtime=runtime,
        variant=variant,
        log_level=log_level,
        api_keys=_parse_api_key_options(api_key, api_keys_file),
        hostname=hostname,
        tls=tls,
        https_port=https_port,
        data_dir=data_dir,
        namespace=namespace,
        storage_class=storage_class,
        ingress_class=ingress_class,
        ingress_controller=ingress_controller,
        ingress_namespace=ingress_namespace,
        cluster_cidrs=cluster_cidr,
        tls_secret_name=tls_secret_name,
        dev_mode=dev_mode,
        registry=registry,
        tag=tag,
        tag_overrides=_parse_image_tags_or_exit(image_tag),
        add=add,
        remove=remove,
        apps=apps,
        app_sources=_parse_app_sources_or_exit(app_source),
        apps_from_registry=list(app_from_registry),
        privileged_apps=list(privileged_app),
        auth_mode=auth_mode,
        auth_gateway=auth_gateway,
        secrets_backend=secrets_backend,
        secrets_location=secrets_location,
        repo_root=repo_root,
        name=name,
        skip_discovery=True,
    )

    dumped = deployment.model_dump(mode="json")
    if output_format == "json":
        import json

        typer.echo(json.dumps(dumped, indent=2, default=str))
    else:
        typer.echo(yaml.safe_dump(dumped, sort_keys=False))


# ────────────────────────────────────────────────────────────────────
# render
# ────────────────────────────────────────────────────────────────────


@app.command()
def render(
    preset: Annotated[str, _preset_opt()] = "standard",
    target: Annotated[str, _target_opt()] = "compose",
    runtime: Annotated[str | None, _runtime_opt()] = None,
    variant: Annotated[str, _variant_opt()] = "dev",
    log_level: Annotated[str | None, _log_level_opt()] = None,
    api_key: Annotated[list[str] | None, _api_key_opt()] = None,
    api_keys_file: Annotated[str | None, _api_keys_file_opt()] = None,
    hostname: Annotated[str | None, _hostname_opt()] = None,
    tls: Annotated[str, _tls_opt()] = "internal",
    https_port: Annotated[int | None, _https_port_opt()] = None,
    data_dir: Annotated[Path | None, _data_dir_opt()] = None,
    namespace: Annotated[str, _namespace_opt()] = "wip",
    storage_class: Annotated[str, _storage_class_opt()] = DEFAULT_STORAGE_CLASS,
    ingress_class: Annotated[str, _ingress_class_opt()] = DEFAULT_INGRESS_CLASS,
    ingress_controller: Annotated[str, _ingress_controller_opt()] = DEFAULT_INGRESS_CONTROLLER,
    ingress_namespace: Annotated[str | None, _ingress_namespace_opt()] = None,
    cluster_cidr: Annotated[list[str] | None, _cluster_cidr_opt()] = None,
    tls_secret_name: Annotated[str, _tls_secret_opt()] = "wip-tls",
    dev_mode: Annotated[str, _dev_mode_opt()] = "simple",
    registry: Annotated[str | None, _registry_opt()] = None,
    tag: Annotated[str | None, _tag_opt()] = None,
    image_tag: Annotated[list[str], _image_tag_opt()] = [],
    add: Annotated[list[str], _add_opt()] = [],
    remove: Annotated[list[str], _remove_opt()] = [],
    apps: Annotated[list[str], _app_opt()] = [],
    app_source: Annotated[list[str], _app_source_opt()] = [],
    app_from_registry: Annotated[list[str], _app_from_registry_opt()] = [],
    privileged_app: Annotated[list[str], _privileged_app_opt()] = [],
    auth_mode: Annotated[str | None, _auth_mode_opt()] = None,
    auth_gateway: Annotated[bool | None, _auth_gateway_opt()] = None,
    secrets_backend: Annotated[str | None, _secrets_backend_opt()] = None,
    secrets_location: Annotated[str | None, _secrets_location_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
    name: Annotated[str | None, _name_opt()] = None,
    output_dir: Annotated[
        Path | None,
        typer.Option(
            "--output-dir",
            help="Where to write the rendered tree. Default: ~/.wip-deploy/<name>/",
        ),
    ] = None,
) -> None:
    """Render the deployment to a directory without applying.

    Useful for inspection: look at the generated docker-compose.yaml,
    Caddyfile, and Dex config before starting the stack.

    A dry run writes only the rendered tree. It reads an existing secret
    store but never creates or changes one (missing secrets are generated
    in memory), and it refuses to write into a directory that holds a live
    install — use `redeploy` to re-render an install.

    Examples:

      wip-deploy render --preset standard
      wip-deploy render --preset full --output-dir /tmp/wip-render
      wip-deploy render --target k8s --namespace wip
    """
    hostname = _resolve_hostname(hostname, target)
    namespace = _resolve_namespace(name, target=target, namespace=namespace)
    name = _resolve_name(name, target=target, namespace=namespace)
    deployment, components, apps_list = _assemble(
        preset=preset,
        target=target,
        runtime=runtime,
        variant=variant,
        log_level=log_level,
        api_keys=_parse_api_key_options(api_key, api_keys_file),
        hostname=hostname,
        tls=tls,
        https_port=https_port,
        data_dir=data_dir,
        namespace=namespace,
        storage_class=storage_class,
        ingress_class=ingress_class,
        ingress_controller=ingress_controller,
        ingress_namespace=ingress_namespace,
        cluster_cidrs=cluster_cidr,
        tls_secret_name=tls_secret_name,
        dev_mode=dev_mode,
        registry=registry,
        tag=tag,
        tag_overrides=_parse_image_tags_or_exit(image_tag),
        add=add,
        remove=remove,
        apps=apps,
        app_sources=_parse_app_sources_or_exit(app_source),
        apps_from_registry=list(app_from_registry),
        privileged_apps=list(privileged_app),
        auth_mode=auth_mode,
        auth_gateway=auth_gateway,
        secrets_backend=secrets_backend,
        secrets_location=secrets_location,
        repo_root=repo_root,
        name=name,
    )

    # No install_dir: this verb writes a preview tree and refuses a directory
    # that holds a live install (the check below), so it never resolves an
    # install home for the advice's `--name` to be corrected against.
    _validate_or_exit(deployment, components, apps_list)
    install_dir = output_dir or _default_install_dir(name)

    # A render is assembled from flags, not from an install's saved spec, and
    # `rebuild`/`restart`/`start` act on the rendered files as they stand —
    # so writing a preview over a live install would silently replace what
    # those verbs run.
    saved_state = next(
        (install_dir / n for n in STATE_FILENAMES if (install_dir / n).exists()), None,
    )
    if saved_state is not None:
        typer.echo(
            f"error: {install_dir} holds a live install (it has a "
            f"{saved_state.name}); render will not overwrite its "
            "files. Pass --output-dir <scratch dir> to preview, or use "
            "`wip-deploy redeploy` to re-render the install itself.",
            err=True,
        )
        raise typer.Exit(2)

    # Read-only: a preview must never create or extend a secret store.
    secrets = _ensure_secrets_via_spec(
        deployment, components, apps_list, persist=False,
    )
    # The same root _assemble discovered from; its success above
    # guarantees the walk resolves.
    render_root = (repo_root or find_repo_root()).resolve()
    # CASE-355: render-time errors (e.g. dev app without source) surface
    # as a clean actionable message instead of a Python traceback.
    try:
        tree = _render_tree(
            deployment, components, apps_list, secrets, repo_root=render_root,
            show_notes=True,
        )
    except (ValueError, LookupError) as e:
        # LookupError: an env reference the render cannot resolve (an inactive
        # component, a secret nothing collected) is the operator's to fix,
        # not a traceback.
        typer.echo(
            typer.style(f"✗ render aborted: {e}", fg=typer.colors.RED, bold=True),
            err=True,
        )
        raise typer.Exit(2) from e

    install_dir.mkdir(parents=True, exist_ok=True)
    tree.write(install_dir)

    typer.echo(typer.style(f"✓ Rendered to {install_dir}", fg=typer.colors.GREEN))
    for path in tree.paths():
        typer.echo(f"  {path}")
    typer.echo(
        "note: the rendered files contain secret values (.env, the Dex "
        "config, k8s secrets.yaml); delete the directory when done. No "
        "secret store was created or changed."
    )


# ────────────────────────────────────────────────────────────────────
# install
# ────────────────────────────────────────────────────────────────────


@app.command()
def install(
    preset: Annotated[str, _preset_opt()] = "standard",
    target: Annotated[str, _target_opt()] = "compose",
    runtime: Annotated[str | None, _runtime_opt()] = None,
    variant: Annotated[str, _variant_opt()] = "dev",
    log_level: Annotated[str | None, _log_level_opt()] = None,
    api_key: Annotated[list[str] | None, _api_key_opt()] = None,
    api_keys_file: Annotated[str | None, _api_keys_file_opt()] = None,
    hostname: Annotated[str | None, _hostname_opt()] = None,
    tls: Annotated[str, _tls_opt()] = "internal",
    https_port: Annotated[int | None, _https_port_opt()] = None,
    data_dir: Annotated[Path | None, _data_dir_opt()] = None,
    namespace: Annotated[str, _namespace_opt()] = "wip",
    storage_class: Annotated[str, _storage_class_opt()] = DEFAULT_STORAGE_CLASS,
    ingress_class: Annotated[str, _ingress_class_opt()] = DEFAULT_INGRESS_CLASS,
    ingress_controller: Annotated[str, _ingress_controller_opt()] = DEFAULT_INGRESS_CONTROLLER,
    ingress_namespace: Annotated[str | None, _ingress_namespace_opt()] = None,
    cluster_cidr: Annotated[list[str] | None, _cluster_cidr_opt()] = None,
    tls_secret_name: Annotated[str, _tls_secret_opt()] = "wip-tls",
    dev_mode: Annotated[str, _dev_mode_opt()] = "simple",
    registry: Annotated[str | None, _registry_opt()] = None,
    tag: Annotated[str | None, _tag_opt()] = None,
    image_tag: Annotated[list[str], _image_tag_opt()] = [],
    add: Annotated[list[str], _add_opt()] = [],
    remove: Annotated[list[str], _remove_opt()] = [],
    apps: Annotated[list[str], _app_opt()] = [],
    app_source: Annotated[list[str], _app_source_opt()] = [],
    app_from_registry: Annotated[list[str], _app_from_registry_opt()] = [],
    privileged_app: Annotated[list[str], _privileged_app_opt()] = [],
    auth_mode: Annotated[str | None, _auth_mode_opt()] = None,
    auth_gateway: Annotated[bool | None, _auth_gateway_opt()] = None,
    secrets_backend: Annotated[str | None, _secrets_backend_opt()] = None,
    secrets_location: Annotated[str | None, _secrets_location_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Where to materialize the stack. Default: ~/.wip-deploy/<name>/",
        ),
    ] = None,
    no_wait: Annotated[
        bool,
        typer.Option(
            "--no-wait",
            help="Skip waiting for healthy, and the post-install hooks that need it, "
            "for this run only; later applies wait.",
        ),
    ] = False,
    wait_timeout: Annotated[
        int | None,
        typer.Option(
            "--wait-timeout",
            help="Seconds to wait for healthy; saved with the install, so later "
            "applies (redeploy, add-app, …) wait as long. The same value bounds "
            "each post-install hook and each Garage provisioning call.",
        ),
    ] = None,
    reconcile: Annotated[
        bool,
        typer.Option(
            "--reconcile",
            help=(
                "Allow this install to reshape an existing install: "
                "remove apps or optional modules that were present in "
                "the previous install but absent from this invocation, "
                "or change identity fields (target, hostname, TLS, "
                "ports, registry, auth mode) recorded in the saved "
                "spec. Without this flag, such a re-run aborts with an "
                "actionable error listing what would change."
            ),
        ),
    ] = False,
    kube_context: Annotated[
        str | None,
        typer.Option(
            "--kube-context",
            help="K8s: record the cluster this install lives on as this kubectl "
            "context (and its cluster's identity), then install there. Required "
            "to re-specify an install whose saved state cannot be read: its "
            "cluster cannot be recovered from that state, so the run refuses "
            "rather than take the shell's. Without the flag a new install "
            "records the shell's current context.",
        ),
    ] = None,
    kubeconfig: Annotated[
        str | None,
        typer.Option(
            "--kubeconfig",
            help="With --kube-context: the kubeconfig the context lives in "
            "(default: $KUBECONFIG, else ~/.kube/config).",
        ),
    ] = None,
) -> None:
    """Build → validate → render → apply. The end-to-end install verb.

    Creates a NEW install. A re-run against an existing install name
    re-specifies the FULL spec from CLI flags — the saved spec is NOT
    loaded (secrets are the one exception: existing values are picked
    up, never regenerated). A re-run that would drop apps/modules or
    change identity fields (target, hostname, TLS, ports, registry,
    auth mode) aborts unless --reconcile is passed. To re-apply or
    roll an existing install, use `redeploy` — it loads the saved spec.

    Examples:

      # Quick localhost dev (no /etc/hosts magic, source bind-mounted, --reload)
      wip-deploy install --target dev --preset standard

      # First Pi install with self-signed TLS
      wip-deploy install --hostname wip-pi.local --preset standard

      # Pi or cloud install with Let's Encrypt
      wip-deploy install --hostname wip.example.com --tls letsencrypt

      # Hot-reload an app from a local checkout (react-console needs the
      # master-key grant: it declares privileged_key)
      wip-deploy install --target dev --app-source react-console=$HOME/Dev/WIP-ReactConsole \\
        --privileged-app react-console

      # Deploy the platform at one tag (apps keep their manifest pins)
      wip-deploy install --hostname wip.example.com --tag 20260610a --registry ghcr.io/you

      # Override the tag for a single service (beats --tag and pins)
      wip-deploy install --hostname wip.example.com --tag 20260610a --image-tag registry=20260611-fix

      # Render against K8s instead of compose
      wip-deploy install --target k8s --namespace wip --hostname wip.example.com --tls external

      # Re-specify a k8s install whose saved state this deployer cannot read
      wip-deploy install --target k8s --name wip --reconcile --kube-context k3s

    Run 'wip-deploy examples' for more workflows.
    """
    if target not in ("compose", "k8s", "dev"):
        typer.echo(
            f"error: install supports target=compose|k8s|dev (got {target!r})",
            err=True,
        )
        raise typer.Exit(2)

    if kubeconfig and not kube_context:
        typer.echo("error: --kubeconfig goes with --kube-context", err=True)
        raise typer.Exit(2)
    if kube_context and target != "k8s":
        typer.echo(
            f"error: --kube-context is for k8s installs only (this one is "
            f"{target!r})",
            err=True,
        )
        raise typer.Exit(2)

    # Checked after the existing-install guard below, whose "use redeploy"
    # message is the better answer for a re-run over a live install.
    hostname_missing = hostname is None and target != "dev"
    hostname = _resolve_hostname(hostname, target)
    namespace = _resolve_namespace(name, target=target, namespace=namespace)
    name = _resolve_name(name, target=target, namespace=namespace)
    secrets_location = _install_secrets_location(secrets_location, install_dir)
    deployment, components, apps_list = _assemble(
        preset=preset,
        target=target,
        runtime=runtime,
        variant=variant,
        log_level=log_level,
        api_keys=_parse_api_key_options(api_key, api_keys_file),
        hostname=hostname,
        tls=tls,
        https_port=https_port,
        data_dir=data_dir,
        namespace=namespace,
        storage_class=storage_class,
        ingress_class=ingress_class,
        ingress_controller=ingress_controller,
        ingress_namespace=ingress_namespace,
        cluster_cidrs=cluster_cidr,
        tls_secret_name=tls_secret_name,
        dev_mode=dev_mode,
        registry=registry,
        tag=tag,
        tag_overrides=_parse_image_tags_or_exit(image_tag),
        add=add,
        remove=remove,
        apps=apps,
        app_sources=_parse_app_sources_or_exit(app_source),
        apps_from_registry=list(app_from_registry),
        privileged_apps=list(privileged_app),
        auth_mode=auth_mode,
        auth_gateway=auth_gateway,
        secrets_backend=secrets_backend,
        secrets_location=secrets_location,
        repo_root=repo_root,
        name=name,
    )

    target_dir = install_dir or _default_install_dir(name)

    # Refuse to silently reshape an existing install. `install` builds
    # its spec from CLI flags alone — it never loads the saved spec — so
    # a re-run with reduced flags renders a defaults-shaped config over
    # whatever is deployed. Two comparisons against the persisted
    # previous spec, both overridable with --reconcile: (1) enabled apps
    # / optional modules that would be dropped; (2) identity fields
    # (target, hostname, TLS, ports, registry, auth mode) that would
    # silently change — hostname and TLS feed the ingress host, cert
    # SANs, and the OIDC issuer, so a silent change there rewrites the
    # install's identity, it doesn't tweak it. This guard runs BEFORE
    # spec validation so its actionable "install exists — use redeploy"
    # message wins over incidental validation errors; a missing
    # --registry error used to fire first and mask exactly this
    # situation on a live production install.
    previous, previous_unreadable = _previous_deployment_or_unreadable(target_dir)
    if previous_unreadable is not None:
        # A state file that exists but cannot be understood is not "nothing to
        # compare against": both guards below would be skipped, and the run
        # would look like a routine re-install over an install whose recorded
        # spec nobody has read. `--reconcile` is the same acknowledgement this
        # command already demands for a dropped app or a drifted identity field,
        # and it stays the escape hatch — a state written by a newer deployer is
        # refreshed by this very command, so refusing outright would block the
        # repair it recommends.
        if not reconcile:
            _print_unreadable_state_and_exit(name=name, reason=previous_unreadable)
        if target == "k8s" and kube_context is None:
            _print_unreadable_state_needs_a_cluster_and_exit(
                name=name, reason=previous_unreadable, namespace=namespace,
            )
        typer.echo(
            f"warning: {previous_unreadable} — continuing under --reconcile; "
            "the drop and identity guards cannot run against this install's "
            "previous spec.",
            err=True,
        )
        typer.echo(
            f"  It is set aside under a "
            f"{(target_dir / _DEPLOYMENT_STATE_FILENAME).name}.retired name "
            "(.retired2 and on when that is taken; the exact name is printed when "
            "it moves) before the new state is written, so its bytes — including "
            "the secret digests it carried — survive to be compared against.",
            err=True,
        )
    if kube_context is not None and previous is not None and previous.spec.target == "k8s":
        # A state that reads leaves the install's own cluster as the record, so
        # the flag would be dropped on the floor; `redeploy` is the verb that
        # re-pins one.
        typer.echo(
            f"error: install '{name}' reads its saved spec, so --kube-context "
            "would be ignored — `install` over one keeps the cluster that spec "
            f"records. Re-pin it with `wip-deploy redeploy --name {name} "
            "--kube-context <context> [--kubeconfig <path>]`.",
            err=True,
        )
        raise typer.Exit(2)
    if previous is not None:
        _refuse_runtime_change(previous, deployment, name)
        dropped_apps, dropped_modules = _diff_spec_for_drops(previous, deployment)
        drifted = _diff_spec_for_identity_drift(previous, deployment)
        if (dropped_apps or dropped_modules or drifted) and not reconcile:
            _print_existing_install_conflict_and_exit(
                name=name,
                dropped_apps=dropped_apps,
                dropped_modules=dropped_modules,
                drifted=drifted,
            )

    if hostname_missing:
        # The hostname is identity: it is the Ingress host, Dex's issuer and
        # every service's token issuer, and the TLS certificate's SAN. A
        # silent placeholder gives an install that looks healthy and cannot
        # be logged into from the name the operator actually uses.
        typer.echo(
            f"error: --hostname is required for --target {target}: it becomes "
            "the Ingress host, the OIDC issuer and the TLS certificate's name, "
            "so it must be the name browsers use (e.g. --hostname "
            "wip.example.org). Only --target dev defaults it (to wip.localhost).",
            err=True,
        )
        raise typer.Exit(2)

    _validate_or_exit(deployment, components, apps_list, install_dir=target_dir)

    # --wait-timeout is the install's own pace and is saved with it;
    # --no-wait belongs to this run and is applied to a copy below, so the
    # saved spec keeps waiting on every later apply.
    if wait_timeout is not None:
        deployment.spec.apply.timeout_seconds = wait_timeout

    # Preflight: catch port conflicts and stale containers before any work
    # happens. Only applies to compose/dev targets that bind host ports;
    # k8s installs happen inside the cluster.
    if deployment.spec.target in ("compose", "dev"):
        _run_preflight_or_exit(deployment, target_dir)

    _record_cluster_for_install(
        deployment, previous, kube_context=kube_context, kubeconfig=kubeconfig,
    )
    _select_cluster_or_exit(deployment, mutating=True)
    # Resolved in memory; written once the render below has succeeded, so an
    # install that was refused never extends the secret store.
    secrets = _ensure_secrets_via_spec(
        deployment, components, apps_list, install_dir=target_dir, persist=False,
    )
    _refuse_runtime_reservation_collisions(deployment, apps_list, secrets, install_dir=target_dir)
    _refuse_attachment_collisions(deployment, apps_list, secrets, install_dir=target_dir)

    # CASE-459: stamp the source checkout into the deployer-state so the
    # mutation verbs (add-app / app-deploy / ...) can discover manifests
    # from any cwd. Same resolution _assemble used — its success above
    # guarantees the walk resolves; the guard is belt-and-braces. The dev
    # target also mounts its source from this root, so what is stamped is
    # what runs.
    try:
        effective_repo_root = (repo_root or find_repo_root()).resolve()
    except FileNotFoundError:
        effective_repo_root = None

    # CASE-355: render-time errors (e.g., dev app without source) bubble
    # as ValueError from the renderer. Surface them as a clean
    # actionable message + exit 2, not as a traceback.
    try:
        tree = _render_tree(
            deployment, components, apps_list, secrets,
            repo_root=effective_repo_root, show_notes=True,
        )
    except (ValueError, LookupError) as e:
        # LookupError: an env reference the render cannot resolve (an inactive
        # component, a secret nothing collected) is the operator's to fix,
        # not a traceback.
        typer.echo(
            typer.style(f"✗ install aborted: {e}", fg=typer.colors.RED, bold=True),
            err=True,
        )
        raise typer.Exit(2) from e
    _persist_generated_secrets(deployment, secrets)

    typer.echo(f"Install dir: {target_dir}")
    typer.echo(
        f"Services:    {len([c for c in components if is_component_active(c, deployment)])} active, "
        f"{len([a for a in apps_list if a.metadata.name in {ref.name for ref in deployment.spec.apps if ref.enabled}])} apps"
    )
    if deployment.spec.target != "k8s":
        typer.echo(f"Runtime:     {deployment.spec.runtime}")
    typer.echo("")

    apply_fn = apply_k8s if deployment.spec.target == "k8s" else apply_compose
    try:
        result = apply_fn(
            deployment=_for_this_run(deployment, no_wait=no_wait),
            components=components,
            apps=apps_list,
            tree=tree,
            install_dir=target_dir,
        )
    except ApplyError as e:
        # CASE-455: if the apply already mutated the running deployment
        # (compose up / kubectl apply ran), the old state is no longer a
        # truthful last-known-good — persist the spec that was actually
        # applied so add-app/status/rebuild reason from reality and a
        # flagless re-install can't silently revert the deployment shape.
        if getattr(e, "mutated", False):
            _persist_deployment(
                deployment, target_dir, repo_root=effective_repo_root, secrets=secrets,
            )
            typer.echo(
                "deployer-state persisted: the apply changed the running "
                "deployment before failing",
                err=True,
            )
        typer.echo(
            typer.style(f"✗ install failed: {e}", fg=typer.colors.RED, bold=True),
            err=True,
        )
        raise typer.Exit(1) from e

    # Persist the Deployment so `wip-deploy status --diff` can re-render
    # against the same spec without needing the install args. Written
    # post-apply; PRE-mutation failures (render/build errors) leave the
    # prior state in place as last-known-good, while post-mutation
    # failures persist in the except-branch above (CASE-455).
    _persist_deployment(
        deployment, target_dir, repo_root=effective_repo_root, secrets=secrets,
    )

    typer.echo("")
    _echo_apply_outcome(result, "Install complete", "Install")
    _echo_skipped_post_install(result)
    scheme_port = deployment.spec.network.https_port
    scheme_suffix = "" if scheme_port in (443,) else f":{scheme_port}"
    typer.echo(f"  https://{deployment.spec.network.hostname}{scheme_suffix}")


# ────────────────────────────────────────────────────────────────────
# recover-state
# ────────────────────────────────────────────────────────────────────


@app.command("recover-state")
def recover_state_cmd(
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option("--install-dir", help="The install folder. Default: ~/.wip-deploy/<name>/"),
    ] = None,
    write: Annotated[
        bool,
        typer.Option("--write", help="Write the state when the comparison allows it."),
    ] = False,
    accept_diff: Annotated[
        bool,
        typer.Option(
            "--accept-diff",
            help="With --write: write although files differ, when every spec "
            "field the tree shows matches (the differences are the renderer's).",
        ),
    ] = False,
    target: Annotated[str | None, _target_opt()] = None,
    runtime: Annotated[str | None, _runtime_opt()] = None,
    variant: Annotated[str | None, _variant_opt()] = None,
    log_level: Annotated[str | None, _log_level_opt()] = None,
    hostname: Annotated[str | None, _hostname_opt()] = None,
    tls: Annotated[str | None, _tls_opt()] = None,
    https_port: Annotated[int | None, _https_port_opt()] = None,
    namespace: Annotated[str | None, _namespace_opt()] = None,
    storage_class: Annotated[str | None, _storage_class_opt()] = None,
    ingress_class: Annotated[str | None, _ingress_class_opt()] = None,
    ingress_controller: Annotated[str | None, _ingress_controller_opt()] = None,
    ingress_namespace: Annotated[str | None, _ingress_namespace_opt()] = None,
    cluster_cidr: Annotated[list[str] | None, _cluster_cidr_opt()] = None,
    tls_secret_name: Annotated[str | None, _tls_secret_opt()] = None,
    registry: Annotated[str | None, _registry_opt()] = None,
    tag: Annotated[str | None, _tag_opt()] = None,
    image_tag: Annotated[list[str], _image_tag_opt()] = [],
    add: Annotated[list[str], _add_opt()] = [],
    remove: Annotated[list[str], _remove_opt()] = [],
    apps: Annotated[list[str], _app_opt()] = [],
    app_source: Annotated[list[str], _app_source_opt()] = [],
    app_from_registry: Annotated[list[str], _app_from_registry_opt()] = [],
    privileged_app: Annotated[list[str], _privileged_app_opt()] = [],
    auth_mode: Annotated[str | None, _auth_mode_opt()] = None,
    auth_gateway: Annotated[bool | None, _auth_gateway_opt()] = None,
    secrets_backend: Annotated[str | None, _secrets_backend_opt()] = None,
    secrets_location: Annotated[str | None, _secrets_location_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
    wait_timeout: Annotated[
        int | None,
        typer.Option("--wait-timeout", help="Seconds applies wait for healthy (not in the tree)."),
    ] = None,
    kube_context: Annotated[
        str | None,
        typer.Option(
            "--kube-context",
            help="K8s: the kubectl context the install lives on. Default: every "
            "context in $KUBECONFIG, ~/.kube/config and ~/.kube/* is searched for "
            "the cluster whose namespace runs the install.",
        ),
    ] = None,
    kubeconfig: Annotated[
        str | None,
        typer.Option("--kubeconfig", help="With --kube-context: its kubeconfig."),
    ] = None,
    diff_dir: Annotated[
        Path | None,
        typer.Option(
            "--diff-dir",
            help="Write the complete diff of every file that differs to this folder "
            "(<file>.diff; it holds secret values, so it is made readable by you only).",
        ),
    ] = None,
    secretless_connector: Annotated[
        list[str],
        typer.Option(
            "--secretless-connector",
            help="With --write: confirm that this Dex connector (its id; repeatable) "
            "has no secret. Needed when its config shows none by name and the store "
            "holds none for it.",
        ),
    ] = [],
) -> None:
    """Rebuild a lost saved spec from the install's rendered files.

    Reads the install folder (docker-compose.yaml or the k8s manifests, the
    key file, the Dex config, the namespace reservations), builds the spec
    they show, renders it in memory with the install's own secrets and
    compares the result with the files on disk. Every flag overrides what was
    read; a list flag replaces the list read. It never changes the running
    stack, and writes nothing but `deployment.deployer-state` (and its copy),
    only with --write:

      - every file matches: written;
      - files differ but every spec field the tree shows matches: the
        renderer changed since the last apply; written with --accept-diff;
      - a spec field differs: refused. Pass the flag the report names.

    On k8s the install's cluster is found, not assumed: the one cluster
    whose namespace runs the tree's workloads, among every context in
    $KUBECONFIG, ~/.kube/config and ~/.kube/* (none or several: refused; a
    --kube-context that does not run them: refused). The TLS mode and which of the tree's
    cluster ranges are node, pod and Service ranges are read from it.

    A tree rendered from another checkout of the deployer differs in ways
    its spec does not explain; its `render-stamp`, when present, names the
    commit to run this from for an exact comparison.

    Examples:

      wip-deploy recover-state --name tc02
      wip-deploy recover-state --name tc02 --write
      wip-deploy recover-state --name wip-k3s --diff-dir /tmp/wip-k3s-diff
    """
    if name is None:
        typer.echo("error: --name is required: it names the install to recover", err=True)
        raise typer.Exit(2)
    folder = install_dir or _default_install_dir(name)
    _refuse_readable_state(folder, name)
    disk, view = _read_install_tree(folder)
    root = (repo_root or recover_state.source_checkout(view) or _cwd_repo_root()).resolve()
    discovery = _discover_or_exit(root)
    inferred = recover_state.infer(view, discovery.components, discovery.apps)
    explicit = _recover_explicit_flags(locals())
    cluster = None
    if {**inferred.flags, **explicit}.get("target") == "k8s":
        merged = {**inferred.flags, **explicit}
        k8s_namespace = merged.get("namespace") or name
        cluster = _recover_cluster_or_exit(
            k8s_namespace, view.workloads, kube_context=kube_context, kubeconfig=kubeconfig,
        )
        facts = recover_state.read_cluster(k8s_namespace, merged.get("tls_secret_name") or "wip-tls")
        recover_state.infer_from_cluster(view, inferred, facts, merged.get("hostname"))
    flags = {**inferred.flags, **explicit}
    _print_recover_inference(inferred, explicit, flags)
    deployment, components, apps_list = _recover_assemble(
        flags, name=name, root=root, folder=folder,
        secrets_location=_install_secrets_location(secrets_location, install_dir),
    )
    deployment = recover_state.apply_parts(deployment, inferred.parts)
    _recover_connector_secrets_or_exit(
        deployment, write=write, confirmed=frozenset(secretless_connector),
    )
    if wait_timeout is not None:
        deployment.spec.apply.timeout_seconds = wait_timeout
    if deployment.spec.target != "k8s" and runtime is None:
        deployment.spec.runtime = _running_runtime(name)
    _validate_or_exit(deployment, components, apps_list, install_dir=folder)
    k8s = deployment.spec.platform.k8s
    if deployment.spec.target == "k8s" and k8s is not None:
        k8s.kube = cluster
        _select_cluster_or_exit(deployment, mutating=False)
    secrets = _ensure_secrets_via_spec(
        deployment, components, apps_list, install_dir=folder, persist=False,
    )
    try:
        tree = _render_tree(deployment, components, apps_list, secrets, repo_root=root)
    except (ValueError, LookupError) as e:
        typer.echo(typer.style(f"✗ render aborted: {e}", fg=typer.colors.RED, bold=True), err=True)
        raise typer.Exit(2) from e
    rendered = {p.as_posix(): e.content for p, e in tree.files.items()}
    comparison = recover_state.compare(rendered, disk)
    # Fields are compared as the two trees show them: what was read from the
    # cluster has no counterpart in a tree.
    fields = recover_state.field_differences(
        recover_state.infer(view, components, apps_list),
        recover_state.infer(recover_state.read_tree(rendered), components, apps_list),
    )
    _print_recover_comparison(comparison, fields, disk, rendered, secrets)
    if diff_dir is not None and not comparison.matches:
        _write_recover_diffs(diff_dir, comparison, disk, rendered)
    # On k8s the TLS mode is read from the cluster; unread, the default would
    # be recorded as if it were known.
    unread = ["--tls"] if deployment.spec.target == "k8s" and "tls" not in flags else []
    if not _recover_may_write(comparison, fields, write=write, accept_diff=accept_diff, unread=unread):
        raise typer.Exit(0 if comparison.matches and not write else 1)
    # Record only what the store holds. A secret this render generated in
    # memory (one today's renderer needs and the install never had) is in
    # neither the store nor the cluster; recording its digest would make the
    # next apply refuse the store as missing a secret the install runs.
    stored = ResolvedSecrets(values={
        k: v for k, v in secrets.values.items() if k not in secrets.generated
    })
    _persist_deployment(deployment, folder, repo_root=root, secrets=stored)
    typer.echo(typer.style(
        f"✓ wrote {folder / _DEPLOYMENT_STATE_FILENAME}; the running stack was not touched",
        fg=typer.colors.GREEN,
    ))


def _recover_connector_secrets_or_exit(
    deployment: Deployment, *, write: bool, confirmed: frozenset[str],
) -> None:
    """Move each connector's secret out of the recovered spec, or refuse. A
    connector with no secret in sight may still hold one under a key only the
    lost spec named: a dry run says so, a write needs the operator to confirm
    it (`confirmed`)."""
    spec = deployment.spec.secrets
    if spec.backend != "file" or spec.location is None:
        return  # _ensure_secrets_via_spec refuses both
    backend = FileSecretBackend(Path(spec.location))
    present = set(backend.list_names())
    stored = {
        c.secret_name: backend.get_or_generate(c.secret_name, str)
        for c in deployment.spec.auth.connectors if c.secret_name in present
    }
    try:
        without = recover_state.declare_connector_secrets(deployment, stored)
    except recover_state.RecoverError as e:
        typer.echo(f"error: {e}; nothing was written", err=True)
        raise typer.Exit(2) from e
    unconfirmed = [c for c in without if c not in confirmed]
    for connector_id in unconfirmed:
        typer.echo(
            f"{'error' if write else 'note'}: connector {connector_id!r}: its config has "
            "neither clientSecret nor bindPW, and the store holds no "
            f"dex-connector-{connector_id}. If it has a secret under another key, put "
            "its value in the store under that name; if it has none, --write needs "
            f"--secretless-connector {connector_id}",
            err=write,
        )
    if write and unconfirmed:
        typer.echo("nothing was written", err=True)
        raise typer.Exit(2)


def _recover_shown(field_name: str, value: Any) -> Any:
    """A recovered part as it is printed: connector configs by key only, since
    one can hold a secret under a key the reader does not know."""
    if field_name != "auth.connectors" or not value:
        return value
    return [{**c, "config": sorted(c["config"])} for c in value]


def _recover_cluster_or_exit(
    namespace: str, workloads: set[str], *, kube_context: str | None, kubeconfig: str | None,
) -> K8sCluster:
    """The cluster a k8s install lives on: the one whose `namespace` runs the
    tree's workloads. With --kube-context, that context's cluster, which must
    run them; without, every context of `kube.kubeconfig_files()` is
    searched, and none or several is a refusal. Never the shell's context by
    default: an install recorded against the wrong cluster sends every later
    verb there."""
    from wip_deploy import kube

    try:
        if kube_context is not None:
            cluster = kube.record(kube_context, kubeconfig)
            if not kube.runs_workloads(cluster, namespace, workloads):
                typer.echo(
                    f"error: namespace {namespace!r} on context {kube_context!r} "
                    f"(cluster {cluster.cluster_uid}) does not run this install's "
                    f"workloads ({', '.join(sorted(workloads))}); nothing was written",
                    err=True,
                )
                raise typer.Exit(2)
        else:
            search = kube.find_install_cluster(namespace, workloads)
            if len(search.found) != 1:
                _refuse_cluster_search(namespace, search)
            cluster = search.found[0]
        kube.select(cluster, namespace=namespace, mutating=False)
    except kube.KubeError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(
        f"Cluster:     context {cluster.context!r} (cluster {cluster.cluster_uid}, "
        f"kubeconfig {cluster.kubeconfig}): its namespace {namespace!r} runs this install"
    )
    return cluster


def _refuse_cluster_search(namespace: str, search: Any) -> None:
    if search.found:
        typer.echo(
            f"error: namespace {namespace!r} runs this install's workloads on "
            f"{len(search.found)} clusters; name the one with --kube-context "
            "[--kubeconfig]:",
            err=True,
        )
        for c in search.found:
            typer.echo(f"  context {c.context!r} (cluster {c.cluster_uid}, kubeconfig {c.kubeconfig})", err=True)
    else:
        typer.echo(
            f"error: no cluster reachable from this host runs namespace {namespace!r} "
            f"with this install's workloads ({search.searched} contexts searched in "
            "$KUBECONFIG, ~/.kube/config and ~/.kube/*); name it with --kube-context "
            "[--kubeconfig]",
            err=True,
        )
    for line in search.unreachable:
        typer.echo(f"  did not answer: {line}", err=True)
    raise typer.Exit(2)


def _write_recover_diffs(
    diff_dir: Path, comparison: recover_state.Comparison, disk: dict[str, str], rendered: dict[str, str],
) -> None:
    """One unified diff per differing file (the whole rendered file for one not
    on disk). The files hold secret values: owner-only permissions."""
    import difflib

    diff_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for rel in [*comparison.changed, *comparison.missing]:
        text = "".join(difflib.unified_diff(
            disk.get(rel, "").splitlines(keepends=True), rendered[rel].splitlines(keepends=True),
            fromfile=f"on disk/{rel}", tofile=f"this render/{rel}",
        ))
        target = diff_dir / f"{rel}.diff"
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.touch(mode=0o600)
        target.write_text(text)
    typer.echo(f"Complete diffs: {diff_dir}")


def _refuse_readable_state(folder: Path, name: str) -> None:
    deployment, _reason = _previous_deployment_or_unreadable(folder)
    if deployment is not None:
        typer.echo(
            f"error: {folder / _DEPLOYMENT_STATE_FILENAME} exists and reads: install "
            f"'{name}' has its spec, so there is nothing to recover",
            err=True,
        )
        raise typer.Exit(2)


def _read_install_tree(folder: Path) -> tuple[dict[str, str], recover_state.TreeView]:
    if not folder.is_dir():
        typer.echo(f"error: {folder} does not exist", err=True)
        raise typer.Exit(2)
    disk = recover_state.load_disk_files(folder)
    try:
        return disk, recover_state.read_tree(disk)
    except recover_state.RecoverError as e:
        typer.echo(f"error: {folder}: {e}", err=True)
        raise typer.Exit(2) from e


# Flags of recover-state that override what the tree shows, as the keyword
# arguments of _assemble they set.
_RECOVER_FLAGS = {
    "target": "target", "runtime": "runtime", "variant": "variant",
    "log_level": "log_level", "hostname": "hostname", "tls": "tls",
    "https_port": "https_port", "namespace": "namespace",
    "storage_class": "storage_class", "ingress_class": "ingress_class",
    "ingress_controller": "ingress_controller", "ingress_namespace": "ingress_namespace",
    "tls_secret_name": "tls_secret_name", "registry": "registry", "tag": "tag",
    "add": "add", "remove": "remove", "apps": "apps",
    "app_from_registry": "apps_from_registry", "privileged_app": "privileged_apps",
    "auth_mode": "auth_mode", "auth_gateway": "auth_gateway",
    "secrets_backend": "secrets_backend",
}


def _recover_explicit_flags(given: dict[str, Any]) -> dict[str, Any]:
    """The flags the operator passed, as _assemble keyword arguments."""
    explicit = {
        kw: given[opt] for opt, kw in _RECOVER_FLAGS.items()
        if given[opt] is not None and given[opt] != []
    }
    if given["image_tag"]:
        explicit["tag_overrides"] = _parse_image_tags_or_exit(given["image_tag"])
    if given["app_source"]:
        explicit["app_sources"] = _parse_app_sources_or_exit(given["app_source"])
    if given["cluster_cidr"]:
        explicit["cluster_cidrs"] = given["cluster_cidr"]
    return explicit


def _print_recover_inference(
    inferred: recover_state.Inference, explicit: dict[str, Any], flags: dict[str, Any],
) -> None:
    typer.echo("Spec read from the install's files:")
    for key in sorted(flags):
        origin = "flag" if key in explicit else inferred.sources.get(key, "")
        typer.echo(f"  {key}: {flags[key]!r}  ({origin})")
    for key, value in sorted(inferred.parts.items()):
        if key != "apps" and value:
            origin = {
                "source_checkout": "the source mounts",
                "cluster_ranges": "the app-edge egress policy",
            }.get(key, "the rendered config")
            typer.echo(f"  {key}: {_recover_shown(key, value)!r}  ({origin})")
    for app_name, extra in sorted(inferred.parts.get("apps", {}).items()):
        if extra["namespaces"] or extra["namespace_access"]:
            typer.echo(f"  apps[{app_name}]: {extra!r}  (reservations and its key)")
    typer.echo("Not in the files:")
    for line in inferred.undetermined:
        typer.echo(f"  - {line}")


def _recover_assemble(
    flags: dict[str, Any], *, name: str, root: Path, folder: Path, secrets_location: str | None,
) -> tuple[Deployment, list[Component], list[App]]:
    target = flags.get("target", "compose")
    kwargs: dict[str, Any] = {
        "preset": "standard", "target": target, "runtime": None, "variant": "dev",
        "log_level": None, "hostname": flags.get("hostname") or _resolve_hostname(None, "dev"),
        "tls": "internal", "https_port": None, "data_dir": None, "namespace": "wip",
        "storage_class": DEFAULT_STORAGE_CLASS, "ingress_class": DEFAULT_INGRESS_CLASS,
        "ingress_controller": DEFAULT_INGRESS_CONTROLLER, "ingress_namespace": None, "cluster_cidrs": None,
        "tls_secret_name": "wip-tls", "dev_mode": "simple", "registry": None, "tag": None,
        "tag_overrides": {}, "add": [], "remove": [], "apps": [], "app_sources": {},
        "apps_from_registry": [], "privileged_apps": [], "auth_mode": None,
        "auth_gateway": None, "secrets_backend": None,
    }
    kwargs.update(flags)
    return _assemble(
        **kwargs, secrets_location=secrets_location, repo_root=root, name=name,
    )


def _running_runtime(name: str) -> Runtime:
    """The runtime whose containers this install runs: docker when only docker
    holds its registry container, else podman (the default)."""
    wanted = container_name(name, "registry")
    for runtime in ("podman", "docker"):
        cli_name = container_runtime.cli(runtime)
        if cli_name is None:
            continue
        try:
            out = subprocess.run(
                [cli_name, "ps", "-a", "--filter", f"name=^{wanted}$", "--format", "{{.Names}}"],
                capture_output=True, text=True, timeout=30, check=False,
            ).stdout.split()
        except (OSError, subprocess.SubprocessError):
            continue
        if wanted in out:
            return runtime  # type: ignore[return-value]
    return "podman"


def _print_recover_comparison(
    comparison: recover_state.Comparison,
    fields: list[tuple[str, Any, Any]],
    disk: dict[str, str],
    rendered: dict[str, str],
    secrets: ResolvedSecrets,
) -> None:
    stamp = recover_state.stamped_commit(disk.get(recover_state.RENDER_STAMP))
    current = recover_state.stamped_commit(rendered.get(recover_state.RENDER_STAMP))
    if stamp and stamp != current:
        typer.echo(
            f"note: the files were rendered from commit {stamp}; this render is from "
            f"{current or 'an unknown commit'}. Run from a checkout at {stamp} for "
            "an exact comparison."
        )
    if comparison.matches:
        typer.echo(typer.style("✓ every rendered file matches the install's files", fg=typer.colors.GREEN))
        return
    typer.echo(f"Files that differ: {len(comparison.changed)}; not on disk: {len(comparison.missing)}")
    for rel in comparison.missing:
        typer.echo(f"  missing  {rel}")
    for rel in comparison.changed:
        typer.echo(f"  differs  {rel}")
        if any(v and (v in disk[rel] or v in rendered[rel]) for v in secrets.values.values()):
            typer.echo("      not shown: the file holds secret values (--diff-dir writes the diff)")
        else:
            _echo_short_diff(disk[rel], rendered[rel])
    for field_name, on_disk, candidate in fields:
        typer.echo(typer.style(
            f"✗ {field_name}: the files show {_recover_shown(field_name, on_disk)!r}; "
            f"this spec renders {_recover_shown(field_name, candidate)!r}",
            fg=typer.colors.RED,
        ))


def _echo_short_diff(old: str, new: str, limit: int = 12) -> None:
    import difflib

    lines = [
        line for line in difflib.unified_diff(
            old.splitlines(), new.splitlines(), "on disk", "rendered", lineterm="", n=0,
        )
        if not line.startswith(("---", "+++", "@@"))
    ]
    for line in lines[:limit]:
        typer.echo(f"      {line}")
    if len(lines) > limit:
        typer.echo(f"      … {len(lines) - limit} more line(s)")


def _recover_may_write(
    comparison: recover_state.Comparison,
    fields: list[tuple[str, Any, Any]],
    *,
    write: bool,
    accept_diff: bool,
    unread: list[str] | None = None,
) -> bool:
    """Whether the verb writes, saying why not when it does not. `unread`
    names the flags for values neither the files nor the cluster showed: a
    write needs them passed."""
    if fields:
        typer.echo(
            "error: the spec does not render what the files show (✗ above). Pass "
            "the flag that sets each field; nothing was written.",
            err=True,
        )
        return False
    if write and unread:
        typer.echo(
            "error: neither the files nor the cluster show what these record; pass "
            f"them to write the state: {', '.join(unread)}. Nothing was written.",
            err=True,
        )
        return False
    if not write:
        typer.echo("Dry run: nothing written. Pass --write to write the state.")
        return False
    if not comparison.matches and not accept_diff:
        typer.echo(
            "error: files differ although every spec field matches: the renderer "
            "changed since the files were written. Read the differences; pass "
            "--accept-diff with --write to write the state anyway.",
            err=True,
        )
        return False
    return True


# ────────────────────────────────────────────────────────────────────
# status
# ────────────────────────────────────────────────────────────────────


@app.command()
def status(
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help=(
                "Install directory for compose/dev targets. Defaults to "
                "~/.wip-deploy/<name>/ when --name is used."
            ),
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    namespace: Annotated[
        str | None,
        typer.Option(
            "--namespace", "-n",
            help=(
                "Kubernetes namespace to query. When set, queries k8s "
                "instead of compose. Optional for a k8s install reached by "
                "--name: the target + namespace are auto-detected from the "
                "saved deployer-state. Requires kubectl to be configured "
                "against the target cluster."
            ),
        ),
    ] = None,
    diff: Annotated[
        bool,
        typer.Option(
            "--diff",
            help=(
                "Re-render manifests from the persisted spec and run "
                "`kubectl diff` against the live cluster. K8s only. "
                "Exits 0 on no drift, 1 on drift, 2 on error. Requires "
                "an install dir with a saved spec "
                "(deployment.deployer-state, written by `wip-deploy install`)."
            ),
        ),
    ] = False,
) -> None:
    """Print a compact table of deployed services and their health.

    Compose/dev: reads `compose ps` from the install directory, for the
    install's recorded runtime (podman-compose, or docker compose).
    K8s: reads `kubectl get pods` from the namespace — given via --namespace,
    or auto-detected from the saved deployer-state when reached by --name.

    With `--diff` (k8s only): re-renders manifests from the persisted
    spec and shells out to `kubectl diff` against the live cluster.
    Catches drift from kubectl one-shots, deployer-side renderer
    changes, and edits to wip-component.yaml that haven't been
    re-installed yet.

    Examples:

      wip-deploy status
      wip-deploy status --name wip-dev-local
      wip-deploy status --namespace wip
      wip-deploy status --namespace wip-kb --diff
    """
    name = _resolve_name(
        name,
        target=("k8s" if namespace is not None else None),
        namespace=namespace,
    )

    if diff:
        resolved_dir = install_dir or _default_install_dir(name)
        _do_status_diff(resolved_dir, namespace_override=namespace)
        return

    from wip_deploy.status import (
        StatusError,
        format_table,
        read_compose_status,
        read_k8s_status,
        split_services_and_apps,
    )

    resolved_dir = install_dir or _default_install_dir(name)

    # CASE-364: with no explicit --namespace, auto-detect the target from the
    # persisted deployer-state so `status --name <k8s-install>` works without
    # the operator remembering --namespace. Previously this fell straight to
    # the compose path and errored "not a compose install" on a k8s install
    # (the case's reproduced failure). Reuses the CASE-362 detection helper;
    # falls through to compose on any read error or a non-k8s target.
    if namespace is None:
        saved_target, saved_ns = _read_saved_target_and_namespace(resolved_dir)
        if saved_target == "k8s":
            namespace = saved_ns

    if namespace is not None:
        _select_cluster_for_namespace_verb(resolved_dir, namespace, mutating=False)
        try:
            rows = read_k8s_status(namespace)
        except StatusError as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(1) from e
        typer.echo(f"Namespace: {namespace}")
        typer.echo("")
        typer.echo(format_table(rows))
        return

    try:
        rows = read_compose_status(resolved_dir)
    except StatusError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e
    typer.echo(f"Install dir: {resolved_dir}")

    # CASE-331 Fix C — separate services from apps so the table makes
    # the "did the apps make it back up" question answerable from
    # `wip-deploy status` alone. App names come from the persisted
    # deployer-state; if the state file is missing or unreadable we
    # fall back to the pre-CASE-331 single-table render.
    previous = _try_load_previous_deployment(resolved_dir)
    if previous is None:
        typer.echo("")
        typer.echo(format_table(rows))
        return

    enabled_app_names = {a.name for a in previous.spec.apps if a.enabled}
    services_rows, apps_rows = split_services_and_apps(
        rows, enabled_app_names, previous.metadata.name
    )

    typer.echo("")
    typer.echo("Services:")
    typer.echo(format_table(services_rows))

    if enabled_app_names:
        typer.echo("")
        typer.echo("Apps:")
        if apps_rows:
            typer.echo(format_table(apps_rows))
        else:
            # State declares apps but none are running — surface the
            # gap loudly. This is the post-reboot-without-apps shape
            # the case body called out.
            declared = ", ".join(sorted(enabled_app_names))
            typer.echo(
                typer.style(
                    f"  ⚠ declared but not running: {declared}",
                    fg=typer.colors.YELLOW,
                )
            )


# ────────────────────────────────────────────────────────────────────
# verify (CASE-445 — pre-exposure security check)
# ────────────────────────────────────────────────────────────────────


@app.command()
def verify(
    security: Annotated[
        bool,
        typer.Option(
            "--security",
            help=(
                "Run the pre-exposure security checklist: secret file "
                "permissions, API-key strength, TLS-vs-hostname sanity, "
                "variant-vs-exposure, published host ports, security "
                "headers. Read-only."
            ),
        ),
    ] = False,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help=(
                "Install directory. Defaults to ~/.wip-deploy/<name>/ "
                "when --name is used."
            ),
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help=(
                "Also probe the running install through its public base URL: "
                "every protected route group must refuse a request without "
                "credentials (JSON 401/403/404) and health probes must answer "
                "without one; reporting-sync must run on unprivileged "
                "PostgreSQL roles; the install's canary key (authenticates, "
                "authorized for nothing) must be refused by each service's "
                "privileged and namespace-scoped routes; each enabled app's "
                "own key must be refused outside its namespaces and pass "
                "inside them. Canary writes carry invalid bodies, except the "
                "namespace upsert (it parses first; a missing check would "
                "create 'wip-canary-probe'); app-key writes carry "
                "recognisable values (wip-verify-*, WIP_VERIFY_PROBE). A "
                "failure names anything that may have been written. The "
                "probes send the admin key only to a certificate that "
                "verifies against the install's trust anchor: the system "
                "trust store (tls letsencrypt or external), the internal CA "
                "read from its Caddy container (internal), or the TLS Secret "
                "read from the cluster the install records (k8s "
                "self-signed). Without the "
                "anchor, or when that cluster cannot be selected, the live "
                "checks are reported as not run, a failed check."
            ),
        ),
    ] = False,
    api_key_file: Annotated[
        Path | None,
        typer.Option(
            "--api-key-file",
            help=(
                "File holding the install's admin api-key for the --live "
                "roles check. Defaults to the install's file secret backend."
            ),
        ),
    ] = None,
    canary_key_file: Annotated[
        Path | None,
        typer.Option(
            "--canary-key-file",
            help=(
                "File holding the install's canary key for the --live "
                "authorization probes. Defaults to the install's file secret "
                "backend."
            ),
        ),
    ] = None,
) -> None:
    """Verify an install against a pre-exposure checklist. Read-only.

    Successor to the retired v1 `production-check.sh` (CASE-383/445):
    reads the persisted deployer-state, the rendered artifacts, and the
    secret backend — the things a v2 install actually consists of.

    Run this BEFORE exposing an install beyond the local machine, and
    from the release checklist.

    Exit codes:
      0 — all checks passed
      1 — at least one check failed, or the --live checks could not run
          (no trust anchor, or the install's cluster could not be
          selected); fix-hints printed per failure
      2 — couldn't start (no install / no persisted state)

    Examples:

      wip-deploy verify --security
      wip-deploy verify --security --name wip-prod
      wip-deploy verify --security --live --name dev-test
    """
    if not security:
        typer.echo("nothing to verify: pass --security", err=True)
        raise typer.Exit(2)

    from wip_deploy.verify_security import verify_security

    name = _resolve_name(name)
    resolved_dir = (install_dir or _default_install_dir(name)).expanduser()
    if not resolved_dir.is_dir():
        typer.echo(
            typer.style(f"✗ no install at {resolved_dir}", fg=typer.colors.RED),
            err=True,
        )
        raise typer.Exit(2)

    previous = _try_load_previous_deployment(resolved_dir)
    if previous is None:
        typer.echo(
            typer.style(
                f"✗ no readable deployer-state under {resolved_dir} — "
                "cannot verify an install without its persisted spec",
                fg=typer.colors.RED,
            ),
            err=True,
        )
        raise typer.Exit(2)

    report = verify_security(resolved_dir, previous)

    from wip_deploy.verify_app_keys import app_keys, check_rendered_master_key

    root = _install_repo_root(resolved_dir) or _cwd_repo_root(exit_code=2)
    discovery = _discover_or_exit(root)
    report.results.append(check_rendered_master_key(resolved_dir, previous, discovery.apps))

    if live:
        from wip_deploy.verify_security import (
            read_admin_key,
            read_canary_key,
            verify_live,
        )

        active = {
            c.metadata.name
            for c in discovery.components
            if is_component_active(c, previous)
        }
        admin_key = (
            api_key_file.read_text().strip()
            if api_key_file is not None
            else read_admin_key(resolved_dir, previous)
        )
        canary_key = (
            canary_key_file.read_text().strip()
            if canary_key_file is not None
            else read_canary_key(resolved_dir, previous)
        )
        # Only a self-signed install's trust anchor is the certificate in its
        # TLS Secret, read with kubectl from the cluster the install records;
        # `letsencrypt` and `external` anchor on the system trust store and
        # `internal` on the Caddy CA, so they select no cluster here. A cluster
        # that cannot be selected leaves a self-signed install's live checks not
        # run, reported with every other check, as a missing anchor does.
        from wip_deploy.check_app import CheckResult

        refused = (
            _select_cluster(previous, mutating=False) if anchor_from_cluster(previous) else None
        )
        with _install_trust(previous, install_dir=resolved_dir) if refused is None else contextlib.nullcontext(
            Untrusted(
                f"the install's cluster could not be selected ({refused}), and "
                "its trust anchor is read from that cluster"
            )
        ) as verify:
            if isinstance(verify, Untrusted):
                report.results.append(CheckResult(
                    "live checks", False,
                    f"not run: {verify.why}. They send the admin key, which is never "
                    "sent unverified",
                ))
            else:
                report.results.extend(
                    verify_live(
                        previous, active, admin_key, canary_key=canary_key,
                        app_keys=app_keys(resolved_dir, previous, discovery.apps),
                        verify=verify,
                    )
                )

    typer.echo(f"Security verification: {resolved_dir}")
    typer.echo(
        f"  target={previous.spec.target}  variant={previous.spec.variant}  "
        f"tls={previous.spec.network.tls}  hostname={previous.spec.network.hostname}"
    )
    typer.echo("")
    for r in report.results:
        if r.passed:
            typer.echo(
                typer.style(f"  ✓ {r.name}", fg=typer.colors.GREEN) + f"  {r.message}"
            )
        else:
            typer.echo(
                typer.style(f"  ✗ {r.name}", fg=typer.colors.RED) + f"  {r.message}"
            )
            if r.fix_hint:
                for line in r.fix_hint.split("\n"):
                    typer.echo(f"      {line}")

    typer.echo("")
    if report.ok:
        typer.echo(
            typer.style(
                f"✓ {len(report.results)} check(s) passed.",
                fg=typer.colors.GREEN,
                bold=True,
            )
        )
        raise typer.Exit(0)

    n_failed = len(report.failures)
    typer.echo(
        typer.style(
            f"✗ {n_failed} of {len(report.results)} check(s) failed.",
            fg=typer.colors.RED,
            bold=True,
        )
    )
    raise typer.Exit(1)


# ────────────────────────────────────────────────────────────────────
# rebuild
# ────────────────────────────────────────────────────────────────────


@app.command()
def rebuild(
    services: Annotated[
        list[str],
        typer.Argument(
            help=(
                "One or more service names to rebuild (matches keys under "
                "`services:` in the rendered docker-compose.yaml). At least "
                "one is required."
            ),
        ),
    ],
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help=(
                "Compose install directory. Defaults to "
                "~/.wip-deploy/<name>/."
            ),
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    no_wait: Annotated[
        bool,
        typer.Option(
            "--no-wait",
            help="Don't poll for healthy after rebuild.",
        ),
    ] = False,
    wait_timeout: Annotated[
        int | None,
        typer.Option(
            "--wait-timeout",
            help=(
                "Seconds to wait for healthy. Default: the install's saved "
                "timeout (set by `install --wait-timeout`), else 300."
            ),
        ),
    ] = None,
) -> None:
    """Rebuild and recreate one or more services in an existing install.

    Compose/dev only. Reads the rendered docker-compose.yaml under the
    install directory (no spec, no render — the install must already
    exist) and runs `compose up -d --build --force-recreate <svc>...`
    for the requested services. Polls `compose ps` until each service
    with a healthcheck reports healthy unless `--no-wait` is set.

    This is the verb for Dockerfile or requirements.txt/package.json
    edits — changes that need a new image. On a dev install it first
    re-copies each named component's build context (the component plus
    the wip-auth / wip-archive it bakes in) from the repo the install was
    rendered from, so the image is built from the files as they are now,
    not as they were at the last render; nothing else is re-rendered.
    Source-only edits on a dev
    install need nothing for the uvicorn services: source is bind-mounted
    and hot-reloads within seconds (the dev renderer injects
    WATCHFILES_FORCE_POLLING so --reload works across the bind mount).
    mcp-server and app-edge are mounted but have no watcher, so an edit
    needs `wip-deploy restart <svc>`; the render says so. Restart is also
    the fallback for stacks rendered before that fix shipped.

    Examples:

      wip-deploy rebuild mcp-server
      wip-deploy rebuild registry def-store --name wip-dev-local
    """
    from wip_deploy.apply import ApplyError, rebuild_compose_services

    name = _resolve_name(name)
    target_dir = install_dir or _default_install_dir(name)

    if not services:
        typer.echo("error: at least one service name is required", err=True)
        raise typer.Exit(2)

    refreshed = _refresh_dev_build_contexts(target_dir, list(services))
    if refreshed:
        typer.echo(f"↻ Build context refreshed from the repo: {', '.join(refreshed)}")

    try:
        rebuild_compose_services(
            install_dir=target_dir,
            services=list(services),
            wait=not no_wait,
            timeout_seconds=(
                wait_timeout if wait_timeout is not None else _saved_wait_timeout(target_dir)
            ),
        )
    except ApplyError as e:
        typer.echo(typer.style(f"✗ {e}", fg=typer.colors.RED), err=True)
        raise typer.Exit(1) from e

    _echo_compose_verb_outcome(f"Rebuilt {', '.join(services)}", health_checked=not no_wait)


def _refresh_dev_build_contexts(install_dir: Path, services: list[str]) -> list[str]:
    """On a dev install, re-copy the named services' build contexts from
    the repo the install was rendered from (see
    renderers.dev_simple.refresh_dev_build_contexts). Any other install,
    or one without a readable saved spec, is left as it is."""
    from wip_deploy.renderers.dev_simple import refresh_dev_build_contexts

    deployment = _try_load_previous_deployment(install_dir)
    if deployment is None or deployment.spec.target != "dev":
        return []
    repo_root = _install_repo_root(install_dir) or _cwd_repo_root()
    return refresh_dev_build_contexts(
        install_dir, repo_root, _discover_or_exit(repo_root).components, services,
    )


# ────────────────────────────────────────────────────────────────────
# restart
# ────────────────────────────────────────────────────────────────────


@app.command()
def restart(
    services: Annotated[
        list[str],
        typer.Argument(
            help=(
                "One or more service names to restart (matches keys "
                "under `services:` in the rendered docker-compose.yaml). "
                "At least one is required."
            ),
        ),
    ],
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help=(
                "Compose install directory. Defaults to "
                "~/.wip-deploy/<name>/."
            ),
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
) -> None:
    """Restart one or more services in an existing install.

    Compose/dev only. Reads the rendered docker-compose.yaml under
    the install directory and runs `compose restart <svc>...` — does
    not rebuild the image or recreate the container, just bounces
    the process. Use it to re-import bind-mounted source edits.

    A restart does NOT pick up env or secret changes: the container
    keeps the environment it was created with. After editing the
    install's .env or secrets, use `wip-deploy redeploy` (recreates
    the containers). For Dockerfile or package.json/requirements.txt
    edits use `wip-deploy rebuild` — restart alone won't pick up
    a new image.

    Examples:

      wip-deploy restart react-console
      wip-deploy restart def-store template-store --name wip-dev-local
    """
    from wip_deploy.apply import ApplyError, restart_compose_services

    name = _resolve_name(name)
    target_dir = install_dir or _default_install_dir(name)

    if not services:
        typer.echo("error: at least one service name is required", err=True)
        raise typer.Exit(2)

    try:
        restart_compose_services(
            install_dir=target_dir,
            services=list(services),
        )
    except ApplyError as e:
        typer.echo(typer.style(f"✗ {e}", fg=typer.colors.RED), err=True)
        raise typer.Exit(1) from e

    restarted = ", ".join(services)
    typer.echo(
        typer.style(
            f"✓ Restarted {restarted}", fg=typer.colors.GREEN, bold=True
        )
    )


# ────────────────────────────────────────────────────────────────────
# up
# ────────────────────────────────────────────────────────────────────


@app.command()
def up(
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help=(
                "Compose install directory. Defaults to "
                "~/.wip-deploy/<name>/."
            ),
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    no_wait: Annotated[
        bool,
        typer.Option("--no-wait", help="Skip waiting for healthy."),
    ] = False,
    wait_timeout: Annotated[
        int | None,
        typer.Option(
            "--wait-timeout",
            help=(
                "Seconds to wait for healthy. Default: the install's saved "
                "timeout (set by `install --wait-timeout`), else 300."
            ),
        ),
    ] = None,
) -> None:
    """Bring an existing install back to running, no spec recomputation.

    Compose/dev only. Reads the rendered docker-compose.yaml under the
    install directory and runs `compose up -d` against it — picks up
    exited containers after a host reboot, laptop sleep, or
    podman-machine restart without going through the full
    `install` flow. No rebuild, no re-render, no risk of dropping
    apps that weren't re-specified on the command line (CASE-331
    Fix A; the install flow's destructive shape is the reason this
    subcommand exists).

    For Dockerfile / package.json edits use `wip-deploy rebuild`.
    For spec or component-manifest edits use `wip-deploy install`.

    Examples:

      wip-deploy up
      wip-deploy up --name wip-dev-local
      wip-deploy up --name wip-dev-local --no-wait
    """
    from wip_deploy.apply import ApplyError, up_compose_install

    name = _resolve_name(name)
    target_dir = install_dir or _default_install_dir(name)

    try:
        up_compose_install(
            install_dir=target_dir,
            wait=not no_wait,
            timeout_seconds=(
                wait_timeout if wait_timeout is not None else _saved_wait_timeout(target_dir)
            ),
        )
    except ApplyError as e:
        typer.echo(typer.style(f"✗ {e}", fg=typer.colors.RED), err=True)
        raise typer.Exit(1) from e

    _echo_compose_verb_outcome(f"Brought up install at {target_dir}", health_checked=not no_wait)


def _saved_wait_timeout(install_dir: Path) -> int:
    """How long `up` and `rebuild` wait for health when --wait-timeout is not
    given: the install's saved `spec.apply.timeout_seconds` — its own pace,
    which every apply waits as long — else the spec's default. A state that
    cannot be read is reported, and the default used."""
    from wip_deploy.spec.deployment import ApplySpec

    deployment, reason = _previous_deployment_or_unreadable(install_dir)
    if deployment is not None:
        return deployment.spec.apply.timeout_seconds
    default = ApplySpec().timeout_seconds
    if reason is not None:
        typer.echo(
            f"warning: {reason} — waiting the default {default} s for health.",
            err=True,
        )
    return default


def _echo_compose_verb_outcome(done: str, *, health_checked: bool) -> None:
    """`up`/`rebuild` outcome: green only when health was waited for and held
    (a failed wait raised before this); --no-wait never checked it."""
    if health_checked:
        typer.echo(typer.style(f"✓ {done}", fg=typer.colors.GREEN, bold=True))
    else:
        typer.echo(
            typer.style(
                f"⊙ {done}; health not checked (--no-wait) — `wip-deploy status` shows it.",
                fg=typer.colors.YELLOW,
                bold=True,
            )
        )


# ────────────────────────────────────────────────────────────────────
# stop / start (CASE-475) — reversible, zero-delete halt + resume
# ────────────────────────────────────────────────────────────────────


def _stop_namespace_opt() -> typer.models.OptionInfo:
    return _option(
        "--namespace", "-n",
        help=(
            "Kubernetes namespace to act on. When set, operates on k8s "
            "instead of compose. Optional for a k8s install reached by "
            "--name: the target + namespace are auto-detected from the "
            "saved deployer-state. Requires kubectl configured against "
            "the target cluster."
        ),
    )


@app.command()
def stop(
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    namespace: Annotated[str | None, _stop_namespace_opt()] = None,
) -> None:
    """Halt a running install without deleting anything (CASE-475).

    Run-state only — no render, no rebuild, no spec recompute (the same
    class as `up` / `restart`). Reverse with `wip-deploy start`.

    compose/dev: `compose stop` — stops the containers but keeps them
    (NOT `nuke` / `down`). k8s: scales every wip Deployment AND
    StatefulSet to 0 replicas — PVCs, Services, Ingress, and secrets are
    left intact. Scaling both kinds is deliberate: a bare `kubectl scale
    deployment --all` would leave the storage StatefulSets
    (mongodb/postgres/garage/nats/dex) running. The target + namespace are
    auto-detected from the saved deployer-state when reached by --name;
    pass --namespace to address a k8s install directly.

    Useful for cutovers, idle/cost parking, and maintenance windows
    without the `nuke` + re-`install` round trip.

    Examples:

      wip-deploy stop
      wip-deploy stop --name wip-dev-local
      wip-deploy stop --namespace wip-kb
    """
    from wip_deploy.apply import ApplyError, stop_install

    name = _resolve_name(
        name,
        target=("k8s" if namespace is not None else None),
        namespace=namespace,
    )
    resolved_dir = install_dir or _default_install_dir(name)

    # No explicit --namespace: auto-detect the target from the persisted
    # deployer-state so `stop --name <k8s-install>` works without the
    # operator remembering --namespace (mirrors `status`, CASE-364). Falls
    # through to compose on any read error or a non-k8s target.
    if namespace is None:
        saved_target, saved_ns = _read_saved_target_and_namespace(resolved_dir)
        if saved_target == "k8s":
            namespace = saved_ns

    target = "k8s" if namespace is not None else "compose"
    if namespace is not None:
        _select_cluster_for_namespace_verb(resolved_dir, namespace, mutating=True)

    try:
        stop_install(
            install_dir=resolved_dir, target=target, namespace=namespace
        )
    except ApplyError as e:
        typer.echo(typer.style(f"✗ {e}", fg=typer.colors.RED), err=True)
        raise typer.Exit(1) from e

    where = (
        f"namespace {namespace}" if target == "k8s"
        else f"install at {resolved_dir}"
    )
    typer.echo(
        typer.style(f"✓ Stopped {where}", fg=typer.colors.GREEN, bold=True)
    )


@app.command()
def start(
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    namespace: Annotated[str | None, _stop_namespace_opt()] = None,
) -> None:
    """Bring a stopped install back to running (CASE-475).

    The reciprocal of `wip-deploy stop` — run-state only, no render, no
    rebuild, no spec recompute.

    compose/dev: `compose start` — revives the stopped containers. k8s:
    scales every wip Deployment AND StatefulSet back to 1 replica (the
    renderer's count). The target + namespace are auto-detected from the
    saved deployer-state when reached by --name; pass --namespace to
    address a k8s install directly.

    For a post-reboot compose recovery that picks up *exited* containers
    use `wip-deploy up`; `start` is specifically the resume half of a
    `stop`.

    Examples:

      wip-deploy start
      wip-deploy start --name wip-dev-local
      wip-deploy start --namespace wip-kb
    """
    from wip_deploy.apply import ApplyError, start_install

    name = _resolve_name(
        name,
        target=("k8s" if namespace is not None else None),
        namespace=namespace,
    )
    resolved_dir = install_dir or _default_install_dir(name)

    if namespace is None:
        saved_target, saved_ns = _read_saved_target_and_namespace(resolved_dir)
        if saved_target == "k8s":
            namespace = saved_ns

    target = "k8s" if namespace is not None else "compose"
    if namespace is not None:
        _select_cluster_for_namespace_verb(resolved_dir, namespace, mutating=True)

    try:
        start_install(
            install_dir=resolved_dir, target=target, namespace=namespace
        )
    except ApplyError as e:
        typer.echo(typer.style(f"✗ {e}", fg=typer.colors.RED), err=True)
        raise typer.Exit(1) from e

    where = (
        f"namespace {namespace}" if target == "k8s"
        else f"install at {resolved_dir}"
    )
    typer.echo(
        typer.style(f"✓ Started {where}", fg=typer.colors.GREEN, bold=True)
    )


# ────────────────────────────────────────────────────────────────────
# register-app / unregister-app (CASE-356)
#
# Per-operator local-app-source registry at `~/.wip-deploy/apps/`.
# Each entry is a one-key YAML file pointing at the app's local
# checkout. `wip-deploy install --target dev` consults the directory
# automatically; CLI `--app-source NAME=PATH` overrides on a per-
# invocation basis.
# ────────────────────────────────────────────────────────────────────


@app.command("register-app")
def register_app_cmd(
    app_name: Annotated[
        str,
        typer.Argument(
            help="App name (kebab-case, matches metadata.name in wip-app.yaml)."
        ),
    ],
    path: Annotated[
        Path,
        typer.Option(
            "--path",
            help=(
                "Absolute path to the app's source checkout. The directory "
                "must exist. Used as the build context for `--target dev` "
                "installs that enable this app."
            ),
        ),
    ],
) -> None:
    """Register a local source path for an app (CASE-356 Phase 1).

    Writes `~/.wip-deploy/apps/<name>.yaml`. Future `wip-deploy install
    --target dev --app <name>` invocations discover the path automatically
    — no need to re-type `--app-source NAME=PATH` on every install. CLI
    `--app-source` still wins per invocation, useful for testing a
    branch from a different checkout.

    Idempotent: re-running with the same name overwrites the entry
    (how you migrate a moved checkout). Operators can also edit the
    YAML file by hand.

    Examples:

      wip-deploy register-app react-console --path /Users/peter/Development/WIP-ReactConsole
      wip-deploy register-app wip-kb --path /Users/peter/Development/WIP-KB
    """
    from wip_deploy.app_registry import AppRegistryError, register_app

    try:
        entry_file = register_app(app_name, path)
    except AppRegistryError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e

    typer.echo(
        typer.style(
            f"✓ Registered {app_name!r} → {path.expanduser().resolve()}\n"
            f"  {entry_file}",
            fg=typer.colors.GREEN,
        )
    )


@app.command("unregister-app")
def unregister_app_cmd(
    app_name: Annotated[
        str,
        typer.Argument(help="App name to unregister."),
    ],
) -> None:
    """Remove an app's local-source registration (CASE-356 Phase 1).

    Deletes every file under `~/.wip-deploy/apps/` that registers the app
    (by the `name` it holds, as installs read it, not by filename). Silent +
    idempotent when there is none — safe to call repeatedly.

    Examples:

      wip-deploy unregister-app wip-kb
    """
    from wip_deploy.app_registry import AppRegistryError, unregister_app

    try:
        existed = unregister_app(app_name)
    except AppRegistryError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    if existed:
        typer.echo(
            typer.style(f"✓ Unregistered {app_name!r}", fg=typer.colors.GREEN)
        )
    else:
        typer.echo(f"⊙ {app_name!r} was not registered — no change.")


# ────────────────────────────────────────────────────────────────────
# validate-manifest (CASE-353)
#
# Validates a single `wip-app.yaml` against the current WIP root's
# discovered components/apps — schema (Pydantic on `App`) plus the rules a
# manifest can be judged by on its own (references, name, label, from_spec,
# operator-supplied secrets). The `/deploy ready` slash command wraps it;
# APP-YACs can run it standalone too. The install's rules that need the
# install are validate_manifest.INSTALL_ONLY_RULES; no build context, no env
# value resolution, no live cluster.
# ────────────────────────────────────────────────────────────────────


@app.command("validate-manifest")
def validate_manifest_cmd(
    manifest_path: Annotated[
        Path,
        typer.Argument(
            help=(
                "Path to a `wip-app.yaml` file, or a directory containing "
                "one. The validator reads the file but never modifies it."
            ),
        ),
    ],
    repo_root: Annotated[
        Path | None,
        typer.Option(
            "--repo-root",
            help=(
                "WIP repo root to discover components/apps against. "
                "Defaults to the repo containing the running wip-deploy "
                "installation; when that install sits outside any checkout (a "
                "wheel or pipx install), the working directory is used "
                "instead and the substitution is announced."
            ),
        ),
    ] = None,
) -> None:
    """Validate an external `wip-app.yaml` against the current WIP root.

    Answers "would this manifest be accepted by the deployer?" for every
    rule a manifest can be judged by on its own — without staging the
    manifest into the WIP repo first.
    Use it from an APP-YAC's repo to verify a draft manifest before
    asking an operator to integrate it.

    Two layers of validation:

      1. Schema — Pydantic validation on the `App` model. Catches
         missing fields, wrong types, bad enum values.
      2. References — names in `from_component*` and `depends_on` must be
         a discovered component or app, the app's name must not be a
         component's, and its label must not be another app's (the label
         names its origin). Every `from_spec` must name a value the spec
         context provides, and an operator-supplied secret must not be a
         name the deployer, the app's own key or another owner in this repo
         uses. Any reference that doesn't resolve is flagged with the list of
         valid alternatives.

    Not checked here: the rules that depend on the install, which a passing
    run lists. Out of scope: build context, whether a secret exists, live
    cluster state.

    Exit codes:
      0  Manifest passes schema + reference validation.
      1  Validation failed, or the resolved root holds no WIP manifests —
         a root that discovers nothing validates every reference against
         nothing, so it is a failure, not a pass (errors to stderr).
      2  Could not load the manifest (file missing, YAML parse error,
         not a YAML mapping) or find a WIP repo root at all.

    Examples:

      wip-deploy validate-manifest /Users/peter/Development/WIP-KB/wip-app.yaml
      wip-deploy validate-manifest /Users/peter/Development/WIP-KB
      wip-deploy validate-manifest ./apps/react-console/wip-app.yaml --repo-root .
    """
    from wip_deploy.validate_manifest import (
        ManifestLoadError,
        resolve_manifest_path,
        validate_manifest,
    )

    try:
        resolved = resolve_manifest_path(manifest_path)
    except ManifestLoadError as e:
        typer.echo(f"error: {e.message}", err=True)
        raise typer.Exit(2) from None

    if repo_root is None:
        try:
            # The help promises the repo this wip-deploy was installed *from*, so
            # the walk starts at the package, not at the operator's cwd: run from
            # an app checkout, a cwd walk finds that repo instead, and every
            # reference in the manifest then reads as unresolved.
            repo_root = find_repo_root(Path(__file__).resolve().parent)
        except FileNotFoundError:
            # Only an editable install puts the package inside a checkout. From a
            # wheel or pipx install the walk starts in site-packages and finds
            # nothing, which would stop an operator standing in a WIP repo — so
            # fall back to the cwd walk, announced: the root it yields is not the
            # repo this command's help names, and the operator should know which
            # repo its references were validated against.
            typer.echo(
                "note: this wip-deploy installation does not live in a WIP checkout "
                "(a wheel or pipx install?), so the repo root is taken from the "
                "working directory. Pass --repo-root to name it.",
                err=True,
            )
            repo_root = _cwd_repo_root(exit_code=2)
    elif not repo_root.is_dir():
        typer.echo(
            f"error: --repo-root {repo_root} is not a directory",
            err=True,
        )
        raise typer.Exit(2)

    # A root holding no manifests checks every reference against nothing and
    # passes; the guard every other verb uses names the real cause instead.
    _discover_or_exit(repo_root)

    try:
        app_obj, errors = validate_manifest(resolved, repo_root)
    except ManifestLoadError as e:
        typer.echo(f"error: {e.message}", err=True)
        raise typer.Exit(2) from None

    if errors:
        typer.echo(
            typer.style(
                f"✗ {resolved}: {len(errors)} validation error"
                f"{'s' if len(errors) != 1 else ''}",
                fg=typer.colors.RED,
                bold=True,
            ),
            err=True,
        )
        for err in errors:
            typer.echo(err.format(), err=True)
        raise typer.Exit(1)

    assert app_obj is not None  # errors empty → app populated
    typer.echo(
        typer.style(
            f"✓ {resolved}: {app_obj.metadata.name!r} manifest is valid",
            fg=typer.colors.GREEN,
            bold=True,
        )
    )
    from wip_deploy.validate_manifest import INSTALL_ONLY_RULES

    typer.echo("  Checked at install, not here: the rules that depend on the install:")
    for rule in INSTALL_ONLY_RULES:
        typer.echo(f"    - {rule}")


# ────────────────────────────────────────────────────────────────────
# add-app / remove-app / add-module / remove-module (CASE-313)
#
# Additive mutation verbs. Load the persisted deployment-state, mutate
# the named field (apps or modules.optional), re-discover, validate,
# render, apply, persist. Lets the operator add WIP-KB without
# re-specifying every existing --app-source flag, and remove an app
# cleanly without dropping the rest of the install by accident.
# Symmetric to the CASE-331 Fix B drop-warning: that case made the
# silent destructive shape loud; these verbs make additive change
# the documented happy path.
# ────────────────────────────────────────────────────────────────────


def _note_repo_root_move(
    root: Path, stamped: Path, deployment: Deployment, *, will_persist: bool,
) -> None:
    """An explicit root that differs from the stamped one moves the install:
    discovery, the re-stamped state and — on the dev target — the
    bind-mounted source all follow the flag. Legitimate, but never silent.
    A read-only verb re-stamps nothing, and says so."""
    mounts = " and the dev source mounts" if deployment.spec.target == "dev" else ""
    restamp = (
        f"manifests{mounts} now come from {root}, and the install is re-stamped to it"
        if will_persist
        else f"this read uses {root}'s manifests; the install is not changed"
    )
    typer.echo(
        f"note: --repo-root {root} differs from the checkout this install "
        f"was stamped with ({stamped}); {restamp}.",
        err=True,
    )


def _load_and_discover_for_mutation(
    install_name: str | None,
    install_dir: Path | None,
    repo_root: Path | None = None,
    *,
    will_persist: bool = True,
) -> tuple[str, Path, Deployment, list[Component], list[App], Path]:
    """Shared prelude for the additive verbs. A read-only caller passes
    `will_persist=False`: it re-stamps nothing, so the note says so.

    Resolves the install dir, loads the persisted Deployment (exits
    cleanly if missing — additive verbs only make sense against an
    existing install), discovers components + apps in the WIP repo,
    and returns the tuple. Errors hit typer.Exit with actionable
    messages.

    Discovery-root resolution (CASE-459): `--repo-root` flag > root
    stamped into the deployer-state envelope at install time > .git
    walk from cwd. The cwd walk alone matched ANY git repo — run from
    an app checkout it "succeeded" with the wrong root, discovery came
    back empty, and validation emitted misdirecting per-item
    "unknown component/app (known: [])" errors.
    """
    resolved_name = _resolve_name(install_name)
    target_dir = install_dir or _default_install_dir(resolved_name)
    deployment = _load_deployment(target_dir)

    # Discover against the WIP repo root — components/apps may have
    # been added since the last install (which is exactly what the
    # operator is trying to use here).
    root = repo_root
    stamped = _load_state_repo_root(target_dir)
    if root is None:
        root = _install_repo_root(target_dir)
    elif stamped is not None and stamped.resolve() != root.resolve():
        _note_repo_root_move(root, stamped, deployment, will_persist=will_persist)
    if root is None:
        root = _cwd_repo_root()

    discovery = _discover_or_exit(root)

    # The resolved root rides along so the verb's persist re-stamps it —
    # a successful mutation heals a pre-CASE-459 (unstamped) state file.
    return (
        resolved_name,
        target_dir,
        deployment,
        discovery.components,
        discovery.apps,
        root.resolve(),
    )


def _apply_and_persist_mutation(
    deployment: Deployment,
    components: list[Component],
    apps_list: list[App],
    target_dir: Path,
    action_label: str,
    services_scope: list[str] | None = None,
    repo_root: Path | None = None,
    regenerate: frozenset[str] = frozenset(),
    removes_workloads: bool = False,
    after_persist: Callable[[], None] | None = None,
    show_notes: bool = False,
) -> None:
    """Shared post-mutation lifecycle: validate → render → apply → persist.

    Mirrors the back half of `install` but starts from a fully-mutated
    Deployment loaded off disk rather than reconstructed from CLI
    flags. The render+apply path is the same; persistence overwrites
    the deployment-state with the mutated spec so subsequent verbs
    see the latest.

    `services_scope`: scope the apply to the named services instead of
    a full-stack re-up/re-apply — see `apply_compose` and `apply_k8s`.
    App verbs pass it; module verbs deliberately do NOT — flipping a
    module changes OTHER services' rendered env (e.g. NATS_URL appears
    on document-store when nats arrives via from_component), so the
    full apply is semantically required there. On k8s a scope, empty or
    not, narrows the apply: "kubectl apply is already incremental" is not
    a substitute for scoping (a full-tree apply recreates unrelated
    drifted manifests — a one-app tag roll once bounced mongodb as
    collateral). An empty scope with nothing widened (group-map,
    app-namespace) applies the shared files alone there; only None applies
    the whole tree.

    `removes_workloads`: the mutation drops workloads from the render
    (remove-app, remove-module). On k8s they go only through the full apply's
    prune — the removed Deployment or StatefulSet and its Service — so such a
    mutation always applies the whole tree there, however its scope was widened
    and whether it arrived scoped at all, and says so: a widened scope is a
    scoped apply, which never prunes, and the removed workload kept running.
    That apply waits for every workload, as any whole-tree apply does. A volume
    claim is never in the prune, removal or not: the claims the render no longer
    names stay, and the apply names each with the command that deletes it.

    A scope is widened, never trusted blindly: services outside it whose
    rendered configuration changed (a secret they read, the router's
    routes, MongoDB's user set) are added to it, so the change goes live
    now instead of on their next unrelated restart.

    `regenerate` names secrets the verb deliberately replaces (rotate-key);
    every other secret must match what the install runs (see
    `_ensure_secrets_via_spec`). Values generated on this run are written once
    the render has succeeded: a render refusal leaves no secrets behind that no
    install runs.

    `after_persist` runs whenever the mutated spec is saved: after a
    successful apply, and also when the apply failed after it had already
    changed the running install (that failure saves the spec too). A verb
    whose cleanup has to follow the saved spec puts the cleanup here. If it
    ran only after a successful return, a failure that saved the spec would
    skip it. remove-app is the case: its spec no longer lists the app, so a
    re-run of the verb could not remove the container; only a full
    `redeploy` or `install` did.
    """
    _validate_or_exit(deployment, components, apps_list, install_dir=target_dir)
    _refuse_sourceless_dev_apps(deployment)

    _select_cluster_or_exit(deployment, mutating=True)
    # Values are resolved in memory here and written only once the render below
    # has succeeded: a refusal must not leave the store holding secrets no
    # install runs.
    secrets = _ensure_secrets_via_spec(
        deployment, components, apps_list,
        install_dir=target_dir, regenerate=regenerate, persist=False,
    )
    _refuse_runtime_reservation_collisions(deployment, apps_list, secrets, install_dir=target_dir)
    _refuse_attachment_collisions(deployment, apps_list, secrets, install_dir=target_dir)
    # CASE-355: surface render-time errors cleanly through the additive
    # verbs too — an app whose image the target cannot produce still fails
    # the render of `add-module`, `redeploy` and friends.
    try:
        tree = _render_tree(
            deployment, components, apps_list, secrets, repo_root=repo_root,
            show_notes=show_notes,
        )
    except (ValueError, LookupError) as e:
        # LookupError: an env reference to an inactive component, as in install.
        typer.echo(
            # action_label is the success sentence a finished change prints
            # ("Added app 'x' to <install>"); this change was not made.
            typer.style(
                f"✗ not done: {action_label} — the render refused: {e}",
                fg=typer.colors.RED, bold=True,
            ),
            err=True,
        )
        raise typer.Exit(2) from e
    _persist_generated_secrets(deployment, secrets)

    whole_tree_announced = False
    if services_scope is not None and _k8s_render_predates_front_door(
        deployment, target_dir
    ):
        # The previous render routed with per-route Ingresses straight to the
        # backends. Only a full apply prunes them; a scoped one would leave
        # them shadowing the front door, blocked by the new NetworkPolicy.
        typer.echo(
            "This install was last applied before wip-caddy became the k8s front "
            "door: applying the whole install once (with prune) instead of only "
            + (", ".join(services_scope) or "the shared configuration") + "."
        )
        services_scope = None
        whole_tree_announced = True

    if removes_workloads and deployment.spec.target == "k8s":
        # A removal may arrive scoped (remove-app's config-only scope) or
        # unscoped (remove-module passes no scope at all); either way this is
        # the whole install here, and the operator hears it beforehand.
        if not whole_tree_announced:
            typer.echo(
                "Applying the whole install (with prune): on k8s that is how the "
                "removed workloads are deleted. Volume claims are kept. It waits "
                "for every workload and re-runs the post-install hooks."
            )
        services_scope = None

    if services_scope is not None:
        widened = changed_outside_scope(
            tree, target_dir, deployment.spec.target, services_scope,
        )
        if widened:
            typer.echo(
                "Also applying " + ", ".join(widened)
                + ": this change adds them or alters configuration they read at start."
            )
            services_scope = [*services_scope, *widened]

    apply_fn = apply_k8s if deployment.spec.target == "k8s" else apply_compose
    apply_kwargs: dict[str, Any] = {}
    if deployment.spec.target != "k8s" or services_scope is not None:
        apply_kwargs["services_scope"] = services_scope
    try:
        result = apply_fn(
            deployment=deployment,
            components=components,
            apps=apps_list,
            tree=tree,
            install_dir=target_dir,
            **apply_kwargs,
        )
    except ApplyError as e:
        # CASE-455: see the install command — post-mutation failures must
        # persist the applied spec or state diverges from reality.
        if getattr(e, "mutated", False):
            _persist_deployment(deployment, target_dir, repo_root=repo_root, secrets=secrets)
            typer.echo(
                "deployer-state persisted: the apply changed the running "
                "deployment before failing",
                err=True,
            )
            if after_persist is not None:
                after_persist()
            # The change is in place and saved; only a later step failed. A
            # bare "failed" would tell the operator the change did not happen.
            failure = (
                f"✗ {action_label} — the change is applied and saved, but a "
                f"later step of the apply failed: {e}"
            )
        else:
            failure = f"✗ {action_label} failed: {e}"
        typer.echo(
            typer.style(failure, fg=typer.colors.RED, bold=True),
            err=True,
        )
        raise typer.Exit(1) from e

    _persist_deployment(deployment, target_dir, repo_root=repo_root, secrets=secrets)
    if after_persist is not None:
        after_persist()

    _echo_apply_outcome(result, action_label, action_label)
    _echo_skipped_post_install(result)


def _for_this_run(deployment: Deployment, *, no_wait: bool) -> Deployment:
    """The deployment one install run applies: with --no-wait, a copy that does
    not wait. The caller saves the original, so the flag never reaches a later
    apply (redeploy, add-app, …), which would otherwise skip both the health
    wait and the post-install hooks."""
    if not no_wait:
        return deployment
    applied = deployment.model_copy(deep=True)
    applied.spec.apply.wait = False
    return applied


def _echo_apply_outcome(result: ApplyResult, done: str, what: str) -> None:
    """Green only when health was checked and held; --no-wait never checked."""
    if not result.health_checked:
        typer.echo(
            typer.style(
                f"⊙ {what} applied; health not checked (--no-wait) — "
                f"`wip-deploy status` shows it.",
                fg=typer.colors.YELLOW,
                bold=True,
            )
        )
    elif result.healthy:
        typer.echo(typer.style(f"✓ {done}.", fg=typer.colors.GREEN, bold=True))
    else:
        typer.echo(
            typer.style(
                f"⚠ {what} finished, but not all services reached healthy",
                fg=typer.colors.YELLOW,
                bold=True,
            )
        )


def _refuse_sourceless_dev_apps(deployment: Deployment) -> None:
    """Refuse a verb applying a saved dev install that lists an enabled app
    with neither a checkout nor the registry opt-in.

    The dev renderer cannot produce such an app's image and raises on it, so
    the run aborts either way; only the advice differs. The renderer names
    `install`'s flags (`--app-source NAME=PATH`, `--app-from-registry NAME`)
    and a re-install — right for `install` and `render`, which build their
    spec from flags and never come through here, but nothing a verb editing an
    existing install accepts. This names the per-app routes, with this
    install's `--name`.

    Runs after the verb's own mutation and before anything reaches the cluster
    or the secret store, so `remove-app` of such an app is a way out rather
    than another refusal.
    """
    if deployment.spec.target != "dev":
        return
    dev = deployment.spec.platform.dev
    bound = (set(dev.app_sources) | set(dev.apps_from_registry)) if dev else set()
    unbound = sorted(
        a.name for a in deployment.spec.apps
        if a.enabled and a.name not in bound
    )
    if not unbound:
        return

    install_name = deployment.metadata.name
    for app_name in unbound:
        typer.echo(
            f"error: app {app_name!r} is enabled in this install but has no "
            "source for --target dev, so nothing can render it. Either: (a) "
            f"`wip-deploy add-app {app_name} --app-source <path-to-checkout> "
            f"--name {install_name}`, (b) `wip-deploy add-app {app_name} "
            f"--app-from-registry --name {install_name}`, or (c) "
            f"`wip-deploy remove-app {app_name} --name {install_name}`.",
            err=True,
        )
    raise typer.Exit(2)


def _refuse_unworkable_dev_app(
    app_name: str,
    install_name: str,
    *,
    source: Path | None,
    from_registry: bool,
    tag: str | None,
    dev_plat: DevPlatform | None,
    enabled: bool,
) -> None:
    """Stop an `add-app` whose result the dev renderer cannot honour.

    `enabled` says whether the install already runs the app: only then is
    taking it out of the install (`remove-app`) a way out.

    A dev app is built from its `app_sources` checkout, or pulls its registry
    image only when named in `apps_from_registry`; with neither the render
    refuses the install. (`build_context` is no third path for apps:
    `_resolve_build_context` returns None for them.) A `--tag` reaches a
    container only through the registry image — a locally built app renders as
    `<image>:dev-<install>` — so recording one against a source-bound app
    persists an intent that never takes effect and reports it as done.

    Named in `add-app` syntax: what the renderer advises (`--app-source
    NAME=PATH`, `--app-from-registry NAME`) is `install`'s, and this verb takes
    neither a name nor that form. Runs before any mutation, so a refusal leaves
    the spec describing what the install still runs.
    """
    checkout = dev_plat.app_sources.get(app_name) if dev_plat is not None else None
    if source is not None:
        checkout = source
    opted_in = from_registry or bool(
        dev_plat and app_name in dev_plat.apps_from_registry
    )

    if from_registry and checkout is not None:
        typer.echo(
            f"error: --app-from-registry cannot take effect for {app_name!r}: "
            + (
                f"--app-source points it at {checkout}, and dev builds the app "
                "from the checkout."
                if source is not None
                else f"this install builds it from {checkout}."
            ),
            err=True,
        )
        typer.echo(
            "  Pass one or the other."
            if source is not None
            else (
                f"  To follow published images instead: `wip-deploy remove-app "
                f"{app_name} --name {install_name}`, then `wip-deploy add-app "
                f"{app_name} --app-from-registry --name {install_name}`."
            ),
            err=True,
        )
        raise typer.Exit(2)

    if checkout is None and not opted_in:
        if enabled:
            typer.echo(
                f"error: app {app_name!r} is enabled but has no source for "
                "--target dev. Either: (a) pass --app-source <path-to-checkout> "
                "to bind-mount the app's source, (b) pass --app-from-registry to "
                "run its published image, or (c) take the app out of the install "
                f"with `wip-deploy remove-app {app_name} --name {install_name}`.",
                err=True,
            )
        else:
            typer.echo(
                f"error: app {app_name!r} has no source for --target dev, so "
                "adding it would leave it nothing to run. Either: (a) pass "
                "--app-source <path-to-checkout> to bind-mount the app's source, "
                "or (b) pass --app-from-registry to run its published image.",
                err=True,
            )
        raise typer.Exit(2)

    if tag is not None and checkout is not None:
        # An app both opted into the registry and pointed at a checkout is
        # built from the checkout: the renderer tests source first.
        typer.echo(
            f"error: app {app_name!r} is built from source in this dev install "
            f"(--app-source points it at {checkout}) — --target dev renders its "
            f"image as <image>:dev-{install_name}, so --tag {tag!r} would be "
            "remembered and reported without ever reaching a container.",
            err=True,
        )
        typer.echo(
            f"  To have this install follow published images for {app_name}, "
            f"drop the source and re-add it with the opt-in: `wip-deploy "
            f"remove-app {app_name} --name {install_name}` then `wip-deploy "
            f"add-app {app_name} --app-from-registry --tag {tag} --name "
            f"{install_name}`. Tag rolls are for compose and k8s installs, "
            "where the image comes from the registry.",
            err=True,
        )
        raise typer.Exit(2)


@app.command("add-app")
def add_app(
    app_name: Annotated[
        str,
        typer.Argument(
            help="Name of the app to enable (matches `apps/<name>/wip-app.yaml`)."
        ),
    ],
    source: Annotated[
        Path | None,
        typer.Option(
            "--app-source",
            "--source",
            help=(
                "Local checkout path for hot-reload (dev target only). "
                "Bind-mounts the source into the app container and runs "
                "the app's Dockerfile.dev. Equivalent to `--app-source "
                "NAME=PATH` on install."
            ),
        ),
    ] = None,
    from_registry: Annotated[
        bool,
        typer.Option(
            "--app-from-registry",
            help=(
                "Run the app from its registry image instead of building it "
                "locally (dev target only). Dev refuses an app that has "
                "neither a local source nor this opt-in, so it is how a "
                "stable app you are not iterating on joins a dev install. "
                "On/off: the app is the command's argument, so no name "
                "follows it (install takes `--app-from-registry NAME`). "
                "Mutually exclusive with `--app-source`. The image is pulled "
                "from the install's registry (`install --registry`), which a "
                "dev install made without one does not have."
            ),
        ),
    ] = False,
    tag: Annotated[
        str | None,
        typer.Option(
            "--tag",
            "--image-tag",
            help=(
                "Image tag override for this app, written to "
                "`spec.images.tag_overrides` in the same mutation that "
                "enables it. Name it when the app's image is not published "
                "at the install's base tag — without it the app renders at "
                "`spec.images.tag`, and a missing image rides the whole "
                "health wait in ImagePullBackOff. Needs "
                "`--app-from-registry` on a dev target: an app built from "
                "source renders as `<image>:dev-<install>`, so a tag would "
                "reach no container."
            ),
        ),
    ] = None,
    privileged: Annotated[
        bool,
        typer.Option(
            "--privileged",
            help=(
                "Let the app hold the install's master key (admin on every "
                "namespace). Required for an app whose manifest declares "
                "privileged_key: true, such as react-console; also grants it "
                "on an app already enabled."
            ),
        ),
    ] = False,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Add an app to an existing install without dropping anything else.

    Loads the persisted spec, appends the named app, re-discovers,
    re-renders, re-applies, and overwrites the deployment-state.
    The rest of the install (other apps, optional modules, secrets,
    network) is preserved untouched. `--tag` sets the app's
    image-tag override in the same mutation — one render, one apply —
    for apps whose images are built on their own cadence and don't
    exist at the install's base tag.

    An app the install does not already run gets a new key of its own
    (`app-<name>`), never the one an earlier enablement had. The command then
    waits for the Registry to accept that key — up to about three minutes on
    k8s, where the key file only reaches the Registry when the kubelet
    refreshes its mount, and the app is refused with 401 until it does — and
    fails if the key is still unknown once that window has passed.

    On a dev target the app must have a source: a local checkout
    (`--app-source`) or, deliberately, its published registry image
    (`--app-from-registry`). An app with neither is refused before anything
    is written, because the dev renderer refuses it too.

    Examples:

      wip-deploy add-app react-console --privileged --name wip-dev-local
      wip-deploy add-app wip-kb --app-source /Users/peter/Development/WIP-KB
      wip-deploy add-app wip-kb --app-from-registry --tag 20261113d --name tc01
      wip-deploy add-app wip-aa --tag 20261018a --name prod-test
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    # Verify the named app actually has a manifest in the WIP repo.
    available = {a.metadata.name for a in apps_list}
    if app_name not in available:
        typer.echo(
            f"error: app {app_name!r} not found in `apps/*/wip-app.yaml`. "
            f"Available: {', '.join(sorted(available)) or '(none)'}",
            err=True,
        )
        raise typer.Exit(2)

    if tag is not None:
        tag = tag.strip()
        if not tag:
            typer.echo("error: --tag must be a non-empty image tag", err=True)
            raise typer.Exit(2)

    # source override only makes sense for dev target.
    if source is not None:
        # Resolve where it was typed, the way `install`'s parser does
        # (`_parse_app_sources`). A path stored as given lands in the spec and
        # later renders as `build.context: <relative>`, which compose resolves
        # against the compose file's own directory — the install dir — not the
        # cwd the operator typed it in. expanduser also covers a quoted '~',
        # which typer leaves literal and the is_dir() check below would reject.
        source = source.expanduser().resolve()
    if source is not None and deployment.spec.target != "dev":
        typer.echo(
            f"error: --app-source is only valid for target=dev "
            f"(this install's target is {deployment.spec.target!r})",
            err=True,
        )
        raise typer.Exit(2)
    if source is not None and not source.is_dir():
        typer.echo(f"error: --app-source path is not a directory: {source}", err=True)
        raise typer.Exit(2)
    # The registry opt-in is the dev target's escape hatch: compose and k8s
    # take the registry image anyway, so there it would name nothing.
    if from_registry and deployment.spec.target != "dev":
        typer.echo(
            f"error: --app-from-registry is only valid for target=dev "
            f"(this install's target is {deployment.spec.target!r})",
            err=True,
        )
        raise typer.Exit(2)

    # Already-enabled is a friendly no-op; flipping disabled → enabled
    # is a real mutation — and so is a --tag, --app-source or
    # --app-from-registry on an app that is already enabled (the tag path
    # then behaves like app-deploy).
    existing = next((a for a in deployment.spec.apps if a.name == app_name), None)
    grants = privileged and not (existing is not None and existing.privileged)
    if (existing is not None and existing.enabled and source is None and tag is None
            and not from_registry and not grants):
        typer.echo(
            f"⊙ app {app_name!r} is already enabled in this install — no change."
        )
        return

    if deployment.spec.target == "dev":
        _refuse_unworkable_dev_app(
            app_name,
            resolved_name,
            source=source,
            from_registry=from_registry,
            tag=tag,
            dev_plat=deployment.spec.platform.dev,
            enabled=existing is not None and existing.enabled,
        )

    # An app the install does not run yet gets a key of its own made for it
    # now, never one an earlier enablement left in the store.
    fresh_key = (
        _app_key(apps_list, app_name)
        if existing is None or not existing.enabled
        else None
    )
    if existing is None:
        deployment.spec.apps.append(AppRef(name=app_name, enabled=True, privileged=privileged))
    else:
        existing.enabled = True
        existing.privileged = existing.privileged or privileged

    if tag is not None:
        deployment.spec.images.tag_overrides[app_name] = tag

    if source is not None:
        # Mutate the DevPlatform.app_sources mapping.
        if deployment.spec.platform.dev is None:
            typer.echo(
                "error: install has no dev platform block; cannot set --app-source",
                err=True,
            )
            raise typer.Exit(2)
        deployment.spec.platform.dev.app_sources[app_name] = source
        # Dev builds a source-bound app from its checkout, so an earlier
        # registry opt-in would name nothing; the checkout replaces it.
        deployment.spec.platform.dev.apps_from_registry = [
            n for n in deployment.spec.platform.dev.apps_from_registry if n != app_name
        ]

    if from_registry:
        if deployment.spec.platform.dev is None:
            typer.echo(
                "error: install has no dev platform block; cannot set "
                "--app-from-registry",
                err=True,
            )
            raise typer.Exit(2)
        if app_name not in deployment.spec.platform.dev.apps_from_registry:
            deployment.spec.platform.dev.apps_from_registry.append(app_name)

    if fresh_key is not None:
        # Safe before the apply: the saved spec does not enable the app, so
        # the install runs no value of this secret. On k8s the live Secret
        # may still carry the value of an earlier removal (an apply cannot
        # drop a key from its stringData); `regenerate` lets the new value
        # replace it instead of stopping the apply as drift.
        _forget_secret(deployment, fresh_key.secret_name)

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Added app {app_name!r} to {resolved_name}",
        # CASE-443: up only the new app's service; reload proxies whose
        # config changed; leave everything else genuinely untouched.
        services_scope=[app_name],
        repo_root=repo_root,
        regenerate=(
            frozenset({fresh_key.secret_name}) if fresh_key is not None else frozenset()
        ),
        # A new app source is where the dev render's notes are news.
        show_notes=source is not None,
    )
    if fresh_key is not None:
        _await_app_key(deployment, fresh_key, install_dir=target_dir)


@app.command("remove-app")
def remove_app(
    app_name: Annotated[
        str,
        typer.Argument(help="Name of the app to remove from the install."),
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Remove an app from an existing install without dropping the rest.

    Mutation is the inverse of `add-app`: drops the AppRef from
    `spec.apps`, drops any `app_sources` and `apps_from_registry` entry for the
    app on the dev platform and any `images.tag_overrides` entry, re-renders,
    re-applies, persists. On compose and dev the removed app's container
    is force-removed (`podman rm -f <install>_wip-<name>`) once the spec
    that drops it is saved, so it doesn't linger as an orphan after the
    rendered compose stops mentioning it; when the install no longer lists
    the app, a container an earlier removal left behind is swept the same
    way. On k8s the app's Deployment and Service are deleted by a
    whole-install apply with prune, which also waits for every workload; a
    volume claim the app declared is kept, and named. The spec is saved after a
    successful apply, and also after a failed one that had already changed
    the install.

    The app's own key (`app-<name>`) leaves the key file in the same apply,
    so the Registry revokes it, and its secret is deleted from the store once
    the spec is saved: adding the app again gives it a new key. An app that
    holds the master key (`privileged_key`) has no key of its own; the master
    key is untouched.

    Examples:

      wip-deploy remove-app clintrial --name wip-dev-local
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    before = len(deployment.spec.apps)
    deployment.spec.apps = [
        a for a in deployment.spec.apps if a.name != app_name
    ]
    removed = before > len(deployment.spec.apps)
    key_secret = _app_key_secret(apps_list, app_name) if removed else None

    if not removed:
        if _sweep_orphan_app_container(deployment, components, apps_list, app_name):
            typer.echo(
                f"⊙ app {app_name!r} is not in this install — no change to the "
                "spec; any container it left behind was removed."
            )
        else:
            typer.echo(
                f"⊙ app {app_name!r} is not in this install — no change."
            )
        return

    dev_plat = deployment.spec.platform.dev
    if dev_plat is not None:
        dev_plat.app_sources.pop(app_name, None)
        # The registry opt-in goes with it: it is this install's permission for
        # this app to run from the registry, and a removed app keeping it is
        # dead state that would silently decide where the app's image comes
        # from the next time it is added.
        dev_plat.apps_from_registry = [
            n for n in dev_plat.apps_from_registry if n != app_name
        ]

    # Drop the app's image-tag override with it — a removed app's
    # override is dead state that warns on every later render and, if
    # the app returns months later, silently pins it to a stale tag.
    deployment.spec.images.tag_overrides.pop(app_name, None)

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Removed app {app_name!r} from {resolved_name}",
        # Config-only apply: an empty scope skips `compose up` entirely (a
        # bare `up -d` would recreate the whole stack) and still reloads
        # the proxies so the dropped route disappears. The container is
        # removed once the spec is saved (after_persist, below). On k8s the
        # app's objects go only through the full apply's prune, which
        # removes_workloads selects.
        services_scope=[],
        repo_root=repo_root,
        removes_workloads=True,
        # The container goes once the spec that drops the app is saved.
        # That covers a successful apply and an apply that failed after it
        # had already changed the install, because that failure saves the
        # spec as well. A refused validation, secret check or render, or a
        # failure that changed nothing, saves nothing, so the app keeps
        # running, matching the saved spec that still lists it.
        # The app's key secret goes at the same moment: the saved spec no
        # longer lists the app, so the applied key file no longer names its
        # key, and the Registry's next import of that file revokes it.
        # Adding the app again then generates a new key.
        after_persist=lambda: _after_app_removal(
            deployment, app_name, key_secret,
        ),
    )


def _app_key(apps_list: list[App], app_name: str) -> SpecAPIKey | None:
    """The app's own derived key, or None: no such app, or one that holds the
    install's master key (`privileged_key`) instead."""
    manifest = next((a for a in apps_list if a.metadata.name == app_name), None)
    return app_api_key(manifest) if manifest is not None else None


def _app_key_secret(apps_list: list[App], app_name: str) -> str | None:
    """The secret that holds the app's own key, or None: no such app, or one
    that holds the install's master key (`privileged_key`) instead."""
    key = _app_key(apps_list, app_name)
    return key.secret_name if key is not None else None


def _read_file_secret(deployment: Deployment, secret_name: str) -> str | None:
    """A secret's plaintext from the install's file store, or None: the store is
    not a readable file location, or holds nothing for that name."""
    spec = deployment.spec.secrets
    if spec.backend != "file" or spec.location is None:
        return None
    try:
        return (Path(spec.location) / secret_name).read_text().rstrip("\n") or None
    except OSError:
        return None


# The window `_key_arrival_note` names for k8s: about three minutes. The
# probe sleeps two seconds between attempts and not after the last, so 90
# attempts wait 89 x 2 s = 178 s plus request time. rotate-key gives a
# declared key the same window.
_KEY_ARRIVAL_ATTEMPTS = 90


def _await_app_key(deployment: Deployment, key: SpecAPIKey, *, install_dir: Path) -> None:
    """Report when an app's freshly minted key reaches the Registry, and wait.

    The apply put the key into api-keys.json, but the Registry learns it only by
    re-importing the file it mounts — on k8s once the kubelet refreshes that
    mount. The app holds the value from the moment it starts, so inside that
    window every request it makes is refused with a 401 it cannot fix. The
    command therefore names the window, and calls the app done only once the
    Registry answers for its key; a key still refused after the full window is
    not a ready app, however applied and saved the spec is.

    Asking needs the plaintext, so a store that holds none for this key gets the
    window alone.
    """
    typer.echo("")
    typer.echo(_key_arrival_note(old_key_refused=False))
    typer.echo(f"Until it is accepted, every request {key.name} makes is refused with 401.")
    plaintext = _read_file_secret(deployment, key.secret_name)
    if plaintext is None:
        _report_key_check_not_run(
            f"the install's secret store holds no readable {key.secret_name} to send"
        )
        return
    typer.echo(f"Waiting for the Registry to accept {key.name}…")
    acceptance = _probe_key_at_registry(
        deployment, plaintext, None, attempts=_KEY_ARRIVAL_ATTEMPTS, install_dir=install_dir,
    )
    if acceptance.not_run is not None:
        _report_key_check_not_run(acceptance.not_run)
        return
    if acceptance.problems:
        typer.echo(
            typer.style(
                f"✗ the Registry did not accept {key.name} within the window "
                "above: the app is applied and saved, but it cannot reach WIP "
                "until its key is accepted.",
                fg=typer.colors.RED,
                bold=True,
            ),
            err=True,
        )
        for problem in acceptance.problems:
            typer.echo(f"  - {problem}", err=True)
        typer.echo(
            "  A last answer of 401 means the key has not arrived; no response "
            "means the install did not answer, so check that it is reachable; "
            "a 5xx means a service behind its edge answered with an error, "
            "often one still restarting. When the key is accepted, restart the app so it "
            "connects again; `wip-deploy verify --security --live` probes it.",
            err=True,
        )
        raise typer.Exit(1)
    typer.echo(typer.style(f"✓ the Registry accepts {key.name}.", fg=typer.colors.GREEN))


def _report_key_check_not_run(why: str) -> None:
    """A key probe that could not ask is said as such: the change is applied and
    saved, only the confirmation is missing, and the key is never sent
    unverified to try again."""
    typer.echo(
        typer.style(
            f"⚠ key check not run: {why}. The app itself is applied and saved — "
            "expect it to report 401 until the Registry accepts its key; "
            "`wip-deploy verify --security --live` probes it.",
            fg=typer.colors.YELLOW,
        ),
        err=True,
    )


def _forget_secret(deployment: Deployment, secret_name: str) -> bool:
    """Delete one secret from the install's file store. Returns whether the
    store held it."""
    location = deployment.spec.secrets.location
    if deployment.spec.secrets.backend != "file" or location is None:
        return False
    backend = FileSecretBackend(Path(location))
    held = secret_name in backend.list_names()
    backend.remove(secret_name)
    return held


def _after_app_removal(
    deployment: Deployment, app_name: str, key_secret: str | None,
) -> None:
    """What follows a saved remove-app: the container goes, then the app's
    key secret, so `add-app` later makes a new key."""
    from wip_deploy.apply import stop_and_remove_container

    container_runtime.select(deployment.spec.runtime)
    stop_and_remove_container(deployment.metadata.name, app_name)
    if key_secret is None:
        return
    if _forget_secret(deployment, key_secret):
        typer.echo(
            f"Deleted {app_name}'s key ({key_secret}) from the secret store: the "
            "Registry revokes it at its next import of the key file, and adding "
            "the app again gives it a new key."
        )
    _forget_live_secret(deployment, key_secret)


def _forget_live_secret(
    deployment: Deployment,
    secret_name: str,
    unused_because: str = "The Registry revokes the key at its next import of the key file",
) -> None:
    """On k8s, take a removed secret's value (an app's key, a spec-declared
    key, a removed Dex user's password) out of the live `wip-secrets`, which an
    apply leaves holding it. What used it is already out of the render, so a
    cluster that cannot be read or patched only warns, naming the kubectl
    command that removes the value."""
    k8s = deployment.spec.platform.k8s
    if deployment.spec.target != "k8s" or k8s is None:
        return
    try:
        removed = remove_live_secret_value(k8s.namespace, secret_name)
    except LiveSecretReadUnavailable as e:
        typer.echo(
            f"warning: {secret_name} may still be in the live wip-secrets ({e}). "
            f"{unused_because}; remove the value with `kubectl patch "
            f"secret wip-secrets -n {k8s.namespace} --type=json -p "
            f"'[{{\"op\":\"remove\",\"path\":\"/data/{secret_name}\"}}]'`.",
            err=True,
        )
        return
    if removed:
        typer.echo(f"Removed {secret_name} from the live wip-secrets.")


def _sweep_orphan_app_container(
    deployment: Deployment, components: list[Component], apps_list: list[App], app_name: str,
) -> bool:
    """Remove the container an earlier remove-app left running, when the spec
    no longer lists the app: a removal whose apply failed after it saved the
    spec once kept the container, and the verb's re-run had nothing to do.

    Only on compose and dev, where the container is `<install>_wip-<app>`,
    and only for a name that is a known app's and no component's, so the
    sweep can never take a component's container. Returns whether it ran.
    """
    if deployment.spec.target == "k8s":
        return False
    if app_name not in {a.metadata.name for a in apps_list}:
        return False
    if app_name in {c.metadata.name for c in components}:
        return False
    from wip_deploy.apply import stop_and_remove_container

    container_runtime.select(deployment.spec.runtime)
    stop_and_remove_container(deployment.metadata.name, app_name)
    return True


@app.command("app-deploy")
def app_deploy(
    app_name: Annotated[
        str,
        typer.Argument(help="Name of an app already enabled in the install."),
    ],
    tag: Annotated[
        str,
        typer.Option(
            "--tag",
            help=(
                "Image tag to roll the app to (e.g. sha-abc1234). Must "
                "already exist on the install's registry — this verb does "
                "NOT build or push; the app repo's CI does that."
            ),
        ),
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Roll ONE enabled app to a new image tag on an existing install.

    The APP-YAC self-deploy last mile (CASE-410): the app's own repo CI
    builds and pushes the image (sha-tagged, on GHCR); this verb points
    the install at that tag and recreates only the named app's container
    (CASE-443 scoped apply — other apps, components, secrets, network
    untouched; proxies reloaded only if their config changed, which a
    tag roll doesn't cause).

    The override persists in the install's own state
    (`spec.images.tag_overrides[<app>]`, highest precedence per
    CASE-438) — no World-in-a-Pie manifest edit involved. Fails loudly
    if the tag can't be pulled.

    Examples:

      wip-deploy app-deploy wip-kb --tag sha-6ceff9a --name wip-local
      wip-deploy app-deploy song --tag sha-b2f664c
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    if not tag.strip():
        typer.echo("error: --tag must be a non-empty image tag", err=True)
        raise typer.Exit(2)
    tag = tag.strip()

    ref = next((a for a in deployment.spec.apps if a.name == app_name), None)
    if ref is None or not ref.enabled:
        enabled = sorted(a.name for a in deployment.spec.apps if a.enabled)
        typer.echo(
            f"error: app {app_name!r} is not enabled in this install — "
            f"app-deploy rolls tags for already-enabled apps only "
            f"(use `add-app` first). Enabled: "
            f"{', '.join(enabled) or '(none)'}",
            err=True,
        )
        raise typer.Exit(2)

    if deployment.spec.images.tag_overrides.get(app_name) == tag:
        typer.echo(
            f"⊙ app {app_name!r} is already pinned to tag {tag!r} — no change."
        )
        return

    dev_plat = deployment.spec.platform.dev
    registry_opted = set(dev_plat.apps_from_registry) if dev_plat is not None else set()
    app_sources = dev_plat.app_sources if dev_plat is not None else {}
    source_overridden = app_name in app_sources
    if deployment.spec.target == "dev" and (
        app_name not in registry_opted or source_overridden
    ):
        # Dev mode means dev: for an app the renderer builds locally, a
        # `tag_overrides` entry never reaches the container — dev_simple names the
        # image `<image>:dev-<install>` (`renderers/dev_simple.py`). Recording it
        # anyway persisted an intent that could not take effect and reported it as
        # done — and the stale override then resurfaced later, silently applying a
        # tag the operator had not asked for at that point.
        #
        # `--app-from-registry` alone does not make a roll real: the renderer's
        # build chain tests `--app-source` BEFORE the registry opt-in, so an app
        # that is both opted in and pointed at a local checkout is still built
        # from source. (An app-declared `build_context` would be a third path, but
        # `_resolve_build_context` returns None for apps and the materialized
        # per-service contexts cover components only, so it cannot arise here.)
        why_built = (
            f"--app-source points it at {app_sources[app_name]}"
            if source_overridden
            else "it is not opted into the registry with --app-from-registry"
        )
        typer.echo(
            f"error: app {app_name!r} is built from source in this dev install "
            f"({why_built}) — --target dev renders its image as "
            f"<image>:dev-{resolved_name}, so pointing the install at registry tag "
            f"{tag!r} would be remembered and reported without ever reaching a "
            "container.",
            err=True,
        )
        if source_overridden:
            typer.echo(
                f"  To have this install follow published images for {app_name}, "
                f"re-install it without the --app-source override (keeping "
                f"--app-from-registry {app_name}); the checkout is bind-mounted and "
                "rebuilds in place, so that is also how new code reaches the "
                "container. Tag rolls are for compose and k8s installs, where the "
                "image comes from the registry.",
                err=True,
            )
        else:
            typer.echo(
                f"  To run new code here, change the app's source: a --app-source "
                f"checkout is bind-mounted and rebuilds in place. To have this install "
                f"follow published registry images for {app_name}, re-install it with "
                "--app-from-registry <name>. Tag rolls are for compose and k8s "
                "installs, where the image comes from the registry.",
                err=True,
            )
        raise typer.Exit(2)

    deployment.spec.images.tag_overrides[app_name] = tag

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Rolled app {app_name!r} to tag {tag!r} on {resolved_name}",
        # CASE-443/410: recreate only this app's container.
        services_scope=[app_name],
        repo_root=repo_root,
    )


@app.command()
def redeploy(
    services: Annotated[
        list[str] | None,
        typer.Argument(
            help=(
                "Optional subset of services to recreate (e.g. 'registry "
                "def-store'). Default: re-up the whole install and let "
                "compose recreate only the services whose rendered config "
                "actually changed. Compose/dev only; rejected on k8s."
            ),
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    tag: Annotated[str | None, _tag_opt(redeploy=True)] = None,
    image_tag: Annotated[list[str] | None, _image_tag_opt()] = None,
    cluster_cidr: Annotated[
        list[str] | None,
        typer.Option(
            "--cluster-cidr",
            help="K8s: replace the install's saved cluster ranges with these, as "
            "pods=CIDR, services=CIDR or nodes=CIDR (repeatable). Ranges not given "
            "are cleared, so pass every kind you want kept.",
        ),
    ] = None,
    kube_context: Annotated[
        str | None,
        typer.Option(
            "--kube-context",
            help="K8s: record the cluster this install lives on as this kubectl "
            "context (and its cluster's identity), then apply there. Every later "
            "verb acts on that cluster only. Needed once for an install made "
            "before clusters were recorded, and after a kubeconfig moves or a "
            "cluster is rebuilt.",
        ),
    ] = None,
    kubeconfig: Annotated[
        str | None,
        typer.Option(
            "--kubeconfig",
            help="With --kube-context: the kubeconfig the context lives in "
            "(default: $KUBECONFIG, else ~/.kube/config).",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Re-render an existing install from its saved spec, recreating only what changed.

    The missing middle between `rebuild` (recreate, no re-render — can't
    pick up a deployer renderer/spec change) and `install` (full
    re-render from CLI flags — must re-specify --preset/modules/apps,
    whole-stack blast radius). `redeploy` reuses the install's persisted
    `deployment.deployer-state` spec, RE-RENDERS it (so deployer
    renderer/spec changes take effect — e.g. CASE-523's
    WATCHFILES_FORCE_POLLING env injection), then re-applies through the
    same lifecycle as `install` (`compose up -d`; on a dev target it also
    rebuilds the bind-mount image) — recreating only the services whose
    rendered config actually changed. Untouched containers keep running
    (CASE-528).

    `--tag` / `--image-tag` roll the install to new image tags in the same
    pass: they update the SAVED spec (`spec.images.tag` /
    `tag_overrides`) before the re-render, so the deployer-state and the
    running install stay in agreement — the sanctioned form of the former
    hand-edit-then-redeploy workaround. `--image-tag NAME=TAG` upserts the
    named overrides and keeps the others; removing an override remains a
    deliberate state edit. An override naming no enabled component/app
    warns; the override is ignored, and the service it was meant for keeps
    the tag it would have without it.

    A `--tag` change does not move apps. Each enabled app that the new
    base tag alone would move is pinned to the image it runs now, and the
    command says so; apps are built and tagged in their own repos, so a
    platform tag rarely exists for them. Move an app with `--image-tag
    APP=TAG` in the same call, or with `app-deploy`. Preview any roll first
    with `wip-deploy images --tag …`.

    Pass service names to scope the apply to a subset (compose/dev only;
    a k8s `kubectl apply` is already incremental, so a service list is
    rejected there).

    Examples:

      # Activate a deployer renderer change on an existing dev install
      wip-deploy redeploy --name wip-local

      # Re-render but recreate only two backend services
      wip-deploy redeploy registry def-store --name wip-local

      # Roll every WIP-built image to a new tag (overrides keep their pins)
      wip-deploy redeploy --name dev-test --tag 20261013a

      # Hotfix one service on top of the rolled tag
      wip-deploy redeploy --name dev-test --tag 20261013a --image-tag registry=20261014-fix

      # Pin a k8s install to the cluster it lives on (once, for an older install)
      wip-deploy redeploy --name wip-k3s --kube-context k3s --kubeconfig ~/.kube/k3s.yaml
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    # Tag roll (CASE-863): mutate the loaded spec before the re-render, the
    # same shape as app-deploy's single-app override write. The persist at
    # the end of this verb writes the updated spec back to deployer-state.
    tag_changes: list[str] = []
    before_roll = deployment.model_copy(deep=True)
    if tag is not None:
        if not tag.strip():
            typer.echo("error: --tag must be a non-empty image tag", err=True)
            raise typer.Exit(2)
        tag = tag.strip()
        if deployment.spec.images.tag == tag:
            typer.echo(f"⊙ base tag is already {tag!r} — no change.")
        else:
            deployment.spec.images.tag = tag
            tag_changes.append(f"tag={tag}")
    overrides = _parse_image_tags_or_exit(image_tag or [])
    for svc, svc_tag in overrides.items():
        if deployment.spec.images.tag_overrides.get(svc) == svc_tag:
            typer.echo(f"⊙ {svc!r} is already pinned to {svc_tag!r} — no change.")
        else:
            deployment.spec.images.tag_overrides[svc] = svc_tag
            tag_changes.append(f"{svc}={svc_tag}")
    # Apps are built and tagged in their own repos: a new base tag rarely
    # names an image that exists for them. Keep every app the base tag
    # alone would move on the image it runs now; moving one stays possible
    # with an explicit --image-tag APP=TAG.
    from wip_deploy.image_plan import pin_apps_carried_by_base_tag

    for app_name, kept in pin_apps_carried_by_base_tag(
        before_roll, deployment, components, apps_list
    ):
        tag_changes.append(f"{app_name}={kept}")
        typer.echo(
            f"⊙ app {app_name!r} stays on {kept!r} (pinned; the base tag "
            f"no longer moves it — roll it with --image-tag {app_name}=<tag> "
            "or `app-deploy`)."
        )
    # An override that matches no enabled component/app is never consulted:
    # warn on every redeploy, as install does, not only when this call
    # passes one, so a pin an earlier mutation left dead still surfaces.
    _warn_unmatched_tag_overrides(deployment, components, apps_list)
    if overrides:
        _warn_app_edge_reach(deployment)
    ranges_changed = False
    if cluster_cidr:
        k8s_platform = deployment.spec.platform.k8s
        if deployment.spec.target != "k8s" or k8s_platform is None:
            typer.echo(
                f"error: --cluster-cidr is for k8s installs only (this one is "
                f"{deployment.spec.target!r})",
                err=True,
            )
            raise typer.Exit(2)
        from wip_deploy.build import parse_cluster_cidrs
        from wip_deploy.spec.deployment import K8sClusterRanges

        try:
            ranges = K8sClusterRanges.model_validate(parse_cluster_cidrs(cluster_cidr))
        except ValueError as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(2) from e
        if ranges != k8s_platform.cluster_ranges:
            k8s_platform.cluster_ranges = ranges
            ranges_changed = True
        else:
            typer.echo("⊙ cluster ranges are already these — no change.")
        _warn_app_edge_reach(deployment)
    _warn_shared_rate_limit(deployment)

    cluster_pinned = False
    if kubeconfig and not kube_context:
        typer.echo("error: --kubeconfig goes with --kube-context", err=True)
        raise typer.Exit(2)
    if kube_context:
        k8s_platform = deployment.spec.platform.k8s
        if deployment.spec.target != "k8s" or k8s_platform is None:
            typer.echo(
                f"error: --kube-context is for k8s installs only (this one is "
                f"{deployment.spec.target!r})",
                err=True,
            )
            raise typer.Exit(2)
        from wip_deploy.kube import KubeError, record

        try:
            pinned = record(kube_context, kubeconfig)
        except KubeError as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(2) from e
        previous_cluster = k8s_platform.kube
        if previous_cluster is not None and previous_cluster.cluster_uid != pinned.cluster_uid:
            typer.secho(
                f"warning: re-pinning from cluster {previous_cluster.cluster_uid} "
                f"(context {previous_cluster.context!r}) to cluster "
                f"{pinned.cluster_uid}: this applies the whole install there.",
                fg=typer.colors.YELLOW,
                err=True,
            )
        if pinned != previous_cluster:
            k8s_platform.kube = pinned
            cluster_pinned = True
        typer.echo(
            f"Cluster: context {pinned.context!r} (cluster {pinned.cluster_uid}, "
            f"kubeconfig {pinned.kubeconfig})"
        )

    scope = [s.strip() for s in (services or []) if s.strip()]
    if scope:
        if deployment.spec.target == "k8s":
            typer.echo(
                "error: a service list is compose/dev only — on k8s "
                "`kubectl apply` is already incremental. Re-run "
                "`wip-deploy redeploy` without service names.",
                err=True,
            )
            raise typer.Exit(2)
        # Validate against the currently-rendered compose service set so a
        # typo fails cleanly instead of as an opaque `compose up` error.
        # (The re-render below regenerates this file; the saved spec is
        # unchanged here, so its service set is authoritative for this
        # install.)
        from wip_deploy.apply import _services_in_compose

        compose_file = target_dir / "docker-compose.yaml"
        known = (
            _services_in_compose(compose_file) if compose_file.is_file() else set()
        )
        unknown = [s for s in scope if known and s not in known]
        if unknown:
            typer.echo(
                f"error: unknown service(s): {', '.join(sorted(set(unknown)))}. "
                f"Known: {', '.join(sorted(known)) or '(none)'}",
                err=True,
            )
            raise typer.Exit(2)

    if tag_changes and scope:
        typer.echo(
            "warning: tag change with a service subset — services outside "
            f"the scope ({', '.join(scope)}) keep running their old images "
            "while the saved spec now names the new tag; the next unscoped "
            "`redeploy` rolls them.",
            err=True,
        )

    rolled = f" (rolled {', '.join(tag_changes)})" if tag_changes else ""
    if ranges_changed:
        rolled += " (new cluster ranges)"
    if cluster_pinned:
        rolled += " (cluster pinned)"
    label = (
        f"Redeployed {', '.join(scope)} on {resolved_name}{rolled}"
        if scope
        else (
            f"Redeployed {resolved_name} (re-rendered; recreated changed "
            f"services){rolled}"
        )
    )
    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        label,
        services_scope=scope or None,
        repo_root=repo_root,
    )


@app.command()
def images(
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    tag: Annotated[
        str | None,
        typer.Option(
            "--tag",
            help="Preview a new deployment-wide tag: show what would move and what stays.",
        ),
    ] = None,
    image_tag: Annotated[
        list[str] | None,
        typer.Option(
            "--image-tag",
            help="Preview a per-service pin NAME=TAG (repeatable), as `redeploy --image-tag`.",
        ),
    ] = None,
    output_format: Annotated[
        str, typer.Option("--format", help="table | json")
    ] = "table",
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Show the image each component and app of an install runs, and why
    (not the public edge, which runs the pinned upstream caddy image). Changes nothing.

    SOURCE names the rule that decided the tag: `pin` (a per-service
    `--image-tag`, also written by `add-app --tag` / `app-deploy --tag`),
    `base` (the deployment-wide `--tag`), `manifest` (the tag in the
    component's or app's manifest), `latest`, `upstream` (an infra image's
    own version pin, which a base tag never touches), or `source` (dev
    target: built locally as `<name>:dev-<install>`, tags do not apply).

    With `--tag` / `--image-tag` it previews exactly the roll `redeploy`
    would make with the same flags, without applying it: each row says
    whether it would move or stay. Apps the new base tag alone would move
    are pinned to their current images, as `redeploy --tag` does, and
    named. The preview ends with the `redeploy` command that applies it.

    Examples:

      wip-deploy images --name prod-test
      wip-deploy images --name prod-test --tag 20261101a
      wip-deploy images --name prod-test --format json
    """
    from wip_deploy.image_plan import (
        format_image_json,
        format_image_table,
        pin_apps_carried_by_base_tag,
        plan_images,
    )

    if output_format not in ("table", "json"):
        typer.echo("error: --format must be 'table' or 'json'", err=True)
        raise typer.Exit(2)

    resolved_name, _, deployment, components, apps_list, _ = (
        _load_and_discover_for_mutation(name, install_dir, repo_root, will_persist=False)
    )

    preview = tag is not None or bool(image_tag)
    after = None
    pinned: list[tuple[str, str]] = []
    overrides = _parse_image_tags_or_exit(image_tag or [])
    if preview:
        after = deployment.model_copy(deep=True)
        if tag is not None:
            if not tag.strip():
                typer.echo("error: --tag must be a non-empty image tag", err=True)
                raise typer.Exit(2)
            tag = tag.strip()
            after.spec.images.tag = tag
        after.spec.images.tag_overrides.update(overrides)
        # The same pinning `redeploy --tag` applies, so the preview is the roll.
        pinned = pin_apps_carried_by_base_tag(deployment, after, components, apps_list)

    rows = plan_images(deployment, components, apps_list, after=after)
    if output_format == "json":
        typer.echo(format_image_json(rows))
        return
    typer.echo(format_image_table(rows, preview=preview))
    if not preview:
        return

    if pinned:
        typer.echo(
            f"\n⊙ {len(pinned)} app(s) stay on their current images: the roll "
            f"pins {', '.join(f'{n}={t}' for n, t in pinned)}. To move one too, "
            "add --image-tag <app>=<tag>."
        )
    if not any(r.moves for r in rows):
        typer.echo("\nNothing would move.")
        return
    target = (
        f"--install-dir {install_dir}" if install_dir is not None
        else f"--name {resolved_name}"
    )
    flags = [f"--tag {tag}"] if tag is not None else []
    flags += [f"--image-tag {svc}={svc_tag}" for svc, svc_tag in overrides.items()]
    typer.echo(f"\nTo apply: wip-deploy redeploy {target} {' '.join(flags)}")


# Install secrets rotate-key may regenerate in place: rotating them needs only
# a re-render and the restart of the services that read them. Database
# passwords and other generated secrets also need a store-side change.
_ROTATABLE_SECRETS = ("api-key",)


def _key_readers(
    secret_name: str,
    deployment: Deployment,
    components: list[Component],
    apps_list: list[App],
) -> list[str]:
    """Active services that read `secret_name` at start, storage-bearing
    components excepted (config_hash.restarts_on_config_change).

    These are the services the rotation's apply restarts: their rendered
    definition carries a hash of the secrets they take from the environment —
    the env their manifest declares and the env the deployer adds (an app's
    own WIP_API_KEY is the deployer's, never its manifest's). The key file
    (api-keys.json) is not among them — the Registry, which alone reads it,
    re-imports it while running, and every other service learns the change by
    key sync, so a declared key needs no restart.
    """
    from wip_deploy.config_gen.config_hash import restarts_on_config_change
    from wip_deploy.config_gen.env import owner_env_vars

    enabled_apps = {ref.name for ref in deployment.spec.apps if ref.enabled}
    owners: list[Component | App] = [
        c for c in components if is_component_active(c, deployment)
    ] + [a for a in apps_list if a.metadata.name in enabled_apps]
    readers = set()
    for owner in owners:
        if not restarts_on_config_change(owner):
            continue
        required, optional = owner_env_vars(owner, deployment, components, apps_list)
        if any(ev.source.from_secret == secret_name for ev in (*required, *optional)):
            readers.add(owner.metadata.name)
    return sorted(readers)


def _key_arrival_note(*, old_key_refused: bool) -> str:
    """How long a key the apply declared takes to reach the Registry, which
    rotate-key and add-app both say before they wait for it.

    A declared key restarts nothing: the key file is deliberately out of the
    config hash (see config_gen/config_hash.py), the Registry re-imports it
    while running every 10 s, and the other services learn the change by key
    sync. On k8s the file the Registry reads is a mounted Secret, so the
    kubelet's refresh comes first — the deployer plans for three minutes there,
    which is what its probe waits.
    """
    accepted = "the new key is accepted"
    if old_key_refused:
        accepted += ", and the old one refused,"
    return (
        "The Registry re-imports api-keys.json while running and every service "
        f"learns the change by key sync: {accepted} within about 40 s on compose "
        "and dev (10 s import, 30 s key sync), and within about three minutes on "
        "k8s, where the kubelet first refreshes the mounted file."
    )


def _rotation_restart_lines(target: str, readers: list[str], *, declared_key: bool) -> list[str]:
    """What rotate-key reports about restarts, from what its apply does.

    The rotation's apply is unscoped. On dev a full apply removes and
    recreates every container of the install, whatever reads the key; on
    compose and k8s only the services whose rendered definition carries a
    hash of the key restart (`readers`). A declared key reaches everything
    else through api-keys.json and key sync, without a restart.

    The report is predicted from the spec, not observed: an apply that also
    restarts services for another reason (a first apply after a deployer
    upgrade changed how they render) restarts more than it names, and "for
    it" scopes the "Nothing restarts" line to the key.
    """
    lines: list[str] = []
    if target == "dev":
        lines.append(
            "Restarted by this apply: every container of the install (a dev "
            "install's full apply recreates them all)."
        )
    elif readers:
        lines.append(
            "Restarted by this apply (they read the key at start): " + ", ".join(readers)
        )
    if declared_key:
        sync = _key_arrival_note(old_key_refused=True)
        if target != "dev" and not readers:
            sync += " Nothing restarts for it."
        lines.append(sync)
    return lines


class KeyAcceptance(NamedTuple):
    """What a post-apply probe of the install's Registry found.

    `not_run` names why the question never reached the install — no trust
    anchor, or a certificate that does not verify against it. That is not an
    answer and never fails the caller: the install's keys are not sent
    unverified. `problems` is what the probe found wrong: an answer other than
    200 for the new key (a 401 refusal, an edge error) or no answer at all;
    empty means the new key is accepted, and, when an old key is given, refused.
    """

    not_run: str | None = None
    problems: tuple[str, ...] = ()


def _probe_key_at_registry(
    deployment: Deployment, new_key: str, old_key: str | None, *, attempts: int,
    install_dir: Path,
) -> KeyAcceptance:
    """Ask the install whether its Registry accepts the key, retrying `attempts`
    times two seconds apart — the window a declared key needs to arrive (see
    `_key_arrival_note`), and the one restarted services need to come back.

    The Registry validates every key the install knows and lists what the caller
    may see, so any valid key gets a 200 from `/api/registry/namespaces`
    whatever namespaces it is scoped to; a 401 there means the Registry does not
    hold this key yet.
    """
    from wip_deploy.verify_security import RotationNotChecked, check_key_rotation

    with _install_trust(deployment, install_dir=install_dir) as verify:
        if isinstance(verify, Untrusted):
            return KeyAcceptance(not_run=verify.why)
        try:
            problems = check_key_rotation(
                deployment, new_key, old_key, attempts=attempts, verify=verify,
            )
        except RotationNotChecked as e:
            return KeyAcceptance(not_run=str(e))
    return KeyAcceptance(problems=tuple(problems))


@app.command("rotate-key")
def rotate_key(
    key_name: Annotated[
        str | None,
        typer.Argument(
            help="Name of the config API key to rotate: a spec-declared key "
            "(one of auth.api_keys) or an app's key (app-<app>). Omit when "
            "rotating with --secret."
        ),
    ] = None,
    secret: Annotated[
        str | None,
        typer.Option(
            "--secret",
            help="Rotate an install secret instead of a declared key. "
            "Supported: api-key (the install's master key, read by every "
            "service and app).",
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
    check: Annotated[
        bool,
        typer.Option(
            "--check/--no-check",
            help="After the apply, probe the install's public URL: the new "
            "key must be accepted and the old one refused (default: check).",
        ),
    ] = True,
    show_key: Annotated[
        bool,
        typer.Option(
            "--show-key",
            help="Also print the new plaintext. By default only the secret "
            "file that holds it is named, so the key never lands in a "
            "terminal log or an agent's transcript; read it from that file "
            "when a copy has to be handed out.",
        ),
    ] = False,
) -> None:
    """Rotate an API key in place — mint a fresh plaintext, re-apply, check it.

    Three kinds of key rotate here:

      wip-deploy rotate-key NAME            a spec-declared config key (auth.api_keys)
      wip-deploy rotate-key app-APP         an app's key (generated by the deployer)
      wip-deploy rotate-key --secret api-key  the install's master key

    The secret is removed from the install's secret backend and the saved
    spec is re-rendered and re-applied, which generates a fresh value. The
    services that read the key restart in that apply: each one's rendered
    definition carries a hash of the secrets and key files it reads at
    start, so a changed key is a changed definition (k8s rolls those pods,
    compose recreates those containers; dev recreates everything anyway).
    The new plaintext is not printed unless --show-key is passed (then once).

    No grace window: once the apply completes the old value is refused.
    Holders outside the install (scripts, other machines, people) must be
    re-handed the new value. With --check (the default) the command then
    probes the install's public URL and fails if the new key is not
    accepted or the old one still is.

    Runtime keys (console / POST /api-keys) have a server-generated,
    once-returned plaintext — rotate those by revoke + create. Database
    passwords and other generated secrets need a store-side change this
    command does not make, and are refused.

    Zero-downtime rotation when external consumers can't switch atomically:
    declare a second key, apply, migrate consumers, then remove the first and
    apply.
    """
    if (key_name is None) == (secret is None):
        typer.echo(
            "error: name a declared key (rotate-key NAME) or an install secret "
            "(rotate-key --secret api-key) — exactly one of the two.",
            err=True,
        )
        raise typer.Exit(2)

    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    if secret is not None:
        if secret not in _ROTATABLE_SECRETS:
            typer.echo(
                f"error: {secret!r} cannot be rotated by rotate-key. Supported "
                f"secrets: {', '.join(_ROTATABLE_SECRETS)}. Database passwords "
                "and other generated secrets also need a change in the store "
                "that uses them, which this command does not make.",
                err=True,
            )
            raise typer.Exit(2)
        secret_name = secret
        label = f"install secret {secret!r}"
    else:
        try:
            keys = effective_api_keys(deployment, apps_list)
        except DuplicateKeyName as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(2) from e
        match = next((k for k in keys if k.name == key_name), None)
        if match is None:
            declared = ", ".join(sorted(k.name for k in keys)) or "(none)"
            typer.echo(
                f"error: {key_name!r} is not a spec-declared api key on this "
                f"install. Declared config keys: {declared}. The install's "
                "master key rotates with `rotate-key --secret api-key`. Runtime "
                "keys (console / POST /api-keys) can't be rotated in place — "
                "revoke and create a new one instead.",
                err=True,
            )
            raise typer.Exit(2)
        secret_name = match.secret_name
        label = f"api key {key_name!r}"

    secrets_spec = deployment.spec.secrets
    if secrets_spec.backend != "file" or secrets_spec.location is None:
        typer.echo(
            "error: rotate-key requires the file secret backend with a "
            "location set.",
            err=True,
        )
        raise typer.Exit(2)

    secrets_location = Path(secrets_spec.location)
    secret_path = secrets_location / secret_name
    try:
        old_plaintext: str | None = secret_path.read_text().rstrip("\n") or None
    except OSError:
        old_plaintext = None
    # Remove the current secret so the re-apply's ensure_secrets regenerates
    # a fresh plaintext (get_or_generate: absent → generate). A rotation that
    # is not saved puts the current value back.
    with _store_edits_kept_if_saved(secrets_location, [secret_name]) as mark_saved:
        FileSecretBackend(secrets_location).remove(secret_name)
        _apply_and_persist_mutation(
            deployment,
            components,
            apps_list,
            target_dir,
            f"Rotated {label} on {resolved_name}",
            repo_root=repo_root,
            regenerate=frozenset({secret_name}),
            after_persist=mark_saved,
        )

    # Read the regenerated plaintext straight off disk (the apply used its own
    # backend instance; this reads the persisted value).
    new_plaintext = secret_path.read_text().rstrip("\n")

    typer.echo("")
    if show_key:
        typer.echo(typer.style(f"New plaintext for {label} (shown once):", bold=True))
        typer.echo(f"  {new_plaintext}")
    else:
        typer.echo(typer.style(f"New value for {label} is in:", bold=True))
    typer.echo(f"  secret file: {secret_path}")

    readers = _key_readers(secret_name, deployment, components, apps_list)
    typer.echo("")
    for line in _rotation_restart_lines(
        deployment.spec.target, readers, declared_key=key_name is not None
    ):
        typer.echo(line)
    typer.echo(
        typer.style(
            "External holders of the OLD key (scripts, other machines, "
            "humans) will now get 401 — re-hand them the new value from "
            "the secret file.",
            fg=typer.colors.YELLOW,
        )
    )

    if not check:
        return

    # A declared key arrives by the Registry re-importing api-keys.json, which
    # on k8s waits for the kubelet to refresh the mount, so its probe gets the
    # longer window — the three minutes `_key_arrival_note` names, rather than
    # the one a restart needs. The probe asks the Registry; other services
    # follow within one key sync.
    # A check that could not ask over TLS (no trust anchor, one that cannot be
    # loaded, a certificate that does not verify against it, or no answer at all
    # with the last attempt failing the handshake) is reported as not run: the
    # rotation is done, and only an answer from the install, or its silence, can
    # fail it.
    acceptance = _probe_key_at_registry(
        deployment, new_plaintext, old_plaintext,
        attempts=_KEY_ARRIVAL_ATTEMPTS if key_name is not None else 30,
        install_dir=target_dir,
    )
    if acceptance.not_run is not None:
        typer.echo(
            typer.style(
                f"⚠ post-rotation check not run: {acceptance.not_run}. The keys "
                "are never sent unverified; the rotation itself completed — "
                "check it by hand.",
                fg=typer.colors.YELLOW,
            ),
            err=True,
        )
        return
    if acceptance.problems:
        typer.echo(
            typer.style("✗ post-rotation check failed:", fg=typer.colors.RED, bold=True),
            err=True,
        )
        for problem in acceptance.problems:
            typer.echo(f"  - {problem}", err=True)
        raise typer.Exit(1)
    typer.echo(
        typer.style(
            "✓ post-rotation check: the Registry accepts the new key and "
            "refuses the old one",
            fg=typer.colors.GREEN,
        )
    )

# ─────────────────────────────────────────────────────────────────────
# Dex user management — `wip-deploy user add|remove|list`
#
# Users are SPEC configuration (auth.users in the deployer-state), the
# same shape as auth.api_keys: declared once, rendered on every apply,
# each with a generated password that lives in the secret backend
# (dex-password-<username>) and stays stable across renders. Hand-edits
# to the rendered dex config.yaml are OUTPUT edits — the next render
# overwrites them by design. These verbs are the missing operator write
# path into the spec list, mirroring --api-key / rotate-key.
# ─────────────────────────────────────────────────────────────────────

secrets_app = typer.Typer(no_args_is_help=True)
app.add_typer(
    secrets_app,
    name="secrets",
    help=(
        "Bring an install's secret store back in step with what the install "
        "runs. Every apply refuses a store that is missing a known secret or "
        "holds a different value for one."
    ),
)


def _file_secret_store(deployment: Deployment) -> Path:
    spec = deployment.spec.secrets
    if spec.backend != "file" or spec.location is None:
        typer.echo(
            "error: this verb needs the file secret backend with a location set.",
            err=True,
        )
        raise typer.Exit(2)
    return Path(spec.location)


@secrets_app.command("pull")
def secrets_pull(
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
) -> None:
    """Copy the running values of a k8s install's secrets into its store.

    Reads the live `wip-secrets` Secret and writes every value the store is
    missing or holds differently. Use it when the store on this machine is
    stale or incomplete — for example a copy from another machine — and
    the cluster runs the right values. Prints the names it wrote, never the
    values. Nothing is applied.
    """
    resolved_name = _resolve_name(name)
    target_dir = install_dir or _default_install_dir(resolved_name)
    deployment = _load_deployment(target_dir)
    k8s = deployment.spec.platform.k8s
    if deployment.spec.target != "k8s" or k8s is None:
        typer.echo(
            "error: `secrets pull` reads the live k8s Secret; a compose or dev "
            "install has none. Copy the install's secrets/ folder from the "
            "machine that last drove it instead.",
            err=True,
        )
        raise typer.Exit(2)
    _select_cluster_or_exit(deployment, mutating=True)
    store = _file_secret_store(deployment)
    try:
        live = read_live_secrets(k8s.namespace)
    except LiveSecretReadUnavailable as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    if not live:
        typer.echo(
            f"error: no secret wip-secrets in namespace {k8s.namespace!r} — the "
            "cluster was reached and answered that it has none, so there is "
            "nothing to pull.",
            err=True,
        )
        raise typer.Exit(2)

    backend = FileSecretBackend(store)
    present = set(backend.list_names())
    written: list[str] = []
    for secret_name, value in sorted(live.items()):
        if secret_name in present and backend.get_or_generate(secret_name, lambda: "") == value:
            continue
        backend.remove(secret_name)
        backend.get_or_generate(secret_name, functools.partial(str, value))
        written.append(secret_name)
    backend.persist()

    if written:
        typer.echo(f"Wrote {len(written)} secret(s) from the cluster: " + ", ".join(written))
    else:
        typer.echo("The store already holds every running value.")


@secrets_app.command("accept")
def secrets_accept(
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Record the secret store as the one this install runs.

    Overwrites the digests the last apply recorded with those of the
    store's current values, so the next apply checks against them. Use it
    only when the store is right and the record is not — for example after
    restoring the install's own secrets/ folder from a backup. Nothing is
    applied, and on k8s the live Secret is still checked on every apply.
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    store = _file_secret_store(deployment)
    backend = FileSecretBackend(store)
    present = set(backend.list_names())
    required = collect_required_secrets(deployment, components, apps_list)
    missing = sorted(required - present)
    if missing:
        typer.echo(
            "error: the store has no value for: " + ", ".join(missing)
            + ". Bring the complete secrets/ folder first.",
            err=True,
        )
        raise typer.Exit(2)
    values = {
        n: backend.get_or_generate(n, lambda: "") for n in sorted(required)
    }
    _persist_deployment(
        deployment, target_dir, repo_root=repo_root,
        secrets=ResolvedSecrets(values=values),
    )
    typer.echo(f"Recorded {len(values)} secret(s) of {store} as the ones {resolved_name} runs.")


# ─────────────────────────────────────────────────────────────────────
# Spec-declared API keys on an existing install
#
# The key file reaches only the Registry, mounted as a directory it
# re-imports while running, so every verb here applies the shared files
# alone (empty scope): a key restarts no service. The apply still widens to
# any service whose rendered definition changed for another reason.
# ─────────────────────────────────────────────────────────────────────

api_key_app = typer.Typer(no_args_is_help=True)
app.add_typer(
    api_key_app,
    name="api-key",
    help=(
        "Manage the install's spec-declared API keys (auth.api_keys): add, "
        "update, remove, list. A key restarts no service; the Registry "
        "re-imports the key file. Rotate one with `rotate-key`."
    ),
)


def _api_key_from_json(raw: str) -> SpecAPIKey:
    """One key declaration, refused cleanly as `install --api-key` refuses it."""
    [entry] = _parse_api_key_options([raw])
    return SpecAPIKey(**entry)


def _refuse_provisioned_key_name(
    deployment: Deployment, apps_list: list[App], key_name: str
) -> None:
    """A key wip-deploy provisions itself (an app's, the canary, the app
    edge's) is not in auth.api_keys and cannot be managed here."""
    owner = next(
        (k.owner for k in provisioned_api_keys(deployment, apps_list) if k.name == key_name),
        None,
    )
    if owner is not None:
        typer.echo(
            f"error: {key_name!r} is a key wip-deploy provisions itself "
            f"(owner {owner}), not a spec-declared key; it follows its app "
            "or module.",
            err=True,
        )
        raise typer.Exit(2)


def _declared_key_or_exit(deployment: Deployment, key_name: str) -> SpecAPIKey:
    keys = deployment.spec.auth.api_keys
    match = next((k for k in keys if k.name == key_name), None)
    if match is None:
        declared = ", ".join(sorted(k.name for k in keys)) or "(none)"
        typer.echo(
            f"error: {key_name!r} is not a spec-declared key on this install. "
            f"Declared keys: {declared}.",
            err=True,
        )
        raise typer.Exit(2)
    return match


@api_key_app.command("add")
def api_key_add(
    key_json: Annotated[
        str,
        typer.Argument(
            help='The key as a JSON object, as `install --api-key` takes it: '
            '\'{"name": "kbc-client", "namespaces": ["kb", "library"], '
            '"grants": {"kb": "write", "library": "write"}}\'.'
        ),
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Declare an API key on the install and apply.

    The plaintext is generated into the install's secret store
    (<name>-api-key) on this apply. When that secret already exists (a runtime
    key of the same name whose plaintext was saved there), it is kept, and the
    Registry takes the key over from the key file: with `grants` declared, its
    grants become the file's. Read the plaintext from the secret store; it is
    not printed.
    """
    key = _api_key_from_json(key_json)
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    _refuse_provisioned_key_name(deployment, apps_list, key.name)
    if any(k.name == key.name for k in deployment.spec.auth.api_keys):
        typer.echo(
            f"error: key {key.name!r} is already declared on this install — "
            "change it with `wip-deploy api-key update`.",
            err=True,
        )
        raise typer.Exit(2)
    _replace_auth(deployment, api_keys=[*deployment.spec.auth.api_keys, key])
    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Declared API key {key.name!r} on {resolved_name}",
        repo_root=repo_root,
        services_scope=[],
    )
    typer.echo(
        f"The plaintext is in the secret store as {key.secret_name!r}; the "
        "Registry imports the key within seconds."
    )


@api_key_app.command("update")
def api_key_update(
    key_json: Annotated[
        str,
        typer.Argument(
            help="The key's complete new declaration as a JSON object; its "
            "name selects the declared key it replaces."
        ),
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Replace a declared key's namespaces, grants, owner or groups, and apply.

    The key and its plaintext stay: holders keep working, with the new
    access once the Registry re-imports the key file. (Removing and adding the
    key instead would revoke it in between.)
    """
    key = _api_key_from_json(key_json)
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    _refuse_provisioned_key_name(deployment, apps_list, key.name)
    current = _declared_key_or_exit(deployment, key.name)
    if current == key:
        typer.echo(f"Key {key.name!r} already reads that way on {resolved_name}; nothing to apply.")
        return
    _replace_auth(deployment, api_keys=[
        key if k.name == key.name else k for k in deployment.spec.auth.api_keys
    ])
    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Updated API key {key.name!r} on {resolved_name}",
        repo_root=repo_root,
        services_scope=[],
    )


@api_key_app.command("remove")
def api_key_remove(
    key_name: Annotated[str, typer.Argument(help="Name of the spec-declared key.")],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Remove a declared key from the install and apply.

    The Registry revokes the key, with all its grants, when it re-imports the
    key file; its holders get 401 from then on. Its secret is deleted whenever
    the spec without the key is saved, so declaring it again mints a new
    plaintext.
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    _refuse_provisioned_key_name(deployment, apps_list, key_name)
    key = _declared_key_or_exit(deployment, key_name)
    _replace_auth(deployment, api_keys=[
        k for k in deployment.spec.auth.api_keys if k.name != key_name
    ])
    def remove_secret() -> None:
        # Runs whenever the spec without the key is saved: after a successful
        # apply, and after one that failed once it had changed the install.
        # Otherwise the secret would outlive the declaration, and a later `add`
        # of the name would bring the revoked plaintext back. An apply that
        # failed before changing anything saves nothing, and the key stays
        # declared with its secret. On k8s the live wip-secrets keeps a value
        # the render no longer names, so it is removed there too: left in
        # place, it makes a later `add` stop on secret drift, whose remedy
        # (`secrets pull`) would restore the revoked plaintext.
        if _forget_secret(deployment, key.secret_name):
            typer.echo(f"Removed secret {key.secret_name!r}.")
        _forget_live_secret(deployment, key.secret_name)

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Removed API key {key_name!r} from {resolved_name}",
        repo_root=repo_root,
        services_scope=[],
        after_persist=remove_secret,
    )
    typer.echo(
        f"The Registry revokes {key_name!r} at its next import of the key file; "
        "requests with it are refused from then on."
    )


@api_key_app.command("list")
def api_key_list(
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
) -> None:
    """List the install's spec-declared API keys (never their plaintext)."""
    resolved_name = _resolve_name(name)
    target_dir = install_dir or _default_install_dir(resolved_name)
    keys = _load_deployment(target_dir).spec.auth.api_keys
    if not keys:
        typer.echo(f"No API keys declared on {resolved_name}.")
        return
    typer.echo(f"{'NAME':<24} {'NAMESPACES':<32} GRANTS")
    for k in sorted(keys, key=lambda k: k.name):
        grants = (
            "(from the API)" if k.grants is None
            else ",".join(f"{ns}={lvl}" for ns, lvl in sorted(k.grants.items())) or "(read only)"
        )
        typer.echo(f"{k.name:<24} {','.join(k.namespaces):<32} {grants}")


user_app = typer.Typer(no_args_is_help=True)
app.add_typer(
    user_app,
    name="user",
    help=(
        "Manage the install's Dex static users (spec-declared — they "
        "survive every re-render; never hand-edit the rendered dex "
        "config.yaml)."
    ),
)

# The username names the password secret (dex-password-<username>) and
# the derived Dex user id, so it must be a safe filename component.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _dex_password_secret(username: str) -> str:
    return dex_password_secret(username)


def _parse_groups(value: str) -> list[str]:
    """`--group` takes one group or a comma-separated list."""
    groups = [g.strip() for g in value.split(",") if g.strip()]
    if not groups:
        typer.echo("error: --group needs at least one group name.", err=True)
        raise typer.Exit(2)
    return groups


def _admin_count(users: list[DexUser]) -> int:
    return sum(1 for u in users if ADMIN_GROUP in u.groups)


def _user_verb_scope(
    deployment: Deployment, components: list[Component]
) -> list[str]:
    """The user set reaches only Dex (its config.yaml), so the apply is
    scoped to it. Dex's config hash changes with the users, which makes the
    scoped apply recreate it while every other container keeps running.
    Without an active Dex (api-key-only) there is nothing to restart: the
    empty scope is the config-only apply."""
    dex = next((c for c in components if c.metadata.name == "dex"), None)
    if dex is not None and is_component_active(dex, deployment):
        return ["dex"]
    return []


@user_app.command("add")
def user_add(
    username: Annotated[
        str,
        typer.Argument(
            help="Login username. Also names the generated password secret "
            "(dex-password-<username>)."
        ),
    ],
    email: Annotated[
        str,
        typer.Option(
            "--email",
            help="Login email. Dex identifies static users by email, so it "
            "must be unique on the install.",
        ),
    ],
    group: Annotated[
        str,
        typer.Option(
            "--group",
            help="Authorization group, or a comma-separated list of groups "
            "(e.g. wip-admins, wip-editors, wip-viewers, or an app-defined "
            "group).",
        ),
    ],
    password_hash_file: Annotated[
        Path | None,
        typer.Option(
            "--password-hash-file",
            help="File holding the user's existing bcrypt hash ('-' reads "
            "stdin). The user keeps that password; none is generated or "
            "printed.",
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Declare a Dex static user on the install and apply.

    Appends the user to the spec's auth.users and re-renders, so the user
    survives every later operation (install, redeploy, rebuild, add-app).
    The password is generated on this apply, stays stable across renders,
    and is printed ONCE below. With --password-hash-file the user keeps an
    existing password instead: its bcrypt hash is stored as the user's
    secret, and no password is generated. For many existing users at once,
    use `wip-deploy user import`.
    """
    if not _USERNAME_RE.match(username):
        typer.echo(
            "error: username must start with a letter or digit and contain "
            "only letters, digits, '.', '_' or '-' — it names the password "
            "secret file and the Dex user id.",
            err=True,
        )
        raise typer.Exit(2)
    groups = _parse_groups(group)
    supplied_hash = (
        _read_password_hash(password_hash_file) if password_hash_file is not None else None
    )

    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    users = deployment.spec.auth.users
    taken = next((u.username for u in users if username_key(u.username) == username_key(username)), None)
    if taken is not None:
        typer.echo(
            f"error: user {taken!r} is already declared on this install "
            f"(usernames are compared without case) — change its groups with `wip-deploy user set-groups`, or "
            f"remove it first to re-create it with a fresh password.",
            err=True,
        )
        raise typer.Exit(2)
    clash = next((u for u in users if email_key(u.email) == email_key(email)), None)
    if clash is not None:
        typer.echo(
            f"error: email {email!r} is already used by user "
            f"{clash.username!r} — Dex identifies static users by email, so "
            "it must be unique.",
            err=True,
        )
        raise typer.Exit(2)

    try:
        new_user = DexUser(
            email=email, username=username, groups=groups,
            password="generated" if supplied_hash is None else "supplied",
        )
    except ValidationError as e:
        first = e.errors()[0]
        typer.echo(
            f"error: invalid user: {'.'.join(str(p) for p in first['loc'])} — "
            f"{first['msg']}",
            err=True,
        )
        raise typer.Exit(2) from e

    users.append(new_user)

    if supplied_hash is not None:
        _apply_with_supplied_hashes(
            deployment, components, apps_list, target_dir,
            {username: supplied_hash},
            f"Added Dex user {username!r} to {resolved_name}",
            repo_root=repo_root,
        )
        typer.echo("")
        typer.echo(
            f"{username!r} ({email}, groups {','.join(new_user.groups)}) keeps "
            "the password of the supplied hash; none was generated."
        )
        return

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Added Dex user {username!r} to {resolved_name}",
        services_scope=_user_verb_scope(deployment, components),
        repo_root=repo_root,
    )

    secret_name = _dex_password_secret(username)
    secrets_spec = deployment.spec.secrets
    typer.echo("")
    if secrets_spec.backend == "file" and secrets_spec.location is not None:
        secret_path = Path(secrets_spec.location) / secret_name
        plaintext = secret_path.read_text().rstrip("\n")
        typer.echo(
            typer.style(
                f"Password for {username!r} ({email}, groups "
                f"{','.join(new_user.groups)}) — "
                "shown once:",
                bold=True,
            )
        )
        typer.echo(f"  {plaintext}")
        typer.echo(f"  secret file: {secret_path}")
    else:
        typer.echo(
            f"Password generated in secret {secret_name!r} "
            f"(backend: {secrets_spec.backend})."
        )


def _read_password_hash(source: Path) -> str:
    """A bcrypt hash from a file, or from stdin for '-'. Refuses anything
    else, so a plaintext password is never stored as if it were a hash."""
    value = _read_secret_source(source)
    if not is_bcrypt_hash(value):
        typer.echo(
            f"error: {source} does not hold a bcrypt hash ($2a$, $2b$ or $2y$, "
            "60 characters) — pass the hash Dex has for the user, not a password.",
            err=True,
        )
        raise typer.Exit(2)
    return value


def _apply_with_supplied_hashes(
    deployment: Deployment,
    components: list[Component],
    apps_list: list[App],
    target_dir: Path,
    hashes: dict[str, str],
    action_label: str,
    *,
    repo_root: Path | None,
) -> None:
    """Store each user's supplied bcrypt hash, then apply.

    The hash has to be in the secret store before the render, which reads
    it. If the verb ends without saving the spec (the render refused, the
    apply changed nothing, an interrupt), the store is put back as it was:
    a hash left behind without its user would be read, unchecked, by a later
    `user add` of the same name as the hash of a freshly generated password.
    A failure that moved the install saves the spec, which names the users
    with supplied passwords, so their hashes stay: removing them would stop
    every later mutation on the missing operator secret.
    """
    secrets_dir = _file_secrets_dir(deployment, what="supplied password hashes")
    names = {u: bcrypt_secret_name(_dex_password_secret(u)) for u in hashes}
    with _store_edits_kept_if_saved(secrets_dir, list(names.values())) as mark_saved:
        for username, value in hashes.items():
            _store_secret(secrets_dir, names[username], value)
        _apply_and_persist_mutation(
            deployment,
            components,
            apps_list,
            target_dir,
            action_label,
            services_scope=_user_verb_scope(deployment, components),
            repo_root=repo_root,
            after_persist=mark_saved,
        )


def _as_group_list(value: Any) -> list[str] | None:
    """A groups value read out of a file — a YAML list or a comma-separated
    string — as names, or None when it carries none."""
    items = value if isinstance(value, list) else str(value or "").split(",")
    groups = [str(g).strip() for g in items if str(g).strip()]
    return groups or None


def _load_import_entries(path: Path, fmt: str) -> list[dict[str, Any]]:
    """The users in an import file, each {username, email, hash, groups,
    user_id}; groups and user_id are None when the file does not carry them.

    `dex`: a Dex config (its `staticPasswords` list) or that list alone.
    `csv`: a header row naming `username`, `email` and `hash`, and
    optionally `groups` (comma-separated, quoted when there are several).

    Both formats can carry groups. The dex-format reader matters for the
    config this deployer renders itself — `renderers/compose_dex.py` writes a
    `groups:` list on every static password — so a migrating operator feeding
    an exported Dex config back must not lose the memberships with it.
    """
    import csv

    if fmt == "auto":
        fmt = "csv" if path.suffix.lower() == ".csv" else "dex"
    text = _read_operator_file(path)
    entries: list[dict[str, Any]] = []
    if fmt == "csv":
        reader = csv.DictReader(text.splitlines())
        missing = {"username", "email", "hash"} - set(reader.fieldnames or [])
        if missing:
            typer.echo(
                f"error: {path} lacks the column(s) {', '.join(sorted(missing))} — "
                "the header must name username, email and hash (groups is optional).",
                err=True,
            )
            raise typer.Exit(2)
        for row in reader:
            entries.append({
                "username": (row.get("username") or "").strip(),
                "email": (row.get("email") or "").strip(),
                "hash": (row.get("hash") or "").strip(),
                "groups": _as_group_list(row.get("groups")),
                "user_id": None,
            })
        return entries

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        typer.echo(f"error: {path} is not valid YAML: {e}", err=True)
        raise typer.Exit(2) from e
    static = data.get("staticPasswords") if isinstance(data, dict) else data
    if not isinstance(static, list):
        typer.echo(
            f"error: {path} has no staticPasswords list — pass a Dex config, "
            "or --format csv for a CSV file.",
            err=True,
        )
        raise typer.Exit(2)
    for item in static:
        item = item if isinstance(item, dict) else {}
        entries.append({
            "username": str(item.get("username") or "").strip(),
            "email": str(item.get("email") or "").strip(),
            "hash": str(item.get("hash") or "").strip(),
            "groups": _as_group_list(item.get("groups")),
            "user_id": item.get("userID"),
        })
    return entries


def _load_groups_file(path: Path) -> dict[str, list[str]]:
    """username -> groups, from a YAML (or JSON) mapping whose values are a
    list of groups or a comma-separated string."""
    data = _load_operator_yaml(path) or {}
    if not isinstance(data, dict):
        typer.echo(
            f"error: {path} must map usernames to groups, e.g. "
            "'alice: [wip-editors]'.",
            err=True,
        )
        raise typer.Exit(2)
    out: dict[str, list[str]] = {}
    for username, value in data.items():
        out[str(username)] = _as_group_list(value) or []
    return out


@user_app.command("import")
def user_import(
    file: Annotated[
        Path,
        typer.Argument(
            help="A Dex config (its staticPasswords) or a CSV file with "
            "username, email and hash. Either may carry groups too — a CSV "
            "groups column, or a groups key on each Dex entry (what this "
            "deployer renders).",
            exists=True, dir_okay=False,
        ),
    ],
    fmt: Annotated[
        str,
        typer.Option(
            "--format",
            help="dex, csv, or auto (csv for a .csv file, dex otherwise).",
        ),
    ] = "auto",
    group: Annotated[
        str | None,
        typer.Option(
            "--group",
            help="Groups for every user the file and --groups-file give none "
            "(comma-separated).",
        ),
    ] = None,
    groups_file: Annotated[
        Path | None,
        typer.Option(
            "--groups-file",
            help="YAML mapping username -> groups (a list, or a comma-separated "
            "string). Wins over --group; groups the imported file carries "
            "itself (a CSV groups column, a Dex entry's groups key) win over "
            "both.",
            exists=True, dir_okay=False,
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Report what would be declared; change nothing."),
    ] = False,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Declare existing Dex users with their bcrypt hashes, in one apply.

    Each user keeps their password: the hash is stored as the user's secret,
    and no password is generated or printed. Groups come from the file when it
    carries them — a CSV groups column, or the groups key this deployer writes
    on every staticPasswords entry it renders, so a config exported from one
    install keeps its memberships when imported into another — then from
    --groups-file, then from --group. A user already declared on the install is
    reported and left as it is. Every other problem (a bad hash, an email taken
    by another user, a user without groups) refuses the whole import before
    anything changes.
    """
    if fmt not in ("auto", "dex", "csv"):
        typer.echo("error: --format must be dex, csv or auto.", err=True)
        raise typer.Exit(2)
    default_groups = _parse_groups(group) if group is not None else None
    mapped = _load_groups_file(groups_file) if groups_file is not None else {}
    entries = _load_import_entries(file, fmt)

    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(
            name, install_dir, repo_root, will_persist=not dry_run,
        )
    )
    declared = {u.username: u for u in deployment.spec.auth.users}
    # Every username taken so far, as declared or as the file spells it.
    taken = {username_key(u): u for u in declared}
    emails = {email_key(u.email): u.username for u in deployment.spec.auth.users}

    errors: list[str] = []
    skipped: list[str] = []
    new_users: list[DexUser] = []
    hashes: dict[str, str] = {}
    seen: set[str] = set()
    for i, e in enumerate(entries, start=1):
        username = e["username"]
        where = f"entry {i}" + (f" ({username})" if username else "")
        if username in declared:
            skipped.append(username)
            continue
        if not username or not _USERNAME_RE.match(username):
            errors.append(f"{where}: username must start with a letter or digit "
                          "and contain only letters, digits, '.', '_' or '-'")
            continue
        if username_key(username) in taken:
            errors.append(f"{where}: username is already taken by "
                          f"{taken[username_key(username)]!r} (compared without case)")
            continue
        taken[username_key(username)] = username
        seen.add(username)
        if not is_bcrypt_hash(e["hash"]):
            errors.append(f"{where}: hash is not a bcrypt hash")
        if email_key(e["email"]) in emails:
            errors.append(f"{where}: email {e['email']!r} is already used by "
                          f"{emails[email_key(e['email'])]!r}")
        groups = e["groups"] or mapped.get(username) or default_groups
        if not groups:
            errors.append(f"{where}: no groups — give it a groups column (CSV) "
                          "or a groups key (Dex config), a --groups-file "
                          "entry, or pass --group")
            continue
        try:
            user = DexUser(
                email=e["email"], username=username, groups=groups, password="supplied"
            )
        except ValidationError as err:
            first = err.errors()[0]
            errors.append(f"{where}: {'.'.join(str(p) for p in first['loc'])} — "
                          f"{first['msg']}")
            continue
        emails[email_key(user.email)] = username
        new_users.append(user)
        hashes[username] = e["hash"]
        if e["user_id"] and e["user_id"] != f"{username}-001":
            typer.echo(
                f"warning: {username!r} had userID {e['user_id']!r}; the install "
                f"declares it as {username + '-001'!r}, so its token subject changes.",
                err=True,
            )

    unused = sorted(set(mapped) - seen - set(declared))
    if unused:
        typer.echo(
            f"warning: --groups-file names user(s) not in {file}: {', '.join(unused)}",
            err=True,
        )
    if errors:
        for line in errors:
            typer.echo(f"error: {line}", err=True)
        typer.echo(f"Nothing imported ({len(errors)} problem(s)).", err=True)
        raise typer.Exit(2)

    for u in new_users:
        typer.echo(f"  {u.username:<20} {u.email:<32} {','.join(u.groups)}")
    if skipped:
        typer.echo(f"Already declared, left as they are: {', '.join(skipped)}")
    if not new_users:
        typer.echo("No new users to import.")
        return
    if dry_run:
        typer.echo(f"Dry run: {len(new_users)} user(s) would be declared on {resolved_name}.")
        return

    deployment.spec.auth.users.extend(new_users)
    _apply_with_supplied_hashes(
        deployment, components, apps_list, target_dir, hashes,
        f"Imported {len(new_users)} Dex user(s) into {resolved_name}",
        repo_root=repo_root,
    )
    typer.echo(
        f"Declared {len(new_users)} user(s); each keeps the password of its "
        "supplied hash."
    )


@user_app.command("remove")
def user_remove(
    username: Annotated[
        str, typer.Argument(help="Username of the spec-declared user to remove.")
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Remove a Dex static user from the install and apply.

    Logins stop working on the apply; the user's password secret (and its
    cached bcrypt hash) are deleted, so a later re-add mints a fresh
    password. Refuses to remove the last wip-admins user — that would lock
    the install out of administration; declare another admin first.
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    users = deployment.spec.auth.users
    match = next((u for u in users if u.username == username), None)
    if match is None:
        declared = ", ".join(sorted(u.username for u in users)) or "(none)"
        typer.echo(
            f"error: {username!r} is not a spec-declared user on this "
            f"install. Declared users: {declared}.",
            err=True,
        )
        raise typer.Exit(2)
    if ADMIN_GROUP in match.groups and _admin_count(users) == 1:
        typer.echo(
            f"error: {username!r} is the last wip-admins user — removing it "
            "would lock the install out of administration. Add another "
            "wip-admins user first (wip-deploy user add).",
            err=True,
        )
        raise typer.Exit(2)

    deployment.spec.auth.users = [u for u in users if u.username != username]
    secret_name = _dex_password_secret(username)

    def remove_secrets() -> None:
        # The password secret and its derived bcrypt hash go whenever the spec
        # without the user is saved: after a successful apply, and after one
        # that failed once it had changed the install. An apply that failed
        # before changing anything saves nothing, and the user keeps both. On
        # k8s the live wip-secrets keeps values the render no longer names, so
        # they are removed there too: left in place, they make a later
        # `user add` stop on secret drift, whose remedy (`secrets pull`) would
        # restore the removed user's password.
        for name in (secret_name, bcrypt_secret_name(secret_name)):
            if _forget_secret(deployment, name):
                typer.echo(f"Removed secret {name!r}.")
            _forget_live_secret(
                deployment, name,
                unused_because="Dex no longer has the user, so the password logs no one in",
            )

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Removed Dex user {username!r} from {resolved_name}",
        services_scope=_user_verb_scope(deployment, components),
        repo_root=repo_root,
        after_persist=remove_secrets,
    )
    typer.echo(
        f"Logins for {match.email!r} stop working now; re-adding the user "
        "mints a fresh password."
    )


@user_app.command("set-groups")
def user_set_groups(
    username: Annotated[
        str, typer.Argument(help="Username of the spec-declared user to change.")
    ],
    group: Annotated[
        str,
        typer.Option(
            "--group",
            help="The user's complete group set, comma-separated "
            "(e.g. wip-editors,wip-admins). Replaces the current groups.",
        ),
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Replace a Dex static user's groups and apply.

    The password is kept. Tokens issued before the apply carry the old
    groups; a fresh login picks up the new ones. Refuses to take wip-admins away
    from the last wip-admins user.
    """
    groups = _parse_groups(group)

    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    users = deployment.spec.auth.users
    match = next((u for u in users if u.username == username), None)
    if match is None:
        declared = ", ".join(sorted(u.username for u in users)) or "(none)"
        typer.echo(
            f"error: {username!r} is not a spec-declared user on this "
            f"install. Declared users: {declared}.",
            err=True,
        )
        raise typer.Exit(2)
    if (
        ADMIN_GROUP in match.groups
        and ADMIN_GROUP not in groups
        and _admin_count(users) == 1
    ):
        typer.echo(
            f"error: {username!r} is the last wip-admins user — taking "
            "wip-admins away would lock the install out of administration. "
            "Add another wip-admins user first (wip-deploy user add).",
            err=True,
        )
        raise typer.Exit(2)

    try:
        match.groups = groups
    except ValidationError as e:
        typer.echo(f"error: invalid groups: {e.errors()[0]['msg']}", err=True)
        raise typer.Exit(2) from e

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Set groups of Dex user {username!r} on {resolved_name} to "
        f"{','.join(match.groups)}",
        services_scope=_user_verb_scope(deployment, components),
        repo_root=repo_root,
    )
    typer.echo(
        f"{username!r} now holds {','.join(match.groups)}. Tokens issued "
        "before this apply carry the old groups; a fresh login picks up the "
        "new ones."
    )


@user_app.command("list")
def user_list(
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
) -> None:
    """List the install's spec-declared Dex static users."""
    resolved_name = _resolve_name(name)
    target_dir = install_dir or _default_install_dir(resolved_name)
    deployment = _load_deployment(target_dir)

    users = deployment.spec.auth.users
    if not users:
        typer.echo(f"No Dex users declared on {resolved_name}.")
        return

    secrets_spec = deployment.spec.secrets
    secrets_dir = (
        Path(secrets_spec.location)
        if secrets_spec.backend == "file" and secrets_spec.location is not None
        else None
    )

    width_user = max(len("USERNAME"), *(len(u.username) for u in users))
    width_email = max(len("EMAIL"), *(len(u.email) for u in users))
    width_group = max(len("GROUPS"), *(len(",".join(u.groups)) for u in users))
    typer.echo(
        f"{'USERNAME':<{width_user}}  {'EMAIL':<{width_email}}  "
        f"{'GROUPS':<{width_group}}  PASSWORD SECRET"
    )
    for u in sorted(users, key=lambda u: u.username):
        secret_name = _dex_password_secret(u.username)
        if u.password == "supplied":
            secret_name = bcrypt_secret_name(secret_name)
        if secrets_dir is None:
            state = f"{secret_name} (backend: {secrets_spec.backend})"
        elif u.password == "supplied":
            state = f"{secret_name} (supplied hash" + (
                ")" if (secrets_dir / secret_name).exists() else " — MISSING)"
            )
        elif (secrets_dir / secret_name).exists():
            state = secret_name
        else:
            state = f"{secret_name} (not yet generated — apply pending)"
        typer.echo(
            f"{u.username:<{width_user}}  {u.email:<{width_email}}  "
            f"{','.join(u.groups):<{width_group}}  {state}"
        )


# ─────────────────────────────────────────────────────────────────────
# Dex connectors and federated group mappings
#
# External identity providers (auth.connectors) and the WIP groups their
# users get (auth.group_mappings) are spec-declared like users, so they
# survive every re-render. The group policy reaches every token-validating
# service and the gateway as a file (federated-groups.json, next to the API
# keys) that they re-read while running, so a mapping change restarts
# nothing and a connector change restarts only Dex, which reads its
# config.yaml only at start. Anything else the render changes is added to
# the scope by `_apply_and_persist_mutation`.
# ─────────────────────────────────────────────────────────────────────

connector_app = typer.Typer(no_args_is_help=True)
app.add_typer(
    connector_app,
    name="connector",
    help=(
        "Manage the install's Dex connectors: external identity providers "
        "(Google, GitHub, a corporate OIDC or LDAP) users can log in with."
    ),
)
group_map_app = typer.Typer(no_args_is_help=True)
app.add_typer(
    group_map_app,
    name="group-map",
    help=(
        "Manage the WIP groups granted to users who log in through a "
        "connector. wip-admins and wip-services are never granted this way."
    ),
)


def _install_dir_opt() -> typer.models.OptionInfo:
    return _option(
        "--install-dir", help="Install directory. Defaults to ~/.wip-deploy/<name>/."
    )


def _replace_auth(deployment: Deployment, **changes: Any) -> None:
    """Swap in auth fields, running AuthSpec's cross-field rules on the
    result (assignment alone would skip them)."""
    try:
        deployment.spec.auth = AuthSpec.model_validate(
            {**deployment.spec.auth.model_dump(), **changes}
        )
    except ValidationError as e:
        first = e.errors()[0]
        typer.echo(f"error: {first['msg'].removeprefix('Value error, ')}", err=True)
        raise typer.Exit(2) from e


def _file_secrets_dir(deployment: Deployment, *, what: str = "connector secrets") -> Path:
    spec = deployment.spec.secrets
    if spec.backend != "file" or spec.location is None:
        typer.echo(
            f"error: {what} need the file secret backend; this install "
            f"uses {spec.backend!r}",
            err=True,
        )
        raise typer.Exit(2)
    return Path(spec.location)


def _read_operator_file(path: Path) -> str:
    """An operator-supplied file's text, or `error:` + exit 2 when it is
    missing, unreadable or not UTF-8 (instead of a traceback)."""
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError) as e:
        typer.echo(f"error: cannot read {path}: {e}", err=True)
        raise typer.Exit(2) from e


def _write_operator_file(path: Path, content: bytes) -> None:
    try:
        path.write_bytes(content)
    except OSError as e:
        typer.echo(f"error: cannot write {path}: {e}", err=True)
        raise typer.Exit(2) from e


def _load_operator_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(_read_operator_file(path))
    except yaml.YAMLError as e:
        typer.echo(f"error: {path} is not valid YAML: {e}", err=True)
        raise typer.Exit(2) from e


def _read_secret_source(source: Path) -> str:
    """The secret from a file, or from stdin for '-'. Never from the
    command line, where it would land in shell history."""
    import sys

    value = sys.stdin.read() if str(source) == "-" else _read_operator_file(source)
    value = value.strip()
    if not value:
        typer.echo(f"error: no secret in {source}", err=True)
        raise typer.Exit(2)
    return value


def _store_secret(secrets_dir: Path, name: str, value: str) -> None:
    backend = FileSecretBackend(secrets_dir)
    backend.remove(name)
    backend.get_or_generate(name, lambda: value)
    backend.persist()


@contextlib.contextmanager
def _store_edits_kept_if_saved(secrets_dir: Path, names: list[str]) -> Iterator[Callable[[], None]]:
    """For a verb that edits the secret store before it renders and applies.

    Records the named store files as they are, and yields the callback to
    pass as `after_persist` to _apply_and_persist_mutation, which runs it
    exactly when the mutated spec is saved. If the verb ends any other way
    (the render refused, the apply changed nothing, an interrupt), the files
    are put back: the store then still holds the values the install runs,
    which the kept spec and the install's secret record describe.
    """
    held: dict[str, tuple[bytes, int] | None] = {}
    for name in names:
        path = secrets_dir / name
        held[name] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) if path.is_file() else None
    saved = False

    def mark_saved() -> None:
        nonlocal saved
        saved = True

    try:
        yield mark_saved
    except BaseException:
        if not saved:
            for name, entry in held.items():
                path = secrets_dir / name
                if entry is None:
                    path.unlink(missing_ok=True)
                    continue
                path.write_bytes(entry[0])
                with contextlib.suppress(OSError):
                    path.chmod(entry[1])
        raise


def _parse_connector_config(
    pairs: list[str], config_file: Path | None
) -> dict[str, Any]:
    config: dict[str, Any] = {}
    if config_file is not None:
        loaded = _load_operator_yaml(config_file) or {}
        if not isinstance(loaded, dict):
            typer.echo(f"error: {config_file} must hold a mapping", err=True)
            raise typer.Exit(2)
        config.update(loaded)
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            typer.echo(f"error: --config expects KEY=VALUE, got {pair!r}", err=True)
            raise typer.Exit(2)
        # YAML, so `insecureSkipEmailVerified=true` is a boolean and
        # `scopes=[openid, email]` a list. A value YAML reads as a number or
        # null stays the string it was typed as (`clientID=20250101`):
        # Dex settings of that shape are strings.
        config[key] = _connector_value(raw)
    return config


def _connector_value(raw: str) -> Any:
    if not raw:
        return raw
    try:
        value = yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw
    if value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return raw
    return value


@connector_app.command("add")
def connector_add(
    connector_id: Annotated[
        str, typer.Argument(help="Connector id (lowercase, e.g. google). Shown in tokens.")
    ],
    connector_type: Annotated[
        str,
        typer.Option(
            "--type",
            help="Dex connector type: oidc, google, github, gitlab, microsoft, ldap, saml, …",
        ),
    ],
    display_name: Annotated[
        str, typer.Option("--display-name", help="Button label on the Dex login page.")
    ],
    config: Annotated[
        list[str],
        typer.Option(
            "--config",
            help="Connector setting KEY=VALUE (repeatable), e.g. clientID=… or "
            "issuer=https://accounts.google.com. redirectURI is derived.",
        ),
    ] = [],
    config_file: Annotated[
        Path | None,
        typer.Option("--config-file", help="YAML/JSON mapping of connector settings."),
    ] = None,
    secret_file: Annotated[
        Path | None,
        typer.Option(
            "--secret-file",
            help="File holding the client secret issued by the provider ('-' reads "
            "stdin). Stored in the install's secret backend, never in the spec.",
        ),
    ] = None,
    secret_key: Annotated[
        str,
        typer.Option(
            "--secret-key",
            help="Config key Dex reads the secret from: clientSecret (default), "
            "bindPW for ldap, or 'none' for a connector without a secret.",
        ),
    ] = "clientSecret",
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Declare a Dex connector on the install and apply.

    The connector's redirect URI is <issuer>/callback; register that URL
    with the provider (password connectors — ldap, keystone,
    atlassian-crowd — take none). Users who log in through it get the groups their
    provider sends, minus wip-admins and wip-services, plus any group
    mappings (wip-deploy group-map).
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    auth = deployment.spec.auth
    if any(c.id == connector_id for c in auth.connectors):
        typer.echo(
            f"error: connector {connector_id!r} is already declared — remove it first",
            err=True,
        )
        raise typer.Exit(2)

    key = None if secret_key == "none" else secret_key
    try:
        connector = DexConnector(
            id=connector_id,
            type=connector_type,
            name=display_name,
            config=_parse_connector_config(config, config_file),
            secret_key=key,
        )
    except ValidationError as e:
        first = e.errors()[0]
        typer.echo(f"error: invalid connector: {first['msg'].removeprefix('Value error, ')}", err=True)
        raise typer.Exit(2) from e
    if key is not None and secret_file is None:
        typer.echo(
            f"error: --secret-file is required: the connector reads its secret "
            f"from {key!r} (pass --secret-key none for a connector without one)",
            err=True,
        )
        raise typer.Exit(2)

    _replace_auth(deployment, connectors=[*auth.connectors, connector])
    secret: str | None = None
    secrets_dir: Path | None = None
    if key is not None and secret_file is not None:
        # The backend is settled before the secret is read: '-' would otherwise
        # take the operator's stdin for a value this verb has nowhere to store.
        secrets_dir = _file_secrets_dir(deployment)
        secret = _read_secret_source(secret_file)
    with (
        _store_edits_kept_if_saved(secrets_dir, [connector.secret_name])
        if secrets_dir is not None
        else contextlib.nullcontext(None)
    ) as mark_saved:
        if secrets_dir is not None and secret is not None:
            _store_secret(secrets_dir, connector.secret_name, secret)
        _apply_and_persist_mutation(
            deployment,
            components,
            apps_list,
            target_dir,
            f"Added Dex connector {connector_id!r} to {resolved_name}",
            repo_root=repo_root,
            services_scope=_user_verb_scope(deployment, components),
            after_persist=mark_saved,
        )
    from wip_deploy.config_gen.dex import _PASSWORD_CONNECTOR_TYPES

    if connector_type not in _PASSWORD_CONNECTOR_TYPES:
        issuer = make_spec_context(deployment, components, apps_list).auth.issuer_url_public
        typer.echo(f"Register this redirect URI with the provider: {issuer}/callback")


@connector_app.command("set-secret")
def connector_set_secret(
    connector_id: Annotated[str, typer.Argument(help="Id of a declared connector.")],
    secret_file: Annotated[
        Path,
        typer.Option("--secret-file", help="File holding the new secret ('-' reads stdin)."),
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Replace a connector's secret (rotation) and apply. Dex is recreated
    with the new secret; the spec is unchanged."""
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    connector = next((c for c in deployment.spec.auth.connectors if c.id == connector_id), None)
    if connector is None or connector.secret_key is None:
        typer.echo(
            f"error: {connector_id!r} is not a declared connector that takes a secret",
            err=True,
        )
        raise typer.Exit(2)
    secrets_dir = _file_secrets_dir(deployment)
    secret = _read_secret_source(secret_file)
    with _store_edits_kept_if_saved(secrets_dir, [connector.secret_name]) as mark_saved:
        _store_secret(secrets_dir, connector.secret_name, secret)
        _apply_and_persist_mutation(
            deployment,
            components,
            apps_list,
            target_dir,
            f"Replaced the secret of Dex connector {connector_id!r} on {resolved_name}",
            services_scope=["dex"],
            repo_root=repo_root,
            after_persist=mark_saved,
        )


@connector_app.command("remove")
def connector_remove(
    connector_id: Annotated[str, typer.Argument(help="Id of the connector to remove.")],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Remove a Dex connector and apply. Its users can no longer log in;
    its secret is deleted after the apply."""
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    auth = deployment.spec.auth
    match = next((c for c in auth.connectors if c.id == connector_id), None)
    if match is None:
        declared = ", ".join(sorted(c.id for c in auth.connectors)) or "(none)"
        typer.echo(
            f"error: {connector_id!r} is not a declared connector. Declared: {declared}.",
            err=True,
        )
        raise typer.Exit(2)
    _replace_auth(deployment, connectors=[c for c in auth.connectors if c.id != connector_id])
    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Removed Dex connector {connector_id!r} from {resolved_name}",
        repo_root=repo_root,
        services_scope=_user_verb_scope(deployment, components),
    )
    secrets_spec = deployment.spec.secrets
    if match.secret_key and secrets_spec.backend == "file" and secrets_spec.location:
        FileSecretBackend(Path(secrets_spec.location)).remove(match.secret_name)
        typer.echo(f"Removed secret {match.secret_name!r}.")


@connector_app.command("list")
def connector_list(
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
) -> None:
    """List the install's Dex connectors."""
    resolved_name = _resolve_name(name)
    deployment = _load_deployment(install_dir or _default_install_dir(resolved_name))
    connectors = deployment.spec.auth.connectors
    if not connectors:
        typer.echo(f"No Dex connectors declared on {resolved_name}.")
        return
    for c in sorted(connectors, key=lambda c: c.id):
        secret = c.secret_name if c.secret_key else "(no secret)"
        keys = ", ".join(sorted(c.config)) or "(no settings)"
        typer.echo(f"{c.id}  type={c.type}  name={c.name!r}  secret={secret}  settings: {keys}")


def _mapping_from_options(email: str | None, email_domain: str | None, group: str) -> GroupMapping:
    try:
        return GroupMapping(email=email, email_domain=email_domain, group=group)
    except ValidationError as e:
        first = e.errors()[0]
        typer.echo(f"error: invalid mapping: {first['msg'].removeprefix('Value error, ')}", err=True)
        raise typer.Exit(2) from e


@group_map_app.command("add")
def group_map_add(
    group: Annotated[str, typer.Option("--group", help="WIP group to grant.")],
    email: Annotated[str | None, typer.Option("--email", help="Match this exact email.")] = None,
    email_domain: Annotated[
        str | None, typer.Option("--email-domain", help="Match every email at this domain.")
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Grant a WIP group to federated users by email or domain, and apply.
    wip-admins and wip-services are refused: administrators are always
    local users (wip-deploy user add)."""
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    mapping = _mapping_from_options(email, email_domain, group)
    mappings = deployment.spec.auth.group_mappings
    if mapping in mappings:
        typer.echo("error: this mapping is already declared", err=True)
        raise typer.Exit(2)
    _replace_auth(deployment, group_mappings=[*mappings, mapping])
    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Mapped {email or '*@' + str(email_domain)} to {group!r} on {resolved_name}",
        repo_root=repo_root,
        # Config only: the services re-read the policy file.
        services_scope=[],
    )


@group_map_app.command("remove")
def group_map_remove(
    group: Annotated[str, typer.Option("--group", help="Group of the mapping to remove.")],
    email: Annotated[str | None, typer.Option("--email")] = None,
    email_domain: Annotated[str | None, typer.Option("--email-domain")] = None,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Remove a group mapping and apply."""
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    mappings = deployment.spec.auth.group_mappings
    target = next(
        (m for m in mappings if (m.email, m.email_domain, m.group) == (email, email_domain, group)),
        None,
    )
    if target is None:
        typer.echo("error: no such mapping (see wip-deploy group-map list)", err=True)
        raise typer.Exit(2)
    _replace_auth(deployment, group_mappings=[m for m in mappings if m is not target])
    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Removed a group mapping for {group!r} from {resolved_name}",
        repo_root=repo_root,
        # Config only: the services re-read the policy file.
        services_scope=[],
    )


@group_map_app.command("list")
def group_map_list(
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
) -> None:
    """List the install's federated group mappings."""
    resolved_name = _resolve_name(name)
    deployment = _load_deployment(install_dir or _default_install_dir(resolved_name))
    mappings = deployment.spec.auth.group_mappings
    if not mappings:
        typer.echo(f"No group mappings declared on {resolved_name}.")
        return
    for m in mappings:
        match = f"email={m.email}" if m.email else f"email_domain={m.email_domain}"
        typer.echo(f"{match}  ->  {m.group}")


app_namespace_app = typer.Typer(no_args_is_help=True)
app.add_typer(
    app_namespace_app,
    name="app-namespace",
    help=(
        "Give an app another namespace on this install only: owned (reserved "
        "for it, its key holds admin) or used (--access read|write). Applies "
        "without restarting anything; the Registry re-imports the key file and "
        "the services follow by key sync."
    ),
)


def _app_ref_or_exit(deployment: Deployment, apps_list: list[App], app_name: str) -> AppRef:
    ref = next((r for r in deployment.spec.apps if r.name == app_name), None)
    if ref is None or not ref.enabled:
        typer.echo(f"error: app {app_name!r} is not enabled on this install", err=True)
        raise typer.Exit(2)
    if not any(a.metadata.name == app_name for a in apps_list):
        typer.echo(f"error: no manifest found for app {app_name!r}", err=True)
        raise typer.Exit(2)
    return ref


def _namespace_settings(description: str | None, settings: list[str]) -> NamespaceSettings:
    """`--setting K=V` pairs (plus --description) as reservation settings.
    Lists are comma-separated; id_config is JSON."""
    raw: dict[str, Any] = {}
    if description is not None:
        raw["description"] = description
    for item in settings:
        key, sep, value = item.partition("=")
        if not sep:
            typer.echo(f"error: --setting {item!r}: expected KEY=VALUE", err=True)
            raise typer.Exit(2)
        if key == "allowed_external_refs":
            raw[key] = [v for v in value.split(",") if v]
        elif key == "id_config":
            try:
                raw[key] = json.loads(value)
            except json.JSONDecodeError as e:
                typer.echo(f"error: --setting id_config: not JSON ({e})", err=True)
                raise typer.Exit(2) from e
        else:
            raw[key] = value
    try:
        return NamespaceSettings.model_validate(raw)
    except ValidationError as e:
        typer.echo(f"error: namespace settings: {e}", err=True)
        raise typer.Exit(2) from e


@app_namespace_app.command("add")
def app_namespace_add(
    app_name: Annotated[str, typer.Argument(help="An app enabled on this install.")],
    namespace: Annotated[str, typer.Argument(help="The namespace to give it.")],
    access: Annotated[
        str | None,
        typer.Option(
            "--access",
            help="read | write: let the app USE a namespace it does not own. "
            "Without it the app owns the namespace: reserved for it, admin on it. "
            "The platform's 'wip' namespace is not grantable — the app's key "
            "already holds read on it, and never gets write.",
        ),
    ] = None,
    description: Annotated[
        str | None, typer.Option("--description", help="Owned only: the reserved description.")
    ] = None,
    setting: Annotated[
        list[str] | None,
        typer.Option(
            "--setting",
            help="Owned only, repeatable: a reserved setting as KEY=VALUE "
            "(isolation_mode, deletion_mode, inbound_references, "
            "allowed_external_refs=a,b, id_config=<json>).",
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Give an app another namespace on this install, and apply.

    An owned namespace is reserved for the app, so its own key can create it
    (with the reserved settings) and holds admin on it. The app's manifest
    and other installs are untouched; the app keeps its key, whose scope
    widens within the services' key-file reload interval.

    Examples:

      wip-deploy app-namespace add wip-kb kb-research --description "Research corpus"
      wip-deploy app-namespace add dev-kb library --access write
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    ref = _app_ref_or_exit(deployment, apps_list, app_name)
    if namespace in {n.name for n in ref.namespaces} | {a.namespace for a in ref.namespace_access}:
        typer.echo(f"error: {namespace!r} is already added to {app_name!r}", err=True)
        raise typer.Exit(2)
    try:
        if access is not None:
            if description is not None or setting:
                typer.echo("error: --description / --setting apply to an owned namespace only", err=True)
                raise typer.Exit(2)
            entry = NamespaceAccess.model_validate({"namespace": namespace, "permission": access})
            ref.namespace_access = [*ref.namespace_access, entry]
            what = f"{access} access to {namespace!r}"
        else:
            added = AddedNamespace(name=namespace, settings=_namespace_settings(description, setting or []))
            ref.namespaces = [*ref.namespaces, added]
            what = f"namespace {namespace!r}"
    except ValidationError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Gave app {app_name!r} {what} on {resolved_name}",
        repo_root=repo_root,
        # Config only: the Registry re-imports the key file and the
        # reservations file; the services follow by key sync.
        services_scope=[],
    )


@app_namespace_app.command("remove")
def app_namespace_remove(
    app_name: Annotated[str, typer.Argument(help="An app enabled on this install.")],
    namespace: Annotated[str, typer.Argument(help="A namespace added with app-namespace add.")],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Take a namespace added on this install away from an app, and apply.

    The app's key loses it at once, even while the namespace holds the app's
    data; the namespace and its data stay. Deleting them is a separate
    platform-admin action. Namespaces the app's manifest declares cannot be
    removed here.
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )
    ref = _app_ref_or_exit(deployment, apps_list, app_name)
    owned = [n for n in ref.namespaces if n.name != namespace]
    used = [a for a in ref.namespace_access if a.namespace != namespace]
    if len(owned) == len(ref.namespaces) and len(used) == len(ref.namespace_access):
        typer.echo(
            f"error: {namespace!r} was not added to {app_name!r} on this install "
            "(see wip-deploy app-namespace list)",
            err=True,
        )
        raise typer.Exit(2)
    ref.namespaces = owned
    ref.namespace_access = used
    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Took namespace {namespace!r} away from app {app_name!r} on {resolved_name}",
        repo_root=repo_root,
        services_scope=[],
    )


@app_namespace_app.command("list")
def app_namespace_list(
    app_name: Annotated[str, typer.Argument(help="An app enabled on this install.")],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[Path | None, _install_dir_opt()] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """The namespaces an app's key reaches: its manifest's and this install's."""
    _resolved, _target, deployment, _components, apps_list, _root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root, will_persist=False)
    )
    ref = _app_ref_or_exit(deployment, apps_list, app_name)
    app_manifest = next(a for a in apps_list if a.metadata.name == app_name)
    if app_manifest.spec.privileged_key:
        typer.echo(f"{app_name} holds the master key (privileged_key): every namespace.")
        return
    rows = [
        *((n.name, "admin", "manifest") for n in app_manifest.spec.namespaces),
        *((a.namespace, a.permission, "manifest") for a in app_manifest.spec.namespace_access),
        *((n.name, "admin", "this install") for n in ref.namespaces),
        *((a.namespace, a.permission, "this install") for a in ref.namespace_access),
        ("wip", "read", "platform"),
    ]
    for ns, permission, source in rows:
        typer.echo(f"{ns:<32} {permission:<6} {source}")


@app.command("add-module")
def add_module(
    module_name: Annotated[
        str,
        typer.Argument(
            help=with_modules("Name of the optional module to enable."),
        ),
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Enable an optional module in an existing install without dropping anything.

    Equivalent to passing `--add <module>` on a fresh install, but
    applied to the persisted spec. Other modules, apps, and platform
    state are preserved.

    Examples:

      wip-deploy add-module reporting-sync --name wip-dev-local
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    # Module must exist as a discovered component with category=optional.
    optional_components = {
        c.metadata.name for c in components
        if c.metadata.category == "optional"
    }
    if module_name not in optional_components:
        typer.echo(
            f"error: {module_name!r} is not a discovered optional component. "
            f"Available: {modules_line() or ', '.join(sorted(optional_components)) or '(none)'}",
            err=True,
        )
        raise typer.Exit(2)

    if module_name in deployment.spec.modules.optional:
        typer.echo(
            f"⊙ module {module_name!r} is already enabled in this install — no change."
        )
        return

    deployment.spec.modules.optional.append(module_name)

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Added module {module_name!r} to {resolved_name}",
        repo_root=repo_root,
    )


@app.command("remove-module")
def remove_module(
    module_name: Annotated[
        str,
        typer.Argument(help=with_modules("Name of the optional module to disable.")),
    ],
    name: Annotated[str | None, _name_opt()] = None,
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help="Install directory. Defaults to ~/.wip-deploy/<name>/.",
        ),
    ] = None,
    repo_root: Annotated[Path | None, _repo_root_opt()] = None,
) -> None:
    """Disable an optional module in an existing install without dropping anything.

    Inverse of `add-module`. Force-removes the module's container
    (`podman rm -f <install>_wip-<name>`) so it doesn't linger as an orphan.

    Examples:

      wip-deploy remove-module ingest-gateway --name wip-dev-local
    """
    resolved_name, target_dir, deployment, components, apps_list, repo_root = (
        _load_and_discover_for_mutation(name, install_dir, repo_root)
    )

    if module_name not in deployment.spec.modules.optional:
        typer.echo(
            f"⊙ module {module_name!r} is not enabled in this install — no change."
        )
        return

    deployment.spec.modules.optional = [
        m for m in deployment.spec.modules.optional if m != module_name
    ]

    if module_name == APP_EDGE_MODULE:
        typer.echo(
            typer.style(
                "⚠ Without the app edge, apps attached through the Registry's "
                "API go offline: their records stay as they are but nothing "
                "serves /apps/<name> for them, and the Registry refuses "
                "attachment writes. Deactivate records you no longer "
                "want (POST /api/registry/attachments/deactivate, or in RC); "
                f"`wip-deploy add-module {APP_EDGE_MODULE}` brings the active "
                "ones back.",
                fg=typer.colors.YELLOW,
            ),
            err=True,
        )

    _apply_and_persist_mutation(
        deployment,
        components,
        apps_list,
        target_dir,
        f"Removed module {module_name!r} from {resolved_name}",
        repo_root=repo_root,
        # Disabling a module drops its workloads from the render, so on k8s this
        # is a removal like remove-app: the whole-tree prune is what deletes
        # them, and the verb says so beforehand. The module's volume claim stays
        # with its data — no prune reaches a claim — and the apply names it with
        # the `kubectl delete pvc` command that removes it, which is what this
        # command's promise "without dropping anything" means.
        removes_workloads=True,
    )

    # Only once the apply succeeded: a validation or render failure leaves
    # the module running, matching the saved spec that still lists it. The
    # rendered compose no longer has the service, so the apply left its
    # container alone; removing it here keeps it from lingering as an orphan.
    from wip_deploy.apply import stop_and_remove_container

    container_runtime.select(deployment.spec.runtime)
    stop_and_remove_container(resolved_name, module_name)


# ────────────────────────────────────────────────────────────────────
# nuke
# ────────────────────────────────────────────────────────────────────


@app.command()
def nuke(
    install_dir: Annotated[
        Path | None,
        typer.Option(
            "--install-dir",
            help=(
                "Install directory to tear down. Defaults to "
                "~/.wip-deploy/<name>/ when --name is used."
            ),
        ),
    ] = None,
    name: Annotated[str | None, _name_opt()] = None,
    remove_data: Annotated[
        bool,
        typer.Option(
            "--remove-data",
            help=(
                "Remove named volumes (databases, file storage), and the "
                "install's saved spec, so the next `install` starts fresh. "
                "On k8s: delete the namespace with its PVCs and the PVs bound "
                "to them; without this flag a k8s nuke keeps the namespace, "
                "PVCs and Secrets. Destructive."
            ),
        ),
    ] = False,
    remove_secrets: Annotated[
        bool,
        typer.Option(
            "--remove-secrets",
            help=(
                "Remove the secret backend directory and the rendered files that "
                "hold secret values. Without this, re-installing reuses the "
                "existing secrets."
            ),
        ),
    ] = False,
    remove_images: Annotated[
        bool,
        typer.Option(
            "--remove-images",
            help=(
                "Remove every image referenced by the compose's "
                "services.*.image entries (or, with --purge-all, every "
                "wip-* image on the host). Frees disk; forces the next "
                "install to re-pull or re-build."
            ),
        ),
    ] = False,
    secrets_location: Annotated[
        Path | None,
        typer.Option(
            "--secrets-location",
            help=(
                "Override secrets directory. Default: the location the "
                "install's saved spec records, else ~/.wip-deploy/<name>/secrets/."
            ),
        ),
    ] = None,
    purge_all: Annotated[
        bool,
        typer.Option(
            "--purge-all",
            help=(
                "Nuclear: remove every wip-* container, pod, network, and "
                "(with --remove-data) volume on this host, regardless of "
                "compose project. Use for cross-install cleanup (v1 "
                "leftovers)."
            ),
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Show what would be removed; don't actually remove anything.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("-y", "--yes", help="Skip confirmation prompt."),
    ] = False,
) -> None:
    """Tear down a WIP install.

    By default, runs `compose down` in the install dir (scoped teardown).
    On k8s, deletes WIP's workloads and keeps the namespace, its PVCs and
    its Secrets; `--remove-data` deletes the namespace instead.
    With `--purge-all`, removes every wip-* container/pod on the host; with
    `--remove-secrets` it also deletes the secret store of every install
    under `~/.wip-deploy/`, wherever its saved spec places it (host-wide,
    matching purge-all's blast radius).

    `--remove-secrets` without `--remove-data` keeps the databases and
    deletes the last copy of their passwords on this host (on k8s the
    cluster keeps its own). Back up the secret store first.

    A folder whose files belong to another install (its saved spec, or without
    one its compose file's project: a copied, renamed or leftover install
    folder) is refused before anything is removed: a nuke there would act on
    that install's containers or namespace and its secret store. Delete such a
    copy by hand.

    `--remove-data` also deletes the saved spec (`deployment.deployer-state`)
    of every install whose data it removed: with the data gone, the next
    `install` is a new install, not a reshape of the old one. Without
    `--remove-data` the saved spec stays, and `redeploy` brings the install
    back on its surviving volumes.

    Examples:

      # Tear down (preserve data and secrets — re-install reuses both)
      wip-deploy nuke

      # Full teardown including data volumes (databases gone)
      wip-deploy nuke --remove-data --yes

      # Cross-install cleanup of every wip-* on host (DESTRUCTIVE)
      wip-deploy nuke --purge-all --remove-data --remove-secrets --yes

      # See what would be removed without removing it
      wip-deploy nuke --name <install> --remove-data --dry-run
      wip-deploy nuke --purge-all --dry-run
    """
    if purge_all:
        # CASE-362: --purge-all is compose-scoped. Refuse on hosts that
        # have any k8s install; the right path is `kubectl delete namespace`
        # (or `wip-deploy nuke --name <k8s-install>` on a specific one).
        from wip_deploy.nuke import has_k8s_install
        if has_k8s_install(Path.home() / ".wip-deploy"):
            typer.echo(
                typer.style(
                    "✗ --purge-all is compose-scoped; this host has at least "
                    "one k8s install in ~/.wip-deploy/. Tear k8s installs "
                    "down explicitly via `wip-deploy nuke --name <name>` "
                    "(per-install) or `kubectl delete namespace <ns>` "
                    "(cluster-side).",
                    fg=typer.colors.RED,
                ),
                err=True,
            )
            raise typer.Exit(1)
        _nuke_purge_all(
            remove_data=remove_data,
            remove_images=remove_images,
            remove_secrets=remove_secrets,
            dry_run=dry_run,
            yes=yes,
        )
        return

    name = _resolve_name(name)
    target_dir = install_dir or _default_install_dir(name)
    _refuse_nuke_of_a_copy(target_dir, name, install_dir_given=install_dir is not None)
    target_secrets, secrets_source = _nuke_secrets_location(
        target_dir, secrets_location, remove_secrets,
    )

    # CASE-362: detect target from the persisted deployment state. k8s
    # installs go through a different teardown path (kubectl, not compose).
    # Best-effort read; falls through to compose semantics if absent or
    # unreadable, which matches the historical default.
    saved_target, saved_namespace = _read_saved_target_and_namespace(target_dir)
    if saved_target == "k8s":
        nuked = _load_for_teardown(target_dir)
        if nuked is None:
            typer.echo(
                f"error: the saved spec in {target_dir} cannot be read, so the cluster "
                f"this install lives on is unknown. Check the context, then delete "
                f"namespace {saved_namespace!r} with kubectl by hand.",
                err=True,
            )
            raise typer.Exit(2)
        _select_cluster_or_exit(nuked, mutating=True)

    typer.echo(f"Install dir:   {target_dir}")
    if saved_target == "k8s":
        if remove_data:
            typer.echo(
                typer.style(
                    f"  target: k8s — namespace `{saved_namespace}` will be "
                    f"deleted via kubectl (cascading delete of all namespaced "
                    f"resources including PVCs), and any cluster-scoped PVs "
                    f"bound to it (Retain-policy PVs would otherwise survive)",
                    fg=typer.colors.YELLOW,
                )
            )
        else:
            typer.echo(
                typer.style(
                    f"  target: k8s — WIP's workloads, services, configmaps, "
                    f"ingresses and network policies in `{saved_namespace}` "
                    f"will be deleted; the namespace, its PVCs and its "
                    f"Secrets are kept",
                    fg=typer.colors.YELLOW,
                )
            )
        if remove_images:
            typer.echo(
                typer.style(
                    "  + --remove-images: no-op for k8s installs (images "
                    "live in the registry, not on the operator's host)",
                    fg=typer.colors.YELLOW,
                )
            )
    else:
        if remove_data:
            typer.echo(typer.style("  + data volumes will be removed", fg=typer.colors.YELLOW))
        if remove_images:
            typer.echo(typer.style("  + images will be removed (next install re-pulls/builds)", fg=typer.colors.YELLOW))
    if remove_data:
        typer.echo(
            typer.style(
                "  + the saved spec will be removed — the next install starts fresh",
                fg=typer.colors.YELLOW,
            )
        )
    if remove_secrets:
        typer.echo(
            typer.style(
                f"  + secrets dir will be removed: {target_secrets} ({secrets_source}), "
                "and the rendered files that hold secret values",
                fg=typer.colors.YELLOW,
            )
        )
        if saved_target != "k8s" and target_secrets is not None:
            _warn_data_without_secrets(remove_data, [target_secrets])
    if dry_run:
        typer.echo("  + dry-run: nothing will be removed")
    if not yes and not dry_run and not _confirm("Proceed with teardown?"):
        raise typer.Exit(0)

    try:
        if saved_target == "k8s":
            from wip_deploy.nuke import nuke_k8s_install_dir
            report = nuke_k8s_install_dir(
                target_dir,
                namespace=saved_namespace or "wip",
                remove_data=remove_data,
                secrets_location=target_secrets,
                remove_secrets=remove_secrets,
                dry_run=dry_run,
            )
        else:
            report = nuke_install_dir(
                target_dir,
                remove_data=remove_data,
                secrets_location=target_secrets,
                remove_secrets=remove_secrets,
                remove_images=remove_images,
                dry_run=dry_run,
            )
    except NukeError as e:
        typer.echo(typer.style(f"✗ {e}", fg=typer.colors.RED), err=True)
        raise typer.Exit(1) from e

    _echo_nuke_result(report)


def _install_secrets_location(explicit: str | None, install_dir: Path | None) -> str | None:
    """Where an install keeps its file secrets when --secrets-location is
    not given. With --install-dir: what the saved spec there records (an
    existing install never moves its secrets), else `<install-dir>/secrets`,
    so the install dir holds its own secrets. Without: None, and the build
    default (~/.wip-deploy/<name>/secrets) applies."""
    if explicit is not None or install_dir is None:
        return explicit
    previous = _try_load_previous_deployment(install_dir)
    if previous is not None and previous.spec.secrets.location:
        return previous.spec.secrets.location
    return str(install_dir / "secrets")


@dataclass(frozen=True)
class _NukeRefusal:
    reason: str
    advice: str


def _folder_owner(target_dir: Path) -> tuple[Deployment | None, str | None, bool]:
    """(saved spec, install the folder's files name, whether they could be read).

    The saved spec names the install. Without one (`nuke --remove-data` deletes
    it and leaves the rendered compose file), the compose file's pinned project
    (`name:`) does: it is what `compose down` acts on. A compose file without
    `name:` acts on the folder's own basename; one that cannot be read names
    nothing known."""
    saved = _try_load_previous_deployment(target_dir)
    if saved is not None:
        return saved, saved.metadata.name, True
    compose = target_dir / "docker-compose.yaml"
    if not compose.is_file():
        return None, None, True
    try:
        doc = yaml.safe_load(compose.read_text())
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None, None, False
    if not isinstance(doc, dict):
        return None, None, False
    project = doc.get("name")
    return None, (str(project) if project else target_dir.name), True


def _other_install_holding(store: Path, here: Path) -> Path | None:
    """The folder of another install that `store` lies inside, if any: the
    nearest of its parents that holds a saved spec and is not `here`."""
    for parent in store.parents:
        if parent == here:
            return None
        if (parent / _DEPLOYMENT_STATE_FILENAME).is_file():
            return parent
    return None


def _install_sharing_store(store: Path, here: Path) -> Path | None:
    """Another folder under ~/.wip-deploy/ whose saved spec records `store`
    as its secret store. Two installs never share one, so one of the two
    folders is a copy, even when each carries its own folder stamp (a saving
    verb run in a copy stamps the copy)."""
    root = Path.home() / ".wip-deploy"
    if not root.is_dir():
        return None
    for state in sorted(root.glob(f"*/{_DEPLOYMENT_STATE_FILENAME}")):
        folder = state.parent
        if folder.resolve() == here:
            continue
        other = _try_load_previous_deployment(folder)
        recorded = other.spec.secrets.location if other is not None else None
        if recorded and Path(recorded).resolve() == store:
            return folder
    return None


def _copy_of_another_install(
    target_dir: Path, name: str, *, install_dir_given: bool,
) -> _NukeRefusal | None:
    """Why `nuke` must not act on `target_dir`, or None.

    A copied or renamed folder keeps the original's install name, compose
    project, secrets path and namespace. The state records the folder it was
    written to (`install_dir`): a state stamped with another folder is a copy,
    or an install moved without being saved since. Other checks, on the install
    the folder's files name (the saved spec, else the compose file's project):
    - without --install-dir, it is another install than --name;
    - with --install-dir, whose folder name may differ on purpose, and only for
      a state without the stamp: another folder under ~/.wip-deploy/ also holds
      that install. Which of the two is the original cannot be told then, so
      the advice names both and deletes neither;
    - in both, the secret store lies inside another install's folder, or,
      lying outside this folder, is the store another install under
      ~/.wip-deploy/ records.
    The name and store checks hold for a stamped state too: a verb run in a
    copy saves the copy's spec with the copy's own stamp.
    """
    here = target_dir.resolve()
    stamped = _load_state_install_dir(target_dir)
    saved, owner, readable = _folder_owner(target_dir)
    if stamped is not None and stamped != here:
        return _NukeRefusal(
            reason=f"its saved spec, for install {owner!r}, was written in "
            f"{stamped}, so this folder is a copy of that install, or it was "
            "moved here",
            advice=f"If {target_dir} is a copy, check that nothing in "
            f"{target_dir / 'secrets'} is still needed, then delete the folder "
            f"itself. If the install was moved here, move it back to {stamped} "
            "and run nuke there.",
        )
    if not readable:
        return _NukeRefusal(
            reason="its docker-compose.yaml cannot be read, so the install it "
            "acts on is unknown",
            advice="Check which compose project the file names before removing "
            "anything; a nuke would act on that project.",
        )
    if owner is None:
        return None
    home = _default_install_dir(owner)
    rename_back = (
        f"If it is the only folder of install {owner!r}, renamed, rename it back to "
        f"{home} and run `wip-deploy nuke --name {owner}`. If it is a copy, check "
        f"that nothing in {target_dir / 'secrets'} is still needed, then delete "
        f"the folder itself."
    )
    if not install_dir_given and owner != name:
        return _NukeRefusal(
            reason=f"its files belong to install {owner!r}, not {name!r}",
            advice=rename_back,
        )
    if install_dir_given and stamped is None and home.resolve() != here and (
        (home / _DEPLOYMENT_STATE_FILENAME).is_file()
        or (home / "docker-compose.yaml").is_file()
    ):
        return _NukeRefusal(
            reason=f"{home} also holds install {owner!r}",
            advice=f"One of {home} and {target_dir} is a copy of the other. Find "
            "the one the running install uses, and delete the other by hand, "
            "after checking that nothing in its secrets/ is still needed.",
        )
    location = saved.spec.secrets.location if saved is not None else None
    if location and not Path(location).resolve().is_relative_to(here):
        sharer = _install_sharing_store(Path(location).resolve(), here)
        if sharer is not None:
            return _NukeRefusal(
                reason=f"its files belong to install {owner!r}, whose secret "
                f"store {location} is also the store of {sharer}",
                advice=f"One of {sharer} and {target_dir} is a copy of the other. "
                "Find the one the running install uses, and delete the other by "
                "hand, after checking that nothing in its secrets/ is still needed.",
            )
    if location:
        other = _other_install_holding(Path(location).resolve(), here)
        if other is not None:
            return _NukeRefusal(
                reason=f"its files belong to install {owner!r}, whose secret "
                f"store {location} lies inside another install's folder ({other})",
                advice=f"If {target_dir} is a copy of {other}, check that nothing "
                "in its own secrets/ is still needed, then delete the folder "
                "itself.",
            )
    return None


def _refuse_nuke_of_a_copy(target_dir: Path, name: str, *, install_dir_given: bool) -> None:
    """Refuse a scoped nuke of a folder whose files belong to another install.

    Such a nuke would act on that install: its compose project (containers,
    and with --remove-data its volumes), its k8s namespace, and its secret
    store."""
    refusal = _copy_of_another_install(
        target_dir, name, install_dir_given=install_dir_given,
    )
    if refusal is None:
        return
    typer.echo(
        f"error: nuke refused for {target_dir}: {refusal.reason}. A nuke here "
        "would act on that install. Nothing was removed.",
        err=True,
    )
    typer.echo(f"  {refusal.advice}", err=True)
    raise typer.Exit(2)


def _nuke_secrets_location(
    target_dir: Path, explicit: Path | None, remove_secrets: bool,
) -> tuple[Path | None, str]:
    """The secrets dir a scoped nuke removes, and what decided it.

    An explicit --secrets-location wins; else the install's saved spec
    (where every other verb reads it, and where an install made with
    --install-dir recorded it); with no readable spec, the folder's own
    secrets/. Never a folder derived from --name: with --install-dir that
    would name another install's store (`default`'s, when --name is left out).
    """
    if not remove_secrets:
        return None, ""
    if explicit is not None:
        return Path(explicit), "--secrets-location"
    saved = _load_for_teardown(target_dir)
    if saved is not None and saved.spec.secrets.location:
        return Path(saved.spec.secrets.location), "from the install's saved spec"
    return target_dir / "secrets", "no readable saved spec; the folder's own secrets/"


def _warn_data_without_secrets(remove_data: bool, secret_paths: list[Path]) -> None:
    """Before the prompt: on compose and dev the secret store and the files
    rendered from it are the only copies of the kept databases' passwords."""
    if remove_data or not secret_paths:
        return
    typer.secho(
        "warning: the data volumes are kept, but the last copy of their database "
        "passwords on this host goes. Without a backup of the secrets, `redeploy` "
        "refuses to bring the install back, and PostgreSQL does not take new passwords "
        "for its existing data. Copy the secrets first if you want to use the data again.",
        fg=typer.colors.RED, err=True,
    )


def _echo_nuke_result(report: NukeReport) -> None:
    prefix = "dry-run: " if report.dry_run else ""
    incomplete = report.failed or report.not_checked
    color = typer.colors.YELLOW if incomplete else typer.colors.GREEN
    mark = "!" if incomplete else "✓"
    if report.secret_files_removed:
        typer.echo("  rendered secret files:")
        for path in report.secret_files_removed:
            typer.echo(f"    {path}")
    typer.echo(typer.style(f"{mark} {prefix}{report.summary()}", fg=color))


def _read_saved_target_and_namespace(
    install_dir: Path,
) -> tuple[str | None, str | None]:
    """Best-effort: return (target, k8s_namespace) from the persisted
    deployment state in `install_dir`. Returns (None, None) on any
    error — caller falls through to the historical compose-default
    behaviour. (CASE-362)
    """
    state = next(
        (install_dir / n for n in STATE_FILENAMES if (install_dir / n).is_file()),
        None,
    )
    if state is None:
        return (None, None)
    try:
        import json
        payload = json.loads(state.read_text())
        spec = payload["deployment"]["spec"]
        target = spec.get("target")
        ns: str | None = None
        if target == "k8s":
            k8s = (spec.get("platform") or {}).get("k8s") or {}
            ns = k8s.get("namespace")
        return (target, ns)
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return (None, None)


def _nuke_purge_all(
    *,
    remove_data: bool,
    remove_images: bool,
    remove_secrets: bool,
    dry_run: bool,
    yes: bool,
) -> None:
    typer.echo(
        typer.style("Purge-all scans for every wip-* resource on this host.", bold=True)
    )
    if remove_data:
        typer.echo(
            typer.style(
                "  + named volumes will be removed — databases will be destroyed",
                fg=typer.colors.YELLOW,
            )
        )
        typer.echo(
            typer.style(
                "  + the saved spec of every install under ~/.wip-deploy/ "
                "will be removed — the next install starts fresh",
                fg=typer.colors.YELLOW,
            )
        )
    if remove_images:
        typer.echo(
            typer.style(
                "  + every wip-* image on this host will be removed",
                fg=typer.colors.YELLOW,
            )
        )
    if remove_secrets:
        typer.echo(
            typer.style(
                "  + secrets dirs, and the rendered files that hold secret values, "
                "will be removed for every install under ~/.wip-deploy/ — the next "
                "install regenerates fresh keys",
                fg=typer.colors.YELLOW,
            )
        )
        stores, rendered = purge_all_secrets()
        for store in stores:
            typer.echo(f"      {store}")
        _warn_data_without_secrets(remove_data, [*stores, *rendered])
    if dry_run:
        typer.echo("  + dry-run: nothing will be removed")
    if not yes and not dry_run and not _confirm("Continue?"):
        raise typer.Exit(0)

    try:
        report = nuke_purge_all(
            remove_data=remove_data,
            remove_images=remove_images,
            remove_secrets=remove_secrets,
            dry_run=dry_run,
        )
    except NukeError as e:
        typer.echo(typer.style(f"✗ {e}", fg=typer.colors.RED), err=True)
        raise typer.Exit(1) from e

    if report.containers_removed:
        typer.echo(f"  containers: {', '.join(report.containers_removed)}")
    if report.pods_removed:
        typer.echo(f"  pods:       {', '.join(report.pods_removed)}")
    if report.volumes_removed:
        typer.echo(f"  volumes:    {', '.join(report.volumes_removed)}")
    if report.networks_removed:
        typer.echo(f"  networks:   {', '.join(report.networks_removed)}")
    if report.images_removed:
        typer.echo(f"  images:     {', '.join(report.images_removed)}")
    if report.secrets_dirs_removed:
        typer.echo(
            f"  secrets:    {', '.join(str(p) for p in report.secrets_dirs_removed)}"
        )
    if report.state_files_removed:
        typer.echo(
            f"  state:      {', '.join(str(p) for p in report.state_files_removed)}"
        )
    _echo_nuke_result(report)


# ────────────────────────────────────────────────────────────────────
# check-app-deployability (CASE-379-C)
# ────────────────────────────────────────────────────────────────────


@app.command("check-app-deployability")
def check_app_deployability_cmd(
    source_dir: Annotated[
        Path,
        typer.Argument(
            help="Path to the app's source directory (where Dockerfile.dev "
            "and package.json live).",
        ),
    ],
    manifest: Annotated[
        Path | None,
        typer.Option(
            "--manifest",
            help=(
                "Path to the app's wip-app.yaml. Auto-detected by reading "
                "the source dir's package.json `name` field and matching "
                "against apps/*/wip-app.yaml. Pass explicitly if "
                "auto-detection fails."
            ),
        ),
    ] = None,
    repo_root: Annotated[
        Path | None,
        typer.Option(
            "--repo-root",
            envvar="WIP_REPO_ROOT",
            help=(
                "Path to the World-in-a-Pie repo root. Defaults to the "
                "repo this wip-deploy runs from, else the one above the "
                "working directory."
            ),
        ),
    ] = None,
) -> None:
    """Check if an app source repo + its manifest satisfy the
    wip-deployable-app contract (CASE-379).

    The contract that today's CASE-375 debugging journey hit four
    sequential gaps in. Run this BEFORE `wip-deploy add-app` to surface
    the gaps mechanically — a few seconds vs the same gaps surfacing
    in a crash-loop debugging session.

    Exit codes:
      0 — all checks passed; the app is wip-deployable
      1 — at least one check failed; fix-hints printed per failure
      2 — couldn't even start (source dir doesn't exist, etc.)

    Examples:

      # Most common — let auto-discovery find the manifest
      wip-deploy check-app-deployability ~/Development/WIP-KB

      # Explicit manifest (e.g., apps not yet registered in WIP repo)
      wip-deploy check-app-deployability /path/to/src \\
        --manifest /path/to/wip-app.yaml
    """
    from wip_deploy.check_app import check_app_deployability

    if not source_dir.expanduser().exists():
        typer.echo(
            typer.style(
                f"✗ source directory does not exist: {source_dir}",
                fg=typer.colors.RED,
            ),
            err=True,
        )
        raise typer.Exit(2)

    try:
        report = check_app_deployability(
            source_dir=source_dir,
            manifest_path=manifest,
            repo_root=repo_root,
        )
    except FileNotFoundError as e:
        typer.echo(
            typer.style(f"✗ {e}", fg=typer.colors.RED), err=True,
        )
        raise typer.Exit(2) from e

    typer.echo(f"Checking app source: {report.source_dir}")
    if report.app_name:
        typer.echo(f"  app name:  {report.app_name}")
    if report.manifest_path:
        typer.echo(f"  manifest:  {report.manifest_path}")
    typer.echo("")

    for r in report.results:
        if r.passed:
            typer.echo(
                typer.style(f"  ✓ {r.name}", fg=typer.colors.GREEN)
                + f"  {r.message}"
            )
        else:
            typer.echo(
                typer.style(f"  ✗ {r.name}", fg=typer.colors.RED)
                + f"  {r.message}"
            )
            if r.fix_hint:
                # Indent the hint so it visually belongs to the failed check.
                for line in r.fix_hint.split("\n"):
                    typer.echo(f"      {line}")

    typer.echo("")
    if report.ok:
        typer.echo(
            typer.style(
                f"✓ {len(report.results)} check(s) passed.",
                fg=typer.colors.GREEN,
                bold=True,
            )
        )
        if report.not_checked:
            typer.echo("  Not checked by this tool (see docs/wip-deployable-app-contract.md):")
            for row in report.not_checked:
                typer.echo(f"    - {row}")
        raise typer.Exit(0)

    n_failed = len(report.failures)
    typer.echo(
        typer.style(
            f"✗ {n_failed} of {len(report.results)} check(s) failed.",
            fg=typer.colors.RED,
            bold=True,
        )
    )
    raise typer.Exit(1)


# ────────────────────────────────────────────────────────────────────
# export-ca (CASE-360)
# ────────────────────────────────────────────────────────────────────


@app.command("export-ca")
def export_ca(
    name: Annotated[str | None, _name_opt()] = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            help=(
                "Write the CA to this file. When omitted, the PEM is "
                "printed to stdout — handy for piping to `tee` or `openssl`."
            ),
        ),
    ] = None,
) -> None:
    """Export the Caddy-managed internal CA so off-host clients can trust it.

    `wip-deploy install --tls internal` (the compose/dev default) makes
    Caddy generate a self-signed root CA the first time it serves HTTPS.
    Same-host browsers accept it on first prompt; off-host clients
    (curl, Node.js, embedded devices) reject it without an explicit
    trust step. This verb extracts the CA so the operator can install
    it into the target system's trust store.

    The install must be running — the cert is read live from the
    wip-caddy container, not from a host-side path.

    Limitations:
      - Only supported for installs with `--tls internal` (the default
        for compose/dev). letsencrypt + external + self-signed paths
        each have a different right answer (the modes are listed under
        --tls in `wip-deploy install --help`).
      - k8s installs are not yet supported (they use an operator-
        provided cert in a TLS Secret; the deployer doesn't generate
        a CA).

    Examples:

      # Write to a file and follow the printed trust instructions
      wip-deploy export-ca --out wip-pi.local.crt

      # Print to stdout (pipe to a tool)
      wip-deploy export-ca | openssl x509 -text -noout
    """
    name = _resolve_name(name)
    install_dir = _default_install_dir(name)

    if not install_dir.exists():
        typer.echo(
            typer.style(
                f"✗ install dir does not exist: {install_dir}",
                fg=typer.colors.RED,
            ),
            err=True,
        )
        typer.echo(
            "  Run `wip-deploy install --name ...` first, or pass --name "
            "to point at an existing install.",
            err=True,
        )
        raise typer.Exit(2)

    try:
        deployment = _load_deployment(install_dir)
    except typer.Exit:
        raise  # _load_deployment already printed an actionable message
    except Exception as e:
        typer.echo(
            typer.style(f"✗ could not load deployment spec: {e}", fg=typer.colors.RED),
            err=True,
        )
        raise typer.Exit(2) from e

    # Validate target/tls combination — the friendly-error matrix from
    # the CASE-360 body. Each non-supported mode gets its own message
    # pointing at the right place to look.
    spec = deployment.spec
    if spec.target == "k8s":
        k8s = spec.platform.k8s
        assert k8s is not None  # platform_block_matches_target guarantees it
        typer.echo(
            typer.style(
                "✗ export-ca is not supported for k8s installs.",
                fg=typer.colors.RED,
            ),
            err=True,
        )
        typer.echo(
            f"  K8s installs use an operator-provided TLS cert in the "
            f"{k8s.tls_secret_name!r} Secret. "
            "Export it with: kubectl get secret "
            f"{k8s.tls_secret_name} -n {k8s.namespace} "
            "-o jsonpath='{.data.tls\\.crt}' | base64 -d",
            err=True,
        )
        raise typer.Exit(2)

    if spec.network.tls != "internal":
        typer.echo(
            typer.style(
                f"✗ export-ca only applies to --tls internal installs. "
                f"This install uses --tls {spec.network.tls!r}.",
                fg=typer.colors.RED,
            ),
            err=True,
        )
        if spec.network.tls == "letsencrypt":
            typer.echo(
                "  letsencrypt issues a real certificate trusted by every "
                "browser and OS — no CA export needed. The browser already "
                "trusts the Let's Encrypt root.",
                err=True,
            )
        raise typer.Exit(2)

    try:
        pem = export_caddy_internal_ca(
            container_name(deployment.metadata.name, "caddy"), install_dir=install_dir
        )
    except ExportCAError as e:
        typer.echo(typer.style(f"✗ {e}", fg=typer.colors.RED), err=True)
        raise typer.Exit(1) from e

    if out is None:
        # stdout target — write bytes directly so pipe-to-openssl works.
        # typer.echo would add a trailing newline + apply text coercion.
        import sys

        sys.stdout.buffer.write(pem)
        return

    _write_operator_file(out, pem)
    typer.echo(
        typer.style(
            f"✓ Wrote internal CA to {out}", fg=typer.colors.GREEN,
        ),
    )
    typer.echo("")
    # The absolute path: every line must work from any directory.
    typer.echo(TRUST_INSTRUCTIONS.format(out=out.resolve()))


def _confirm(prompt: str) -> bool:
    response = typer.prompt(f"{prompt} [y/N]", default="n", show_default=False)
    return response.strip().lower() in ("y", "yes")


# ────────────────────────────────────────────────────────────────────
# examples
# ────────────────────────────────────────────────────────────────────


_EXAMPLES_TEXT = """\
wip-deploy — common workflows

GETTING STARTED
  Localhost dev (recommended first install — no /etc/hosts magic):
    wip-deploy install --target dev --preset standard

  First Pi install with self-signed TLS:
    wip-deploy install --hostname wip-pi.local --preset standard

  Pi or cloud install with Let's Encrypt:
    wip-deploy install --hostname wip.example.com --tls letsencrypt

DEV LOOP — hot-reload an app from a local checkout
  React Console with bind-mounted source (it holds the master key, which
  only --privileged-app grants):
    wip-deploy install --target dev --app-source react-console=$HOME/Dev/WIP-ReactConsole \\
      --privileged-app react-console

  Multiple apps from local checkouts (repeat --app-source):
    wip-deploy install --target dev \\
      --app-source react-console=$HOME/Dev/WIP-ReactConsole \\
      --app-source clintrial=$HOME/Dev/WIP-ClinTrial \\
      --privileged-app react-console

  Deploy every WIP-built platform image at one tag (apps keep their manifest pins):
    wip-deploy install --hostname wip.example.com --tag 20260610a --registry ghcr.io/you

  Override the tag for a single service (beats --tag and manifest pins):
    wip-deploy install --hostname wip.example.com --tag 20260610a --image-tag registry=20260611-fix

CHANGING AN EXISTING INSTALL
  Re-import a source edit in dev mode (process bounce only):
    wip-deploy restart def-store

  Apply an env or secret change (recreate — a restart does NOT re-read env):
    wip-deploy redeploy

  Re-render from the saved spec after a deployer upgrade (only changed
  services are recreated; name services to scope it):
    wip-deploy redeploy registry def-store

  Pull a new image and recreate the container:
    wip-deploy rebuild registry

  See current state of running services:
    wip-deploy status

  See which image each service runs and why; preview a tag roll first:
    wip-deploy images --name wip-prod
    wip-deploy images --name wip-prod --tag 20261101a

  Roll the platform to a new tag (apps keep their images unless named):
    wip-deploy redeploy --name wip-prod --tag 20261101a

SECURITY — before exposing an install
  Run the read-only pre-exposure checklist (secret permissions, API-key
  strength, TLS-vs-hostname sanity, published ports, hardening headers):
    wip-deploy verify --security --name wip-prod

DURABLE API KEYS — survive MongoDB wipe-restore (console-minted keys do not)
  Declare a key with write grants on the deployment:
    wip-deploy install --hostname wip.example.com --api-key '{"name": "web-yac", "namespaces": ["kb"], "grants": {"kb": "write"}}'

  Same, from a reviewable YAML/JSON file (merges with --api-key):
    wip-deploy install --hostname wip.example.com --api-keys-file keys.yaml

  Rotate a declared key (names the secret file holding the new value;
  --show-key also prints it; no grace window):
    wip-deploy rotate-key web-yac --name wip-prod

APPS ON A RUNNING INSTALL
  Enable an app (from apps/<name>/wip-app.yaml):
    wip-deploy add-app clintrial

  Enable with hot-reload from a local checkout (dev target):
    wip-deploy add-app react-console --privileged --app-source $HOME/Dev/WIP-ReactConsole

  Remove it again:
    wip-deploy remove-app clintrial

INSPECTION (no-op verbs — useful for debugging)
  See what a preset resolves to without applying:
    wip-deploy show-spec --preset full

  Render the compose / Caddyfile / Dex config to a directory:
    wip-deploy render --preset standard --output-dir /tmp/wip-render

  Validate without rendering or applying:
    wip-deploy validate --preset analytics --target k8s

KUBERNETES
  Render manifests for inspection before applying:
    wip-deploy render --target k8s --namespace wip --preset standard

  Install against a real cluster (needs kubectl context set):
    wip-deploy install --target k8s --namespace wip --hostname wip.example.com --tls external

PAUSE / RESUME (zero-delete halt — keeps every object and all data)
  Stop a running install without deleting anything:
    wip-deploy stop --name wip-dev-local

  Bring it back (scales k8s workloads up / starts compose containers):
    wip-deploy start --name wip-dev-local

  Pause a k8s instance by namespace (scales Deployments AND StatefulSets):
    wip-deploy stop --namespace wip-kb

LOST SAVED SPEC (the stack runs, deployment.deployer-state is gone)
  Restore the copy kept beside it, when one is there:
    cp ~/.wip-deploy/tc02/deployment.deployer-state.copy1 ~/.wip-deploy/tc02/deployment.deployer-state

  Otherwise rebuild it from the install's files (dry run, then write):
    wip-deploy recover-state --name tc02
    wip-deploy recover-state --name tc02 --write

TEARDOWN
  Tear down (preserve data and secrets — re-install reuses both):
    wip-deploy nuke

  Full teardown including data volumes:
    wip-deploy nuke --remove-data --yes

  Cross-install cleanup of every wip-* on host (DESTRUCTIVE):
    wip-deploy nuke --purge-all --remove-data --remove-secrets --yes

Serve apps attached through the Registry's API (the app edge; needs the auth gateway):
    wip-deploy add-module app-edge --name my-install
    then attach each app: POST /api/registry/attachments, or RC's attach screen.
    No preset includes the edge: a new install serves attached apps only after this.

PRESETS — pick one, then tweak with --add NAME / --remove NAME / --app NAME
  core       minimal API-only backend
  headless   same as core, no UI surface
  standard   core + OIDC + auth-gateway (most common)
  analytics  standard minus file storage (no Garage)
  full       analytics + files (Garage) + ingest (NATS streaming)

TARGETS
  compose   production-style compose deployment (podman-compose or docker compose)
  dev       hot-reload for local development (compose + bind-mounts + --reload)
  k8s       Kubernetes manifests (Ingress + Deployment + Service)

For verb-specific options:
  wip-deploy COMMAND --help

More verbs, each with its own --help and examples:
  up · app-deploy · register-app · unregister-app · validate-manifest
  check-app-deployability · add-module · remove-module · export-ca
"""


@app.command()
def examples() -> None:
    """Print common wip-deploy workflows with their exact commands.

    A curated map of "what do I run for X?" — grouped by intent
    (getting started, dev loop, ops, inspection, k8s, teardown). For
    verb-specific options, run 'wip-deploy COMMAND --help'.
    """
    typer.echo(_EXAMPLES_TEXT)


# ────────────────────────────────────────────────────────────────────
# Internal glue
# ────────────────────────────────────────────────────────────────────


def _assemble(
    *,
    preset: str,
    target: str,
    runtime: str | None,
    variant: str,
    log_level: str | None,
    hostname: str,
    tls: str,
    https_port: int | None,
    data_dir: Path | None,
    namespace: str,
    storage_class: str,
    ingress_class: str,
    ingress_controller: str,
    ingress_namespace: str | None,
    cluster_cidrs: list[str] | None,
    tls_secret_name: str,
    dev_mode: str,
    registry: str | None,
    tag: str | None,
    tag_overrides: dict[str, str],
    add: list[str],
    remove: list[str],
    apps: list[str],
    app_sources: dict[str, Path],
    apps_from_registry: list[str],
    privileged_apps: list[str],
    auth_mode: str | None,
    auth_gateway: bool | None,
    secrets_backend: str | None,
    secrets_location: str | None,
    repo_root: Path | None,
    name: str,
    api_keys: list[dict[str, Any]] | None = None,
    skip_discovery: bool = False,
) -> tuple[Deployment, list, list]:  # type: ignore[type-arg]
    """Assemble the Deployment and, unless skipped, discover manifests.

    Centralizes the error-to-exit-code mapping so both `validate` and
    `show-spec` share it.
    """
    # The runtime is a compose/dev decision: a k8s install drives the
    # cluster's runtime, not a local one, and never reads the field.
    if runtime is not None:
        if target == "k8s":
            typer.echo(
                "error: --runtime is for compose/dev installs only — a k8s "
                "install drives the cluster's runtime, not a local one",
                err=True,
            )
            raise typer.Exit(2)
        if runtime not in ("podman", "docker"):
            typer.echo(
                f"error: --runtime must be podman or docker (got {runtime!r})",
                err=True,
            )
            raise typer.Exit(2)

    # `--data-dir` reaches nothing: no renderer reads spec.platform.compose, and
    # compose storage is named volumes. Accepting it let `--data-dir /mnt/ssd`
    # report a successful install with the bytes still on the default
    # filesystem, so an explicit value is refused; the model field keeps only
    # its recorded meaning.
    if data_dir is not None:
        typer.echo(
            typer.style(
                "✗ --data-dir is not implemented — no target renders it. Compose "
                "storage is named volumes, <install>_wip-<component>-<storage>, "
                "under the container engine's volume path. To place one on another "
                "filesystem, create it before the install:\n"
                "    podman volume create --opt type=none --opt o=bind \\\n"
                "        --opt device=/mnt/wip-data/mongodb <install>_wip-mongodb-data\n"
                "docs/deploy/podman/README.md names the volumes of an install.",
                fg=typer.colors.RED,
            ),
            err=True,
        )
        raise typer.Exit(2)

    # Repo root + data_dir defaulting
    try:
        root = repo_root or find_repo_root()
    except FileNotFoundError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e

    if target == "compose":
        data_dir = root / "data"

    # CASE-313 (related): --app-source NAME=PATH implicitly enables NAME.
    # Without this, a user who passes ONLY --app-source has to also
    # remember --app NAME, which the help-text example omits and which
    # produced silent app-drop in past sessions (an --app-source without
    # --app rendered with apps=[] and dropped the app from the deployment
    # entirely). Bind-mounting source for an app you didn't enable has
    # no coherent meaning anyway, so the implication is one-way and safe.
    apps = list(apps)  # copy to avoid mutating caller's list
    for src_name in app_sources:
        if src_name not in apps:
            apps.append(src_name)
    # CASE-355: same implicit-enable for --app-from-registry NAME. Opting
    # an app into the registry-image fallback only makes sense for an
    # app that's actually enabled, so we extend `apps` symmetrically.
    for reg_name in apps_from_registry:
        if reg_name not in apps:
            apps.append(reg_name)

    # CASE-356: merge per-operator registry into app_sources. CLI
    # `--app-source NAME=PATH` wins per invocation; registered paths
    # back-fill for apps the CLI didn't override. Warn when both are
    # set (different) so the operator knows the CLI is shadowing the
    # registered path.
    from wip_deploy.app_registry import read_registry
    # Local name avoids shadowing the `registry` parameter (image registry URL).
    app_path_registry = read_registry()
    final_app_sources: dict[str, Path] = dict(app_sources)
    for reg_name, reg_path in app_path_registry.items():
        if reg_name not in apps:
            # Registry entry for an app that's not enabled in this
            # install — ignore. Registry holds machine state for ALL
            # cloned apps; an install enables a subset.
            continue
        if reg_name in apps_from_registry:
            # The operator explicitly asked for this app's registry image.
            # Back-filling the machine-registered checkout here would make that
            # opt-in unreachable, because dev_simple tests `name in app_sources`
            # before the `apps_from_registry` branch — so the local path would
            # silently win over a deliberate flag.
            typer.echo(
                typer.style(
                    f"⚠ --app-from-registry {reg_name!r}: keeping the registry "
                    f"image — the path registered on this machine ({reg_path}) "
                    "was not applied. To build from that checkout instead, "
                    f"leave out --app-from-registry {reg_name}; the registered "
                    "path then applies.",
                    fg=typer.colors.YELLOW,
                ),
                err=True,
            )
            continue
        if reg_name in final_app_sources:
            if final_app_sources[reg_name] != reg_path:
                # CASE-366: warnings on stderr, never stdout. Operators
                # piping `--format json` into jq (and tests calling
                # `json.loads(r.output)`) get a clean JSON payload;
                # the warning is still visible on the terminal but on
                # the right channel.
                typer.echo(
                    typer.style(
                        f"⚠ --app-source override for {reg_name!r} shadows "
                        f"registered path {reg_path}",
                        fg=typer.colors.YELLOW,
                    ),
                    err=True,
                )
            continue
        final_app_sources[reg_name] = reg_path
    app_sources = final_app_sources

    # Build
    inputs = BuildInputs(
        name=name,
        preset=preset,
        target=target,
        runtime=runtime or "podman",
        variant=variant,
        log_level=log_level,
        api_keys=api_keys or [],
        hostname=hostname,
        tls=tls,
        https_port=https_port,
        compose_data_dir=data_dir,
        k8s_namespace=namespace,
        k8s_storage_class=storage_class,
        k8s_ingress_class=ingress_class,
        k8s_ingress_controller=ingress_controller,
        k8s_ingress_namespace=ingress_namespace,
        k8s_cluster_cidrs=cluster_cidrs,
        k8s_tls_secret_name=tls_secret_name,
        dev_mode=dev_mode,
        registry=registry,
        tag=tag,
        tag_overrides=tag_overrides,
        add=add,
        remove=remove,
        apps=apps,
        app_sources=app_sources,
        apps_from_registry=list(apps_from_registry),
        privileged_apps=list(privileged_apps or []),
        auth_mode=auth_mode,
        auth_gateway=auth_gateway,
        secrets_backend=secrets_backend,
        secrets_location=secrets_location,
    )

    try:
        deployment = build_deployment(inputs)
    except KeyError as e:
        typer.echo(f"error: {e.args[0]}", err=True)
        raise typer.Exit(2) from e
    except ValueError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    except Exception as e:
        # Pydantic ValidationError and anything else
        typer.echo(f"spec construction failed:\n{e}", err=True)
        raise typer.Exit(2) from e

    if skip_discovery:
        return deployment, [], []

    # Discover
    discovery = _discover_or_exit(root)

    _warn_unmatched_tag_overrides(deployment, discovery.components, discovery.apps)
    _warn_app_edge_reach(deployment)
    _warn_shared_rate_limit(deployment)

    return deployment, discovery.components, discovery.apps


def _k8s_render_predates_front_door(deployment: Deployment, install_dir: Path) -> bool:
    """A k8s install whose rendered tree on disk exists but has no wip-caddy:
    it was last applied before wip-caddy became the front door."""
    from wip_deploy.renderers.k8s import PUBLIC_CADDY_NAME

    if deployment.spec.target != "k8s":
        return False
    rendered = Path(install_dir)
    return (rendered / "namespace.yaml").is_file() and not (
        rendered / "services" / f"{PUBLIC_CADDY_NAME}.yaml"
    ).is_file()


def _select_cluster_or_exit(deployment: Deployment, *, mutating: bool) -> None:
    """Make the install's recorded cluster the target of every kubectl call
    in this process (kube.select). A refusal (another cluster behind the
    context, or no record on a verb that changes the cluster) exits 2 before
    anything is applied. Compose and dev: nothing to select."""
    refused = _select_cluster(deployment, mutating=mutating)
    if refused is not None:
        typer.echo(f"error: {refused}", err=True)
        raise typer.Exit(2)


def _select_cluster(deployment: Deployment, *, mutating: bool) -> str | None:
    """Select the install's recorded cluster (see _select_cluster_or_exit);
    the refusal's reason, or None when selected or nothing needs selecting."""
    k8s = deployment.spec.platform.k8s
    if deployment.spec.target != "k8s" or k8s is None:
        return None
    from wip_deploy.kube import KubeError, select

    try:
        warning = select(k8s.kube, namespace=k8s.namespace, mutating=mutating)
    except KubeError as e:
        return str(e)
    if warning:
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)
    return None


def _select_cluster_for_namespace_verb(
    install_dir: Path, namespace: str, *, mutating: bool
) -> None:
    """status, stop and start take --namespace with or without an install on
    this host. With one, its record decides, as for every verb. With none, the
    operator named the namespace by hand and nothing records a cluster: the
    shell's context is used, with a warning."""
    previous = _try_load_previous_deployment(install_dir)
    if previous is not None and previous.spec.target == "k8s":
        _select_cluster_or_exit(previous, mutating=mutating)
        return
    from wip_deploy.kube import select_shell

    typer.secho(f"warning: {select_shell(namespace)}", fg=typer.colors.YELLOW, err=True)


def _record_cluster_for_install(
    deployment: Deployment,
    previous: Deployment | None,
    *,
    kube_context: str | None = None,
    kubeconfig: str | None = None,
) -> None:
    """The cluster a k8s `install` acts on. When `previous` is a k8s spec
    that was read, it is the cluster that spec records (none recorded: the
    selection refuses, as for every verb that changes the cluster).
    Otherwise it is the context `--kube-context` names, or the shell's
    current context when the flag is not given, and the run prints which it
    took."""
    k8s = deployment.spec.platform.k8s
    if deployment.spec.target != "k8s" or k8s is None:
        return
    if previous is not None and previous.spec.target == "k8s":
        prev_k8s = previous.spec.platform.k8s
        k8s.kube = prev_k8s.kube if prev_k8s is not None else None
        return
    from wip_deploy.kube import KubeError, record

    try:
        k8s.kube = record(kube_context, kubeconfig)
    except KubeError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(
        f"Cluster:     context {k8s.kube.context!r} (cluster {k8s.kube.cluster_uid}, "
        f"kubeconfig {k8s.kube.kubeconfig}); every later verb acts on this cluster only"
    )


def _warn_app_edge_reach(deployment: Deployment) -> None:
    """On k8s the app edge reaches attached apps anywhere; without the
    cluster's own ranges (--cluster-cidr) that includes the control plane and
    the kubelets on the node addresses. Warn (stderr), never refuse: the
    deployer cannot discover the ranges itself."""
    from wip_deploy.config_gen.api_keys import app_edge_active

    k8s = deployment.spec.platform.k8s
    if deployment.spec.target != "k8s" or k8s is None or not app_edge_active(deployment):
        return
    ranges = k8s.cluster_ranges
    # Each kind closes its own gap, so a missing one is warned about on its
    # own: giving pods and Services still leaves the control plane open.
    gaps = []
    if not ranges.nodes:
        gaps.append(
            "nodes (e.g. --cluster-cidr nodes=192.168.1.20/32): the control plane and "
            "the kubelets on the node addresses"
        )
    if not ranges.pods:
        gaps.append("pods (e.g. --cluster-cidr pods=10.42.0.0/16): pod addresses")
    if not ranges.services:
        gaps.append("services (e.g. --cluster-cidr services=10.43.0.0/16): Service addresses")
    if not gaps:
        return
    typer.secho(
        "warning: the app edge can reach parts of the cluster itself; "
        "pass the missing ranges. Missing: " + "; ".join(gaps) + ". "
        "Whether it reaches pod and Service addresses depends on the network plugin.",
        fg=typer.colors.YELLOW,
        err=True,
    )


def _warn_shared_rate_limit(deployment: Deployment) -> None:
    """On k8s every request reaches wip-caddy from the ingress controller's
    pod. Without the pod ranges (--cluster-cidr pods=) wip-caddy does not
    keep the controller's X-Forwarded-For, and the services' per-client rate
    limit sees one client: every user shares one budget, and one busy client
    throttles everyone. Warn (stderr), never refuse: the deployer cannot
    discover the ranges itself."""
    k8s = deployment.spec.platform.k8s
    if deployment.spec.target != "k8s" or k8s is None or k8s.cluster_ranges.pods:
        return
    typer.secho(
        "warning: no pod ranges given (--cluster-cidr pods=CIDR, e.g. pods=10.42.0.0/16): "
        "the services' per-client rate limit sees every request as coming from the "
        "ingress controller, so all clients share one budget.",
        fg=typer.colors.YELLOW,
        err=True,
    )


def _warn_unmatched_tag_overrides(
    deployment: Deployment, components: list[Component], apps_list: list[App]
) -> None:
    """CASE-556: image_ref() looks overrides up per rendered owner
    (`tag_overrides.get(owner.metadata.name)`), so an `--image-tag` key that
    matches no enabled component/app is never consulted — its override has no
    effect. Warn (stderr, CASE-366) with the enabled names so the drop is
    visible: a key that is declared but not enabled names the app or component
    that is not deployed in this install; an unknown key says the service it was
    meant for renders at the tag it would have without the override."""
    overrides = deployment.spec.images.tag_overrides
    if not overrides:
        return
    enabled_app_names = {ref.name for ref in deployment.spec.apps if ref.enabled}
    valid_names = {
        c.metadata.name for c in components if is_component_active(c, deployment)
    } | enabled_app_names
    unmatched = sorted(set(overrides) - valid_names)
    if not unmatched:
        return
    declared = {c.metadata.name for c in components} | {
        a.metadata.name for a in apps_list
    }
    for key in unmatched:
        if key in declared:
            detail = (
                "the app or component is declared but not enabled in this "
                "install, so it is not deployed (forgot --app/--add?)"
            )
        else:
            detail = (
                "the service it was meant for renders at the tag it would "
                "have without one"
            )
        typer.echo(
            typer.style(
                f"⚠ --image-tag {key!r} matches no enabled component/app; "
                f"override ignored — {detail}.",
                fg=typer.colors.YELLOW,
            ),
            err=True,
        )
    typer.echo(
        typer.style(
            f"  valid --image-tag keys for this install: "
            f"{', '.join(sorted(valid_names))}",
            fg=typer.colors.YELLOW,
        ),
        err=True,
    )


def _validate_or_exit(
    deployment: Deployment,
    components: list[Component],
    apps_list: list[App],
    install_dir: Path | None = None,
) -> None:
    """Print the validation report and stop on it.

    `install_dir` is the directory the failing verb was pointed at. A refusal
    that spells its fixes with `--name <install>` would have those commands
    resolve to `~/.wip-deploy/<install>/`, which is not this install when it
    lives elsewhere — so the same line says what to pass instead.
    """
    report = validate_all(deployment, components, apps_list)
    if report.ok:
        return
    typer.echo(
        typer.style(
            f"✗ Validation failed ({len(report.errors)} error(s)):",
            fg=typer.colors.RED,
            bold=True,
        ),
        err=True,
    )
    for err in report.errors:
        typer.echo(f"  - {err}", err=True)
    name = deployment.metadata.name
    if install_dir is not None and install_dir != _default_install_dir(name):
        typer.echo(
            f"  this install lives at {install_dir}, not where its name points: "
            f"where a command above says `--name {name}`, pass "
            f"`--install-dir {shlex.quote(str(install_dir))}`.",
            err=True,
        )
    raise typer.Exit(1)


def _run_preflight_or_exit(deployment: Deployment, install_dir: Path) -> None:
    """Port + stale-container checks before compose/dev apply.

    Fatal errors abort with exit 1. Warnings are printed but don't block
    — the user can decide whether to proceed.
    """
    from wip_deploy.preflight import (
        PreflightError,
        check_no_stale_containers,
        check_ports_free,
    )

    ports = [deployment.spec.network.https_port]
    try:
        check_ports_free(ports, install_dir=install_dir)
    except PreflightError as e:
        typer.echo(
            typer.style(f"✗ {e}", fg=typer.colors.RED, bold=True), err=True
        )
        raise typer.Exit(1) from e

    warnings = check_no_stale_containers(install_dir, deployment.spec.runtime)
    for w in warnings:
        typer.echo(
            typer.style(f"⚠ {w.message}", fg=typer.colors.YELLOW), err=True
        )


def _default_install_dir(name: str) -> Path:
    """Default materialization directory — `~/.wip-deploy/<name>/`."""
    return Path.home() / ".wip-deploy" / name


# ────────────────────────────────────────────────────────────────────
# Spec persistence (CASE-294 — for `status --diff` re-rendering)
# ────────────────────────────────────────────────────────────────────


# The deployer reads only its current state format; a file written by an older
# deployer is refused (`_state_version_reason`), and re-specifying the install
# with `install --reconcile` writes it anew.
_DEPLOYMENT_JSON_VERSION = 6


def _state_version_reason(target: Path, version: Any) -> str:
    """Why a state file at another format version is not read."""
    if isinstance(version, int) and version < _DEPLOYMENT_JSON_VERSION:
        return (
            f"{target} carries format version {version}, written by an older "
            f"wip-deploy; this deployer reads only version {_DEPLOYMENT_JSON_VERSION}. "
            "Re-specify the install with `wip-deploy install --name <install> … "
            "--reconcile` and the flags it was installed with"
        )
    return (
        f"{target} carries format version {version!r}; this deployer "
        f"expects {_DEPLOYMENT_JSON_VERSION}"
    )


# File name uses a non-yaml/json extension so kubectl's recursive
# apply filter (`-R -f <install_dir>`) skips it. yaml/yml/json files
# in the install dir are k8s manifests; this one is deployer-internal
# state that would fail kubectl validation if picked up.
_DEPLOYMENT_STATE_FILENAME = "deployment.deployer-state"


def _persist_deployment(
    deployment: Deployment,
    install_dir: Path,
    repo_root: Path | None = None,
    secrets: ResolvedSecrets | None = None,
) -> None:
    """Persist the Deployment to the install dir so `status --diff`
    can re-render against the same spec without needing the install
    args. Versioned envelope so future schema evolution can refuse
    older files cleanly.

    `repo_root` (CASE-459) is stamped into the envelope — NOT the spec,
    which is `extra="forbid"` and would make older deployers hard-fail
    on newer state files — so mutation verbs can discover manifests
    from any cwd. When None (the mutation-verb persists), an existing
    stamp is carried forward; it must be read BEFORE the overwrite.

    `secrets` (the values the apply ran with) are recorded as digests in the
    envelope, `secret_digests`, so the next apply can tell a stale or
    incomplete secret store from the one this install runs. When None, the
    existing record is carried forward.

    The folder the state is written to is stamped as `install_dir`. A copied
    or renamed folder keeps the stamp of the folder it came from, which is how
    `nuke` tells a copy from the install.
    """
    if repo_root is None:
        repo_root = _load_state_repo_root(install_dir)
    digests = (
        {name: secret_digest(v) for name, v in sorted(secrets.values.items())}
        if secrets is not None
        else _load_state_secret_digests(install_dir)
    )
    install_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "wip_deploy_format_version": _DEPLOYMENT_JSON_VERSION,
        "deployment": deployment.model_dump(mode="json"),
    }
    payload["install_dir"] = str(install_dir.resolve())
    if repo_root is not None:
        payload["repo_root"] = str(repo_root)
    if digests:
        payload["secret_digests"] = digests
    # An unreadable predecessor is evidence, not debris: set it aside before the
    # overwrite rather than losing it (CASE-1228 item 2, response #2 finding 2).
    _park_unreadable_state(install_dir)
    _write_state(install_dir, json.dumps(payload, indent=2, default=str) + "\n")


def _write_state(install_dir: Path, text: str) -> None:
    """Write the state and keep copies beside it: `.copy1` holds the same text,
    `.copy2` and `.copy3` the versions before it. The state is the only record
    of how an install was made; with it gone, no verb after `install` can manage
    the install, and `.copy1` gives it back as it was. Writing the same spec
    again does not move the copies, so re-applies keep the earlier versions."""
    target = install_dir / _DEPLOYMENT_STATE_FILENAME
    copies = state_copy_paths(install_dir)
    newest = _read_text_or_none(copies[0])
    if newest != text:
        for older, newer in zip(reversed(copies), reversed(copies[:-1]), strict=False):
            if newer.is_file():
                newer.replace(older)
        if newest is None:
            # No copies yet (an install made before they were kept): what the
            # state held until now is the version before this one.
            previous = _read_text_or_none(target)
            if previous is not None and previous != text:
                copies[1].write_text(previous)
    target.write_text(text)
    shutil.copy2(target, copies[0])


def _read_text_or_none(path: Path) -> str | None:
    try:
        return path.read_text() if path.is_file() else None
    except OSError:
        return None


def _load_state_install_dir(install_dir: Path) -> Path | None:
    """The folder stamped in the deployer-state envelope when it was written;
    None for a state written before the stamp, or a missing or unreadable one."""
    target = install_dir / _DEPLOYMENT_STATE_FILENAME
    try:
        payload = json.loads(target.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    raw = payload.get("install_dir") if isinstance(payload, dict) else None
    return Path(raw) if isinstance(raw, str) and raw else None


def _load_state_repo_root(install_dir: Path) -> Path | None:
    """Repo root stamped in the deployer-state envelope (CASE-459).

    Returns None for pre-CASE-459 state files, missing/corrupt state,
    or an absent stamp — callers fall back to cwd-based discovery.
    """
    target = install_dir / _DEPLOYMENT_STATE_FILENAME
    if not target.exists():
        return None
    try:
        payload = json.loads(target.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    raw = payload.get("repo_root")
    return Path(raw) if isinstance(raw, str) and raw else None


def _install_repo_root(install_dir: Path) -> Path | None:
    """The checkout stamped into this install's state — only if it still exists.

    A stamp naming a directory that is gone is *reported* and treated as
    unknown, not returned as-is and not replaced in silence: callers fall back
    to a cwd walk, and the verb then persists that substitute back into the
    state, so a silent fallback permanently re-points the install at whichever
    checkout the operator happened to be standing in. Returning None is what
    lets a caller's `or find_repo_root()` actually fire — the raw stamp used to
    be returned unchecked, so the fallback was unreachable and the command went
    on to "succeed" against a root holding nothing.
    """
    stamped = _load_state_repo_root(install_dir)
    if stamped is None:
        return None
    if stamped.is_dir():
        return stamped
    typer.echo(
        f"note: the install at {install_dir} is stamped to {stamped}, which no "
        "longer exists; falling back to the working directory for discovery. "
        "Pass --repo-root <path> to name the checkout this install should use.",
        err=True,
    )
    return None


def _cwd_repo_root(*, exit_code: int = 1) -> Path:
    """Walk up from the working directory for the WIP root, or stop cleanly.

    `find_repo_root` raises `FileNotFoundError` when nothing looks like a WIP
    checkout; uncaught, that reaches the operator as a Python traceback where
    the real message is "you are not in a WIP repo, name it". The exit code
    differs by command and is therefore explicit here: `verify` publishes
    `2 — couldn't start`, while the mutation verbs and `status --diff` report a
    failed operation as 1.
    """
    try:
        return find_repo_root()
    except FileNotFoundError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(exit_code) from e


def _load_deployment(install_dir: Path) -> Deployment:
    """Load a previously-persisted Deployment. Refuses a missing file, or one
    at another format version, with an actionable error."""
    target = install_dir / _DEPLOYMENT_STATE_FILENAME
    if not target.exists():
        copy = state_copy_paths(install_dir)[0]
        if copy.is_file():
            typer.echo(
                f"error: {target} not found. Its copy {copy} holds the spec as "
                f"last written: restore it (cp {copy} {target}) and run the "
                "command again.",
                err=True,
            )
            raise typer.Exit(2)
        typer.echo(
            f"error: {target} not found. Run `wip-deploy install` first "
            "(installs since CASE-294 persist the spec).",
            err=True,
        )
        raise typer.Exit(2)
    try:
        payload = json.loads(target.read_text())
    except json.JSONDecodeError as e:
        typer.echo(f"error: {target} is not valid JSON: {e}", err=True)
        raise typer.Exit(2) from e
    version = payload.get("wip_deploy_format_version")
    if version != _DEPLOYMENT_JSON_VERSION:
        typer.echo(f"error: {_state_version_reason(target, version)}.", err=True)
        raise typer.Exit(2)
    try:
        return Deployment.model_validate(payload["deployment"])
    except Exception as e:
        typer.echo(f"error: {target} failed to deserialize: {e}", err=True)
        raise typer.Exit(2) from e


def _previous_deployment_or_unreadable(
    install_dir: Path,
) -> tuple[Deployment | None, str | None]:
    """(deployment, None) when the state reads; (None, None) when there is no
    state at all — a first install, with nothing to compare against; and
    (None, reason) when a file is present but cannot be understood.

    The third case is not "no previous install". It means the comparisons an
    existing install depends on cannot run, so a caller must not treat it as
    clean: `install` weighs it as a conflict the operator has to acknowledge,
    other verbs report it and proceed. `_load_deployment` is the strict twin for
    verbs that cannot work without the state at all.
    """
    target = install_dir / _DEPLOYMENT_STATE_FILENAME
    if not target.exists():
        return None, None
    try:
        payload = json.loads(target.read_text())
    except (json.JSONDecodeError, OSError) as e:
        return None, f"{target} is not readable ({type(e).__name__}: {e})"
    version = payload.get("wip_deploy_format_version")
    if version != _DEPLOYMENT_JSON_VERSION:
        return None, _state_version_reason(target, version)
    try:
        return Deployment.model_validate(payload["deployment"]), None
    except Exception as e:
        return None, f"{target} failed to deserialize ({e})"


def _park_unusable_state(state: Path, *, note: str) -> None:
    """Set an unusable state file aside instead of deleting or overwriting it.

    The `.retired` suffix is what makes this safe: kubectl's recursive apply
    reads json, yaml and yml, so a file under another extension is ignored —
    out of the apply's way, but still on disk to be inspected.
    """
    parked = state.with_name(f"{state.name}.retired")
    n = 1
    while parked.exists():
        n += 1
        parked = state.with_name(f"{state.name}.retired{n}")
    state.rename(parked)
    typer.echo(
        f"warning: {state.name} is not usable state ({note}) — kept unchanged as "
        f"{parked.name}, where kubectl's recursive apply will not see it.",
        err=True,
    )


def _park_unreadable_state(install_dir: Path) -> None:
    """Set the install's canonical state file aside when it exists but cannot be
    understood, immediately before something overwrites it.

    An unreadable state is the only record an older install left behind — which
    deployer wrote it, and the secret digests it carried. Replacing it destroys
    both, and the repair path then has nothing to compare against: the abort
    message for this very situation tells the operator that "a backup copy of it
    is all that is needed to compare again", so the copy has to exist.

    Absent (a first install) and readable (every normal re-render) both return
    without touching anything, so the cost on the happy path is the same read the
    persist already performs.
    """
    target = install_dir / _DEPLOYMENT_STATE_FILENAME
    if not target.exists():
        return
    _deployment, reason = _previous_deployment_or_unreadable(install_dir)
    if _deployment is not None or reason is None:
        return
    _park_unusable_state(target, note=reason)


def _load_for_teardown(install_dir: Path) -> Deployment | None:
    """The saved Deployment as nuke reads it: like
    `_try_load_previous_deployment`, but a state it cannot read is named in a
    warning."""
    deployment, reason = _previous_deployment_or_unreadable(install_dir)
    if reason is not None:
        typer.echo(f"warning: {reason}", err=True)
    return deployment


def _try_load_previous_deployment(install_dir: Path) -> Deployment | None:
    """Return the persisted Deployment, or None if absent / unreadable.

    Forgiving counterpart to `_load_deployment` (which exits the process
    on missing or invalid state). Used by the install flow's
    CASE-331 Fix B drop-warning logic: if there's nothing to compare
    against (first install, corrupt state file, schema mismatch), we
    simply skip the comparison and proceed.

    A file that exists but cannot be understood is reported on stderr rather
    than passed over quietly: silently skipping the comparison is how a re-run
    reshaped an install while looking routine to whoever typed the command.
    """
    deployment, reason = _previous_deployment_or_unreadable(install_dir)
    if reason is not None:
        typer.echo(
            f"warning: {reason} — this run cannot compare against the "
            "install's previous spec.",
            err=True,
        )
    return deployment


def _diff_spec_for_drops(
    previous: Deployment, current: Deployment
) -> tuple[list[str], list[str]]:
    """Return (apps_dropped, modules_dropped) when re-running install.

    An app is "dropped" if it was enabled in the previous spec but is
    either absent or disabled in the current one. A module is "dropped"
    if it was in the previous `modules.optional` list but is absent from
    the current one. (CASE-331 Fix B.)
    """
    prev_enabled_apps = {a.name for a in previous.spec.apps if a.enabled}
    new_enabled_apps = {a.name for a in current.spec.apps if a.enabled}
    dropped_apps = sorted(prev_enabled_apps - new_enabled_apps)

    prev_modules = set(previous.spec.modules.optional)
    new_modules = set(current.spec.modules.optional)
    dropped_modules = sorted(prev_modules - new_modules)

    return dropped_apps, dropped_modules


# Spec paths the identity guard must not compare, and their subtrees.
# `images.tag` and `images.tag_overrides` are roll intent — re-running install
# with --tag or --image-tag means "roll the images", not "reshape the install";
# `tag_overrides` is a mapping, so its entries are skipped with it. `apps` and
# `modules` belong to `_diff_spec_for_drops`, which names what disappeared.
# `apply` holds this invocation's wait/timeout knobs, which say nothing about
# what is deployed. `platform.compose` is recorded into a spec that no renderer
# reads (see the `--data-dir` refusal in `_assemble`), so once an install saved
# a custom one no flag could re-supply it to match.
_DRIFT_SKIP_PREFIXES = (
    "apps",
    "modules",
    "apply",
    "platform.compose",
    "images.tag",
    "images.tag_overrides",
)

# Leaf names that can hold credential material. Nothing in the spec does today —
# `auth.users[].password` is a Literal["generated","supplied"] mode, and a
# connector's `config`/`secret_key` name where the value lives rather than
# carrying it — but the guard's own output is the last place a credential should
# ever surface, so the rule is by name and stays ahead of the model. The
# comparison still sees real values; only the display is replaced, and it names
# the field so the operator learns *what* changed even without the value.
_SECRET_LEAF_NAMES = frozenset(
    {
        "value",
        "password",
        "token",
        "secret",
        "secret_key",
        "client_secret",
        "plaintext",
        "config",
    }
)

_DRIFT_ABSENT = object()
# A path present in the saved spec and missing from this run's is a different
# fact from one absent before this run, and reading "(not present before this
# run)" on the new side states it backwards.
_DRIFT_REMOVED = object()


def _refuse_runtime_change(previous: Deployment, current: Deployment, name: str) -> None:
    """Refuse an install that would move an existing install to another
    container runtime, `--reconcile` included. The apply drives only the new
    runtime: the old runtime's containers keep running (holding the install's
    ports) and its volumes keep the data, and every later verb acts on the
    new runtime alone, so nothing could reach the old stack again. The k8s
    target drives no local runtime and is not compared."""
    old, new = previous.spec.runtime, current.spec.runtime
    if previous.spec.target == "k8s" or current.spec.target == "k8s" or old == new:
        return
    typer.echo(
        f"error: install '{name}' runs on {old}; --runtime {new} would leave its "
        f"{old} containers running and its data in {old}'s volumes, where no "
        "wip-deploy verb reaches them. An install's runtime does not change, "
        f"--reconcile included. Remove it with `wip-deploy nuke --name {name}` "
        f"(it acts on {old}), then install again with --runtime {new}.",
        err=True,
    )
    raise typer.Exit(2)


def _diff_spec_for_identity_drift(
    previous: Deployment, current: Deployment
) -> list[tuple[str, str, str]]:
    """Return (field, old, new) for spec fields that differ on a re-install.

    `install` builds its spec from CLI flags alone — the saved spec is
    never loaded — so every field the operator does not re-specify
    reverts to its flag default. For most fields that is an
    inconvenience; for these it rewrites the install's identity:
    hostname feeds the ingress host, the TLS cert SANs, and the OIDC
    issuer; target/registry/auth decide where images come from and how
    requests authenticate; the ports are the public bind. Image tags
    are deliberately NOT compared — re-running install with a new
    --tag is the routine roll intent, not drift. Apps and modules are
    covered separately by `_diff_spec_for_drops`.

    The named checks below carry the labels an operator reads best. They are
    not the whole guard: a field added to the spec later would otherwise
    default to unguarded, which is how `variant` and the k8s namespace came
    to be reset in silence. Everything else in the spec is compared
    structurally, minus `_DRIFT_SKIP_*`.
    """
    prev, curr = previous.spec, current.spec

    def _show(value: object) -> str:
        return "(none)" if value is None else str(value)

    checks: list[tuple[str, object, object]] = [
        ("target", prev.target, curr.target),
        ("network.hostname", prev.network.hostname, curr.network.hostname),
        ("network.tls", prev.network.tls, curr.network.tls),
        ("network.https_port", prev.network.https_port, curr.network.https_port),
        ("images.registry", prev.images.registry, curr.images.registry),
        ("auth.mode", prev.auth.mode, curr.auth.mode),
        # The security posture is identity as much as the hostname is: `variant`
        # is what arms the production guards.
        ("variant", prev.variant, curr.variant),
    ]
    drifted: list[tuple[str, str, str]] = [
        (field, _show(old), _show(new)) for field, old, new in checks if old != new
    ]

    prev_nodes = _drift_nodes(prev.model_dump(mode="json"), "")
    curr_nodes = _drift_nodes(curr.model_dump(mode="json"), "")

    # A list that changed length is reported once, at its parent: element-wise
    # comparison would call every entry different after the shift and bury the
    # change that actually happened.
    changed_lists: list[str] = []
    for path, old in sorted(prev_nodes.items()):
        new = curr_nodes.get(path, _DRIFT_REMOVED)
        if (
            isinstance(old, list)
            and isinstance(new, list)
            and len(old) != len(new)
            and not _drift_skipped(path)
        ):
            changed_lists.append(path)
            drifted.append((path, _drift_show(old, path), _drift_show(new, path)))

    covered = {field for field, _, _ in checks} | set(changed_lists)
    prev_leaves = _drift_leaves(prev.model_dump(mode="json"), "")
    curr_leaves = _drift_leaves(curr.model_dump(mode="json"), "")
    for path in sorted(set(prev_leaves) | set(curr_leaves)):
        if path in covered or _drift_skipped(path):
            continue
        if any(path.startswith(f"{parent}[") for parent in changed_lists):
            continue
        old = prev_leaves.get(path, _DRIFT_ABSENT)
        new = curr_leaves.get(path, _DRIFT_REMOVED)
        if old != new:
            drifted.append((path, _drift_show(old, path), _drift_show(new, path)))

    return drifted


def _drift_nodes(value: object, prefix: str) -> dict[str, object]:
    """Every node of a spec-shaped value — container and leaf — by dotted path."""
    out: dict[str, object] = {}
    if prefix:
        out[prefix] = value
    if isinstance(value, dict):
        for key, sub in value.items():
            out.update(_drift_nodes(sub, f"{prefix}.{key}" if prefix else key))
    elif isinstance(value, list):
        for i, sub in enumerate(value):
            out.update(_drift_nodes(sub, f"{prefix}[{i}]"))
    return out


def _drift_leaves(value: object, prefix: str) -> dict[str, object]:
    """Terminal nodes only — what a structural comparison can actually diff."""
    return {
        path: node
        for path, node in _drift_nodes(value, prefix).items()
        if not isinstance(node, (dict, list))
    }


def _drift_skipped(path: str) -> bool:
    """Whether a spec path — or anything beneath it — sits outside the identity
    guard by design."""
    return any(
        path == head or path.startswith(f"{head}.") or path.startswith(f"{head}[")
        for head in _DRIFT_SKIP_PREFIXES
    )


def _drift_show(value: object, path: str) -> str:
    """One side of a drift, as the operator sees it. Never a credential."""
    if value is _DRIFT_ABSENT:
        return "(not present before this run)"
    if value is _DRIFT_REMOVED:
        return "(not in this run's spec)"
    if _drift_holds_secret(path):
        return "(not printed — credential material)"
    if isinstance(value, list):
        return f"{len(value)} item(s)"
    if isinstance(value, dict):
        return f"{len(value)} key(s)"
    return "(none)" if value is None else str(value)


def _drift_holds_secret(path: str) -> bool:
    """Whether this path is, or sits inside, a credential-bearing field.

    Ancestors count, not just the leaf: a connector's `config` is a free-form
    mapping whose entries are named by the identity provider (clientSecret,
    bindPW, …), so the sensitive name can be several levels below the field the
    model declares.
    """
    return any(name in _SECRET_LEAF_NAMES for name in _drift_path_names(path))


def _drift_path_names(path: str) -> list[str]:
    """The key names along a dotted path; a list index is dropped with the
    brackets that carry it, so `auth.users[0].password` yields auth, users,
    password."""
    names: list[str] = []
    for part in path.split("."):
        base = part.split("[", 1)[0]
        if base:
            names.append(base)
    return names


def _print_existing_install_conflict_and_exit(
    *,
    name: str,
    dropped_apps: list[str],
    dropped_modules: list[str],
    drifted: list[tuple[str, str, str]],
) -> None:
    """Abort message for a re-install that would reshape the existing
    install — dropped apps/modules or drifted identity fields."""
    typer.echo(
        typer.style(
            f"✗ install aborted: install '{name}' already exists and "
            "this run would reshape it. `install` re-specifies the full "
            "spec from flags; it does not load the saved spec.",
            fg=typer.colors.RED,
            bold=True,
        ),
        err=True,
    )
    if drifted:
        typer.echo("", err=True)
        typer.echo("  Identity fields that would change:", err=True)
        for field, old, new in drifted:
            typer.echo(f"    - {field}: {old} → {new}", err=True)
    if dropped_apps:
        typer.echo("", err=True)
        typer.echo("  Apps to remove:", err=True)
        for app_name in dropped_apps:
            typer.echo(f"    - {app_name}", err=True)
    if dropped_modules:
        typer.echo("", err=True)
        typer.echo("  Optional modules to remove:", err=True)
        for module_name in dropped_modules:
            typer.echo(f"    - {module_name}", err=True)
    typer.echo("", err=True)
    typer.echo(
        f"  To re-apply or roll the existing install, use `wip-deploy "
        f"redeploy --name {name}` (it loads the saved spec). To reshape "
        "the install from these flags deliberately, re-run with "
        "--reconcile.",
        err=True,
    )
    raise typer.Exit(2)


def _print_unreadable_state_and_exit(*, name: str, reason: str) -> None:
    """Abort message for a re-install over an existing install whose saved spec
    cannot be read — the guard that would catch a reshape has nothing to
    compare against, so silence here would be indistinguishable from a clean
    run."""
    typer.echo(
        typer.style(
            f"✗ install aborted: install '{name}' has a saved spec this deployer "
            f"cannot read — {reason}.",
            fg=typer.colors.RED,
            bold=True,
        ),
        err=True,
    )
    typer.echo(
        "  Without it neither the app/module-drop guard nor the identity guard can "
        "run, so this command would apply whatever its flags say over a live "
        "install — including flags you did not pass, which fall back to their "
        "defaults.",
        err=True,
    )
    typer.echo(
        f"  Repair or remove the file (a backup copy of it is all that is needed to "
        f"compare again), then re-run. If you mean to re-specify install '{name}' "
        "from these flags as it stands, re-run with --reconcile.",
        err=True,
    )
    raise typer.Exit(2)


def _print_unreadable_state_needs_a_cluster_and_exit(
    *, name: str, reason: str, namespace: str
) -> None:
    """Abort message for `install --reconcile` over a k8s install whose saved
    spec cannot be read and with no `--kube-context`. The unreadable state is
    the only place the install's cluster was recorded, so the run would take
    the shell's kubectl context instead — the wrong-cluster path cluster
    recording exists to close."""
    from wip_deploy.kube import ambient_hint

    typer.echo(
        typer.style(
            f"✗ install aborted: install '{name}' has a saved spec this deployer "
            f"cannot read — {reason}. The cluster it lives on cannot be recovered "
            "from it.",
            fg=typer.colors.RED,
            bold=True,
        ),
        err=True,
    )
    typer.echo(
        f"  Without --kube-context this run would record whichever cluster the "
        f"shell's kubectl points at — {ambient_hint(namespace)} — and apply the "
        "whole install there.",
        err=True,
    )
    typer.echo(
        f"  Name the cluster it lives on and re-run: `wip-deploy install --name "
        f"{name} --reconcile --kube-context <context> [--kubeconfig <path>]`. "
        "`kubectl config get-contexts` lists them.",
        err=True,
    )
    raise typer.Exit(2)


def _do_status_diff(install_dir: Path, namespace_override: str | None) -> None:
    """Re-render manifests from the persisted Deployment, write to a
    temp dir, run `kubectl diff` against the live cluster, exit with
    its return code. K8s target only.
    """
    deployment = _load_deployment(install_dir)
    _select_cluster_or_exit(deployment, mutating=False)
    if deployment.spec.target != "k8s":
        typer.echo(
            f"error: --diff currently supports k8s target only "
            f"(got {deployment.spec.target!r})",
            err=True,
        )
        raise typer.Exit(2)

    # The install's stamped checkout first, then the cwd — the same order
    # the mutation verbs use, so a diff run from another checkout still
    # compares against this install's manifests.
    root = _install_repo_root(install_dir) or _cwd_repo_root()

    discovery = _discover_or_exit(root)

    # Read-only: a status command must never create or extend a secret store, so
    # persist is off (the same reason `_do_render` passes it — a preview that
    # mints passwords leaves the operator's store holding values no install
    # runs). `install_dir` is passed so the store is still CHECKED against what
    # this install is known to run: without it `known` is None and the drift
    # check never fires, which made the one command that exists to report
    # differences hide a drifted secret store.
    secrets = _ensure_secrets_via_spec(
        deployment, discovery.components, discovery.apps,
        persist=False, install_dir=install_dir,
    )
    # A render refusal (ValueError: an upstream the render cannot produce;
    # LookupError: an env reference to an inactive component) is the
    # operator's to fix — a message, not a traceback.
    try:
        tree = _render_tree(
            deployment, discovery.components, discovery.apps, secrets,
            repo_root=root.resolve(),
        )
    except (ValueError, LookupError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e

    with tempfile.TemporaryDirectory(prefix="wip-deploy-diff-") as td:
        td_path = Path(td)
        tree.write(td_path)

        ns = namespace_override or (
            deployment.spec.platform.k8s.namespace
            if deployment.spec.platform.k8s
            else None
        )
        cmd = [*kubectl(), "diff", "-f", str(td_path), "-R"]
        if ns:
            cmd.extend(["-n", ns])

        try:
            result = subprocess.run(cmd, check=False)
        except FileNotFoundError as e:
            typer.echo(
                "error: kubectl not found on PATH. Install kubectl and "
                "ensure it's configured against the target cluster.",
                err=True,
            )
            raise typer.Exit(2) from e
        raise typer.Exit(result.returncode)


@contextlib.contextmanager
def _install_trust(
    deployment: Deployment, *, install_dir: Path,
) -> Iterator[bool | str | Untrusted]:
    """The trust anchor for a request carrying the install's keys
    (tls_trust.trust_anchor), with the temporary CA file it may write removed
    afterwards. Selects the install's recorded runtime first: an `internal`
    anchor is read from the install's Caddy container, and every verb that
    asks for the anchor (install, the mutation verbs, verify) reaches it
    before its apply selects one."""
    from wip_deploy.tls_trust import anchor_path, trust_anchor

    container_runtime.select(deployment.spec.runtime)
    verify = trust_anchor(deployment, install_dir=install_dir)
    try:
        yield verify
    finally:
        path = anchor_path(verify)
        if path is not None:
            path.unlink(missing_ok=True)


def _refuse_runtime_reservation_collisions(
    deployment: Deployment, apps_list: list[App], secrets: ResolvedSecrets,
    *, install_dir: Path,
) -> None:
    """Stop an apply that would claim an ID prefix a runtime reservation
    already claims in the running Registry, and say which runtime
    reservations the install's would replace. See runtime_reservations.py;
    an unreachable Registry is a note, not a stop."""
    from wip_deploy.runtime_reservations import RuntimeReservationCheck, check_runtime_reservations

    with _install_trust(deployment, install_dir=install_dir) as verify:
        result = (
            RuntimeReservationCheck(note=f"runtime reservations not checked: {verify.why}; "
                                    "the admin key is never sent unverified")
            if isinstance(verify, Untrusted)
            else check_runtime_reservations(
                deployment, apps_list, secrets.values.get("api-key"), verify=verify,
            )
        )
    if result.note:
        typer.echo(f"note: {result.note}", err=True)
    for warning in result.warnings:
        typer.echo(f"warning: {warning}", err=True)
    if result.refused:
        typer.echo(f"error: {result.refused}", err=True)
        raise typer.Exit(2)
    if result.errors:
        typer.echo(
            "error: the install's namespace reservations claim ID prefixes runtime "
            "reservations in the Registry already claim — a prefix names one ID sequence:",
            err=True,
        )
        for error in result.errors:
            typer.echo(f"  {error}", err=True)
        raise typer.Exit(2)


def _refuse_attachment_collisions(
    deployment: Deployment, apps_list: list[App], secrets: ResolvedSecrets,
    *, install_dir: Path,
) -> None:
    """Stop an apply that would give an app a route an app attachment in the
    running Registry already owns. See attachment_check.py; an unreachable
    Registry is a note, not a stop."""
    from wip_deploy.attachment_check import AttachmentCheck, check_attachment_collisions

    with _install_trust(deployment, install_dir=install_dir) as verify:
        result = (
            AttachmentCheck(note=f"app attachments not checked: {verify.why}; the admin "
                            "key is never sent unverified")
            if isinstance(verify, Untrusted)
            else check_attachment_collisions(
                deployment, apps_list, secrets.values.get("api-key"), verify=verify,
            )
        )
    if result.note:
        typer.echo(f"note: {result.note}", err=True)
    if result.refused:
        typer.echo(f"error: {result.refused}", err=True)
        raise typer.Exit(2)
    if result.errors:
        typer.echo("error: the install's apps would take routes app attachments own:", err=True)
        for error in result.errors:
            typer.echo(f"  {error}", err=True)
        raise typer.Exit(2)


def _persist_generated_secrets(
    deployment: Deployment, secrets: ResolvedSecrets
) -> None:
    """Write this run's new secret values to the store `spec.secrets` names.

    A resolution made with `persist=False` holds what it generated in memory
    only. The apply paths resolve that way and call this once their render has
    succeeded, so a refused run leaves the store as the install found it:
    values minted by an attempt that applied nothing are not the install's, and
    a store quietly extended by one looks like a store that is. Staging the
    resolved values, instead of generating again, is what makes the bytes on
    disk the ones the render put into the configuration being applied.
    """
    generated = tuple(secrets.generated)
    if not generated:
        return
    spec = deployment.spec.secrets
    if spec.backend != "file" or spec.location is None:
        return
    backend = FileSecretBackend(Path(spec.location))
    for secret_name in generated:
        # Clear first, so a value that appeared while the render ran cannot win
        # over the one that was just rendered into the configuration.
        backend.remove(secret_name)
        backend.get_or_generate(
            secret_name, functools.partial(str, secrets.values[secret_name])
        )
    backend.persist()
    typer.echo("Generated new secrets: " + ", ".join(generated))


def _ensure_secrets_via_spec(
    deployment: Deployment,
    components: list[Component],
    apps_list: list[App],
    *,
    persist: bool = True,
    install_dir: Path | None = None,
    regenerate: frozenset[str] = frozenset(),
) -> ResolvedSecrets:
    """Construct the secret backend from `spec.secrets` and run
    `ensure_secrets` (`persist=False`: read-only, for dry runs).

    The apply paths pass `persist=False` and write afterwards, once their
    render has succeeded — see `_persist_generated_secrets`.

    With `install_dir` (every apply), the store is first checked against
    what the install is known to run — see `_known_secret_digests` — so a
    stale or incomplete store stops the apply instead of minting new
    passwords. `regenerate` names secrets the calling verb replaces on
    purpose.
    """
    spec = deployment.spec.secrets
    if spec.backend != "file":
        typer.echo(
            f"error: only the file secret backend is implemented; "
            f"got {spec.backend!r}",
            err=True,
        )
        raise typer.Exit(2)

    location = spec.location
    if location is None:
        typer.echo("error: secrets.location is required for file backend", err=True)
        raise typer.Exit(2)

    backend = FileSecretBackend(Path(location))
    known = _known_secret_digests(deployment, install_dir) if install_dir else None
    try:
        # Resolved in memory first: the store is written only once the
        # values pass the checks below, so a refused apply leaves the store
        # and the install's record as they were.
        secrets = ensure_secrets(
            deployment, components, apps_list, backend,
            persist=False, known=known, regenerate=regenerate,
        )
    except DuplicateKeyName as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    except SecretDrift as e:
        install = deployment.metadata.name
        typer.echo(f"error: the secret store at {location} is out of step with this install.", err=True)
        if e.missing:
            typer.echo(
                "  Missing (the apply would generate new values the running "
                "datastores do not hold): " + ", ".join(e.missing),
                err=True,
            )
        if e.changed:
            typer.echo(
                "  Different from what the install runs: " + ", ".join(e.changed),
                err=True,
            )
        if deployment.spec.target == "k8s":
            # The live Secret wins over the record, so `accept` cannot clear
            # a mismatch with the cluster; adopting its values can.
            remedy = (
                "or take the running values from the cluster with "
                f"`wip-deploy secrets pull --name {install}`."
            )
        else:
            remedy = (
                "or, if this store is the right one and only the record is "
                f"stale, record it with `wip-deploy secrets accept --name {install}`."
            )
        typer.echo(
            "  Copy the install's complete secrets/ folder from the machine that "
            "last drove it, " + remedy,
            err=True,
        )
        # A changed app key is most often a key pasted in to change what the
        # app may reach — which an app key's value cannot do.
        app_keys = app_key_secrets(deployment, apps_list)
        for secret_name in [n for n in e.changed if n in app_keys]:
            app_name = app_keys[secret_name]
            typer.echo(
                f"  {secret_name} is {app_name}'s key, which the deployer generates and "
                "scopes from the app's namespaces; a different value does not change "
                "what the app may reach, and a key copied from the console or "
                "POST /api-keys would then be two keys with one value. To give the "
                f"app another namespace: `wip-deploy app-namespace add {app_name} "
                f"<namespace> --name {install}`. To give it a fresh key: "
                f"`wip-deploy rotate-key app-{app_name} --name {install}`.",
                err=True,
            )
        raise typer.Exit(2) from e
    except OperatorSecretMissing as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    shared = shared_api_key_values(deployment, apps_list, secrets)
    if shared:
        typer.echo(
            "error: API keys that share one value — a value must belong to exactly "
            "one key, or each service authenticates it as whichever key it matched "
            "first, and services disagree:",
            err=True,
        )
        for group in shared:
            typer.echo("  " + ", ".join(group), err=True)
        typer.echo(
            "  Give each its own value: `wip-deploy rotate-key <key name> --name "
            f"{deployment.metadata.name}` generates a fresh one (an app's key is "
            "app-<app>; the master key is --secret api-key).",
            err=True,
        )
        raise typer.Exit(2)
    if persist:
        _persist_generated_secrets(deployment, secrets)
    # An operator-supplied secret the store lacks leaves its vars unset; say
    # so, or a misplaced or misnamed file looks like "no key configured".
    readers = operator_secret_readers(deployment, components, apps_list)
    for name, owners in sorted(readers.items()):
        if name in secrets.values:
            continue
        for owner, var in owners:
            typer.echo(
                f"note: {owner}: {var} not set — no secret {name!r} at "
                f"{Path(location) / name}",
                err=True,
            )
    return secrets


def _known_secret_digests(
    deployment: Deployment, install_dir: Path
) -> dict[str, str]:
    """Secret name -> digest of the value this install is known to run.

    Two sources: the digests the last apply recorded in the deployer-state,
    and on k8s the live `wip-secrets` Secret, which wins where both name a
    secret (it is what the pods read on their next start). Values never
    leave this function; only their digests do.
    """
    known = dict(_load_state_secret_digests(install_dir))
    k8s = deployment.spec.platform.k8s
    if deployment.spec.target == "k8s" and k8s is not None:
        try:
            live = read_live_secrets(k8s.namespace)
        except LiveSecretReadUnavailable as e:
            # Unknown, not absent. Proceeding on the host record alone would let
            # the drift guard certify an install against a cluster it never read,
            # which is how a rotated or missing live Secret passes as in step.
            typer.echo(
                f"error: {e}",
                err=True,
            )
            typer.echo(
                f"  The secret-drift check needs the live wip-secrets in "
                f"{k8s.namespace!r} to know what this install actually runs. "
                f"Confirm this host can read it with `kubectl auth can-i get "
                f"secrets/wip-secrets -n {k8s.namespace}` (on the kubeconfig and "
                f"context this install uses); or, if the cluster is deliberately "
                f"unreachable and the store on this host is authoritative, record "
                f"it with `wip-deploy secrets accept --name "
                f"{deployment.metadata.name}`.",
                err=True,
            )
            raise typer.Exit(2) from e
        if live:
            known.update({name: secret_digest(v) for name, v in live.items()})
    return known


def _load_state_secret_digests(install_dir: Path) -> dict[str, str]:
    target = install_dir / _DEPLOYMENT_STATE_FILENAME
    try:
        raw = json.loads(target.read_text()).get("secret_digests")
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _render_tree(
    deployment: Deployment,
    components: list[Component],
    apps_list: list[App],
    secrets: ResolvedSecrets,
    *,
    repo_root: Path | None,
    show_notes: bool = False,
) -> FileTree:
    """The target's render, plus the stamp naming the deployer and checkout
    that produced it (`render-stamp`): a lost state is rebuilt by comparing
    a render with this tree, and an exact comparison needs the same checkout."""
    tree = _render_target_tree(
        deployment, components, apps_list, secrets,
        repo_root=repo_root, show_notes=show_notes,
    )
    tree.add(RENDER_STAMP, render_stamp_text(repo_root))
    return tree


def _render_target_tree(
    deployment: Deployment,
    components: list[Component],
    apps_list: list[App],
    secrets: ResolvedSecrets,
    *,
    repo_root: Path | None,
    show_notes: bool = False,
) -> FileTree:
    """Dispatch to the right renderer for the deployment's target.

    `show_notes` prints the dev render's notes (components that need a
    restart after an edit, an app source built without a Dockerfile.dev).
    The verbs that create the stack or set an app source pass it; every
    other re-render would only repeat them.

    `repo_root` is the checkout the caller resolved for discovery (and
    stamps into the deployer-state). The dev target bind-mounts its source
    from it, so it must be that same root — never a fresh lookup from the
    cwd, which would mount whichever clone the command happens to run in.
    Compose and k8s render image references and ignore it.
    """
    if deployment.spec.target == "compose":
        return render_compose(deployment, components, apps_list, secrets)
    if deployment.spec.target == "k8s":
        return render_k8s(deployment, components, apps_list, secrets)
    if deployment.spec.target == "dev":
        dev_plat = deployment.spec.platform.dev
        if dev_plat is None or dev_plat.mode != "simple":
            typer.echo(
                f"error: dev target requires mode='simple'; got "
                f"{dev_plat.mode if dev_plat else None!r}",
                err=True,
            )
            raise typer.Exit(2)
        if repo_root is None:
            typer.echo(
                "error: cannot resolve the WIP repo root for the dev target's "
                "source mounts — pass --repo-root <path>",
                err=True,
            )
            raise typer.Exit(1)
        tree = render_dev_simple(
            deployment, components, apps_list, secrets, repo_root=repo_root,
        )
        if show_notes:
            for note in tree.notes:
                typer.echo(f"note: {note}", err=True)
        return tree
    typer.echo(
        f"error: renderer for target={deployment.spec.target!r} not implemented yet",
        err=True,
    )
    raise typer.Exit(2)


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":
    main()
