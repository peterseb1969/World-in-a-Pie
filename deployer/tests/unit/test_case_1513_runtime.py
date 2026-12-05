"""The container runtime is one decision for the whole install.

The install's saved spec records its runtime (podman or docker); the verb
selects it before the first container call, and every helper asks
`wip_deploy.runtime` for the compose command and the CLI instead of
choosing on its own. A host with both runtimes never mixes them within one
install: the record decides.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from wip_deploy import runtime
from wip_deploy.apply import _deliver_proxy_configs, runtime_cli
from wip_deploy.runtime import ContainerRuntimeError


def _which(*present: str):
    return lambda name: f"/usr/bin/{name}" if name in present else None


# ── the decision itself ──────────────────────────────────────────────


def test_resolve_accepts_the_two_runtimes() -> None:
    assert runtime.resolve("podman") == "podman"
    assert runtime.resolve("docker") == "docker"


def test_resolve_refuses_anything_else() -> None:
    with pytest.raises(ContainerRuntimeError, match="podman or docker"):
        runtime.resolve("containerd")


def test_current_without_a_selection_is_an_error() -> None:
    runtime.reset_for_tests()
    with pytest.raises(ContainerRuntimeError, match="before the install's runtime"):
        runtime.current()


def test_select_is_idempotent() -> None:
    runtime.select("docker")
    runtime.select("docker")
    assert runtime.current() == "docker"


# ── the compose command and the CLI ─────────────────────────────────


def test_compose_cmd_podman() -> None:
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which("podman-compose")):
        assert runtime.compose_cmd("podman") == ["podman-compose", "--parallel", "4"]


def test_compose_cmd_docker() -> None:
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which("docker")):
        assert runtime.compose_cmd("docker") == ["docker", "compose"]


def test_compose_cmd_refuses_when_the_tool_is_absent() -> None:
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which()):
        with pytest.raises(ContainerRuntimeError, match="podman-compose is required"):
            runtime.compose_cmd("podman")
        with pytest.raises(ContainerRuntimeError, match="docker compose is required"):
            runtime.compose_cmd("docker")


def test_compose_cmd_reads_the_selected_runtime() -> None:
    runtime.select("docker")
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which("docker")):
        assert runtime.compose_cmd() == ["docker", "compose"]


def test_cli_returns_the_runtime_or_none() -> None:
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which("podman")):
        assert runtime.cli("podman") == "podman"
        assert runtime.cli("docker") is None


def test_cli_reads_the_selected_runtime() -> None:
    runtime.select("docker")
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which("podman")):
        assert runtime.cli() is None


def test_compose_tool_names() -> None:
    assert runtime.compose_tool("podman") == "podman-compose"
    assert runtime.compose_tool("docker") == "docker compose"


# ── the saved record ─────────────────────────────────────────────────


def _write_state(install_dir: Path, spec: dict) -> None:
    install_dir.mkdir(parents=True, exist_ok=True)
    (install_dir / "deployment.deployer-state").write_text(
        json.dumps({"wip_deploy_format_version": 6, "deployment": {"spec": spec}})
    )


def test_for_install_reads_the_recorded_runtime(tmp_path: Path) -> None:
    _write_state(tmp_path, {"target": "compose", "runtime": "docker"})
    assert runtime.for_install(tmp_path) == "docker"


def test_for_install_defaults_to_podman(tmp_path: Path) -> None:
    """No state, or a state from before the field: podman, the only runtime
    such an install could have been made with."""
    assert runtime.for_install(tmp_path) == "podman"
    _write_state(tmp_path, {"target": "compose"})
    assert runtime.for_install(tmp_path) == "podman"


def test_for_install_ignores_an_unreadable_state(tmp_path: Path) -> None:
    (tmp_path / "deployment.deployer-state").write_text("not json")
    assert runtime.for_install(tmp_path) == "podman"


# ── the helpers ask the module ──────────────────────────────────────


def test_runtime_cli_follows_the_selection() -> None:
    runtime.select("docker")
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which("docker")):
        assert runtime_cli() == "docker"


def test_docker_alone_is_not_a_podman_runtime() -> None:
    """A podman install on a host with only docker has no runtime to ask:
    the CLI is None, never a docker call."""
    runtime.select("podman")
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which("docker")):
        assert runtime_cli() is None


def test_export_ca_reads_the_ca_through_the_selected_runtime() -> None:
    from wip_deploy.export_ca import _runtime

    runtime.select("docker")
    with patch("wip_deploy.runtime.shutil.which", side_effect=_which("docker")):
        assert _runtime() == "docker"


def test_the_reload_runs_the_selected_runtime(tmp_path) -> None:
    caddy = tmp_path / "config/caddy/Caddyfile"
    caddy.parent.mkdir(parents=True)
    runtime.select("docker")
    with (
        patch("wip_deploy.runtime.shutil.which", side_effect=_which("docker")),
        patch("wip_deploy.apply.subprocess.run", return_value=MagicMock(returncode=1)) as run,
    ):
        caddy.write_text("edge")
        _deliver_proxy_configs(tmp_path, "tc01", started=set(), reload=True)
    assert run.call_args_list[0].args[0][:2] == ["docker", "exec"]
