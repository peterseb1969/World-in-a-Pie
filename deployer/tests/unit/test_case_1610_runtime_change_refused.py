"""An existing install's container runtime does not change.

`install --runtime <other> --reconcile` over an existing install applied
through the new runtime alone: the old runtime's containers kept running and
its volumes kept the data, and every later verb acted on the new runtime, so
the old stack was reachable only by `nuke --purge-all`. `install` now refuses
a runtime change, `--reconcile` included, and names the `nuke` to run first.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import typer

from wip_deploy.cli import _refuse_runtime_change

from .test_case_1228_drift_guard_and_state import _deployment, _install, _persist


def _on(runtime: str, **kw: object):
    d = _deployment(users=[], **kw)  # type: ignore[arg-type]
    return d.model_copy(update={"spec": d.spec.model_copy(update={"runtime": runtime})})


def test_install_refuses_another_runtime_even_with_reconcile(tmp_path: Path) -> None:
    _persist(tmp_path, _on("podman"))
    result = _install(tmp_path, "--runtime", "docker", "--reconcile")
    assert result.exit_code == 2, result.output


def test_the_same_runtime_passes() -> None:
    _refuse_runtime_change(_on("docker"), _on("docker"), "guard")


def test_a_k8s_install_is_not_compared() -> None:
    _refuse_runtime_change(_on("podman", target="k8s", k8s_namespace="wip"),
                           _on("docker", target="k8s", k8s_namespace="wip"), "guard")


def test_a_change_is_refused() -> None:
    with pytest.raises(typer.Exit):
        _refuse_runtime_change(_on("podman"), _on("docker"), "guard")
