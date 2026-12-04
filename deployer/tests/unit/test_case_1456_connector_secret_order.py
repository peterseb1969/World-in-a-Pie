"""`connector add` settles the secret backend before it reads the secret.

On an install whose secret backend is not `file`, the verb read the secret —
`--secret-file -` takes stdin, so on a terminal it waited for input with no
message — and refused the backend a line later, throwing the secret away, instead
of the exit 2 naming the backend. `connector set-secret` has always checked the
backend first; the two now agree.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from wip_deploy.cli import _load_deployment, _persist_deployment

from .test_dex_connectors import _install, _invoke

REPO_ROOT = Path(__file__).resolve().parents[3]


def _non_file_backend_install(tmp_path: Path) -> Path:
    """An install whose spec names a secret backend the file verbs refuse.

    `sops` rather than `k8s-secret`: the spec validator ties the latter to
    target='k8s', and this install is compose.
    """
    install = _install(tmp_path)
    deployment = _load_deployment(install)
    secrets = deployment.spec.secrets.model_copy(update={"backend": "sops", "location": None})
    spec = deployment.spec.model_copy(update={"secrets": secrets})
    _persist_deployment(deployment.model_copy(update={"spec": spec}), install, repo_root=REPO_ROOT)
    return install


def test_connector_add_refuses_a_non_file_backend_before_reading_stdin(tmp_path: Path) -> None:
    install = _non_file_backend_install(tmp_path)
    read_secret = MagicMock(name="_read_secret_source")
    with patch("wip_deploy.cli._read_secret_source", read_secret):
        result = _invoke(
            install, "connector", "add", "google", "--type", "oidc", "--display-name", "Google",
            "--config", "issuer=https://accounts.google.com", "--config", "clientID=abc",
            "--secret-file", "-", input="a-secret-this-verb-never-uses\n",
        )
    assert result.exit_code == 2, result.output
    assert "file secret backend" in result.output, result.output
    assert "'sops'" in result.output, result.output
    read_secret.assert_not_called()
    assert "a-secret-this-verb-never-uses" not in result.output
