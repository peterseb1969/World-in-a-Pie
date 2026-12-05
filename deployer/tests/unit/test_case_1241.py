"""unregister-app checks the name it deletes by; validate-manifest applies
the install's rules a manifest can be judged by alone.

1. `unregister_app` joined an unchecked name into a path and unlinked it, so
   `unregister-app ../prod/docker-compose` deleted an install's compose file
   (and an absolute name any `.yaml` the operator could write). The name is now
   checked as `register_app` checks it, and the verb exits 2 with the reason.
2. `validate-manifest` called itself the canonical answer but skipped the
   install's app-name-vs-component rule, and refused `from_component` /
   `depends_on` naming an app, which the install accepts. Both now match, and
   its output names the checks that need an install.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from wip_deploy.app_registry import AppRegistryError, read_registry, register_app, unregister_app
from wip_deploy.cli import app as cli_app
from wip_deploy.validate_manifest import INSTALL_ONLY_RULES, validate_manifest

from .test_case_353 import _valid_manifest_body, _write_manifest

runner = CliRunner()
REPO_ROOT = Path(__file__).resolve().parents[3]


# ── 1. unregister_app ────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["../prod/docker-compose", "/etc/hosts-backup", "a/b", "Upper"])
def test_a_path_like_name_is_refused_before_anything_is_deleted(tmp_path: Path, name: str) -> None:
    registry = tmp_path / "apps"
    registry.mkdir()
    victim = tmp_path / "prod" / "docker-compose.yaml"
    victim.parent.mkdir()
    victim.write_text("services: {}\n")
    with pytest.raises(AppRegistryError, match="must match"):
        unregister_app(name, directory=registry)
    assert victim.exists()


def test_a_valid_name_still_unregisters(tmp_path: Path) -> None:
    registry = tmp_path / "apps"
    register_app("wip-kb", tmp_path, directory=registry)
    assert unregister_app("wip-kb", directory=registry) is True
    assert unregister_app("wip-kb", directory=registry) is False


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """`Path.home()` under tmp_path, so the verb never reaches the real
    `~/.wip-deploy/apps/` whatever it does with the name."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def test_the_verb_exits_2_with_the_reason(isolated_home: Path) -> None:
    r = runner.invoke(cli_app, ["unregister-app", "../prod/docker-compose"])
    assert r.exit_code == 2
    assert "must match" in r.output


def test_a_copied_or_renamed_registration_is_removed_too(tmp_path: Path) -> None:
    """Installs read a registry file by the name it holds, not its filename:
    a copy under another filename still registers the app, so it goes too."""
    registry = tmp_path / "apps"
    entry = register_app("wip-kb", tmp_path, directory=registry)
    (registry / "wip-kb-old.yaml").write_text(entry.read_text())
    entry.rename(registry / "renamed.yaml")
    assert set(read_registry(registry)) == {"wip-kb"}

    assert unregister_app("wip-kb", directory=registry) is True

    assert read_registry(registry) == {}
    assert unregister_app("wip-kb", directory=registry) is False


def test_a_file_named_for_the_app_but_holding_another_stays(tmp_path: Path) -> None:
    """`<name>.yaml` that registers another app is that app's registration."""
    registry = tmp_path / "apps"
    other = register_app("other-app", tmp_path, directory=registry)
    other.rename(registry / "wip-kb.yaml")

    assert unregister_app("wip-kb", directory=registry) is False

    assert set(read_registry(registry)) == {"other-app"}


def test_a_directory_named_for_the_app_is_no_registration(tmp_path: Path) -> None:
    """`<name>.yaml` that is a directory registers nothing — `read_registry`
    cannot read it and skips it — so unregistering leaves it alone rather
    than raising on the unlink."""
    registry = tmp_path / "apps"
    registry.mkdir()
    (registry / "wip-kb.yaml").mkdir()

    assert unregister_app("wip-kb", directory=registry) is False

    assert (registry / "wip-kb.yaml").is_dir()


# ── 2. validate_manifest ─────────────────────────────────────────────────


def _validate(tmp_path: Path, body: dict) -> list[str]:
    _app, errors = validate_manifest(_write_manifest(tmp_path / "wip-app.yaml", body), REPO_ROOT)
    return [e.format() for e in errors]


@pytest.mark.parametrize("name,what", [("registry", "a component"), ("caddy", "the front door")])
def test_an_app_named_like_a_component_is_refused(tmp_path: Path, name: str, what: str) -> None:
    body = _valid_manifest_body(name)
    body["app_metadata"]["label"] = f"{name}-ui"
    errors = _validate(tmp_path, body)
    assert any(f"is the name of {what}" in e for e in errors), errors


