"""Tests for nuke.py.

Covers the dry-runnable logic (resource classification) and the
orchestration shape (how it invokes podman). Uses `monkeypatch` to stub
subprocess so tests don't need a real podman install.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from wip_deploy.cli import _echo_nuke_result
from wip_deploy.nuke import (
    NukeError,
    _images_in_compose,
    _looks_like_wip_image,
    _looks_like_wip_pod,
    _looks_like_wip_volume,
    _networks_in_compose,
    has_k8s_install,
    nuke_install_dir,
    nuke_k8s_install_dir,
    nuke_purge_all,
)

# ────────────────────────────────────────────────────────────────────
# Resource classification
# ────────────────────────────────────────────────────────────────────


class TestPodClassification:
    @pytest.mark.parametrize(
        "name",
        [
            "pod_wip-demo",
            "pod_wip-deploy",
            "pod_wip-foo-bar",
            "pod_docker-compose",
            "pod_registry",
            "pod_def-store",
            "pod_document-store",
            "pod_auth-gateway",
        ],
    )
    def test_matches(self, name: str) -> None:
        assert _looks_like_wip_pod(name) is True

    @pytest.mark.parametrize(
        "name",
        ["pod_unrelated", "pod_redis", "random-pod", "", "wip-only-no-prefix"],
    )
    def test_does_not_match(self, name: str) -> None:
        assert _looks_like_wip_pod(name) is False


class TestVolumeClassification:
    @pytest.mark.parametrize(
        "name",
        [
            "wip-mongo-data",
            "wip-postgres-data",
            "wip-demo_wip-mongo-data",
            "default_wip-caddy-data",
            "wip-deploy_wip-dex-data",
        ],
    )
    def test_matches(self, name: str) -> None:
        assert _looks_like_wip_volume(name) is True

    @pytest.mark.parametrize(
        "name",
        [
            "",
            "redis-data",
            "690c8d3431d01aa777356304af8ead3229a14087c6fb36b4e97294a5ac02babd",
            "myapp_data",
        ],
    )
    def test_does_not_match(self, name: str) -> None:
        assert _looks_like_wip_volume(name) is False


# ────────────────────────────────────────────────────────────────────
# nuke_install_dir — error paths
# ────────────────────────────────────────────────────────────────────


class TestNukeInstallDirErrors:
    def test_missing_dir_raises(self, tmp_path: Path) -> None:
        with pytest.raises(NukeError, match="does not exist"):
            nuke_install_dir(tmp_path / "nosuch")

    def test_missing_compose_file_raises(self, tmp_path: Path) -> None:
        (tmp_path / "empty").mkdir()
        with pytest.raises(NukeError, match="no docker-compose"):
            nuke_install_dir(tmp_path / "empty")

    def test_without_podman_compose_raises(self, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
        """A podman install needs podman-compose: the refusal surfaces as a
        NukeError, before any compose down."""
        install = tmp_path / "install"
        install.mkdir()
        (install / "docker-compose.yaml").write_text("services: {}\n")
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: None)
        with pytest.raises(NukeError, match="podman-compose is required"):
            nuke_install_dir(install)

    def test_docker_install_needs_docker(self, tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
        """An install whose saved spec records docker drives docker compose;
        without docker on PATH the refusal names it, before any compose down."""
        install = tmp_path / "install"
        install.mkdir()
        (install / "docker-compose.yaml").write_text("services: {}\n")
        (install / "deployment.deployer-state").write_text(
            '{"deployment": {"spec": {"target": "compose", "runtime": "docker"}}}'
        )
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: None)
        with pytest.raises(NukeError, match="docker compose is required"):
            nuke_install_dir(install)


# ────────────────────────────────────────────────────────────────────
# nuke_install_dir — success path with stubbed subprocess
# ────────────────────────────────────────────────────────────────────


class TestNukeInstallDirSuccess:
    def _make_install_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "install"
        d.mkdir()
        (d / "docker-compose.yaml").write_text("services: {}\n")
        return d

    def test_basic_down_runs_compose_without_v(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, cwd, check):  # type: ignore[no-untyped-def]
            calls.append(cmd)
            import subprocess

            return subprocess.CompletedProcess(cmd, returncode=0)

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: "/usr/bin/podman-compose")

        install = self._make_install_dir(tmp_path)
        report = nuke_install_dir(install, remove_data=False)

        assert report.compose_down_ran is True
        # No -v flag
        assert "-v" not in calls[0]

    def test_remove_data_adds_minus_v(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, cwd, check):  # type: ignore[no-untyped-def]
            calls.append(cmd)
            import subprocess

            return subprocess.CompletedProcess(cmd, returncode=0)

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: "/usr/bin/podman-compose")

        install = self._make_install_dir(tmp_path)
        nuke_install_dir(install, remove_data=True)
        assert "-v" in calls[0]

    def test_remove_secrets_removes_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "wip_deploy.nuke.subprocess.run",
            lambda *a, **kw: __import__("subprocess").CompletedProcess(a, returncode=0),
        )
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: "/usr/bin/podman-compose")

        install = self._make_install_dir(tmp_path)
        secrets = tmp_path / "secrets"
        secrets.mkdir()
        (secrets / "api-key").write_text("value")

        report = nuke_install_dir(
            install, remove_secrets=True, secrets_location=secrets
        )
        assert not secrets.exists()
        assert report.secrets_dir_removed == secrets

    def test_prefers_production_compose_file_when_primary_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """v1 installs have docker-compose.production.yml, not
        docker-compose.yaml."""
        captured: list[list[str]] = []

        def fake_run(cmd, cwd, check):  # type: ignore[no-untyped-def]
            captured.append(cmd)
            import subprocess

            return subprocess.CompletedProcess(cmd, returncode=0)

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: "/usr/bin/podman-compose")

        install = tmp_path / "v1install"
        install.mkdir()
        (install / "docker-compose.production.yml").write_text("services: {}\n")

        nuke_install_dir(install)
        # -f flag is followed by the filename
        cmd = captured[0]
        idx = cmd.index("-f")
        assert cmd[idx + 1] == "docker-compose.production.yml"


# ────────────────────────────────────────────────────────────────────
# nuke_purge_all — with stubbed podman
# ────────────────────────────────────────────────────────────────────


class TestPurgeAll:
    @staticmethod
    def _only_podman(monkeypatch: pytest.MonkeyPatch) -> None:
        """Podman on PATH, docker not: purge-all sweeps podman alone."""
        monkeypatch.setattr(
            "wip_deploy.runtime.shutil.which",
            lambda name: "/usr/bin/podman" if name == "podman" else None,
        )

    def test_dry_run_does_not_mutate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dry-run reports what would be removed but never invokes a
        destructive runtime command."""
        call_log: list[tuple[str, ...]] = []

        def fake_ls_names(runtime, args):  # type: ignore[no-untyped-def]
            if args[0] == "ps":
                return ["wip-mongodb", "wip-registry"]
            if args[0] == "pod":
                return ["pod_docker-compose", "pod_other", "pod_wip-demo"]
            if args[0] == "volume":
                return ["wip-mongo-data", "some-anonymous"]
            return []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            import subprocess
            call_log.append(tuple(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self._only_podman(monkeypatch)
        monkeypatch.setattr("wip_deploy.nuke._ls_names", fake_ls_names)
        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)

        report = nuke_purge_all(remove_data=True, dry_run=True, install_root=tmp_path)

        # Report: containers + pods (wip-ish) + volumes (wip-ish)
        assert report.containers_removed == ["wip-mongodb", "wip-registry"]
        assert set(report.pods_removed) == {"pod_docker-compose", "pod_wip-demo"}
        assert report.volumes_removed == ["wip-mongo-data"]
        # No mutating calls happened
        assert call_log == []

    def test_live_run_invokes_destructive_commands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        call_log: list[tuple[str, ...]] = []

        def fake_ls_names(runtime, args):  # type: ignore[no-untyped-def]
            if args[0] == "ps":
                return ["wip-x"]
            if args[0] == "pod":
                return ["pod_wip-y"]
            return []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            import subprocess
            call_log.append(tuple(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self._only_podman(monkeypatch)
        monkeypatch.setattr("wip_deploy.nuke._ls_names", fake_ls_names)
        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)

        nuke_purge_all(remove_data=False, install_root=tmp_path)

        # Exactly two destructive calls: rm containers, pod rm — through podman.
        cmds = [c[1] for c in call_log]
        assert cmds == ["rm", "pod"]
        assert all(c[0] == "podman" for c in call_log)

    def test_no_remove_data_skips_volume_scan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queried: list[str] = []

        def fake_ls_names(runtime, args):  # type: ignore[no-untyped-def]
            queried.append(args[0])
            return []

        self._only_podman(monkeypatch)
        monkeypatch.setattr("wip_deploy.nuke._ls_names", fake_ls_names)
        monkeypatch.setattr(
            "wip_deploy.nuke.subprocess.run",
            lambda cmd, **kw: __import__("subprocess").CompletedProcess(cmd, 0),
        )

        nuke_purge_all(remove_data=False, install_root=tmp_path)

        # ps, pod, network scanned; volume not (no --remove-data)
        assert "ps" in queried
        assert "pod" in queried
        assert "network" in queried
        assert "volume" not in queried

    def test_a_docker_only_host_is_swept_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """purge-all is host-wide: a host with only docker sweeps docker,
        and never a pod (docker has none)."""
        queried: list[tuple[str, str]] = []

        def fake_ls_names(runtime, args):  # type: ignore[no-untyped-def]
            queried.append((runtime, args[0]))
            return []

        monkeypatch.setattr(
            "wip_deploy.runtime.shutil.which",
            lambda name: "/usr/bin/docker" if name == "docker" else None,
        )
        monkeypatch.setattr("wip_deploy.nuke._ls_names", fake_ls_names)
        monkeypatch.setattr(
            "wip_deploy.nuke.subprocess.run",
            lambda cmd, **kw: __import__("subprocess").CompletedProcess(cmd, 0),
        )

        nuke_purge_all(remove_data=True, install_root=tmp_path)

        # Every scan runs against docker; no pod scan (podman's).
        assert all(rt == "docker" for rt, _ in queried)
        assert ("docker", "ps") in queried
        assert not any(kind == "pod" for _, kind in queried)


# ────────────────────────────────────────────────────────────────────
# purge-all + --remove-secrets (CASE-387)
#
# The bug: `nuke --purge-all --remove-secrets` silently dropped the
# secrets removal, so a surviving secrets/api-key made the next install
# reuse the same master key. purge-all is host-wide, so its secrets
# removal sweeps every install's secrets/ dir under the install root.
# ────────────────────────────────────────────────────────────────────


class TestPurgeAllRemoveSecrets:
    @staticmethod
    def _stub_podman(monkeypatch: pytest.MonkeyPatch) -> None:
        """No containers/pods/volumes/images on the host — isolate the
        secrets-removal behaviour from the resource sweep."""
        monkeypatch.setattr(
            "wip_deploy.runtime.shutil.which",
            lambda name: "/usr/bin/podman" if name == "podman" else None,
        )
        monkeypatch.setattr("wip_deploy.nuke._ls_names", lambda runtime, args: [])
        monkeypatch.setattr(
            "wip_deploy.nuke.subprocess.run",
            lambda cmd, **kw: __import__("subprocess").CompletedProcess(cmd, 0),
        )

    @staticmethod
    def _make_install_root(tmp_path: Path, names: list[str]) -> Path:
        """Build a fake ~/.wip-deploy/ with one install dir per name, each
        carrying a secrets/api-key."""
        root = tmp_path / ".wip-deploy"
        root.mkdir()
        for name in names:
            secrets = root / name / "secrets"
            secrets.mkdir(parents=True)
            (secrets / "api-key").write_text("master-key-value")
        return root

    def test_removes_secrets_dir_for_every_install(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_podman(monkeypatch)
        root = self._make_install_root(tmp_path, ["default", "wip-dev-local"])

        report = nuke_purge_all(remove_secrets=True, install_root=root)

        assert not (root / "default" / "secrets").exists()
        assert not (root / "wip-dev-local" / "secrets").exists()
        assert sorted(report.secrets_dirs_removed) == [
            root / "default" / "secrets",
            root / "wip-dev-local" / "secrets",
        ]

    def test_without_remove_secrets_leaves_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_podman(monkeypatch)
        root = self._make_install_root(tmp_path, ["default"])

        report = nuke_purge_all(remove_secrets=False, install_root=root)

        assert (root / "default" / "secrets").exists()
        assert report.secrets_dirs_removed == []

    def test_dry_run_reports_but_preserves(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_podman(monkeypatch)
        root = self._make_install_root(tmp_path, ["default"])

        report = nuke_purge_all(
            remove_secrets=True, install_root=root, dry_run=True
        )

        # Reported as would-remove, but the dir survives the dry run.
        assert (root / "default" / "secrets").exists()
        assert report.secrets_dirs_removed == [root / "default" / "secrets"]

    def test_install_without_secrets_dir_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_podman(monkeypatch)
        root = tmp_path / ".wip-deploy"
        root.mkdir()
        # An install dir with no secrets/ subdir (e.g. a k8s-secrets install).
        (root / "no-secrets-install").mkdir()
        secrets = root / "has-secrets" / "secrets"
        secrets.mkdir(parents=True)
        (secrets / "api-key").write_text("v")

        report = nuke_purge_all(remove_secrets=True, install_root=root)

        assert report.secrets_dirs_removed == [root / "has-secrets" / "secrets"]

    def test_missing_install_root_is_noop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_podman(monkeypatch)
        report = nuke_purge_all(
            remove_secrets=True, install_root=tmp_path / "nonexistent"
        )
        assert report.secrets_dirs_removed == []


# ────────────────────────────────────────────────────────────────────
# Image classification + parsing
# ────────────────────────────────────────────────────────────────────


class TestImageClassification:
    @pytest.mark.parametrize(
        "image",
        [
            "wip-registry:dev",
            "registry:dev",
            "def-store:latest",
            "mcp-server:dev",
            "auth-gateway:1.2.3",
            "ghcr.io/peterseb1969/wip-registry:v1.1.0",
            "ghcr.io/peterseb1969/registry:v1.1.0",
            "localhost/mcp-server:dev",
            "docker.io/some-org/wip-foo:latest",
        ],
    )
    def test_matches(self, image: str) -> None:
        assert _looks_like_wip_image(image) is True

    @pytest.mark.parametrize(
        "image",
        [
            "mongo:7.0",
            "postgres:16",
            "minio/minio:latest",
            "ghcr.io/random/totally-unrelated:1.0",
            "alpine:3.19",
        ],
    )
    def test_does_not_match(self, image: str) -> None:
        assert _looks_like_wip_image(image) is False


class TestImagesInCompose:
    def test_collects_unique_image_values(self, tmp_path: Path) -> None:
        compose = tmp_path / "docker-compose.yaml"
        compose.write_text(
            """
services:
  registry:
    image: registry:dev
  def-store:
    image: def-store:dev
  mcp-server:
    image: mcp-server:dev
  also-mcp:
    image: mcp-server:dev
"""
        )
        images = _images_in_compose(compose)
        assert images == ["registry:dev", "def-store:dev", "mcp-server:dev"]

    def test_skips_services_without_image(self, tmp_path: Path) -> None:
        compose = tmp_path / "docker-compose.yaml"
        compose.write_text(
            """
services:
  built-locally:
    build: ./components/foo
  with-image:
    image: registry:dev
"""
        )
        assert _images_in_compose(compose) == ["registry:dev"]

    def test_returns_empty_for_malformed(self, tmp_path: Path) -> None:
        compose = tmp_path / "docker-compose.yaml"
        compose.write_text("not: [valid yaml structure")
        assert _images_in_compose(compose) == []


class TestNetworksInCompose:
    def test_uses_explicit_name_override(self, tmp_path: Path) -> None:
        compose = tmp_path / "docker-compose.yaml"
        compose.write_text(
            """
services: {}
networks:
  default-key:
    name: wip-network
  other:
    driver: bridge
"""
        )
        networks = _networks_in_compose(compose)
        # default-key has a name override → wip-network. other has no
        # override → uses the key.
        assert "wip-network" in networks
        assert "other" in networks


# ────────────────────────────────────────────────────────────────────
# remove_images integration via nuke_install_dir
# ────────────────────────────────────────────────────────────────────


class TestNukeInstallDirRemoveImages:
    def _make_install_dir_with_images(
        self, tmp_path: Path, images: list[str]
    ) -> Path:
        d = tmp_path / "install"
        d.mkdir()
        services = "\n".join(
            f"  svc{i}:\n    image: {img}" for i, img in enumerate(images)
        )
        (d / "docker-compose.yaml").write_text(
            f"services:\n{services}\nnetworks:\n  wip-network:\n    name: wip-network\n"
        )
        return d

    def test_remove_images_calls_rmi_for_each(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rmi_calls: list[list[str]] = []

        def fake_run(cmd, cwd=None, check=False, capture_output=False, text=False):  # type: ignore[no-untyped-def]
            import subprocess
            if "rmi" in cmd:
                rmi_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, returncode=0)

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        install = self._make_install_dir_with_images(
            tmp_path, ["registry:dev", "mcp-server:dev"]
        )
        report = nuke_install_dir(install, remove_images=True)

        assert sorted(report.images_removed) == ["mcp-server:dev", "registry:dev"]
        # Exactly one rmi call per image.
        assert len(rmi_calls) == 2

    def test_remove_images_off_skips_rmi(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rmi_calls: list[list[str]] = []

        def fake_run(cmd, cwd=None, check=False, capture_output=False, text=False):  # type: ignore[no-untyped-def]
            import subprocess
            if "rmi" in cmd:
                rmi_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        install = self._make_install_dir_with_images(tmp_path, ["registry:dev"])
        report = nuke_install_dir(install, remove_images=False)

        assert report.images_removed == []
        assert rmi_calls == []

    def test_network_sweep_attempts_each_declared(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        net_calls: list[list[str]] = []

        def fake_run(cmd, cwd=None, check=False, capture_output=False, text=False):  # type: ignore[no-untyped-def]
            import subprocess
            if "network" in cmd and "rm" in cmd:
                net_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        install = self._make_install_dir_with_images(tmp_path, ["registry:dev"])
        report = nuke_install_dir(install)

        # The compose declares one network (wip-network) — sweep tries to
        # remove it. Whether it succeeds depends on returncode=0 above.
        assert net_calls and net_calls[0][-1] == "wip-network"
        assert report.networks_removed == ["wip-network"]


# ────────────────────────────────────────────────────────────────────
# purge-all with images + networks
# ────────────────────────────────────────────────────────────────────


class TestPurgeAllImagesNetworks:
    def test_remove_images_collects_wip_images(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_ls_names(runtime, args):  # type: ignore[no-untyped-def]
            if args[0] == "ps":
                return []
            if args[0] == "pod":
                return []
            if args[0] == "network":
                return ["wip-network", "bridge", "host"]
            if args[0] == "images":
                return [
                    "registry:dev",
                    "mcp-server:dev",
                    "ghcr.io/peterseb1969/wip-registry:v1",
                    "mongo:7.0",
                    "postgres:16",
                ]
            return []

        rmi_calls: list[list[str]] = []
        net_calls: list[list[str]] = []

        def fake_run(cmd, cwd=None, check=False, capture_output=False, text=False):  # type: ignore[no-untyped-def]
            import subprocess
            if "rmi" in cmd:
                rmi_calls.append(cmd)
            if "network" in cmd and "rm" in cmd:
                net_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr(
            "wip_deploy.runtime.shutil.which",
            lambda name: "/usr/bin/podman" if name == "podman" else None,
        )
        monkeypatch.setattr("wip_deploy.nuke._ls_names", fake_ls_names)
        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)

        report = nuke_purge_all(remove_images=True, install_root=tmp_path)

        # All three wip-* images filtered in, mongo/postgres filtered out.
        assert sorted(report.images_removed) == [
            "ghcr.io/peterseb1969/wip-registry:v1",
            "mcp-server:dev",
            "registry:dev",
        ]
        assert len(rmi_calls) == 3
        # Networks: only wip-network filtered in (bridge + host filtered out).
        assert report.networks_removed == ["wip-network"]
        assert len(net_calls) == 1

    def test_dry_run_does_not_invoke_rmi(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_ls_names(runtime, args):  # type: ignore[no-untyped-def]
            if args[0] == "images":
                return ["registry:dev", "mongo:7.0"]
            if args[0] == "network":
                return ["wip-network"]
            return []

        rmi_calls: list[list[str]] = []

        def fake_run(cmd, cwd=None, check=False, capture_output=False, text=False):  # type: ignore[no-untyped-def]
            import subprocess
            if "rmi" in cmd:
                rmi_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr(
            "wip_deploy.runtime.shutil.which",
            lambda name: "/usr/bin/podman" if name == "podman" else None,
        )
        monkeypatch.setattr("wip_deploy.nuke._ls_names", fake_ls_names)
        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)

        report = nuke_purge_all(remove_images=True, dry_run=True, install_root=tmp_path)

        # Reported but not actually removed.
        assert report.images_removed == ["registry:dev"]
        assert report.networks_removed == ["wip-network"]
        assert rmi_calls == []


# ────────────────────────────────────────────────────────────────────
# k8s teardown (CASE-362)
# ────────────────────────────────────────────────────────────────────


class TestNukeK8sInstallDir:
    """`wip-deploy nuke --name <k8s-install>` teardown path. Mocks
    `kubectl` so tests don't need a real cluster."""

    def _make_install_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "install"
        d.mkdir()
        # k8s installs render manifests, not docker-compose.yaml. The
        # exact files don't matter for nuke_k8s_install_dir — it works
        # off the namespace, not the files.
        (d / "namespace.yaml").write_text("kind: Namespace\n")
        return d

    def test_basic_keeps_namespace_pvcs_and_secrets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without --remove-data the namespace stays: deleting it would
        cascade to the PVCs (the data). WIP's labelled workloads go."""
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(cmd)
            import subprocess
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        install = self._make_install_dir(tmp_path)
        report = nuke_k8s_install_dir(install, namespace="wip-kb")

        assert not any("namespace" in cmd for cmd in calls)
        assert len(calls) == 1
        (cmd,) = calls
        assert cmd[:2] == ["kubectl", "delete"]
        kinds = cmd[2].split(",")
        assert "persistentvolumeclaims" not in kinds and "secrets" not in kinds
        assert "deployments.apps" in kinds and "statefulsets.apps" in kinds
        assert cmd[cmd.index("-n") + 1] == "wip-kb"
        assert cmd[cmd.index("-l") + 1] == "app.kubernetes.io/part-of=wip"
        assert report.k8s_namespace_removed is None
        assert report.k8s_workloads_removed_from == "wip-kb"
        assert report.k8s_pvs_removed == []
        assert report.compose_down_ran is False

    def test_remove_data_deletes_namespace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(cmd)
            import subprocess
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        report = nuke_k8s_install_dir(
            self._make_install_dir(tmp_path), namespace="wip-kb", remove_data=True,
        )
        assert any(cmd[:4] == ["kubectl", "delete", "namespace", "wip-kb"] for cmd in calls)
        assert report.k8s_namespace_removed == "wip-kb"

    @pytest.mark.parametrize("remove_data", [False, True])
    def test_dry_run_runs_no_delete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remove_data: bool,
    ) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(cmd)
            import subprocess
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")
        install = self._make_install_dir(tmp_path)
        (install / "deployment.deployer-state").write_text("{}")

        report = nuke_k8s_install_dir(
            install, namespace="wip-kb", remove_data=remove_data, dry_run=True,
        )
        assert not any("delete" in cmd for cmd in calls)
        assert report.dry_run is True
        assert (install / "deployment.deployer-state").exists()
        assert "would be removed" in report.summary()

    def test_remove_data_deletes_pvs_bound_to_namespace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(cmd)
            import subprocess
            stdout = ""
            # The PV-list query returns the data shape jsonpath produces.
            if cmd[:3] == ["kubectl", "get", "pv"]:
                stdout = (
                    "wip-kb\tpvc-mongo-001\n"
                    "wip-kb\tpvc-postgres-002\n"
                    "other-ns\tpvc-unrelated-003\n"
                )
            return subprocess.CompletedProcess(
                cmd, returncode=0, stdout=stdout, stderr=""
            )

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        install = self._make_install_dir(tmp_path)
        report = nuke_k8s_install_dir(
            install, namespace="wip-kb", remove_data=True
        )

        # PVs in the target namespace got deleted (other-ns one didn't).
        assert report.k8s_pvs_removed == ["pvc-mongo-001", "pvc-postgres-002"]
        # The namespace delete still ran.
        assert report.k8s_namespace_removed == "wip-kb"
        # The unrelated PV was never targeted.
        assert not any(
            cmd[:4] == ["kubectl", "delete", "pv", "pvc-unrelated-003"]
            for cmd in calls
        )

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_a_failed_pv_listing_is_reported_as_not_checked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], dry_run: bool,
    ) -> None:
        import subprocess

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            if cmd[:3] == ["kubectl", "get", "pv"]:
                raise subprocess.CalledProcessError(1, cmd, stderr="Error: PVs are forbidden\n")
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        report = nuke_k8s_install_dir(
            self._make_install_dir(tmp_path), namespace="wip-kb", remove_data=True, dry_run=dry_run,
        )

        assert report.k8s_namespace_removed == "wip-kb"
        assert report.not_checked == ["PVs of namespace wip-kb (Error: PVs are forbidden)"]
        assert "`kubectl get pv`" in report.summary()
        _echo_nuke_result(report)
        assert capsys.readouterr().out.startswith("!")

    def test_pvs_that_stay_are_reported_with_reason_and_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            if cmd[:3] == ["kubectl", "get", "pv"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="wip-kb\tpv-gone\nwip-kb\tpv-refused\nwip-kb\tpv-stuck\n", stderr="",
                )
            if "pv-refused" in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr="Error: denied\n")
            if "pv-stuck" in cmd:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        report = nuke_k8s_install_dir(
            self._make_install_dir(tmp_path), namespace="wip-kb", remove_data=True,
        )

        assert report.k8s_pvs_removed == ["pv-gone"]
        assert report.failed[0] == "PV pv-refused (Error: denied)"
        assert report.failed[1].startswith("PV pv-stuck (no answer within")
        assert "`kubectl delete pv pv-refused pv-stuck`" in report.summary()

    def test_a_secrets_dir_that_stays_is_not_reported_as_removed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess
        monkeypatch.setattr(
            "wip_deploy.nuke.subprocess.run",
            lambda *a, **kw: subprocess.CompletedProcess(a, returncode=0, stdout="", stderr=""),
        )
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")
        monkeypatch.setattr("wip_deploy.nuke.shutil.rmtree", lambda *a, **kw: None)
        secrets = tmp_path / "secrets"
        secrets.mkdir()

        report = nuke_k8s_install_dir(
            self._make_install_dir(tmp_path), namespace="wip-kb",
            remove_secrets=True, secrets_location=secrets,
        )

        assert report.secrets_dir_removed is None
        assert report.failed == [f"secrets dir {secrets}"]

    def test_remove_secrets_removes_file_backend_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess
        monkeypatch.setattr(
            "wip_deploy.nuke.subprocess.run",
            lambda *a, **kw: subprocess.CompletedProcess(a, returncode=0, stdout="", stderr=""),
        )
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        install = self._make_install_dir(tmp_path)
        secrets = tmp_path / "secrets"
        secrets.mkdir()
        (secrets / "api-key").write_text("value")

        report = nuke_k8s_install_dir(
            install,
            namespace="wip-kb",
            remove_secrets=True,
            secrets_location=secrets,
        )
        assert not secrets.exists()
        assert report.secrets_dir_removed == secrets

    def test_missing_install_dir_raises(self, tmp_path: Path) -> None:
        with pytest.raises(NukeError, match="install dir does not exist"):
            nuke_k8s_install_dir(
                tmp_path / "nope", namespace="wip-kb"
            )

    def test_missing_kubectl_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # shutil.which returns None for kubectl → loud refusal.
        monkeypatch.setattr(
            "wip_deploy.nuke.shutil.which",
            lambda cmd: None if cmd == "kubectl" else f"/usr/bin/{cmd}",
        )
        install = self._make_install_dir(tmp_path)
        with pytest.raises(NukeError, match="kubectl is not available"):
            nuke_k8s_install_dir(install, namespace="wip-kb")

    def test_kubectl_delete_failure_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            import subprocess
            if cmd[:2] == ["kubectl", "delete"]:
                raise subprocess.CalledProcessError(returncode=1, cmd=cmd)
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

        install = self._make_install_dir(tmp_path)
        with pytest.raises(NukeError, match="kubectl delete of WIP workloads"):
            nuke_k8s_install_dir(install, namespace="wip-kb")
        with pytest.raises(NukeError, match="kubectl delete namespace"):
            nuke_k8s_install_dir(install, namespace="wip-kb", remove_data=True)


class TestHasK8sInstall:
    """Detect any k8s install under `~/.wip-deploy/` (CASE-362's
    --purge-all guard)."""

    def _write_state(
        self, install_dir: Path, target: str
    ) -> None:
        import json
        install_dir.mkdir(parents=True, exist_ok=True)
        (install_dir / "deployment.deployer-state").write_text(
            json.dumps(
                {
                    "wip_deploy_format_version": 6,
                    "deployment": {
                        "metadata": {"name": install_dir.name},
                        "spec": {"target": target},
                    },
                }
            )
        )

    def test_empty_root_returns_false(self, tmp_path: Path) -> None:
        assert has_k8s_install(tmp_path / "nope") is False

    def test_only_compose_installs_returns_false(self, tmp_path: Path) -> None:
        self._write_state(tmp_path / "wip-local", target="compose")
        self._write_state(tmp_path / "wip-dev", target="dev")
        assert has_k8s_install(tmp_path) is False

    def test_one_k8s_install_returns_true(self, tmp_path: Path) -> None:
        self._write_state(tmp_path / "wip-kb", target="k8s")
        assert has_k8s_install(tmp_path) is True

    def test_mixed_installs_returns_true(self, tmp_path: Path) -> None:
        self._write_state(tmp_path / "wip-local", target="compose")
        self._write_state(tmp_path / "wip-kb", target="k8s")
        assert has_k8s_install(tmp_path) is True

    def test_malformed_state_file_skipped(self, tmp_path: Path) -> None:
        # Junk JSON in one dir shouldn't crash the scan.
        (tmp_path / "broken").mkdir()
        (tmp_path / "broken" / "deployment.deployer-state").write_text("not json")
        self._write_state(tmp_path / "wip-kb", target="k8s")
        assert has_k8s_install(tmp_path) is True

    def test_missing_state_file_skipped(self, tmp_path: Path) -> None:
        (tmp_path / "no-state").mkdir()
        assert has_k8s_install(tmp_path) is False

    @pytest.mark.parametrize("damaged", [False, True])
    def test_a_copy_tells_when_the_state_is_lost_or_damaged(self, tmp_path: Path, damaged: bool) -> None:
        """CASE-1689: purge-all reads the copies for the secret stores, so
        its refusal has to read them too."""
        self._write_state(tmp_path / "wip-kb", target="k8s")
        state = tmp_path / "wip-kb" / "deployment.deployer-state"
        state.rename(f"{state}.copy1")
        if damaged:
            state.write_text("not json")
        assert has_k8s_install(tmp_path) is True


# ────────────────────────────────────────────────────────────────────
# Removing data also removes the saved deployment state
# ────────────────────────────────────────────────────────────────────


class TestRemoveDataRemovesSavedState:
    """`install` treats a saved deployment state as a live install and
    refuses to reshape it. Once `--remove-data` has destroyed the install's
    data, the state describes nothing and must go with it; without
    `--remove-data` it stays so `redeploy` can bring the volumes back."""

    @staticmethod
    def _stub_compose(monkeypatch: pytest.MonkeyPatch) -> None:
        import subprocess

        monkeypatch.setattr(
            "wip_deploy.nuke.subprocess.run",
            lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, returncode=0, stdout="", stderr=""
            ),
        )
        # kubectl (the k8s path) through nuke's own which; the container
        # runtime (the compose path) through the runtime module's.
        monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: f"/usr/bin/{cmd}")

    @staticmethod
    def _install_dir(root: Path, name: str, compose: bool = True) -> Path:
        d = root / name
        d.mkdir(parents=True)
        if compose:
            (d / "docker-compose.yaml").write_text("services: {}\n")
        (d / "deployment.deployer-state").write_text("{}")
        (d / "secrets").mkdir()
        (d / "secrets" / "api-key").write_text("v")
        return d

    def test_scoped_remove_data_removes_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_compose(monkeypatch)
        d = self._install_dir(tmp_path, "default")

        report = nuke_install_dir(d, remove_data=True)

        assert not (d / "deployment.deployer-state").exists()
        assert report.state_files_removed == [d / "deployment.deployer-state"]
        assert "1 saved install state(s) removed" in report.summary()
        # Secrets are a separate opt-in.
        assert (d / "secrets" / "api-key").exists()

    def test_scoped_without_remove_data_keeps_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_compose(monkeypatch)
        d = self._install_dir(tmp_path, "default")

        report = nuke_install_dir(d)

        assert (d / "deployment.deployer-state").exists()
        assert report.state_files_removed == []

    def test_k8s_remove_data_removes_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_compose(monkeypatch)
        d = self._install_dir(tmp_path, "kb", compose=False)

        report = nuke_k8s_install_dir(d, namespace="wip-kb", remove_data=True)

        assert not (d / "deployment.deployer-state").exists()
        assert report.state_files_removed == [d / "deployment.deployer-state"]

    def test_k8s_without_remove_data_keeps_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_compose(monkeypatch)
        d = self._install_dir(tmp_path, "kb", compose=False)

        nuke_k8s_install_dir(d, namespace="wip-kb")

        assert (d / "deployment.deployer-state").exists()

    @staticmethod
    def _stub_podman(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "wip_deploy.runtime.shutil.which",
            lambda name: "/usr/bin/podman" if name == "podman" else None,
        )
        monkeypatch.setattr("wip_deploy.nuke._ls_names", lambda runtime, args: [])
        monkeypatch.setattr(
            "wip_deploy.nuke.subprocess.run",
            lambda cmd, **kw: __import__("subprocess").CompletedProcess(cmd, 0),
        )

    def test_purge_all_remove_data_removes_every_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_podman(monkeypatch)
        root = tmp_path / ".wip-deploy"
        a = self._install_dir(root, "default")
        b = self._install_dir(root, "wip-dev-local")
        (root / "apps").mkdir()  # not an install: no state, left alone

        report = nuke_purge_all(remove_data=True, install_root=root)

        assert not (a / "deployment.deployer-state").exists()
        assert not (b / "deployment.deployer-state").exists()
        assert sorted(report.state_files_removed) == [
            a / "deployment.deployer-state",
            b / "deployment.deployer-state",
        ]
        assert (root / "apps").is_dir()
        assert (a / "secrets" / "api-key").exists()

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_purge_all_names_a_runtime_that_does_not_answer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool,
    ) -> None:
        """Docker's daemon is stopped: its resources are reported as not
        checked, once, and its install keeps the state its volumes need."""
        import subprocess

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            if cmd[0].endswith("docker"):
                raise subprocess.CalledProcessError(1, cmd, stderr="Cannot connect to the daemon\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        root = tmp_path / ".wip-deploy"
        podman = self._install_dir(root, "default")
        docker = self._install_dir(root, "on-docker")
        (docker / "deployment.deployer-state").write_text(
            '{"deployment": {"spec": {"target": "compose", "runtime": "docker"}}}'
        )

        report = nuke_purge_all(remove_data=True, install_root=root, dry_run=dry_run)

        assert report.not_checked == [
            "docker containers, volumes, networks (Cannot connect to the daemon)"
        ]
        assert report.state_files_removed == [podman / "deployment.deployer-state"]
        assert (docker / "deployment.deployer-state").exists()

    def test_purge_all_without_remove_data_keeps_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_podman(monkeypatch)
        root = tmp_path / ".wip-deploy"
        a = self._install_dir(root, "default")

        report = nuke_purge_all(install_root=root)

        assert (a / "deployment.deployer-state").exists()
        assert report.state_files_removed == []

    def test_purge_all_dry_run_reports_but_keeps_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_podman(monkeypatch)
        root = tmp_path / ".wip-deploy"
        a = self._install_dir(root, "default")

        report = nuke_purge_all(remove_data=True, install_root=root, dry_run=True)

        assert (a / "deployment.deployer-state").exists()
        assert report.state_files_removed == [a / "deployment.deployer-state"]



# ────────────────────────────────────────────────────────────────────
# CASE-1227: scoped dry run, per-item results, upstream images
# ────────────────────────────────────────────────────────────────────


class TestScopedDryRun:
    """`nuke --dry-run` on one install ran `compose down` and deleted the
    secrets dir and the saved spec. A dry run removes nothing."""

    def test_runs_nothing_and_reports_what_would_go(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(cmd)
            raise AssertionError(f"dry run spawned {cmd}")

        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)
        monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda cmd: "/usr/bin/podman-compose")
        install = tmp_path / "install"
        install.mkdir()
        (install / "docker-compose.yaml").write_text(
            "services:\n  a:\n    image: localhost/registry:dev\n"
            "networks:\n  x:\n    name: inst_wip-network\n"
        )
        (install / "deployment.deployer-state").write_text("{}")
        secrets = tmp_path / "secrets"
        secrets.mkdir()
        (secrets / "api-key").write_text("k")

        report = nuke_install_dir(
            install, remove_data=True, remove_secrets=True,
            secrets_location=secrets, remove_images=True, dry_run=True,
        )

        assert calls == []
        assert (install / "deployment.deployer-state").exists()
        assert (secrets / "api-key").exists()
        assert report.dry_run is True
        assert report.images_removed == ["localhost/registry:dev"]
        assert report.networks_removed == ["inst_wip-network"]
        assert report.secrets_dir_removed == secrets
        assert report.state_files_removed == [install / "deployment.deployer-state"]
        summary = report.summary()
        assert "compose down would run" in summary
        assert summary.count(" removed") == summary.count("would be removed")


