"""A scoped `nuke` refuses a folder whose files belong to another install.

A copied or renamed folder keeps the original's install name, compose project,
secrets path and namespace, so a nuke there would act on the original. Each
saved state records the folder it was written to, and states saved before that
record, or folders without a spec, are judged by their files. The home
directory is a scratch folder in every test, since the guard looks for other
installs under ~/.wip-deploy/.
"""

from __future__ import annotations

import json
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


def _unstamp(folder: Path) -> Path:
    """The state as a deployer before the folder stamp wrote it."""
    for path in folder.glob("deployment.deployer-state*"):
        payload = json.loads(path.read_text())
        payload.pop("install_dir", None)
        path.write_text(json.dumps(payload))
    return folder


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


# --- the reopen (#4): leftovers without a spec, copies of --install-dir installs


def _leftover(folder: Path, project: str | None) -> Path:
    """What `nuke --remove-data` leaves: the rendered compose file and the
    secrets, no saved spec."""
    folder.mkdir(parents=True)
    pinned = f"name: {project}\n" if project else ""
    (folder / "docker-compose.yaml").write_text(pinned + "services: {}\n")
    (folder / "secrets").mkdir()
    return folder


@pytest.mark.parametrize("flags", [["--remove-data", "--yes"], ["--yes"]])
def test_a_renamed_leftover_naming_a_live_project_is_refused(
    home: Path, teardowns: list[Path], flags: list[str],
) -> None:
    _install(home / ".wip-deploy/live", "live")
    _leftover(home / ".wip-deploy/live.old", "live")
    result = _nuke("--name", "live.old", *flags)
    assert result.exit_code == 2, result.output
    assert teardowns == []


