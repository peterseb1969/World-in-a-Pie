"""The stale master-key grant names the sequence that drops it.

Provenance: CASE-1424 (D11), widened by CASE-1446. `add-app --privileged` has
no negation and only ever widens the grant, so re-adding an app cannot take it
back; the refusal for a grant the app's manifest no longer asks for therefore
has to name the remove-and-re-add itself, spelled as the operator has to type
it — and say what that sequence takes with it, since removing the app drops the
whole reference this install's own configuration for the app sits on.

Advice that is typed but will not run is worse than no advice: these tests read
every command out of the message and walk it against the real CLI, so a verb
that does not exist, an option the verb does not take, or a command missing one
of its arguments fails here rather than in front of an operator.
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
from wip_deploy.spec.component import NamespaceAccess
from wip_deploy.spec.deployment import AddedNamespace, Deployment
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


def _install(
    apps: list[str],
    privileged: list[str],
    *,
    name: str = "pi-a",
    target: str = "compose",
    app_source: Path | None = None,
    from_registry: bool = False,
) -> Deployment:
    deployment = build_deployment(BuildInputs(
        name=name, preset="standard", target=target, hostname="wip.example.org",
        compose_data_dir=Path("/tmp/wip-1424"), apps=apps, privileged_apps=privileged,
        app_sources={"foo": app_source} if app_source is not None else {},
        apps_from_registry=["foo"] if from_registry else [],
    ))
    return deployment


def _stale_grant_message(
    *,
    install: str = "pi-a",
    tag: str | None = None,
    owned: tuple[str, ...] = (),
    access: tuple[tuple[str, str], ...] = (),
    target: str = "compose",
    app_source: Path | None = None,
    from_registry: bool = False,
) -> str:
    """The refusal here: `foo` is enabled and granted, and its manifest does not
    declare `privileged_key`, so the grant is stale. The keyword arguments put
    this install's own additions on `foo`'s reference — the things the removal
    takes and the advice has to name back."""
    deployment = _install(
        ["foo"], ["foo"], name=install, target=target,
        app_source=app_source, from_registry=from_registry,
    )
    if tag is not None:
        deployment.spec.images.tag_overrides["foo"] = tag
    ref = deployment.spec.apps[0]
    ref.namespaces = [AddedNamespace(name=n) for n in owned]
    ref.namespace_access = [
        NamespaceAccess(namespace=n, permission=p) for n, p in access
    ]
    [error] = _validate_privileged_apps(deployment, [_app()])
    return str(error)


def _named_commands(**kwargs: Any) -> list[str]:
    """Every command the refusal spells out, in the order to run them."""
    return COMMAND_RE.findall(_stale_grant_message(**kwargs))


def _main_sequence(**kwargs: Any) -> list[str]:
    """The remove-and-re-add itself: the two commands that drop the grant."""
    return [
        c for c in _named_commands(**kwargs)
        if shlex.split(c)[1] in ("remove-app", "add-app")
    ]


def _verb(name: str) -> Any:
    """One of wip-deploy's verbs, as the operator's argv would reach it — a
    two-word verb like `app-namespace add` through its group."""
    command: Any = get_command(typer_app)
    for part in name.split():
        subcommands = getattr(command, "commands", None)
        assert subcommands is not None, f"{part}: {command.name} is no verb group"
        command = subcommands.get(part)
        assert command is not None, name
    return command


def _options(verb: Any) -> set[str]:
    return {opt for p in verb.params for opt in [*p.opts, *p.secondary_opts]}


def _argv_of(command: str) -> tuple[str, list[str]]:
    """Split a named command into its verb — two words for a grouped verb like
    `app-namespace add`, the way click resolves it — and the rest of the argv."""
    argv = shlex.split(command)[1:]
    node: Any = get_command(typer_app)
    verb: list[str] = []
    while argv and getattr(node, "commands", None) and argv[0] in node.commands:
        node = node.commands[argv.pop(0)]
        verb.append(node.name)
    assert not getattr(node, "commands", None), f"{command} names no verb below it"
    return " ".join(verb), argv


def _positionals(verb: Any, argv: list[str]) -> list[str]:
    """The bare arguments of an argv, with every option — and the value of every
    option that takes one — left out."""
    takes_value = {
        opt
        for p in verb.params
        if p.opts and not getattr(p, "is_flag", False)
        for opt in [*p.opts, *p.secondary_opts]
    }
    out: list[str] = []
    drop_next = False
    for token in argv:
        if drop_next:
            drop_next = False
            continue
        if token.startswith("--"):
            drop_next = "=" not in token and token in takes_value
            continue
        out.append(token)
    return out


# ── the advice ───────────────────────────────────────────────────────────────


def test_the_stale_grant_refusal_names_the_remove_and_re_add() -> None:
    assert [c.split()[1] for c in _main_sequence()] == ["remove-app", "add-app"]


def test_the_named_sequence_carries_this_install_name() -> None:
    """Each command is complete: `--name` filled in with this install, and the
    app named, so there is nothing left to look up."""
    for command in _named_commands(install="prod-pi"):
        assert "--name prod-pi" in command, command
        assert " foo " in f"{command} ", command


def test_every_command_the_refusal_names_is_a_real_call() -> None:
    """Every verb and option the advice names exists, and each command carries
    the arguments that verb requires — so the advice runs as written."""
    for command in _named_commands(
        tag="20261113d", owned=("kb",), access=(("other", "write"),)
    ):
        verb_name, rest = _argv_of(command)
        verb = _verb(verb_name)
        known = _options(verb)
        for flag in (a for a in rest if a.startswith("--")):
            assert flag.split("=")[0] in known, f"{flag} is not an option of {verb_name}"
        needed = [p for p in verb.params if p.required and not p.opts]
        given = _positionals(verb, rest)
        assert len(given) >= len(needed), f"{command} misses a required argument"


def test_the_refusal_names_the_namespace_grants_by_call() -> None:
    """`add-app` takes no namespace option, so the grants cannot be "named again
    on the re-add": each gets its own `app-namespace add`, and the owned one is
    written without `--access` so it comes back owned rather than as a user."""
    message = _stale_grant_message(owned=("kb",), access=(("other", "write"),))
    assert "`wip-deploy app-namespace add foo kb --name pi-a`" in message
    assert (
        "`wip-deploy app-namespace add foo other --access write --name pi-a`"
        in message
    )
    assert "after the re-add" in message


def test_the_refusal_lists_the_grants_only_when_the_app_has_them() -> None:
    """An app with nothing on its reference is not told to re-apply grants it
    never had."""
    assert "app-namespace" not in _stale_grant_message()


def test_the_refusal_offers_the_capture_step_before_the_removal() -> None:
    """The refusal runs before anything is removed, so it can print what the app
    holds now — the one moment that information is still on the install."""
    assert (
        "`wip-deploy app-namespace list foo --name pi-a`"
        in _stale_grant_message(owned=("kb",))
    )


def test_the_named_commands_are_ordered_as_they_are_meant_to_run() -> None:
    """The capture leads and the grants follow, as in CASE-1424's sequence: the
    list reads the reference the removal is about to drop, and `app-namespace
    add` needs the app re-added. Printed last, the capture read as a step for
    after the removal, when the app has no reference left to list."""
    assert [_argv_of(c)[0] for c in _named_commands(owned=("kb",))] == [
        "app-namespace list", "remove-app", "add-app", "app-namespace add",
    ]


def test_the_re_add_is_named_without_the_flag() -> None:
    """The second command carries no `--privileged` — it is the call that leaves
    the app ungranted — and the refusal says why the sequence is needed."""
    assert "--privileged" not in _main_sequence()[-1]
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
    message = _stale_grant_message(tag="20261113d", owned=("kb",))
    for what in ("app-namespace", "--tag"):
        assert what in message, f"{what} goes with the removal; the advice names it"
    assert "named again" in message


def test_the_re_add_carries_the_tag_override_that_is_about_to_be_lost() -> None:
    """The install pins this app at a tag of its own; the re-add that does not
    name it would put the app back on a different image than the one it ran."""
    assert (
        "`wip-deploy add-app foo --tag 20261113d --name pi-a`"
        in _stale_grant_message(tag="20261113d")
    )


def test_the_re_add_carries_the_source_binding_that_is_about_to_be_lost() -> None:
    """On a dev install an add with no source is refused outright, so the bare
    re-add the advice used to print would not have run."""
    checkout = Path("/home/op/src/wip-foo")
    assert (
        f"`wip-deploy add-app foo --app-source {checkout} --name pi-a`"
        in _stale_grant_message(target="dev", app_source=checkout)
    )


def test_a_checkout_path_with_a_space_survives_the_advice_it_is_printed_into() -> None:
    """`dev.app_sources` holds any path the operator pointed at, spaces included,
    and the advice is text they copy out of a terminal: unquoted, the re-add
    splits into two arguments and `add-app` takes the second as a positional."""
    checkout = Path("/home/op/src/my foo")
    re_add = next(
        c for c in _main_sequence(target="dev", app_source=checkout)
        if c.split()[1] == "add-app"
    )
    argv = shlex.split(re_add)
    assert argv[argv.index("--app-source") + 1] == str(checkout), re_add


def test_a_tag_with_a_space_survives_the_advice_it_is_printed_into() -> None:
    """`images.tag_overrides` holds whatever tag the operator gave, spaces
    included, and the advice is text they copy out of a terminal: unquoted,
    the re-add splits into two arguments and `add-app` reads the second as
    another option's value."""
    re_add = next(
        c for c in _main_sequence(tag="2026 11 13") if c.split()[1] == "add-app"
    )
    argv = shlex.split(re_add)
    assert argv[argv.index("--tag") + 1] == "2026 11 13", re_add


