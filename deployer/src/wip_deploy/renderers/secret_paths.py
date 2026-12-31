"""The rendered files that hold secret values, on any target.

`nuke --remove-secrets` deletes them with the secret store: a teardown has no
rendered tree to ask, and a file of an earlier render may still be there. A
test renders every target and fails when a file holding a secret value is
missing here.
"""

from __future__ import annotations

from pathlib import Path

from wip_deploy.config_gen.api_keys import API_KEYS_RENDER_PATH, LEGACY_API_KEYS_RENDER_PATH
from wip_deploy.config_gen.secret_files import SECRET_FILES_RENDER_DIR

SECRET_RENDER_PATHS = (
    # compose and dev
    ".env",
    API_KEYS_RENDER_PATH,
    LEGACY_API_KEYS_RENDER_PATH,
    "config/dex/config.yaml",
    "config/garage/garage.toml",
    # k8s; configmaps.yaml carries Dex's config, with its client secrets
    "secrets.yaml",
    "api-keys-secret.yaml",
    "configmaps.yaml",
)


def rendered_secret_files(install_dir: Path) -> list[Path]:
    """The files in `install_dir` that hold secret values, as rendered."""
    files = [install_dir / p for p in SECRET_RENDER_PATHS]
    files += sorted((install_dir / SECRET_FILES_RENDER_DIR).glob("*"))
    return [p for p in files if p.is_file()]
