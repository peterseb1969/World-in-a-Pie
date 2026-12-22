"""`recover-state` rebuilds a lost saved spec from the install's rendered files.

Each round trip renders a known spec, reads the spec back from that render
alone, renders the result again and requires the same files and the same spec
(less `created_at`, which no file records). The gate: a spec field the files
show differently is refused, files that differ while every field matches are
written only with --accept-diff, and an install whose state reads is not
touched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import wip_deploy.cli as cli
from wip_deploy import recover_state as rs
from wip_deploy.discovery import Discovery, discover
from wip_deploy.secrets import ensure_secrets
from wip_deploy.secrets_backend import FileSecretBackend
from wip_deploy.spec import Deployment

REPO_ROOT = Path(__file__).parent.parent.parent.parent.resolve()
STATE = "deployment.deployer-state"
runner = CliRunner()


@pytest.fixture(scope="module")
def discovery() -> Discovery:
    return discover(REPO_ROOT)


def _assemble(flags: dict[str, Any], folder: Path) -> tuple[Deployment, list, list]:
    return cli._recover_assemble(
        flags, name="rs", root=REPO_ROOT, folder=folder,
        secrets_location=str(folder / "secrets"),
    )


def _render(deployment: Deployment, components: list, apps: list, folder: Path) -> dict[str, str]:
    secrets = ensure_secrets(deployment, components, apps, FileSecretBackend(folder / "secrets"))
    tree = cli._render_tree(deployment, components, apps, secrets, repo_root=REPO_ROOT)
    return {p.as_posix(): e.content for p, e in tree.files.items()}


def _spec(deployment: Deployment) -> dict[str, Any]:
    data = deployment.model_dump(mode="json")
    data["metadata"].pop("created_at")
    return data


def _round_trip(
    tmp_path: Path, flags: dict[str, Any], parts: dict[str, Any] | None = None,
) -> tuple[Deployment, Deployment, rs.Comparison]:
    original, components, apps = _assemble(flags, tmp_path)
    if parts:
        original = rs.apply_parts(original, parts)
    disk = _render(original, components, apps, tmp_path)

    inferred = rs.infer(rs.read_tree(disk), components, apps)
    rebuilt, _, _ = _assemble(inferred.flags, tmp_path)
    rebuilt = rs.apply_parts(rebuilt, inferred.parts)
    again = _render(rebuilt, components, apps, tmp_path)
    return original, rebuilt, rs.compare(again, disk)


def test_a_dev_install_is_read_back_from_its_files(tmp_path: Path) -> None:
    (tmp_path / "rc").mkdir()
    original, rebuilt, comparison = _round_trip(tmp_path, {
        "target": "dev", "hostname": "wip-rs.localhost", "https_port": 8455,
        "add": ["ingest-gateway"], "apps": ["react-console"],
        "privileged_apps": ["react-console"], "app_sources": {"react-console": tmp_path / "rc"},
    })
    assert comparison.matches
    assert _spec(rebuilt) == _spec(original)


def test_a_compose_install_with_images_and_api_key_auth_is_read_back(tmp_path: Path) -> None:
    original, rebuilt, comparison = _round_trip(tmp_path, {
        "target": "compose", "hostname": "wip.example.org", "tls": "letsencrypt",
        "registry": "ghcr.io/example", "tag": "20261205a",
        "tag_overrides": {"registry": "20261205b"}, "remove": ["mcp-server"],
        "auth_mode": "api-key-only", "apps": ["wip-kb"], "log_level": "DEBUG",
    })
    assert comparison.matches
    assert _spec(rebuilt) == _spec(original)


def test_a_k8s_install_is_read_back_from_its_manifests(tmp_path: Path) -> None:
    original, rebuilt, comparison = _round_trip(tmp_path, {
        "target": "k8s", "namespace": "rs-k8s", "hostname": "wip.example.org",
        "storage_class": "local-path", "ingress_class": "traefik",
        "ingress_controller": "traefik", "ingress_namespace": "edge",
        "tls_secret_name": "rs-tls", "registry": "ghcr.io/example", "tag": "20261205a",
        "apps": ["wip-kb"],
    })
    assert comparison.matches
    assert _spec(rebuilt) == _spec(original)


def test_what_later_verbs_added_is_read_back(tmp_path: Path) -> None:
    parts = {
        "auth.api_keys": [{"name": "ci", "namespaces": ["kb"], "grants": {"kb": "write"}}],
        "auth.users": [
            {"email": "admin@wip.local", "username": "admin", "groups": ["wip-admins"]},
            {"email": "ana@example.org", "username": "ana", "groups": ["wip-editors"]},
        ],
        "apps": {"wip-kb": {
            "namespaces": [{"name": "kb-extra", "settings": {"deletion_mode": "full"}}],
            "namespace_access": [{"namespace": "aa", "permission": "write"}],
        }},
    }
    original, rebuilt, comparison = _round_trip(
        tmp_path, {"target": "compose", "hostname": "wip.example.org", "apps": ["wip-kb"]}, parts,
    )
    assert comparison.matches
    assert _spec(rebuilt) == _spec(original)
    ref = next(a for a in rebuilt.spec.apps if a.name == "wip-kb")
    assert [n.name for n in ref.namespaces] == ["kb-extra"]


def test_a_field_the_files_show_differently_is_named(tmp_path: Path) -> None:
    flags = {"target": "compose", "hostname": "wip.example.org"}
    original, components, apps = _assemble(flags, tmp_path)
    disk = _render(original, components, apps, tmp_path)
    wrong, _, _ = _assemble({**flags, "hostname": "other.example.org"}, tmp_path)
    rendered = _render(wrong, components, apps, tmp_path)

    fields = rs.field_differences(
        rs.infer(rs.read_tree(disk), components, apps),
        rs.infer(rs.read_tree(rendered), components, apps),
    )

    assert ("hostname", "wip.example.org", "other.example.org") in fields


def test_a_dev_install_mounting_another_checkout_is_a_field_difference(discovery: Discovery) -> None:
    def tree(root: str) -> rs.TreeView:
        return rs.read_tree({"docker-compose.yaml": (
            "services:\n  registry:\n    image: registry:dev-rs\n    build: {context: x}\n"
            f"    volumes:\n    - {root}/components/registry/src:/app/src:ro\n"
        )})

    fields = rs.field_differences(
        rs.infer(tree("/checkouts/a"), discovery.components, discovery.apps),
        rs.infer(tree("/checkouts/b"), discovery.components, discovery.apps),
    )

    assert ("source_checkout", "/checkouts/a", "/checkouts/b") in fields


def test_the_comparison_leaves_out_source_copies_and_the_stamp() -> None:
    disk = {"docker-compose.yaml": "a", rs.RENDER_STAMP: "commit x\n"}
    rendered = {
        "docker-compose.yaml": "a", rs.RENDER_STAMP: "commit y\n",
        "build-contexts/registry/src/x.py": "new",
    }
    assert rs.compare(rendered, disk).matches


def test_the_stamp_names_the_checkout(tmp_path: Path) -> None:
    assert rs.stamped_commit(rs.render_stamp_text(None)) is None
    assert rs.stamped_commit("wip-deploy 2.1.0\ncommit abc123\n") == "abc123"


# ── the verb ──────────────────────────────────────────────────────────


def _install_folder(tmp_path: Path, discovery: Discovery) -> tuple[Path, Deployment]:
    folder = tmp_path / "install"
    deployment, components, apps = _assemble(
        {"target": "compose", "hostname": "wip.example.org", "registry": "ghcr.io/example"}, folder,
    )
    secrets = ensure_secrets(deployment, components, apps, FileSecretBackend(folder / "secrets"))
    cli._render_tree(deployment, components, apps, secrets, repo_root=REPO_ROOT).write(folder)
    return folder, deployment


def _recover(folder: Path, *extra: str) -> Any:
    return runner.invoke(cli.app, [
        "recover-state", "--name", "rs", "--install-dir", str(folder),
        "--repo-root", str(REPO_ROOT), *extra,
    ])


@pytest.fixture(autouse=True)
def _no_container_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_running_runtime", lambda _name: "podman")


def test_a_dry_run_writes_nothing(tmp_path: Path, discovery: Discovery) -> None:
    folder, _ = _install_folder(tmp_path, discovery)

    result = _recover(folder)

    assert result.exit_code == 0, result.output
    assert not (folder / STATE).exists()


def test_write_records_the_spec_the_files_show(tmp_path: Path, discovery: Discovery) -> None:
    folder, original = _install_folder(tmp_path, discovery)

    result = _recover(folder, "--write")

    assert result.exit_code == 0, result.output
    assert _spec(cli._load_deployment(folder)) == _spec(original)
    assert json.loads((folder / STATE).read_text())["repo_root"] == str(REPO_ROOT)


def test_files_the_renderer_changed_need_accept_diff(tmp_path: Path, discovery: Discovery) -> None:
    folder, _ = _install_folder(tmp_path, discovery)
    compose = folder / "docker-compose.yaml"
    compose.write_text(compose.read_text().replace("WIP_VARIANT:", "OLD_RENDERER_LINE: x\n      WIP_VARIANT:", 1))

    refused = _recover(folder, "--write")
    accepted = _recover(folder, "--write", "--accept-diff")

    assert refused.exit_code == 1
    assert accepted.exit_code == 0, accepted.output
    assert (folder / STATE).exists()


def test_a_wrong_flag_is_refused_even_with_accept_diff(tmp_path: Path, discovery: Discovery) -> None:
    folder, _ = _install_folder(tmp_path, discovery)

    result = _recover(folder, "--https-port", "9443", "--write", "--accept-diff")

    assert result.exit_code == 1
    assert not (folder / STATE).exists()


def test_an_install_whose_state_reads_is_left_alone(tmp_path: Path, discovery: Discovery) -> None:
    folder, original = _install_folder(tmp_path, discovery)
    cli._persist_deployment(original, folder)
    before = (folder / STATE).read_text()

    result = _recover(folder, "--write")

    assert result.exit_code == 2
    assert (folder / STATE).read_text() == before


def test_a_secret_the_store_lacks_is_not_recorded(tmp_path: Path, discovery: Discovery) -> None:
    # An install rendered before the renderer needed some secret: the store
    # lacks it, so the recovery render generates it in memory. Recording its
    # digest would make the next apply stop as if the store had lost it.
    folder, deployment = _install_folder(tmp_path, discovery)
    store = folder / "secrets"
    missing = sorted(p.name for p in store.iterdir() if p.name.startswith("nats-password-"))[0]
    (store / missing).unlink()

    result = _recover(folder, "--write", "--accept-diff")

    assert result.exit_code == 0, result.output
    assert not (store / missing).exists()
    digests = cli._load_state_secret_digests(folder)
    assert missing not in digests
    assert digests  # the stored secrets are still recorded
    components, apps = discovery.components, discovery.apps
    ensure_secrets(
        deployment, components, apps, FileSecretBackend(store), persist=False, known=digests,
    )


# ── connector secrets ─────────────────────────────────────────────────

BIND_PASSWORD = "ldap-bind-password"


def _connector_folder(
    tmp_path: Path, discovery: Discovery, secret_key: str | None, **config: Any,
) -> tuple[Path, Deployment]:
    """An installed folder whose LDAP connector reads its secret from
    `secret_key` (None: declared without one)."""
    folder = tmp_path / "install"
    deployment, components, apps = _assemble(
        {"target": "compose", "hostname": "wip.example.org", "registry": "ghcr.io/example"}, folder,
    )
    deployment = rs.apply_parts(deployment, {"auth.connectors": [{
        "id": "corp", "type": "ldap", "name": "Corp", "secret_key": secret_key,
        "config": {"host": "ldap.corp:636", **config},
    }]})
    store = folder / "secrets"
    store.mkdir(parents=True)
    if secret_key is not None:
        (store / "dex-connector-corp").write_text(BIND_PASSWORD)
    secrets = ensure_secrets(deployment, components, apps, FileSecretBackend(store))
    cli._render_tree(deployment, components, apps, secrets, repo_root=REPO_ROOT).write(folder)
    return folder, deployment


@pytest.mark.parametrize("secret_key", ["bindPW", "clientSecret", "customSecret"])
def test_a_connector_secret_stays_out_of_the_spec_and_the_output(
    tmp_path: Path, discovery: Discovery, secret_key: str,
) -> None:
    folder, original = _connector_folder(tmp_path, discovery, secret_key)
    assert BIND_PASSWORD in (folder / "config/dex/config.yaml").read_text()

    result = _recover(folder, "--write")

    assert result.exit_code == 0, result.output
    assert BIND_PASSWORD not in (folder / STATE).read_text()
    assert BIND_PASSWORD not in result.output
    assert _spec(cli._load_deployment(folder)) == _spec(original)


@pytest.mark.parametrize("stored", ["rotated-since", "ldap.corp:636-twice"])
def test_a_connector_secret_that_cannot_be_placed_is_refused(
    tmp_path: Path, discovery: Discovery, stored: str,
) -> None:
    # No config key holds the stored value, or two do.
    config = {"host": stored, "other": stored} if stored.endswith("twice") else {}
    folder, _ = _connector_folder(tmp_path, discovery, "customSecret", **config)
    (folder / "secrets" / "dex-connector-corp").write_text(stored)

    result = _recover(folder, "--write", "--accept-diff")

    assert result.exit_code == 2
    assert not (folder / STATE).exists()
    assert BIND_PASSWORD not in result.output


def test_a_connector_without_a_secret_is_written_only_when_confirmed(
    tmp_path: Path, discovery: Discovery,
) -> None:
    folder, original = _connector_folder(tmp_path, discovery, None)

    dry_run = _recover(folder)
    refused = _recover(folder, "--write", "--secretless-connector", "another")
    assert dry_run.exit_code == 0 and "--secretless-connector corp" in dry_run.output
    assert refused.exit_code == 2
    assert not (folder / STATE).exists()

    confirmed = _recover(folder, "--write", "--secretless-connector", "corp")
    assert confirmed.exit_code == 0, confirmed.output
    assert _spec(cli._load_deployment(folder)) == _spec(original)


def test_a_custom_key_whose_secret_the_store_lost_is_not_written(
    tmp_path: Path, discovery: Discovery,
) -> None:
    folder, _ = _connector_folder(tmp_path, discovery, "customSecret")
    (folder / "secrets" / "dex-connector-corp").unlink()

    result = _recover(folder, "--write", "--accept-diff")

    assert result.exit_code == 2
    assert not (folder / STATE).exists()
    assert BIND_PASSWORD not in result.output


def test_the_printed_diff_leaves_out_files_that_hold_secrets(
    tmp_path: Path, discovery: Discovery,
) -> None:
    # The store's bind password changed since the render: the Dex config
    # differs in exactly that line, old value on disk and new one rendered.
    folder, _ = _connector_folder(tmp_path, discovery, "bindPW")
    (folder / "secrets" / "dex-connector-corp").write_text("rotated-password")
    compose = folder / "docker-compose.yaml"
    compose.write_text(compose.read_text().replace("WIP_VARIANT:", "OLD_LINE: x\n      WIP_VARIANT:", 1))

    result = _recover(folder)

    assert "differs  config/dex/config.yaml" in result.output
    assert "not shown: the file holds secret values" in result.output
    assert BIND_PASSWORD not in result.output and "rotated-password" not in result.output
    assert "OLD_LINE" in result.output  # a file without secrets still shows its lines