def test_the_re_add_carries_the_registry_opt_in_and_its_tag() -> None:
    """A dev app following published images needs both: the opt-in, and its tag,
    which on a dev install reaches a container only through the registry image."""
    message = _stale_grant_message(
        target="dev", from_registry=True, tag="20261113d",
    )
    assert (
        "`wip-deploy add-app foo --app-from-registry --tag 20261113d --name pi-a`"
        in message
    )


def test_the_re_add_names_no_tag_for_an_app_built_from_source() -> None:
    """`add-app` refuses `--tag` against a dev checkout, so advice carrying both
    would name a command that cannot run."""
    commands = _main_sequence(
        target="dev", app_source=Path("/home/op/src/wip-foo"), tag="20261113d",
    )
    re_add = next(c for c in commands if c.split()[1] == "add-app")
    assert "--app-source" in re_add and "--tag" not in re_add, re_add


def test_the_collateral_is_named_by_calls_that_exist() -> None:
    """The verb and the flag the collateral is named by exist, so re-applying is
    something the operator can type."""
    group: Any = get_command(typer_app)
    assert "app-namespace" in group.commands
    assert "add" in group.commands["app-namespace"].commands
    assert "list" in group.commands["app-namespace"].commands
    assert "--tag" in _options(_verb("add-app"))
    assert "--access" in _options(_verb("app-namespace add"))


