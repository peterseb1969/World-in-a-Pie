"""`wip-deploy api-key add|update|remove|list` on an existing install.

The verbs edit the saved spec's auth.api_keys and apply the shared files
alone: the key file reaches only the Registry, which re-imports it while
running, so nothing is recreated.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from wip_deploy.apply import ApplyError, changed_outside_scope
from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.cli import _load_deployment, _persist_deployment, app
from wip_deploy.config_gen.api_keys import API_KEYS_RENDER_PATH
from wip_deploy.discovery import Discovery, discover
from wip_deploy.renderers import render_compose
from wip_deploy.secrets import collect_required_secrets, ensure_secrets
from wip_deploy.secrets_backend import FileSecretBackend, ResolvedSecrets
from wip_deploy.spec import AppRef, Deployment
from wip_deploy.spec.deployment import SpecAPIKey

REPO_ROOT = Path(__file__).resolve().parents[3]
runner = CliRunner()

KBC = {"name": "kbc-client", "namespaces": ["kb", "library"],
       "grants": {"kb": "write", "library": "write"}}


@pytest.fixture(scope="module")
def discovery() -> Discovery:
    return discover(REPO_ROOT)


def _install(tmp_path: Path, *keys: SpecAPIKey, apps: tuple[AppRef, ...] = ()) -> Path:
    d = build_deployment(BuildInputs(
        target="compose", variant="dev", hostname="wip.localhost", tls="internal",
        compose_data_dir=tmp_path / "data",
    ))
    secrets = d.spec.secrets.model_copy(update={"location": str(tmp_path / "secrets")})
    d = d.model_copy(update={"spec": d.spec.model_copy(update={"secrets": secrets})})
    d.spec.auth.api_keys = list(keys)
    d.spec.apps = list(apps)
    _persist_deployment(d, tmp_path, repo_root=REPO_ROOT)
    return tmp_path


def _run(install: Path, *args: str) -> tuple[Any, Any]:
    with patch("wip_deploy.cli._apply_and_persist_mutation") as mutate:
        result = runner.invoke(
            app, ["api-key", *args, "--install-dir", str(install), "--repo-root", str(REPO_ROOT)],
        )
    return result, mutate


def _applied_keys(mutate: Any) -> dict[str, SpecAPIKey]:
    deployment: Deployment = mutate.call_args.args[0]
    return {k.name: k for k in deployment.spec.auth.api_keys}


def test_add_declares_the_key_and_applies_config_only(tmp_path: Path) -> None:
    install = _install(tmp_path)
    result, mutate = _run(install, "add", json.dumps(KBC))
    assert result.exit_code == 0, result.output
    assert mutate.call_args.kwargs["services_scope"] == []
    assert _applied_keys(mutate)["kbc-client"] == SpecAPIKey(**KBC)


def test_update_replaces_the_declaration(tmp_path: Path) -> None:
    install = _install(tmp_path, SpecAPIKey(**KBC), SpecAPIKey(name="other", namespaces=["x"]))
    changed = {**KBC, "grants": {"kb": "read"}}
    result, mutate = _run(install, "update", json.dumps(changed))
    assert result.exit_code == 0, result.output
    assert mutate.call_args.kwargs["services_scope"] == []
    keys = _applied_keys(mutate)
    assert keys["kbc-client"].grants == {"kb": "read"}
    assert keys["other"] == SpecAPIKey(name="other", namespaces=["x"])


def test_update_with_the_same_declaration_applies_nothing(tmp_path: Path) -> None:
    install = _install(tmp_path, SpecAPIKey(**KBC))
    result, mutate = _run(install, "update", json.dumps(KBC))
    assert result.exit_code == 0, result.output
    mutate.assert_not_called()


def test_remove_drops_the_key(tmp_path: Path) -> None:
    install = _install(tmp_path, SpecAPIKey(**KBC))
    result, mutate = _run(install, "remove", "kbc-client")
    assert result.exit_code == 0, result.output
    assert mutate.call_args.kwargs["services_scope"] == []
    assert _applied_keys(mutate) == {}
    assert mutate.call_args.kwargs["after_persist"] is not None


def _remove_with_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effect: BaseException | None,
) -> tuple[Any, Path]:
    """`api-key remove` through the real `_apply_and_persist_mutation`, its
    apply raising `effect` (or succeeding)."""
    import wip_deploy.cli as cli
    from wip_deploy.renderers.base import FileTree

    install = _install(tmp_path, SpecAPIKey(**KBC))
    secret = tmp_path / "secrets" / "kbc-client-api-key"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("revoked-plaintext")
    for fn in ("_validate_or_exit", "_select_cluster_or_exit",
               "_refuse_runtime_reservation_collisions", "_refuse_attachment_collisions"):
        monkeypatch.setattr(cli, fn, lambda *a, **k: None)
    monkeypatch.setattr(cli, "_ensure_secrets_via_spec",
                        lambda *a, **k: ResolvedSecrets(values={}, generated=()))
    monkeypatch.setattr(cli, "_render_tree", lambda *a, **k: FileTree())
    monkeypatch.setattr(cli, "changed_outside_scope", lambda *a, **k: [])
    monkeypatch.setattr(cli, "_echo_apply_outcome", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_echo_skipped_post_install", lambda *a, **k: None)

    def apply(**_kw: object) -> object:
        if effect is not None:
            raise effect
        return object()

    monkeypatch.setattr(cli, "apply_compose", apply)
    result = runner.invoke(app, [
        "api-key", "remove", "kbc-client",
        "--install-dir", str(install), "--repo-root", str(REPO_ROOT),
    ])
    return result, secret


def test_a_failure_after_the_change_still_removes_the_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The spec without the key is saved, so the secret goes too: a later
    `add` of the name mints a new plaintext instead of reviving the old one."""
    result, secret = _remove_with_apply(
        tmp_path, monkeypatch, ApplyError("health wait timed out", mutated=True),
    )
    assert result.exit_code == 1, result.output
    assert _load_deployment(tmp_path).spec.auth.api_keys == []
    assert not secret.exists()
    fresh = FileSecretBackend(secret.parent).get_or_generate(
        "kbc-client-api-key", lambda: "new-plaintext",
    )
    assert fresh == "new-plaintext"


