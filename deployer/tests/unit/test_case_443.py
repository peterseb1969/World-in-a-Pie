"""Regression coverage for CASE-443 — scoped compose apply for app verbs.

`add-app`/`remove-app` promised (CASE-313) to preserve the rest of the
install untouched, but on compose the apply path ran an unscoped
`compose up -d`, recreating the whole stack (and on dev target, the
CASE-282 stale-wipe `rm -f`'d every wip-* container first).

Contract under test, all via mocked subprocess / patched helpers:

  - `apply_compose(services_scope=[svc])` passes the scope to `_run_up`,
    skips the dev-target stale wipe, and scopes the health wait.
  - `services_scope=[]` (config-only mutation, e.g. remove-app) runs NO
    `compose up` at all — an empty service list reaching `up -d` would
    be the full-stack up the scoping exists to prevent.
  - `services_scope=None` keeps install semantics: full up + dev wipe.
  - Proxy reload fires only for a proxy whose rendered Caddyfile is not the
    one it is recorded as serving — on every compose apply, scoped or not (a
    full up never recreates a proxy for a routing change), and on every
    scoped dev apply; a full dev apply recreates the proxies instead.
  - `_reload_proxy` execs `caddy reload` and reports whether it worked; a
    failed reload is never followed by a restart (Caddy keeps serving the
    old config; a restart would boot it on the refused file).
  - `_wait_healthy(only=...)` intersects the expected set.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from wip_deploy.apply import _reload_proxy, apply_compose
from wip_deploy.renderers.base import FileTree
from wip_deploy.spec import Deployment


def _deployment(target: str = "compose") -> Deployment:
    platform: dict = {"compose": {"data_dir": "/tmp/wip-test-data"}}
    if target == "dev":
        platform["dev"] = {}
    return Deployment.model_validate(
        {
            "metadata": {"name": "test-install"},
            "spec": {
                "target": target,
                "apps": [],
                "modules": {"optional": []},
                "auth": {"mode": "api-key-only", "gateway": False, "users": []},
                "network": {"hostname": "wip.localhost"},
                "images": {},
                "platform": platform,
                "secrets": {"backend": "file", "location": "/tmp/wip-test-secrets"},
                "apply": {"wait": False},
            },
        }
    )


def _tree(files: dict[str, str] | None = None) -> FileTree:
    tree = FileTree()
    tree.add("docker-compose.yaml", "services: {}\n")
    for rel, content in (files or {}).items():
        tree.add(rel, content)
    return tree


def _apply(tmp_path: Path, *, deployment, tree, services_scope):
    """Run apply_compose with every subprocess-touching helper patched."""
    with (
        patch("wip_deploy.apply._detect_compose_cmd", return_value=["podman-compose"]),
        patch("wip_deploy.apply._run_build"),
        patch("wip_deploy.apply._run_up") as run_up,
        patch("wip_deploy.apply._remove_install_containers") as wipe,
        patch("wip_deploy.apply._check_containers_created"),
        patch("wip_deploy.runtime.cli", return_value=None),
        patch("wip_deploy.apply._reload_proxy") as reload_proxy,
        patch("wip_deploy.apply._run_post_install"),
    ):
        result = apply_compose(
            deployment=deployment,
            components=[],
            apps=[],
            tree=tree,
            install_dir=tmp_path,
            services_scope=services_scope,
        )
    return result, run_up, wipe, reload_proxy


class TestScopedUp:
    def test_scope_passes_services_to_run_up(self, tmp_path: Path) -> None:
        _, run_up, _, _ = _apply(
            tmp_path,
            deployment=_deployment(),
            tree=_tree(),
            services_scope=["wip-aa"],
        )
        assert run_up.call_count == 1
        assert run_up.call_args.kwargs["services"] == ["wip-aa"]

    def test_empty_scope_skips_up_entirely(self, tmp_path: Path) -> None:
        result, run_up, _, _ = _apply(
            tmp_path,
            deployment=_deployment(),
            tree=_tree(),
            services_scope=[],
        )
        run_up.assert_not_called()
        assert result.services_up == 0

    def test_none_scope_keeps_full_up(self, tmp_path: Path) -> None:
        _, run_up, _, _ = _apply(
            tmp_path,
            deployment=_deployment(),
            tree=_tree(),
            services_scope=None,
        )
        assert run_up.call_count == 1
        assert "services" not in run_up.call_args.kwargs

    def test_scoped_up_reports_scope_size(self, tmp_path: Path) -> None:
        result, _, _, _ = _apply(
            tmp_path,
            deployment=_deployment(),
            tree=_tree(),
            services_scope=["wip-aa"],
        )
        assert result.services_up == 1


class TestDevWipeGate:
    def test_dev_full_install_still_wipes(self, tmp_path: Path) -> None:
        _, _, wipe, _ = _apply(
            tmp_path,
            deployment=_deployment(target="dev"),
            tree=_tree(),
            services_scope=None,
        )
        wipe.assert_called_once()

    def test_dev_scoped_mutation_never_wipes(self, tmp_path: Path) -> None:
        _, _, wipe, _ = _apply(
            tmp_path,
            deployment=_deployment(target="dev"),
            tree=_tree(),
            services_scope=["wip-aa"],
        )
        wipe.assert_not_called()


def _serving(install_dir: Path, rel: str, ctr: str, content: str) -> None:
    """A proxy `ctr` that runs `content`: the file is on disk and recorded as
    delivered, as an earlier apply leaves it."""
    import hashlib
    import json

    (install_dir / rel).parent.mkdir(parents=True, exist_ok=True)
    (install_dir / rel).write_text(content)
    stamp = install_dir / ".proxy-config-delivered.json"
    delivered = json.loads(stamp.read_text()) if stamp.is_file() else {}
    delivered[ctr] = hashlib.sha256(content.encode()).hexdigest()
    stamp.write_text(json.dumps(delivered))


class TestProxyReload:
    CADDY = "config/caddy/Caddyfile"
    ROUTER = "config/router/Caddyfile"

    def test_changed_router_config_reloads_router_only(self, tmp_path: Path) -> None:
        _serving(tmp_path, self.CADDY, "caddy", "edge-v1")
        _serving(tmp_path, self.ROUTER, "router", "router-v1")

        _, _, _, reload_proxy = _apply(
            tmp_path,
            deployment=_deployment(),
            tree=_tree({self.CADDY: "edge-v1", self.ROUTER: "router-v2"}),
            services_scope=["wip-aa"],
        )
        assert reload_proxy.call_args_list == [(("test-install_wip-router",),)]

    def test_unchanged_configs_reload_nothing(self, tmp_path: Path) -> None:
        _serving(tmp_path, self.CADDY, "caddy", "edge-v1")

        _, _, _, reload_proxy = _apply(
            tmp_path,
            deployment=_deployment(),
            tree=_tree({self.CADDY: "edge-v1"}),
            services_scope=["wip-aa"],
        )
        reload_proxy.assert_not_called()

    def test_unscoped_compose_install_reloads_a_changed_proxy(self, tmp_path: Path) -> None:
        # A compose full up does not recreate the proxy for a routing change:
        # its service is static and the Caddyfile is a bind mount. Re-running
        # `install` to add an app is a full apply, and its route must go live.
        _serving(tmp_path, self.CADDY, "caddy", "edge-v1")
        _, _, _, reload_proxy = _apply(
            tmp_path,
            deployment=_deployment(),
            tree=_tree({self.CADDY: "edge-v2"}),
            services_scope=None,
        )
        assert reload_proxy.call_args_list == [(("test-install_wip-caddy",),)]

    def test_unscoped_compose_install_with_unchanged_proxies_reloads_nothing(
        self, tmp_path: Path
    ) -> None:
        _serving(tmp_path, self.CADDY, "caddy", "edge-v1")
        _, _, _, reload_proxy = _apply(
            tmp_path,
            deployment=_deployment(),
            tree=_tree({self.CADDY: "edge-v1"}),
            services_scope=None,
        )
        reload_proxy.assert_not_called()

    def test_unscoped_dev_install_needs_no_reload(self, tmp_path: Path) -> None:
        # A full dev apply removes and recreates every container of the
        # install, so each proxy starts on the new config.
        _serving(tmp_path, self.CADDY, "caddy", "edge-v1")
        _, _, _, reload_proxy = _apply(
            tmp_path,
            deployment=_deployment(target="dev"),
            tree=_tree({self.CADDY: "edge-v2"}),
            services_scope=None,
        )
        reload_proxy.assert_not_called()


class TestReloadProxyHelper:
    @patch("wip_deploy.apply.subprocess.run")
    @patch("wip_deploy.apply.shutil.which", return_value="/usr/bin/podman")
    def test_exec_reload_happy_path(self, _which: MagicMock, run: MagicMock) -> None:
        run.return_value = MagicMock(returncode=0)
        _reload_proxy("wip-router")
        assert run.call_count == 1
        cmd = run.call_args_list[0].args[0]
        assert cmd[:3] == ["podman", "exec", "wip-router"]
        assert "reload" in cmd

    @patch("wip_deploy.apply.subprocess.run")
    @patch("wip_deploy.apply.shutil.which", return_value="/usr/bin/podman")
    def test_a_failed_reload_is_not_followed_by_a_restart(
        self, _which: MagicMock, run: MagicMock
    ) -> None:
        run.return_value = MagicMock(returncode=1)
        assert _reload_proxy("wip-caddy") is False
        assert run.call_count == 1
        assert "restart" not in run.call_args_list[0].args[0]

    @patch("wip_deploy.apply.subprocess.run")
    @patch("wip_deploy.apply.shutil.which", return_value=None)
    def test_no_runtime_is_silent(self, _which: MagicMock, run: MagicMock) -> None:
        _reload_proxy("wip-caddy")
        run.assert_not_called()


class TestWaitHealthyOnly:
    def test_only_filters_expected_set(self, tmp_path: Path) -> None:
        from wip_deploy.apply import _wait_healthy

        with (
            patch(
                "wip_deploy.apply._services_with_healthchecks",
                return_value={"wip-a", "wip-b"},
            ),
            patch(
                "wip_deploy.apply._compose_ps",
                return_value={"wip-a": "healthy", "wip-b": "starting"},
            ),
        ):
            deployment = _deployment()
            deployment.spec.apply.wait = True
            # Unscoped would block on wip-b; scoped to wip-a nothing is pending.
            assert not _wait_healthy(
                install_dir=tmp_path,
                compose_cmd=["podman-compose"],
                components=[],
                apps=[],
                deployment=deployment,
                only={"wip-a"},
            )

    def test_only_empty_set_short_circuits(self, tmp_path: Path) -> None:
        from wip_deploy.apply import _wait_healthy

        with patch(
            "wip_deploy.apply._services_with_healthchecks",
            return_value={"wip-a"},
        ):
            assert not _wait_healthy(
                install_dir=tmp_path,
                compose_cmd=["podman-compose"],
                components=[],
                apps=[],
                deployment=_deployment(),
                only=set(),
            )


def _owner(name: str) -> MagicMock:
    owner = MagicMock()
    owner.metadata.name = name
    return owner


def _apply_waiting(tmp_path: Path, *, services_scope):
    """apply_compose with wait on and health confirmed: the post-install hooks
    and Garage provisioning run, and see the component and app lists."""
    deployment = _deployment()
    deployment.spec.apply.wait = True
    components = [_owner("registry"), _owner("garage")]
    apps = [_owner("wip-aa"), _owner("wip-kb")]
    with (
        patch("wip_deploy.apply._detect_compose_cmd", return_value=["podman-compose"]),
        patch("wip_deploy.apply._run_build"),
        patch("wip_deploy.apply._run_up"),
        patch("wip_deploy.apply._check_containers_created"),
        patch("wip_deploy.runtime.cli", return_value=None),
        patch("wip_deploy.apply._reload_proxy"),
        patch("wip_deploy.apply._wait_healthy", return_value=[]),
        patch("wip_deploy.apply._run_post_install") as hooks,
        patch("wip_deploy.apply._provision_garage_if_active") as garage,
    ):
        apply_compose(
            deployment=deployment, components=components, apps=apps,
            tree=_tree(), install_dir=tmp_path, services_scope=services_scope,
        )
    hook_owners = [o.metadata.name for o in (*hooks.call_args.args[2], *hooks.call_args.args[3])]
    garage_components = [c.metadata.name for c in garage.call_args.args[1]]
    return hook_owners, garage_components


class TestScopedPostInstall:
    """A scoped apply runs only the scoped services' hooks and Garage
    provisioning only when garage is in scope, as apply_k8s does."""

    def test_a_scoped_apply_runs_only_the_scoped_owners_hooks(self, tmp_path: Path) -> None:
        hook_owners, garage_components = _apply_waiting(tmp_path, services_scope=["wip-aa"])
        assert hook_owners == ["wip-aa"]
        assert garage_components == []

    def test_garage_in_scope_is_provisioned(self, tmp_path: Path) -> None:
        hook_owners, garage_components = _apply_waiting(tmp_path, services_scope=["garage"])
        assert hook_owners == ["garage"]
        assert garage_components == ["garage"]

    def test_an_empty_scope_runs_no_hook(self, tmp_path: Path) -> None:
        assert _apply_waiting(tmp_path, services_scope=[]) == ([], [])

    def test_a_full_apply_runs_every_owners_hooks(self, tmp_path: Path) -> None:
        hook_owners, garage_components = _apply_waiting(tmp_path, services_scope=None)
        assert hook_owners == ["registry", "garage", "wip-aa", "wip-kb"]
        assert garage_components == ["registry", "garage"]
