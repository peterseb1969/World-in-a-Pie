"""A scoped `nuke` refuses a folder its saved spec does not belong to.

An install's state records no folder, so a copied or renamed folder keeps the
original's install name, secrets path and namespace: a nuke there would down
the original's compose project, delete its k8s namespace and remove its secret
store. The home directory is a scratch folder in every test, since the guard
looks for other installs under ~/.wip-deploy/.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.cli import _persist_deployment, app
from wip_deploy.nuke import NukeReport

from . import test_case_1228_drift_guard_and_state as t1228

REPO_ROOT = Path(__file__).resolve().parents[3]
runner = CliRunner()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    (h / ".wip-deploy").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def teardowns(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """The install dirs a teardown was asked for; nothing is torn down."""
    calls: list[Path] = []

    def fake(install_dir: Path, **kwargs: object) -> NukeReport:
        calls.append(install_dir)
        return NukeReport(dry_run=bool(kwargs.get("dry_run")))

    monkeypatch.setattr("wip_deploy.cli.nuke_install_dir", fake)
    monkeypatch.setattr("wip_deploy.nuke.nuke_k8s_install_dir", fake)
    return calls


def _install(folder: Path, name: str, secrets: Path | None = None) -> Path:
    """A compose install named `name` in `folder`, its store at `secrets`
    (default: the folder's own secrets/)."""
    d = build_deployment(BuildInputs(
        target="compose", variant="dev", hostname="wip.localhost", tls="internal",
        compose_data_dir=folder / "data",
    ))
    d.metadata.name = name
    store = secrets or folder / "secrets"
    d = d.model_copy(update={"spec": d.spec.model_copy(update={
        "secrets": d.spec.secrets.model_copy(update={"location": str(store)}),
    })})
    _persist_deployment(d, folder, repo_root=REPO_ROOT)
    store.mkdir(parents=True, exist_ok=True)
    (store / "api-key").write_text("original\n")
    (folder / "docker-compose.yaml").write_text(f"name: {name}\nservices: {{}}\n")
    return folder


def _copy(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    return dst


def _nuke(*args: str):
    return runner.invoke(app, ["nuke", *args])


# --- refused ----------------------------------------------------------------


@pytest.mark.parametrize("flags", [
    ["--remove-secrets", "--yes"],
    ["--remove-data", "--yes"],
    ["--remove-data", "--remove-secrets", "--yes"],
    ["--yes"],
    ["--remove-secrets", "--dry-run"],
])
def test_a_renamed_copy_is_refused(home: Path, teardowns: list[Path], flags: list[str]) -> None:
    live = _install(home / ".wip-deploy/live", "live")
    _copy(live, home / ".wip-deploy/live.old")
    result = _nuke("--name", "live.old", *flags)
    assert result.exit_code == 2, result.output
    assert teardowns == []
    assert (live / "secrets/api-key").read_text() == "original\n"
    assert (live / "deployment.deployer-state").is_file()
    assert (home / ".wip-deploy/live.old/secrets").is_dir()


def test_an_explicit_secrets_location_does_not_lift_the_refusal(
    home: Path, teardowns: list[Path],
) -> None:
    live = _install(home / ".wip-deploy/live", "live")
    copy = _copy(live, home / ".wip-deploy/live.old")
    result = _nuke("--name", "live.old", "--remove-secrets",
                   "--secrets-location", str(copy / "secrets"), "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []


def test_a_copy_reached_with_install_dir_is_refused(home: Path, teardowns: list[Path]) -> None:
    live = _install(home / ".wip-deploy/live", "live")
    copy = _copy(live, home / ".wip-deploy/live.old")
    result = _nuke("--install-dir", str(copy), "--remove-data", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []


def test_a_copy_of_an_install_dir_install_is_refused(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    orig = _install(tmp_path / "elsewhere/orig", "orig")
    copy = _copy(orig, tmp_path / "elsewhere/orig.bak")
    result = _nuke("--install-dir", str(copy), "--remove-secrets", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []
    assert (orig / "secrets/api-key").read_text() == "original\n"


def test_a_k8s_copy_is_refused_before_the_cluster_is_asked(
    home: Path, teardowns: list[Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import wip_deploy.cli as cli

    def no_cluster(*a: object, **k: object) -> None:
        raise AssertionError("the cluster was asked")

    monkeypatch.setattr(cli, "_select_cluster_or_exit", no_cluster)
    live = home / ".wip-deploy/guard"
    t1228._persist(live, t1228._deployment(
        users=[], target="k8s", secrets_location=str(live / "secrets"),
    ))
    _copy(live, home / ".wip-deploy/guard.old")
    result = _nuke("--name", "guard.old", "--remove-data", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []


# --- still removed ----------------------------------------------------------


def test_the_original_is_still_removed(home: Path, teardowns: list[Path]) -> None:
    live = _install(home / ".wip-deploy/live", "live")
    _copy(live, home / ".wip-deploy/live.old")
    result = _nuke("--name", "live", "--remove-secrets", "--yes")
    assert result.exit_code == 0, result.output
    assert teardowns == [live]


def test_an_install_dir_install_with_another_folder_name_is_removed(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    inst = _install(tmp_path / "somewhere/folder", "named-otherwise")
    result = _nuke("--install-dir", str(inst), "--remove-secrets", "--yes")
    assert result.exit_code == 0, result.output
    assert teardowns == [inst]


def test_a_custom_secrets_location_is_removed(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    inst = _install(home / ".wip-deploy/live", "live", secrets=tmp_path / "vault/live")
    result = _nuke("--name", "live", "--remove-secrets", "--yes")
    assert result.exit_code == 0, result.output
    assert teardowns == [inst]
    inst2 = _install(tmp_path / "x/folder", "other", secrets=tmp_path / "vault/other")
    result = _nuke("--install-dir", str(inst2), "--remove-secrets", "--yes")
    assert result.exit_code == 0, result.output
    assert teardowns == [inst, inst2]


def test_a_folder_without_a_readable_spec_is_left_to_the_teardown(
    home: Path, teardowns: list[Path],
) -> None:
    bare = home / ".wip-deploy/bare"
    bare.mkdir()
    (bare / "docker-compose.yaml").write_text("services: {}\n")
    result = _nuke("--name", "bare", "--yes")
    assert result.exit_code == 0, result.output
    assert teardowns == [bare]