def test_an_app_may_be_named_as_a_reference_target(tmp_path: Path) -> None:
    body = _valid_manifest_body("ref-app")
    body["spec"]["depends_on"] = ["react-console"]
    body["spec"]["env"]["required"].append(
        {"name": "CONSOLE_URL", "source": {"from_component": "react-console"}}
    )
    assert _validate(tmp_path, body) == []


def test_an_unknown_target_is_still_refused(tmp_path: Path) -> None:
    body = _valid_manifest_body("ref-app")
    body["spec"]["depends_on"] = ["no-such-thing"]
    errors = _validate(tmp_path, body)
    assert any("undiscovered component or app 'no-such-thing'" in e for e in errors), errors


def test_a_pass_names_the_checks_that_need_an_install(tmp_path: Path) -> None:
    path = _write_manifest(tmp_path / "wip-app.yaml", _valid_manifest_body("solo-app"))
    r = runner.invoke(cli_app, ["validate-manifest", str(path), "--repo-root", str(REPO_ROOT)])
    assert r.exit_code == 0, r.output
    out = " ".join(r.output.split())
    assert "Checked at install, not here: the rules that depend on the install" in out
    for rule in ("namespace reservations", "from_component target is enabled",
                 "auth mode oidc or hybrid", "privileged_key"):
        assert rule in out


def test_a_pass_lists_every_rule_left_to_the_install(tmp_path: Path) -> None:
    """One list, printed whole: the pass line and the docstrings no longer
    each give their own."""
    path = _write_manifest(tmp_path / "wip-app.yaml", _valid_manifest_body("solo-app"))
    r = runner.invoke(cli_app, ["validate-manifest", str(path), "--repo-root", str(REPO_ROOT)])
    assert r.exit_code == 0, r.output
    out = " ".join(r.output.split())
    for rule in INSTALL_ONLY_RULES:
        assert " ".join(rule.split()) in out
    assert "from_spec" not in " ".join(INSTALL_ONLY_RULES)  # checked here now


def _operator_secret(body: dict, secret: str) -> dict:
    body["spec"]["env"]["optional"].append(
        {"name": "TOKEN", "source": {"from_secret": secret, "supplied_by": "operator"}}
    )
    return body


@pytest.mark.parametrize("secret", ["app-own-app-api-key", "app-own-app-api-key.bcrypt"])
def test_the_apps_own_key_is_not_an_operator_secret(tmp_path: Path, secret: str) -> None:
    """The install counts the app's own derived key (and its bcrypt
    companion) as an owner's, so the author's check refuses it too."""
    errors = _validate(tmp_path, _operator_secret(_valid_manifest_body("own-app"), secret))
    assert any("the app's own key" in e and "the install refuses it" in e for e in errors), errors
    # Only the key itself can be read deployer-supplied: the manifest rule
    # admits an app's own derived key by name, and not its bcrypt companion,
    # so the companion gets the rename hint instead.
    if secret.endswith(".bcrypt"):
        assert any("give the secret a name of the app's own" in e for e in errors), errors
    else:
        assert any("without supplied_by: operator" in e for e in errors), errors


def test_a_bcrypt_companion_of_a_deployer_secret_is_refused(tmp_path: Path) -> None:
    errors = _validate(tmp_path, _operator_secret(_valid_manifest_body("bc-app"), "mongo-root-password.bcrypt"))
    assert any("a secret the deployer generates" in e for e in errors), errors


def test_an_unknown_from_spec_path_is_refused_here(tmp_path: Path) -> None:
    """The path set is the deployer's own and fixed: judged here exactly as
    the install judges it."""
    body = _valid_manifest_body("spec-app")
    body["spec"]["env"]["required"].append(
        {"name": "INTERNAL", "source": {"from_spec": "network.no_such_value"}}
    )
    errors = _validate(tmp_path, body)
    assert any("from_spec 'network.no_such_value'" in e for e in errors), errors


def test_a_known_from_spec_path_passes(tmp_path: Path) -> None:
    from wip_deploy.spec.validators import _spec_context_paths

    body = _valid_manifest_body("spec-ok")
    body["spec"]["env"]["required"].append(
        {"name": "X", "source": {"from_spec": sorted(_spec_context_paths())[0]}}
    )
    assert _validate(tmp_path, body) == []
