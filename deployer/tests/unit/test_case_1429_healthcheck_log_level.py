"""An install says when the podman service would run its healthchecks at
info (CASE-1429).

A healthcheck runs as a transient unit that copies the global flags of the
podman process that created the container. On a podman machine that process
is the API service, whose distro unit sets `--log-level=info`, so every check
wrote four info lines to the host journal per run. A client's `--log-level`
does not reach the service (tested live), so an install cannot set the level
per container; the level is host-wide, so it reads it, read-only, and names
the tune script. A local podman (Linux) defaults to warning and says nothing.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any
from unittest.mock import patch

import pytest

from wip_deploy import podman_service
from wip_deploy.podman_service import healthcheck_log_note

INFO = json.dumps({"host": {"serviceIsRemote": True}})
LOCAL = json.dumps({"host": {"serviceIsRemote": False}})


def _answers(info: str | None, unit: str | None):  # type: ignore[no-untyped-def]
    """subprocess.run as `podman info` and `podman machine ssh` answer."""
    calls: list[list[str]] = []

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        out = info if args[:2] == ["podman", "info"] else unit
        return subprocess.CompletedProcess(args, 0 if out is not None else 125, out or "", "")

    return run, calls


def _note(info: str | None, unit: str | None) -> tuple[str | None, list[list[str]]]:
    run, calls = _answers(info, unit)
    with patch.object(podman_service.subprocess, "run", side_effect=run):
        return healthcheck_log_note(), calls


def test_a_machine_service_at_info_is_named_with_the_tune_script() -> None:
    note, _ = _note(INFO, 'Environment=LOGGING="--log-level=info"\n')
    assert note is not None
    assert "log level info" in note and podman_service.TUNE_SCRIPT in note


@pytest.mark.parametrize("unit", [
    "Environment=LOGGING=--log-level=warn\n",
    'Environment=LOGGING="--log-level=error"\n',
    "Environment=\n",  # no LOGGING: podman's default, warning
], ids=["warn", "error", "default"])
def test_a_quiet_machine_service_says_nothing(unit: str) -> None:
    assert _note(INFO, unit)[0] is None


def test_a_local_podman_says_nothing_and_asks_no_machine() -> None:
    note, calls = _note(LOCAL, None)
    assert note is None
    assert [c[:2] for c in calls] == [["podman", "info"]]


def test_a_podman_that_cannot_be_asked_says_nothing() -> None:
    assert _note(None, None)[0] is None


def test_a_machine_whose_unit_cannot_be_read_says_it_could_not_check() -> None:
    note, _ = _note(INFO, None)
    assert note is not None and note.startswith("note: could not read")


def test_a_compose_apply_says_it_before_creating_containers(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    from wip_deploy.apply import apply_compose
    from wip_deploy.renderers.base import FileTree

    from . import test_case_443 as t443

    order: list[str] = []

    def apply(**_: Any) -> None:
        order.append("apply")
        raise RuntimeError("stop before any container")

    with (
        patch("wip_deploy.apply.shutil.which", return_value="/usr/bin/podman-compose"),
        patch("wip_deploy.podman_service.healthcheck_log_note",
              side_effect=lambda: order.append("note") or "note: info"),
        patch("wip_deploy.apply._apply_compose", side_effect=apply),
        pytest.raises(RuntimeError),
    ):
        apply_compose(
            deployment=t443._deployment("compose"), components=[], apps=[],
            tree=FileTree(), install_dir=tmp_path,
        )
    assert order == ["note", "apply"]
    assert "note: info" in capsys.readouterr().err