def test_a_leftover_reached_with_install_dir_is_refused(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    _install(home / ".wip-deploy/live", "live")
    left = _leftover(tmp_path / "kept/live-old", "live")
    result = _nuke("--install-dir", str(left), "--remove-data", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []


def test_an_installs_own_leftover_is_removed(home: Path, teardowns: list[Path]) -> None:
    left = _leftover(home / ".wip-deploy/live", "live")
    result = _nuke("--name", "live", "--remove-data", "--yes")
    assert result.exit_code == 0, result.output
    assert teardowns == [left]


def test_a_compose_file_that_cannot_be_read_is_refused(
    home: Path, teardowns: list[Path],
) -> None:
    folder = home / ".wip-deploy/broken"
    folder.mkdir()
    (folder / "docker-compose.yaml").write_text("name: [unclosed\n")
    result = _nuke("--name", "broken", "--remove-data", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []


def test_unstamped_a_copy_placed_under_wip_deploy_of_an_install_dir_install_is_refused_both_ways(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    """The original lives at its --install-dir; a copy sits at
    ~/.wip-deploy/<name>. Neither folder is torn down."""
    orig = _unstamp(_install(tmp_path / "elsewhere/orig", "orig"))
    _copy(orig, home / ".wip-deploy/orig")
    copy_nuke = _nuke("--name", "orig", "--remove-secrets", "--yes")
    assert copy_nuke.exit_code == 2, copy_nuke.output
    orig_nuke = _nuke("--install-dir", str(orig), "--remove-secrets", "--yes")
    assert orig_nuke.exit_code == 2, orig_nuke.output
    assert teardowns == []
    assert (orig / "secrets/api-key").read_text() == "original\n"


def test_unstamped_a_store_nested_deeper_in_another_install_is_found(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    orig = _unstamp(_install(tmp_path / "elsewhere/orig", "orig",
                             secrets=tmp_path / "elsewhere/orig/state/secrets"))
    copy = _copy(orig, tmp_path / "elsewhere/orig.bak")
    result = _nuke("--install-dir", str(copy), "--remove-secrets", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []


@pytest.mark.parametrize("stamped", [True, False])
def test_a_renamed_copy_is_refused_with_or_without_the_stamp(
    home: Path, teardowns: list[Path], stamped: bool,
) -> None:
    live = _install(home / ".wip-deploy/live", "live")
    if not stamped:
        _unstamp(live)
    _copy(live, home / ".wip-deploy/live.old")
    result = _nuke("--name", "live.old", "--remove-data", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []


# --- the folder stamp ---------------------------------------------------------


def test_every_save_stamps_the_folder(tmp_path: Path) -> None:
    folder = _install(tmp_path / "inst", "inst")
    states = sorted(folder.glob("deployment.deployer-state*"))
    assert states
    for path in states:
        assert json.loads(path.read_text())["install_dir"] == str(folder.resolve())


def test_a_copy_of_an_install_with_a_store_outside_any_install_is_refused(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    """Nothing but the stamp links this copy to its original."""
    orig = _install(tmp_path / "elsewhere/orig", "orig", secrets=tmp_path / "vault/orig")
    copy = _copy(orig, tmp_path / "elsewhere/orig.bak")
    result = _nuke("--install-dir", str(copy), "--remove-secrets", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []
    assert (tmp_path / "vault/orig/api-key").read_text() == "original\n"


def test_a_moved_install_is_refused(home: Path, tmp_path: Path, teardowns: list[Path]) -> None:
    orig = _install(tmp_path / "a/inst", "inst")
    moved = tmp_path / "b/inst"
    moved.parent.mkdir()
    orig.rename(moved)
    result = _nuke("--install-dir", str(moved), "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []


def test_a_stamped_original_beside_its_copy_is_removed_and_the_copy_refused(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    """With the stamp, the original is known: the copy under ~/.wip-deploy/ no
    longer blocks it."""
    orig = _install(tmp_path / "elsewhere/orig", "orig")
    _copy(orig, home / ".wip-deploy/orig")
    copy_nuke = _nuke("--name", "orig", "--remove-secrets", "--yes")
    assert copy_nuke.exit_code == 2, copy_nuke.output
    assert teardowns == []
    orig_nuke = _nuke("--install-dir", str(orig), "--remove-secrets", "--yes")
    assert orig_nuke.exit_code == 0, orig_nuke.output
    assert teardowns == [orig]


# --- the second reopen (#6) -----------------------------------------------------


@pytest.fixture
def planned_stores(monkeypatch: pytest.MonkeyPatch) -> list[Path | None]:
    """The secrets dir each teardown was asked to remove; nothing is removed."""
    stores: list[Path | None] = []

    def fake(install_dir: Path, **kwargs: object) -> NukeReport:
        stores.append(kwargs.get("secrets_location"))  # type: ignore[arg-type]
        return NukeReport()

    monkeypatch.setattr("wip_deploy.cli.nuke_install_dir", fake)
    return stores


@pytest.mark.parametrize("name_args", [[], ["--name", "tc"]])
def test_a_spec_less_install_dir_removes_its_own_secrets_not_another_installs(
    home: Path, tmp_path: Path, planned_stores: list[Path | None], name_args: list[str],
) -> None:
    """Without --name the name is `default`; the store must still be the
    folder's own, not ~/.wip-deploy/default/secrets."""
    default = _install(home / ".wip-deploy/default", "default")
    left = _leftover(tmp_path / "srv/tc", "tc")
    result = _nuke("--install-dir", str(left), *name_args, "--remove-secrets", "--yes")
    assert result.exit_code == 0, result.output
    assert planned_stores == [left / "secrets"]
    assert (default / "secrets/api-key").is_file()


def test_a_copy_restamped_by_a_saving_verb_is_refused_by_its_shared_store(
    home: Path, tmp_path: Path, teardowns: list[Path],
) -> None:
    """A verb run in the copy stamps the copy with its own folder; the store
    both record still links them."""
    from wip_deploy.cli import _load_deployment

    live = _install(home / ".wip-deploy/live", "live", secrets=tmp_path / "vault/live")
    copy = _copy(live, home / ".wip-deploy/live.old")
    _persist_deployment(_load_deployment(copy), copy, repo_root=REPO_ROOT)
    result = _nuke("--install-dir", str(copy), "--remove-data", "--remove-secrets", "--yes")
    assert result.exit_code == 2, result.output
    assert teardowns == []
    assert (tmp_path / "vault/live/api-key").read_text() == "original\n"