def test_a_failure_before_the_change_keeps_key_and_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, secret = _remove_with_apply(
        tmp_path, monkeypatch, ApplyError("compose binary missing", mutated=False),
    )
    assert result.exit_code == 1, result.output
    assert [k.name for k in _load_deployment(tmp_path).spec.auth.api_keys] == ["kbc-client"]
    assert secret.read_text() == "revoked-plaintext"


def test_a_successful_remove_deletes_the_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, secret = _remove_with_apply(tmp_path, monkeypatch, None)
    assert result.exit_code == 0, result.output
    assert _load_deployment(tmp_path).spec.auth.api_keys == []
    assert not secret.exists()


@pytest.mark.parametrize("args,message", [
    (["add", json.dumps(KBC)], "already declared"),
    (["add", json.dumps({**KBC, "name": "fresh", "grants": {"elsewhere": "write"}})],
     "outside its read scope"),
    (["add", "not json"], "not valid JSON"),
    (["add", json.dumps({**KBC, "name": "legacy"})], "master key"),
    (["add", json.dumps({**KBC, "name": "wip-canary"})], "provisions itself"),
    (["add", json.dumps({**KBC, "name": "app-wip-kb"})], "provisions itself"),
    (["update", json.dumps({**KBC, "name": "unknown"})], "not a spec-declared key"),
    (["update", json.dumps({**KBC, "name": "app-wip-kb"})], "provisions itself"),
    (["remove", "unknown"], "not a spec-declared key"),
    (["remove", "app-wip-kb"], "provisions itself"),
])
def test_refusals(tmp_path: Path, args: list[str], message: str) -> None:
    install = _install(tmp_path, SpecAPIKey(**KBC), apps=(AppRef(name="wip-kb"),))
    result, mutate = _run(install, *args)
    assert result.exit_code != 0, result.output
    assert message in result.output
    mutate.assert_not_called()


def test_list_shows_no_plaintext(tmp_path: Path) -> None:
    install = _install(tmp_path, SpecAPIKey(**KBC), SpecAPIKey(name="api-owned", namespaces=["x"]))
    secret = tmp_path / "secrets" / "kbc-client-api-key"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("plaintext-value")
    result = runner.invoke(app, ["api-key", "list", "--install-dir", str(install)])
    assert result.exit_code == 0, result.output
    rows = [line.split() for line in result.output.strip().splitlines()[1:]]
    assert ["kbc-client", "kb,library", "kb=write,library=write"] in rows
    assert ["api-owned", "x", "(from", "the", "API)"] in rows
    assert "plaintext-value" not in result.output


