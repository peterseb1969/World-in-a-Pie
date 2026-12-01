"""The stale master-key grant names the sequence that drops it.

Provenance: CASE-1424 (D11). `add-app --privileged` has no negation and only
ever widens the grant, so re-adding an app cannot take it back; the refusal for
a grant the app's manifest no longer asks for therefore has to name the
remove-and-re-add itself, spelled as the operator has to type it — and say what
that sequence takes with it, since removing the app drops the whole reference
this install's own configuration for the app sits on.
"""

from __future__ import annotations

import copy
import json
import re
import shlex
from pathlib import Path
from typing import Any

import yaml
from typer.main import get_command
from typer.testing import CliRunner

from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.cli import app as typer_app
from wip_deploy.spec.app import App
from wip_deploy.spec.validators import _validate_privileged_apps

REPO_ROOT = Path(__file__).resolve().parents[3]
COOKING = yaml.safe_load((REPO_ROOT / "apps/wip-cooking/wip-app.yaml").read_text())
COMMAND_RE = re.compile(r"`(wip-deploy [^`]+)`")
runner = CliRunner()


def _app(name: str = "foo", *, privileged_key: bool = False) -> App:
    raw = copy.deepcopy(COOKING)
    raw["metadata"]["name"] = name
    raw["app_metadata"]["label"] = name
    raw["spec"]["env"] = {}
    if privileged_key:
        raw["spec"]["privileged_key"] = True
        raw["spec"].pop("namespaces", None)
        raw["spec"].pop("namespace_access", None)
    return App.model_validate(raw)


def _install(apps: list[str], privileged: list[str], *, name: str = "pi-a"):
    return build_deployment(BuildInputs(
        name=name, preset="standard", target="compose", hostname="wip.example.org",
        compose_data_dir=Path("/tmp/wip-1424"), apps=apps, privileged_apps=privileged,
    ))


def _stale_grant_message(*, install: str = "pi-a") -> str:
    """The refusal here: `foo` is enabled and granted, and its manifest does not
    declare `privileged_key`, so the grant is stale."""
    [error] = _validate_privileged_apps(_install(["foo"], ["foo"], name=install), [_app()])
    return str(error)


def _named_commands(*, install: str = "pi-a") -> list[str]:
    """The commands the refusal spells out, in the order to run them."""
    commands = COMMAND_RE.findall(_stale_grant_message(install=install))
    assert [c.split()[1] for c in commands] == ["remove-app", "add-app"], commands
    return commands


def _verb(name: str) -> Any:
    """One of wip-deploy's verbs, as the operator's argv would reach it."""
    group: Any = get_command(typer_app)
    command = group.commands.get(name)
    assert command is not None, name
    return command


def _options(verb: Any) -> set[str]:
    return {opt for p in verb.params for opt in [*p.opts, *p.secondary_opts]}


# ── the advice ───────────────────────────────────────────────────────────────


def test_the_stale_grant_refusal_names_the_remove_and_re_add() -> None:
    assert [c.split()[1] for c in _named_commands()] == ["remove-app", "add-app"]


def test_the_named_sequence_carries_this_install_name() -> None:
    """Each command is complete: `--name` filled in with this install, and the
    app named, so there is nothing left to look up."""
    for command in _named_commands(install="prod-pi"):
        assert "--name prod-pi" in command, command
        assert " foo " in f"{command} ", command


def test_every_command_the_refusal_names_is_a_real_call() -> None:
    """The verbs and the options it names exist, so the advice runs as written."""
    for command in _named_commands():
        argv = shlex.split(command)[1:]
        known = _options(_verb(argv[0]))
        for flag in (a for a in argv[1:] if a.startswith("--")):
            assert flag.split("=")[0] in known, f"{flag} is not an option of {argv[0]}"


def test_the_re_add_is_named_without_the_flag() -> None:
    """The second command carries no `--privileged` — it is the call that leaves
    the app ungranted — and the refusal says why the sequence is needed."""
    assert "--privileged" not in _named_commands()[-1]
    assert "only grants" in _stale_grant_message()


# ── what the named sequence takes with it ────────────────────────────────────


def test_the_refusal_says_the_app_key_is_replaced() -> None:
    """`remove-app` takes `app-<name>` out of the key file and deletes it from
    the store, so the Registry revokes the old value and the re-add mints a new
    one. An operator told only to remove and re-add would not expect the app's
    credential to change."""
    assert "key is replaced" in _stale_grant_message()


def test_the_refusal_names_the_install_only_configuration_that_goes() -> None:
    """`namespaces` and `namespace_access` live on the AppRef the removal drops,
    with the image-tag override and the dev source binding, and `add-app` puts
    back a bare reference: the advice has to say these are named again."""
    message = _stale_grant_message()
    for what in ("app-namespace", "--tag", "dev source"):
        assert what in message, f"{what} goes with the removal; the advice names it"
    assert "named again" in message


def test_the_collateral_is_named_by_calls_that_exist() -> None:
    """The verb and the flag the collateral is named by exist, so re-applying is
    something the operator can type."""
    group: Any = get_command(typer_app)
    assert "app-namespace" in group.commands
    assert "--tag" in _options(_verb("add-app"))


# ── why a sequence, and not a flag ───────────────────────────────────────────


def test_privileged_has_no_negation() -> None:
    """Accepted at D11: the flag only grants, so only removing the app clears it."""
    [param] = [p for p in _verb("add-app").params if "--privileged" in p.opts]
    assert param.secondary_opts == []


def test_add_app_without_the_flag_keeps_an_existing_grant(tmp_path: Path) -> None:
    """The no-op the operator meets when they try: the grant stays, which is
    exactly why the refusal has to name remove-and-re-add."""
    state = tmp_path / "deployment.deployer-state"
    state.write_text(json.dumps({
        "wip_deploy_format_version": 1,
        "deployment": {
            "metadata": {"name": "test-install"},
            "spec": {
                "target": "compose",
                "apps": [{"name": "react-console", "enabled": True, "privileged": True}],
                "modules": {"optional": []},
                "auth": {"mode": "api-key-only", "gateway": False, "users": []},
                "network": {"hostname": "wip.localhost"},
                "images": {},
                "platform": {"compose": {"data_dir": "/tmp/wip-1424-data"}},
                "secrets": {"backend": "file", "location": "/tmp/wip-1424-secrets"},
                "apply": {},
            },
        },
    }))
    result = runner.invoke(
        typer_app, ["add-app", "react-console", "--install-dir", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output
    assert "no change" in result.output
    apps = json.loads(state.read_text())["deployment"]["spec"]["apps"]
    assert apps[0]["privileged"] is True
