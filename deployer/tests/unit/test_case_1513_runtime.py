"""The container runtime CLI every apply path drives is podman.

wip-deploy requires podman + podman-compose, so there is one runtime:
every runtime call that reaches the stack's containers — the container
listing and wipe, the proxy reload and its warning, export-ca — uses
podman, and reports it is unavailable when podman is not on PATH.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from wip_deploy.apply import _deliver_proxy_configs, runtime_cli


def _which(*present: str):
    return lambda name: f"/usr/bin/{name}" if name in present else None


def test_runtime_cli_is_podman_when_podman_is_on_path() -> None:
    with patch("wip_deploy.apply.shutil.which",
               side_effect=_which("podman-compose", "podman")):
        assert runtime_cli() == "podman"


def test_runtime_cli_needs_nothing_besides_podman() -> None:
    """The runtime call reaches containers, not compose: podman alone is
    enough, with or without podman-compose on PATH."""
    with patch("wip_deploy.apply.shutil.which", side_effect=_which("podman")):
        assert runtime_cli() == "podman"


def test_no_podman_means_no_runtime() -> None:
    with patch("wip_deploy.apply.shutil.which", side_effect=_which()):
        assert runtime_cli() is None


def test_docker_alone_is_not_a_runtime() -> None:
    with patch("wip_deploy.apply.shutil.which", side_effect=_which("docker")):
        assert runtime_cli() is None


def test_export_ca_reads_the_ca_through_podman() -> None:
    from wip_deploy.export_ca import _runtime

    with patch("wip_deploy.apply.shutil.which", side_effect=_which("podman")):
        assert _runtime() == "podman"


def test_the_reload_runs_podman(tmp_path) -> None:
    caddy = tmp_path / "config/caddy/Caddyfile"
    caddy.parent.mkdir(parents=True)
    with (
        patch("wip_deploy.apply.shutil.which", side_effect=_which("podman")),
        patch("wip_deploy.apply.subprocess.run", return_value=MagicMock(returncode=1)) as run,
    ):
        caddy.write_text("edge")
        _deliver_proxy_configs(tmp_path, "tc01", started=set(), reload=True)
    assert run.call_args_list[0].args[0][:2] == ["podman", "exec"]