# ── why a sequence, and not a flag ───────────────────────────────────────────


def test_privileged_has_no_negation() -> None:
    """Accepted at D11: the flag only grants, so only removing the app clears it."""
    [param] = [p for p in _verb("add-app").params if "--privileged" in p.opts]
    assert param.secondary_opts == []


def test_add_app_takes_no_namespace_option() -> None:
    """Why the grants are named as separate calls rather than as flags on the
    re-add: there is nothing on `add-app` that could carry them."""
    assert not [o for o in _options(_verb("add-app")) if "namespace" in o]


def test_app_namespace_add_needs_the_app_enabled(tmp_path: Path) -> None:
    """The order the advice gives is the order the CLI allows: `app-namespace
    add` refuses an app the install does not run, so it follows the re-add."""
    result = runner.invoke(
        typer_app,
        ["app-namespace", "add", "wip-kb", "kb", "--install-dir",
         str(_stale_song_install(tmp_path))],
    )
    assert result.exit_code == 2, result.output
    assert "not enabled" in result.output


def _stale_song_install(directory: Path) -> Path:
    """A persisted install that runs `song` — a real app whose manifest never
    asked for the master key — with the grant on it, sitting at `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "deployment.deployer-state").write_text(json.dumps({
        "wip_deploy_format_version": 6,
        "deployment": {
            "metadata": {"name": "test-install"},
            "spec": {
                "target": "compose",
                "apps": [{"name": "song", "enabled": True, "privileged": True}],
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
    return directory


def test_a_failure_on_an_install_outside_the_default_dir_names_the_dir(tmp_path: Path, monkeypatch: Any) -> None:
    """The advice spells its commands with `--name <install>`, which resolves to
    `~/.wip-deploy/<install>/` — not where this install lives. The failure says
    what to pass instead, or the operator runs it against another install."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    elsewhere = _stale_song_install(tmp_path / "srv" / "wip")
    result = runner.invoke(
        typer_app,
        ["add-app", "song", "--tag", "20261113d", "--install-dir", str(elsewhere)],
    )
    assert result.exit_code == 1, result.output
    assert "grant is stale" in result.output
    assert f"`--install-dir {elsewhere}`" in result.output


