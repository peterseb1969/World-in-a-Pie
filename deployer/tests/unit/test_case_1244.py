"""The apps-only install shape is retired.

An apps-only install ran an app's containers with no WIP backend of its own,
against a remote WIP: `--apps-only` (spec `modules.suppress_core`),
`--remote-wip` (`network.remote_wip_url`) and `import-bundle` (the remote's key
and CA, mounted into the apps through `network.external_ca_mount`). It was the
only shape with no login in front of its apps and the only one whose apps ran on
the install's `api-key` rather than a key of their own. An app that runs away
from its WIP is attached to it through the app edge instead.

What stays, and is pinned here: an app reads the WIP through this install's own
router and public URL, with its own derived key, and core is always active.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.cli import (
    app,
)
from wip_deploy.config_gen import make_spec_context, resolve_from_spec
from wip_deploy.config_gen.env import Literal, resolve_all_env
from wip_deploy.discovery import discover
from wip_deploy.spec.activation import is_component_active
from wip_deploy.spec.component import ActivationSpec
from wip_deploy.spec.deployment import ModulesSpec, NetworkSpec

REPO_ROOT = Path(__file__).resolve().parents[3]
runner = CliRunner()


@pytest.fixture(scope="module")
def discovery():
    return discover(REPO_ROOT)


def _deployment(apps: list[str] | None = None):
    return build_deployment(BuildInputs(
        name="t", preset="standard", target="compose", hostname="wip-pi.local",
        compose_data_dir=Path("/tmp/wip-1244"), apps=apps or [],
    ))


# ── the shape is gone from the spec and the CLI ─────────────────────────


@pytest.mark.parametrize("model,field", [
    (ModulesSpec, "suppress_core"),
    (NetworkSpec, "remote_wip_url"),
    (NetworkSpec, "external_ca_mount"),
    (ActivationSpec, "requires_core"),
])
def test_the_spec_has_no_apps_only_field(model, field: str) -> None:
    assert field not in model.model_fields


@pytest.mark.parametrize("flag", ["--apps-only", "--remote-wip"])
def test_install_has_no_apps_only_flag(flag: str) -> None:
    r = runner.invoke(app, ["install", flag])
    assert r.exit_code == 2 and "No such option" in r.output


def test_import_bundle_is_not_a_verb() -> None:
    r = runner.invoke(app, ["import-bundle", "--help"])
    assert r.exit_code == 2 and "No such command" in r.output


# ── what stays: core always runs, apps use this install's router and key ─


def test_core_and_its_infrastructure_are_always_active(discovery) -> None:
    d = _deployment()
    for name in ("registry", "def-store", "template-store", "document-store", "mongodb", "router"):
        component = next(c for c in discovery.components if c.metadata.name == name)
        assert is_component_active(component, d), name


def test_external_base_url_is_this_installs_public_url() -> None:
    ctx = make_spec_context(_deployment(), [])
    assert ctx.network.external_base_url == "https://wip-pi.local:8443"
    assert resolve_from_spec("network.external_base_url", ctx) == "https://wip-pi.local:8443"


def test_an_app_reaches_the_wip_through_the_router_with_its_own_key(discovery) -> None:
    d = _deployment(apps=["wip-cooking"])
    ctx = make_spec_context(d, discovery.components)
    env = resolve_all_env(d, discovery.components, discovery.apps, ctx)["wip-cooking"].required
    base = env["WIP_BASE_URL"]
    assert isinstance(base, Literal) and base.value == "http://wip-router:8080"
    assert env["WIP_API_KEY"].name == "app-wip-cooking-api-key"


# ── a state an older deployer saved ───────────────────────────────────────


def test_nuke_of_an_older_k8s_state_names_the_namespace_to_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A state below the current format is not read: nuke cannot tell which
    cluster a k8s install lives on, so it stops and names the namespace."""
    import wip_deploy.cli as cli

    payload = {"wip_deploy_format_version": 4, "deployment": _deployment().model_dump(mode="json")}
    (tmp_path / "deployment.deployer-state").write_text(json.dumps(payload))
    monkeypatch.setattr(cli, "_read_saved_target_and_namespace", lambda d: ("k8s", "wip"))
    with pytest.raises(typer.Exit) as stopped:
        cli.nuke(name="old", install_dir=tmp_path)
    assert stopped.value.exit_code == 2
    err = capsys.readouterr().err
    assert "format version 4" in err and "'wip'" in err


# ── a render reference nothing can resolve is an operator error ─────────────


def test_an_unresolvable_env_reference_aborts_the_render_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import wip_deploy.cli as cli
    from wip_deploy.config_gen.env import UncollectedSecretRef

    def refuse(*a, **kw):
        raise UncollectedSecretRef("APP_X: secret 'nope' was not collected")

    monkeypatch.setattr(cli, "_render_tree", refuse)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, [
        "render", "--registry", "ghcr.io/x", "--tag", "t", "--repo-root", str(REPO_ROOT),
        "--name", "preview", "--output-dir", str(tmp_path / "out"),
    ])
    assert result.exit_code == 2, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "render aborted" in result.output and "not collected" in result.output
