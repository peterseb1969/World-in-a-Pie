"""An install says when the podman service would run its healthchecks at
info (CASE-1429).

A healthcheck runs as a transient unit that copies the global flags of the
podman process that created the container. On a podman machine that process
is the API service, whose distro unit sets `--log-level=info`, so every check
wrote four info lines to the host journal per run. A client's `--log-level`
does not reach the service (tested live), so an install cannot set the level
per container; the level is host-wide, so it reads it, read-only, and names
the tune script. A local podman (Linux) defaults to warning and says nothing.

The level is read from the system and the user unit, and only from a unit
systemctl reports loaded: an absent unit answers an empty Environment, which
is not the default level. A remote podman with no podman machine (a Linux
client of a remote service) is not asked.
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


ABSENT = "LoadState=not-found\nEnvironment=\n"


def _unit(env: str) -> str:
    return f"LoadState=loaded\nEnvironment={env}\n"


def _scopes(system: str, user: str) -> str:
    """The ssh answer: the system unit's lines, the separator, the user's."""
    return f"{system}{podman_service._SCOPES}\n{user}"


def _answers(info: str | None, unit: str | None, machine: bool = True):  # type: ignore[no-untyped-def]
    """subprocess.run as `podman info`, `podman machine inspect` and
    `podman machine ssh` answer."""
    calls: list[list[str]] = []

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:2] == ["podman", "info"]:
            out = info
        elif args[:3] == ["podman", "machine", "inspect"]:
            out = "[]" if machine else None
        else:
            out = unit
        return subprocess.CompletedProcess(args, 0 if out is not None else 125, out or "", "")

    return run, calls


def _note(
    info: str | None, unit: str | None, machine: bool = True,
) -> tuple[str | None, list[list[str]]]:
    run, calls = _answers(info, unit, machine)
    with patch.object(podman_service.subprocess, "run", side_effect=run):
        return healthcheck_log_note(), calls


def test_a_machine_service_at_info_is_named_with_the_tune_script() -> None:
    note, _ = _note(INFO, _scopes(ABSENT, _unit('LOGGING="--log-level=info"')))
    assert note is not None
    assert "log level info" in note and podman_service.TUNE_SCRIPT in note


@pytest.mark.parametrize("unit", [
    _scopes(ABSENT, _unit("LOGGING=--log-level=warn")),
    _scopes(_unit('LOGGING="--log-level=error"'), ABSENT),
    _scopes(ABSENT, _unit("")),  # no LOGGING: podman's default, warning
    _scopes(_unit("LOGGING=--log-level=warn"), _unit("LOGGING=--log-level=warn")),
], ids=["warn", "error", "default", "both-warn"])
def test_a_quiet_machine_service_says_nothing(unit: str) -> None:
    assert _note(INFO, unit)[0] is None


def test_the_system_unit_is_read_too() -> None:
    note, calls = _note(INFO, _scopes(_unit("LOGGING=--log-level=info"), _unit("LOGGING=--log-level=warn")))
    assert note is not None and "log level info" in note
    # the stub answers any command, so the command itself must ask both scopes
    (ssh,) = [c for c in calls if c[:3] == ["podman", "machine", "ssh"]]
    assert "systemctl show -p LoadState" in ssh[-1]
    assert "systemctl --user show -p LoadState" in ssh[-1]


def test_a_level_in_capitals_is_read() -> None:
    note, _ = _note(INFO, _scopes(ABSENT, _unit("LOGGING=--log-level=INFO")))
    assert note is not None and "log level info" in note


def test_no_loaded_unit_is_not_read_as_quiet() -> None:
    note, _ = _note(INFO, _scopes(ABSENT, ABSENT))
    assert note is not None and note.startswith("note: could not read")


def test_an_unreachable_user_manager_still_reads_the_system_unit() -> None:
    # `systemctl --user` with no manager prints nothing on stdout
    note, _ = _note(INFO, _scopes(_unit("LOGGING=--log-level=info"), ""))
    assert note is not None and "log level info" in note


def test_a_remote_podman_with_no_machine_says_nothing_and_asks_no_machine() -> None:
    note, calls = _note(INFO, None, machine=False)
    assert note is None
    assert not any(c[:3] == ["podman", "machine", "ssh"] for c in calls)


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
