"""CASE-1689 — `nuke --remove-secrets` deletes the rendered files that hold
secret values, not only the secret store.

The files are named in renderers/secret_paths.py. The first test renders every
target and fails when a file holding a secret value is not named there.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.cli import _echo_nuke_result
from wip_deploy.discovery import Discovery, discover
from wip_deploy.nuke import nuke_install_dir, nuke_k8s_install_dir, nuke_purge_all
from wip_deploy.renderers import render_compose, render_dev_simple, render_k8s
from wip_deploy.renderers.base import FileTree
from wip_deploy.renderers.secret_paths import rendered_secret_files
from wip_deploy.secrets import collect_required_secrets
from wip_deploy.secrets_backend import ResolvedSecrets
from wip_deploy.spec import AppRef

REPO_ROOT = Path(__file__).resolve().parents[3]
APPS = ["wip-kb", "react-console", "wip-aa"]
MARK = "plaintext0of0"


@pytest.fixture(scope="module")
def discovery() -> Discovery:
    return discover(REPO_ROOT)


def _render(target: str, disc: Discovery) -> FileTree:
    d = build_deployment(BuildInputs(
        target=target,  # type: ignore[arg-type]
        preset="full", hostname="wip.example.org", tls="internal", add=["app-edge"],
        registry="ghcr.io/test", compose_data_dir=Path("/tmp/d"), k8s_namespace="wip-t",
    ))
    d.spec.apps = [AppRef(name=n, privileged=n == "react-console") for n in APPS]
    if target == "dev":
        d.spec.platform.dev.apps_from_registry = APPS  # type: ignore[union-attr]
    names = [*collect_required_secrets(d, disc.components, disc.apps), "extra-ca", "anthropic-api-key"]
    secrets = ResolvedSecrets(values={n: MARK + n for n in names})
    if target == "dev":
        return render_dev_simple(d, disc.components, disc.apps, secrets, repo_root=REPO_ROOT)
    render = render_k8s if target == "k8s" else render_compose
    return render(d, disc.components, disc.apps, secrets)


def _holding_secrets(install: Path) -> set[Path]:
    return {p for p in install.rglob("*") if p.is_file() and MARK in p.read_text()}


@pytest.fixture(params=["compose", "dev", "k8s"])
def install(request: pytest.FixtureRequest, discovery: Discovery, tmp_path: Path) -> tuple[str, Path]:
    root = tmp_path / "installs" / "one"
    _render(request.param, discovery).write(root)
    assert _holding_secrets(root)
    return request.param, root


def test_every_rendered_file_with_a_secret_value_is_named(install: tuple[str, Path]) -> None:
    _, root = install
    assert _holding_secrets(root) - set(rendered_secret_files(root)) == set()


def _stub_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "wip_deploy.nuke.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(a, returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr("wip_deploy.nuke.shutil.which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr("wip_deploy.nuke._detect_compose_cmd", lambda: ["podman-compose"])


def _nuke(target: str, root: Path, **kw):  # type: ignore[no-untyped-def]
    if target == "k8s":
        return nuke_k8s_install_dir(root, namespace="wip-t", **kw)
    return nuke_install_dir(root, **kw)


@pytest.mark.parametrize("remove_data", [True, False])
def test_remove_secrets_leaves_no_secret_value(
    install: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, remove_data: bool,
) -> None:
    target, root = install
    _stub_commands(monkeypatch)
    listed = rendered_secret_files(root)

    planned = _nuke(target, root, remove_data=remove_data, remove_secrets=True, dry_run=True)
    assert planned.secret_files_removed == listed
    assert _holding_secrets(root)

    report = _nuke(target, root, remove_data=remove_data, remove_secrets=True)
    assert report.secret_files_removed == listed
    assert f"{len(listed)} rendered secret file(s) removed" in report.summary()
    assert _holding_secrets(root) == set()


def test_without_remove_secrets_the_files_stay(
    install: tuple[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, root = install
    _stub_commands(monkeypatch)
    before = _holding_secrets(root)
    assert _nuke(target, root, remove_data=True).secret_files_removed == []
    assert _holding_secrets(root) == before


def test_a_file_that_cannot_be_removed_is_named(
    install: tuple[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, root = install
    _stub_commands(monkeypatch)
    stuck = rendered_secret_files(root)[0]
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == stuck:
            raise PermissionError(self)
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    report = _nuke(target, root, remove_secrets=True)
    assert stuck not in report.secret_files_removed
    assert report.failed == [f"rendered secret file {stuck}"]


def test_purge_all_covers_every_install(
    discovery: Discovery, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_commands(monkeypatch)
    monkeypatch.setattr("wip_deploy.nuke._present_runtimes", lambda: [])
    for name in ("one", "two"):
        _render("compose", discovery).write(tmp_path / name)

    nuke_purge_all(remove_secrets=True, install_root=tmp_path, dry_run=True)
    assert _holding_secrets(tmp_path)
    nuke_purge_all(remove_secrets=True, install_root=tmp_path)
    assert _holding_secrets(tmp_path) == set()


def _save_spec(install: Path, store: Path) -> None:
    install.mkdir(parents=True, exist_ok=True)
    (install / "deployment.deployer-state").write_text(json.dumps(
        {"deployment": {"spec": {"runtime": "podman", "secrets": {"location": str(store)}}}}
    ))


def test_purge_all_removes_a_store_the_saved_spec_places_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the data too: the saved spec that names the store goes last."""
    _stub_commands(monkeypatch)
    monkeypatch.setattr("wip_deploy.nuke._present_runtimes", lambda: [])
    root, outside, inside = tmp_path / "root", tmp_path / "vault", tmp_path / "root" / "two" / "secrets"
    for store in (outside, inside):
        store.mkdir(parents=True)
        (store / "api-key").write_text(MARK)
    _save_spec(root / "one", outside)
    _save_spec(root / "two", inside)

    planned = nuke_purge_all(remove_secrets=True, remove_data=True, install_root=root, dry_run=True)
    assert planned.secrets_dirs_removed == [outside, inside]
    assert outside.exists()

    report = nuke_purge_all(remove_secrets=True, remove_data=True, install_root=root)
    assert report.secrets_dirs_removed == [outside, inside]
    assert _holding_secrets(tmp_path) == set()


