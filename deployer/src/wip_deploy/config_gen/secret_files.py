"""Operator secrets delivered to a container as files (`as_file: true`).

An optional env var declared as

    {from_secret: <name>, supplied_by: operator, as_file: true}

receives the path `/etc/wip-files/<name>` instead of the secret's value, and
the container gets the secret there, read-only. A variable that names a file
(`NODE_EXTRA_CA_CERTS`, say) is how an app takes a certificate or other
file-shaped input from the operator.

The rules every renderer follows, decided here once:

- Only the containers that declare the var mount the file, and only the
  files they declare: an app trusts an extra CA only when its manifest asks.
- The file is mounted only when the operator has put the secret in the
  install's store. The var is then present in the owner's resolved env;
  absent, env resolution drops the var (the operator-secret rule) and
  nothing is mounted, so an install without the secret renders as before.
- compose and dev render the content into the install's tree
  (`config/files/<name>`, mode 0o644: a container that does not run as root
  cannot read a 0o600 file) and bind it read-only. k8s mounts the key from
  the install's `wip-secrets` Secret, which holds every collected value, as
  a directory with only the owner's keys.
- The content feeds the owner's config hash (`config_hash.py`), so a new
  file restarts the containers that read it: a process reads such a file
  at start.
"""

from __future__ import annotations

from pathlib import Path

from wip_deploy.spec.app import App
from wip_deploy.spec.component import Component

SECRET_FILES_CONTAINER_DIR = "/etc/wip-files"
SECRET_FILES_RENDER_DIR = "config/files"


def container_path(secret: str) -> str:
    """Where a container finds the file of `secret`."""
    return f"{SECRET_FILES_CONTAINER_DIR}/{secret}"


def declared_secret_files(owner: Component | App) -> dict[str, str]:
    """Env var -> secret, for the optional vars `owner` takes as files."""
    return {
        ev.name: ev.source.from_secret
        for ev in owner.spec.env.optional
        if ev.source.as_file and ev.source.from_secret is not None
    }


def mounted_secret_files(owner: Component | App, env_names: set[str]) -> list[str]:
    """The secrets `owner` mounts as files: those it declares whose var
    survived env resolution (`env_names`), which is exactly when the secret
    is in the store. Sorted, so renders are stable."""
    return sorted({
        secret for var, secret in declared_secret_files(owner).items() if var in env_names
    })


def compose_binds(owner: Component | App, env_names: set[str]) -> list[str]:
    """compose/dev volume entries for `owner`'s secret files: each rendered
    file bound read-only at its container path."""
    return [
        f"./{SECRET_FILES_RENDER_DIR}/{secret}:{container_path(secret)}:ro"
        for secret in mounted_secret_files(owner, env_names)
    ]


def rendered_secret_files(
    owners: list[Component | App],
    env_names_by_owner: dict[str, set[str]],
    values: dict[str, str],
) -> dict[str, str]:
    """Install-tree path -> content for every secret file some owner mounts
    (compose/dev). Owners without resolved env (inactive) mount nothing. A
    PEM's final newline is restored if the secret store dropped it."""
    out: dict[str, str] = {}
    for owner in owners:
        names = env_names_by_owner.get(owner.metadata.name)
        if names is None:
            continue
        for secret in mounted_secret_files(owner, names):
            content = values[secret]
            out[f"{SECRET_FILES_RENDER_DIR}/{secret}"] = (
                content if content.endswith("\n") else content + "\n"
            )
    return out


def declared_secret_file_paths(owners: list[Component | App]) -> set[str]:
    """Install-tree paths of every secret file any owner declares (compose/dev).
    The renderers mark them obsolete: a file no owner mounts any more (the
    secret was removed, or the app disabled) is deleted from the install,
    while one rendered by this same render is kept."""
    return {
        f"{SECRET_FILES_RENDER_DIR}/{secret}"
        for owner in owners
        for secret in declared_secret_files(owner).values()
    }


def file_only_secrets(rendered: dict[str, str], env_secret_refs: set[str]) -> set[str]:
    """Secrets rendered as files that no container reads as an env value.
    compose/dev leave them out of `.env`: it exists for `${VAR}`
    interpolation, and a multi-line value (a PEM) breaks its parsing."""
    return {Path(path).name for path in rendered} - env_secret_refs
