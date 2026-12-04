"""The container runtime CLI follows the compose command the apply uses.

A host can carry both CLIs. The apply drives the stack through its compose
command (podman-compose, else `docker compose`), so every runtime call that
reaches the stack's containers — the proxy reload, its warning, export-ca —
uses the CLI matching that command, not whichever CLI happens to be on PATH.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from wip_deploy.apply import _deliver_proxy_configs, runtime_cli


def _which(*present: str):
    return lambda name: f"/usr/bin/{name}" if name in present else None


def test_docker_compose_with_a_podman_cli_on_path_uses_docker() -> None:
    with patch("wip_deploy.apply.shutil.which", side_effect=_which("podman", "docker")):
        assert runtime_cli() == "docker"


def test_podman_compose_uses_podman() -> None:
    with patch("wip_deploy.apply.shutil.which",
               side_effect=_which("podman-compose", "podman", "docker")):
        assert runtime_cli() == "podman"


def test_no_compose_command_means_no_runtime() -> None:
    with patch("wip_deploy.apply.shutil.which", side_effect=_which("podman")):
        assert runtime_cli() is None


def test_export_ca_reads_the_ca_through_the_apply_runtime() -> None:
    from wip_deploy.export_ca import _runtime

    with patch("wip_deploy.apply.shutil.which", side_effect=_which("podman", "docker")):
        assert _runtime() == "docker"


def test_a_refused_reload_on_a_docker_host_names_docker_logs(tmp_path, capsys) -> None:
    caddy = tmp_path / "config/caddy/Caddyfile"
    caddy.parent.mkdir(parents=True)
    with (
        patch("wip_deploy.apply.shutil.which", side_effect=_which("docker")),
        patch("wip_deploy.apply.subprocess.run", return_value=MagicMock(returncode=1)) as run,
    ):
        caddy.write_text("edge")
        _deliver_proxy_configs(tmp_path, "tc01", started=set(), reload=True)
    assert run.call_args_list[0].args[0][:2] == ["docker", "exec"]
    err = capsys.readouterr().err
    assert "`docker logs tc01_wip-caddy` says why" in err
    assert "podman logs" not in err
    assert "if it is running, it still serves its previous config" in err