def test_the_saved_spec_keeps_the_key(tmp_path: Path) -> None:
    """redeploy re-renders the saved spec, so a declared key must round-trip."""
    install = _install(tmp_path, SpecAPIKey(**KBC))
    assert _load_deployment(install).spec.auth.api_keys == [SpecAPIKey(**KBC)]


# --- what the apply changes ---------------------------------------------


def _deployment(*keys: SpecAPIKey) -> Deployment:
    d = build_deployment(BuildInputs(
        target="compose", variant="prod", hostname="wip.example.org", tls="internal",
        registry="ghcr.io/test", compose_data_dir=Path("/tmp/d"),
    ))
    d.spec.auth.api_keys = list(keys)
    return d


def _tree(d: Deployment, disc: Discovery, value: str = "x") -> Any:
    names = collect_required_secrets(d, disc.components, disc.apps)
    secrets = ResolvedSecrets(values=dict.fromkeys(names, value))
    return render_compose(d, disc.components, disc.apps, secrets)


def test_no_service_needs_a_restart(tmp_path: Path, discovery: Discovery) -> None:
    """Why the verbs can apply with an empty scope: the apply widens a scope
    to every service whose rendered definition changed, and a key changes
    none (the .env gains the key's secret, which no service reads)."""
    for path, entry in _tree(_deployment(), discovery).files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(entry.content)
    after = _tree(_deployment(SpecAPIKey(**KBC)), discovery)
    assert changed_outside_scope(after, tmp_path, "compose", []) == []
    # The probe sees a change that does reach services.
    rotated = _tree(_deployment(), discovery, value="y")
    assert changed_outside_scope(rotated, tmp_path, "compose", []) != []
    keys = {
        k["name"]: k
        for k in json.loads(after.files[Path(API_KEYS_RENDER_PATH)].content)["keys"]
    }
    assert keys["kbc-client"]["grants"] == {"kb": "write", "library": "write"}


def test_an_existing_secret_is_adopted(tmp_path: Path, discovery: Discovery) -> None:
    """A runtime key whose plaintext was saved as <name>-api-key keeps that
    plaintext when the key is declared, so its holders keep working."""
    backend = FileSecretBackend(tmp_path)
    (tmp_path / "kbc-client-api-key").write_text("runtime-plaintext")
    secrets = ensure_secrets(
        _deployment(SpecAPIKey(**KBC)), discovery.components, discovery.apps,
        backend, persist=False,
    )
    assert secrets.values["kbc-client-api-key"] == "runtime-plaintext"


# --- k8s: the live wip-secrets ---------------------------------------------


@pytest.fixture
def k8s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """CASE-512's harness on k8s: real secret resolution, drift check and
    state; the cluster's wip-secrets simulated as `live`."""
    from .test_case_512_app_key_follows_the_app import _Harness

    return _Harness(tmp_path, monkeypatch, target="k8s")


def _cluster_holds_the_store(h: Any) -> None:
    """What an apply leaves on the cluster: every value of the store."""
    h.live = {p.name: p.read_text() for p in h.store.iterdir()}


def test_k8s_remove_takes_the_value_out_of_the_live_secret(k8s: Any) -> None:
    """Left in the live Secret, the value would stop a later `add` on secret
    drift, and the drift's remedy (`secrets pull`) would restore the revoked
    plaintext. With it gone, `add` mints a new one."""
    assert k8s.run("api-key", "add", json.dumps(KBC)).exit_code == 0
    first = k8s.value("kbc-client-api-key")
    assert first is not None
    _cluster_holds_the_store(k8s)

    result = k8s.run("api-key", "remove", "kbc-client")
    assert result.exit_code == 0, result.output
    assert "kbc-client-api-key" not in k8s.live
    assert k8s.value("kbc-client-api-key") is None

    result = k8s.run("api-key", "add", json.dumps(KBC))
    assert result.exit_code == 0, result.output
    second = k8s.value("kbc-client-api-key")
    assert second is not None and second != first


def test_k8s_a_cluster_that_refuses_the_patch_does_not_fail_the_remove(k8s: Any) -> None:
    from wip_deploy.apply import LiveSecretReadUnavailable

    assert k8s.run("api-key", "add", json.dumps(KBC)).exit_code == 0
    _cluster_holds_the_store(k8s)
    k8s.patch_effect = LiveSecretReadUnavailable("forbidden")
    result = k8s.run("api-key", "remove", "kbc-client")
    assert result.exit_code == 0, result.output
    assert "kbc-client-api-key" in k8s.live
    assert k8s.value("kbc-client-api-key") is None