@pytest.mark.parametrize("spec", [None, "{not json"])
def test_purge_all_reads_a_copy_when_the_saved_spec_is_lost_or_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec: str | None,
) -> None:
    _stub_commands(monkeypatch)
    monkeypatch.setattr("wip_deploy.nuke._present_runtimes", lambda: [])
    root, vault = tmp_path / "root", tmp_path / "vault"
    vault.mkdir()
    _save_spec(root / "one", vault)
    state = root / "one" / "deployment.deployer-state"
    state.rename(f"{state}.copy1")
    if spec is not None:
        state.write_text(spec)

    report = nuke_purge_all(remove_secrets=True, remove_data=True, install_root=root)
    assert report.secrets_dirs_removed == [vault]
    assert report.not_checked == []


def test_purge_all_says_when_a_saved_spec_cannot_name_its_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_commands(monkeypatch)
    monkeypatch.setattr("wip_deploy.nuke._present_runtimes", lambda: [])
    (tmp_path / "one").mkdir()
    (tmp_path / "one" / "deployment.deployer-state").write_text("{not json")
    [missed] = nuke_purge_all(remove_secrets=True, install_root=tmp_path).not_checked
    assert str(tmp_path / "one") in missed


def test_the_command_lists_the_files(
    install: tuple[str, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, root = install
    _stub_commands(monkeypatch)
    _echo_nuke_result(_nuke(target, root, remove_secrets=True, dry_run=True))
    shown = capsys.readouterr().out
    assert all(str(p) in shown for p in rendered_secret_files(root))
