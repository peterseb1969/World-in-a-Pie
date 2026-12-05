"""The saved spec keeps copies beside it, so losing the file does not lose the
install.

Every verb after `install` loads `deployment.deployer-state`; with it gone the
install cannot be managed. Each write therefore also writes `.copy1` (the same
text) and keeps the two versions before it as `.copy2` and `.copy3`. Removing
an install's data removes the copies with the state, so none outlives the data
it describes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import typer

import wip_deploy.cli as cli
from wip_deploy.nuke import STATE_FILENAMES, _remove_state_files, state_copy_paths
from wip_deploy.spec.deployment import (
    AuthSpec,
    ComposePlatform,
    Deployment,
    DeploymentMetadata,
    DeploymentSpec,
    NetworkSpec,
    PlatformSpec,
    SecretsSpec,
)

STATE = STATE_FILENAMES[0]


def _deployment(hostname: str) -> Deployment:
    return Deployment(
        metadata=DeploymentMetadata(name="copies"),
        spec=DeploymentSpec(
            target="compose",
            auth=AuthSpec(mode="api-key-only", gateway=False, users=[]),
            network=NetworkSpec(hostname=hostname),
            platform=PlatformSpec(compose=ComposePlatform(data_dir=Path("/tmp/wip-copies"))),
            secrets=SecretsSpec(backend="file", location="/tmp/wip-copies-secrets"),
        ),
    )


def _hostname_in(path: Path) -> str:
    import json

    return json.loads(path.read_text())["deployment"]["spec"]["network"]["hostname"]


def test_the_first_copy_is_the_state_and_the_older_ones_its_predecessors(tmp_path: Path) -> None:
    for host in ("a.example", "b.example", "c.example", "d.example"):
        cli._persist_deployment(_deployment(host), tmp_path)

    copy1, copy2, copy3 = state_copy_paths(tmp_path)
    assert (tmp_path / STATE).read_text() == copy1.read_text()
    assert [_hostname_in(p) for p in (copy1, copy2, copy3)] == ["d.example", "c.example", "b.example"]
    assert not (tmp_path / f"{STATE}.copy4").exists()


def test_writing_the_same_spec_again_keeps_the_earlier_versions(tmp_path: Path) -> None:
    cli._persist_deployment(_deployment("a.example"), tmp_path)
    again = _deployment("b.example")
    cli._persist_deployment(again, tmp_path)
    cli._persist_deployment(again, tmp_path)

    copy1, copy2, copy3 = state_copy_paths(tmp_path)
    assert [_hostname_in(copy1), _hostname_in(copy2)] == ["b.example", "a.example"]
    assert not copy3.exists()


def test_an_install_without_copies_keeps_its_old_state_as_the_version_before(tmp_path: Path) -> None:
    cli._persist_deployment(_deployment("old.example"), tmp_path)
    for copy in state_copy_paths(tmp_path):
        copy.unlink(missing_ok=True)

    cli._persist_deployment(_deployment("new.example"), tmp_path)

    copy1, copy2, _copy3 = state_copy_paths(tmp_path)
    assert [_hostname_in(copy1), _hostname_in(copy2)] == ["new.example", "old.example"]


def test_a_lost_state_is_refused_naming_its_copy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli._persist_deployment(_deployment("a.example"), tmp_path)
    (tmp_path / STATE).unlink()

    with pytest.raises(typer.Exit) as exc:
        cli._load_deployment(tmp_path)

    assert exc.value.exit_code == 2
    assert str(state_copy_paths(tmp_path)[0]) in capsys.readouterr().err


def test_the_restored_copy_loads_as_the_spec_last_written(tmp_path: Path) -> None:
    cli._persist_deployment(_deployment("a.example"), tmp_path)
    cli._persist_deployment(_deployment("b.example"), tmp_path)
    (tmp_path / STATE).unlink()

    state_copy_paths(tmp_path)[0].rename(tmp_path / STATE)

    assert cli._load_deployment(tmp_path).spec.network.hostname == "b.example"


def test_removing_the_state_removes_its_copies(tmp_path: Path) -> None:
    for host in ("a.example", "b.example", "c.example"):
        cli._persist_deployment(_deployment(host), tmp_path)

    removed = _remove_state_files(tmp_path)

    assert set(removed) == {tmp_path / STATE, *state_copy_paths(tmp_path)}
    assert not any(p.exists() for p in removed)