def test_a_failure_at_the_default_dir_adds_no_install_dir_line(tmp_path: Path, monkeypatch: Any) -> None:
    """The line is only for an install the name would not find; printing it
    otherwise sends the operator to a path they did not use."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    at_home = _stale_song_install(tmp_path / ".wip-deploy" / "test-install")
    result = runner.invoke(
        typer_app,
        ["add-app", "song", "--tag", "20261113d", "--install-dir", str(at_home)],
    )
    assert result.exit_code == 1, result.output
    assert "grant is stale" in result.output
    assert "--install-dir" not in result.output


def test_a_failure_from_install_names_its_own_directory(tmp_path: Path, monkeypatch: Any) -> None:
    """`install` builds the spec it validates, so it is the verb that first meets
    a refusal spelling its fixes with `--name <install>` — and on `--install-dir`
    that name points at `~/.wip-deploy/<install>/`, which is not this install."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    elsewhere = tmp_path / "srv" / "wip"
    result = runner.invoke(
        typer_app,
        [
            "install", "--name", "fresh", "--install-dir", str(elsewhere),
            "--hostname", "wip.localhost", "--auth-mode", "api-key-only",
            "--no-auth-gateway", "--app", "song", "--privileged-app", "song",
        ],
    )
    assert result.exit_code == 1, result.output
    assert "grant is stale" in result.output
    assert f"`--install-dir {elsewhere}`" in result.output


def test_the_correction_quotes_a_path_it_cannot_predict(tmp_path: Path, monkeypatch: Any) -> None:
    """The install directory is operator-chosen, so the command this line spells
    out has to arrive at the shell as typed: unquoted, a space in the path makes
    the corrected command name two arguments."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    elsewhere = _stale_song_install(tmp_path / "srv" / "my install")
    result = runner.invoke(
        typer_app, ["add-app", "song", "--tag", "20261113d",
                   "--install-dir", str(elsewhere)],
    )
    assert result.exit_code == 1, result.output
    assert f"`--install-dir {shlex.quote(str(elsewhere))}`" in result.output


def test_add_app_without_the_flag_keeps_an_existing_grant(tmp_path: Path) -> None:
    """The no-op the operator meets when they try: the grant stays, which is
    exactly why the refusal has to name remove-and-re-add."""
    state = tmp_path / "deployment.deployer-state"
    state.write_text(json.dumps({
        "wip_deploy_format_version": 6,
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