class TestPurgeAllReportsResults:
    def test_a_refused_removal_is_reported_not_counted(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import subprocess

        def fake_ls_names(runtime, args):  # type: ignore[no-untyped-def]
            return ["wip-a", "wip-b"] if args[0] == "ps" else []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            code = 1 if cmd[-1] == "wip-b" else 0
            return subprocess.CompletedProcess(cmd, code, "", "refused")

        monkeypatch.setattr(
            "wip_deploy.runtime.shutil.which",
            lambda name: "/usr/bin/podman" if name == "podman" else None,
        )
        monkeypatch.setattr("wip_deploy.nuke._ls_names", fake_ls_names)
        monkeypatch.setattr("wip_deploy.nuke.subprocess.run", fake_run)

        report = nuke_purge_all(install_root=tmp_path)
        assert report.containers_removed == ["wip-a"]
        assert report.failed == ["container wip-b"]
        assert "1 NOT removed: container wip-b" in report.summary()


class TestUpstreamImagesAreNotWip:
    @pytest.mark.parametrize(
        "image",
        ["docker.io/library/registry:2", "docker.io/library/caddy:2",
         "docker.io/library/mongo:7"],
    )
    def test_docker_io_images_never_match(self, image: str) -> None:
        assert _looks_like_wip_image(image) is False

    @pytest.mark.parametrize(
        "image", ["localhost/registry:dev-tc02", "registry:dev",
                  "ghcr.io/peterseb1969/registry:20261106b"],
    )
    def test_wip_registry_images_still_match(self, image: str) -> None:
        assert _looks_like_wip_image(image) is True
