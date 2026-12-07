"""Contract tests for the scoped k8s apply.

A single-service mutation on a k8s install (an app tag roll via
app-deploy, an add-app) must apply ONLY the shared cross-cutting files
plus the named services' manifests — never the full tree, never with
--prune. "kubectl apply is already incremental" is not a scope: the
full-tree apply recreates any unrelated manifest that drifted from live
(renderer churn between invocations), which once bounced mongodb and
flashed every Mongo-backed service unhealthy during a one-app tag roll;
prune against a partial apply set would delete what isn't in it.

Deletion still requires the full apply's prune, so a verb that removes
workloads (remove-app) passes None, the full tree. Every scope, empty or
not, narrows the apply: the empty scope is the config-only verbs'
(group-map, app-namespace) apply of the shared files alone.

Layers:
- `_kubectl_apply_scoped` over a synthetic install dir, `_kubectl_run`
  mocked — pins the exact apply set and the absence of -R/--prune.
- `apply_k8s` with a synthetic tree and wait disabled — pins that the
  scope narrows the apply, the workload count, and the hook set.
- `_apply_and_persist_mutation` forwarding — pins that a scope, empty
  or not, is forwarded on k8s, and None is not.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from wip_deploy.apply import ApplyError, _kubectl_apply_scoped, _kubectl_changed, apply_k8s
from wip_deploy.renderers import FileTree
from wip_deploy.spec import (
    AppRef,
    AuthSpec,
    Deployment,
    DeploymentMetadata,
    DeploymentSpec,
    ImagesSpec,
    K8sPlatform,
    NetworkSpec,
    PlatformSpec,
    SecretsSpec,
)

SHARED = (
    "api-keys-secret.yaml", "configmaps.yaml", "ingress.yaml",
    "network-policies.yaml", "secrets.yaml",
)


def _write_install_dir(tmp_path: Path, services: dict[str, str]) -> Path:
    """Materialize a minimal rendered tree: shared files + per-service
    manifests. `services` maps name → subdir ('services' or
    'infrastructure')."""
    (tmp_path / "namespace.yaml").write_text("kind: Namespace\n")
    for rel in SHARED:
        (tmp_path / rel).write_text("{}\n")
    for name, subdir in services.items():
        d = tmp_path / subdir
        d.mkdir(exist_ok=True)
        (d / f"{name}.yaml").write_text("kind: Deployment\n")
    return tmp_path


def _applied_files(mock_run: MagicMock) -> list[str]:
    """Extract the -f argument of every kubectl apply call."""
    out = []
    for call in mock_run.call_args_list:
        args = call.args[0]
        assert args[0] == "apply", args
        out.append(Path(args[args.index("-f") + 1]).name)
    return out


class TestKubectlApplyScoped:
    def test_applies_shared_plus_named_service_only(self, tmp_path: Path) -> None:
        _write_install_dir(
            tmp_path,
            {"wip-kb": "services", "mongodb": "infrastructure"},
        )
        with patch("wip_deploy.apply._kubectl_run") as mock_run:
            _kubectl_apply_scoped(tmp_path, "kb", ["wip-kb"])

        applied = _applied_files(mock_run)
        assert applied == [
            "namespace.yaml", *SHARED, "wip-kb.yaml",
        ]
        # The drifted-collateral regression: an unrelated manifest that
        # exists in the rendered tree must NOT be in the apply set.
        assert "mongodb.yaml" not in applied

    def test_never_recursive_never_prune(self, tmp_path: Path) -> None:
        _write_install_dir(tmp_path, {"wip-kb": "services"})
        with patch("wip_deploy.apply._kubectl_run") as mock_run:
            _kubectl_apply_scoped(tmp_path, "kb", ["wip-kb"])

        for call in mock_run.call_args_list:
            args = call.args[0]
            assert "-R" not in args, args
            assert not any(a.startswith("--prune") for a in args), args

    def test_the_front_door_is_shared(self, tmp_path: Path) -> None:
        # Every app's route is in wip-caddy's Caddyfile ConfigMap, so a
        # one-app apply must carry it, or the app is never routed.
        _write_install_dir(
            tmp_path,
            {"wip-kb": "services", "caddy": "services", "react-console": "services"},
        )
        with patch("wip_deploy.apply._kubectl_run") as mock_run:
            _kubectl_apply_scoped(tmp_path, "kb", ["wip-kb"])
        applied = _applied_files(mock_run)
        assert applied == ["namespace.yaml", *SHARED, "caddy.yaml", "wip-kb.yaml"]
        assert "react-console.yaml" not in applied

    def test_infrastructure_manifest_is_found(self, tmp_path: Path) -> None:
        _write_install_dir(tmp_path, {"statefulapp": "infrastructure"})
        with patch("wip_deploy.apply._kubectl_run") as mock_run:
            _kubectl_apply_scoped(tmp_path, "kb", ["statefulapp"])
        assert "statefulapp.yaml" in _applied_files(mock_run)

    @pytest.mark.parametrize(
        ("kind", "subdir", "deleted_kind"),
        [("StatefulSet", "infrastructure", "deployment"), ("Deployment", "services", "statefulset")],
    )
    def test_a_flipped_workload_kind_deletes_the_other_kind(
        self, tmp_path: Path, kind: str, subdir: str, deleted_kind: str
    ) -> None:
        # A service whose storage flipped its kind: the old workload of the
        # other kind must go, or both run behind one Service. Only that named
        # object, after its own apply, never by prune, and only for the
        # named service (not the front door, not another workload).
        _write_install_dir(tmp_path, {"caddy": "services", "other": "services"})
        d = tmp_path / subdir
        d.mkdir(exist_ok=True)
        (d / "react-console.yaml").write_text(
            "kind: Service\nmetadata: {name: wip-react-console}\n---\n"
            f"kind: {kind}\nmetadata: {{name: wip-react-console}}\n"
        )
        with patch("wip_deploy.apply._kubectl_run") as mock_run:
            _kubectl_apply_scoped(tmp_path, "dev-test", ["react-console"])

        calls = [c.args[0] for c in mock_run.call_args_list]
        assert calls[-2][:2] == ["apply", "-n"]
        assert calls[-2][-1].endswith("react-console.yaml")
        assert calls[-1] == [
            "delete", deleted_kind, "wip-react-console", "-n", "dev-test", "--ignore-not-found",
        ]
        assert [c for c in calls if c[0] == "delete"] == [calls[-1]]

    def test_a_delete_counts_as_a_change(self) -> None:
        # A failed step after the delete must report the cluster as changed,
        # so the CLI keeps the new spec.
        assert _kubectl_changed('deployment.apps "wip-react-console" deleted\n')
        assert not _kubectl_changed('statefulset.apps "wip-x" unchanged\n')

    def test_missing_manifest_is_a_hard_error(self, tmp_path: Path) -> None:
        _write_install_dir(tmp_path, {"wip-kb": "services"})
        with (
            patch("wip_deploy.apply._kubectl_run"),
            pytest.raises(ApplyError, match="no rendered manifest"),
        ):
            _kubectl_apply_scoped(tmp_path, "kb", ["nonexistent"])


# ────────────────────────────────────────────────────────────────────
# apply_k8s with a scope
# ────────────────────────────────────────────────────────────────────


def _k8s_deployment(apps: list[str]) -> Deployment:
    return Deployment(
        metadata=DeploymentMetadata(name="scoped-test"),
        spec=DeploymentSpec(
            target="k8s",
            apps=[AppRef(name=a, enabled=True) for a in apps],
            auth=AuthSpec(mode="api-key-only", gateway=False),
            network=NetworkSpec(hostname="wip-test.local"),
            images=ImagesSpec(registry="ghcr.io/x", tag="t1"),
            platform=PlatformSpec(k8s=K8sPlatform(namespace="kb")),
            secrets=SecretsSpec(backend="file", location="/tmp/s"),
            apply={"wait": False},
        ),
    )


def _fake_app(name: str) -> MagicMock:
    app = MagicMock()
    app.metadata.name = name
    app.spec.storage = None
    app.spec.post_install = []
    return app


def _synthetic_tree(services: dict[str, str]) -> FileTree:
    tree = FileTree()
    tree.add("namespace.yaml", "kind: Namespace\n")
    for rel in SHARED:
        tree.add(rel, "{}\n")
    for name, subdir in services.items():
        tree.add(f"{subdir}/{name}.yaml", "kind: Deployment\n")
    return tree


class TestApplyK8sScoped:
    def test_scope_narrows_apply_and_summary(self, tmp_path: Path) -> None:
        deployment = _k8s_deployment(apps=["wip-kb", "react-console"])
        tree = _synthetic_tree(
            {
                "wip-kb": "services",
                "react-console": "services",
                "mongodb": "infrastructure",
                "caddy": "services",
            }
        )
        with (
            patch("wip_deploy.apply.shutil.which", return_value="/usr/bin/kubectl"),
            patch("wip_deploy.apply._kubectl_run") as mock_run,
        ):
            result = apply_k8s(
                deployment=deployment,
                components=[],
                apps=[_fake_app("wip-kb"), _fake_app("react-console")],
                tree=tree,
                install_dir=tmp_path,
                services_scope=["wip-kb"],
            )

        applied = _applied_files(mock_run)
        assert "wip-kb.yaml" in applied
        assert "react-console.yaml" not in applied
        assert "mongodb.yaml" not in applied
        assert "caddy.yaml" in applied
        # The summary reflects the scoped set (the app and the front door it
        # waits on), not the whole tree.
        assert result.services_up == 2

    def test_no_scope_applies_full_tree(self, tmp_path: Path) -> None:
        deployment = _k8s_deployment(apps=["wip-kb"])
        tree = _synthetic_tree({"wip-kb": "services", "mongodb": "infrastructure"})
        with (
            patch("wip_deploy.apply.shutil.which", return_value="/usr/bin/kubectl"),
            patch("wip_deploy.apply._kubectl_run") as mock_run,
            # The whole-tree apply names the claims its render left behind; this
            # cluster holds none.
            patch("wip_deploy.apply.subprocess.run",
                  return_value=MagicMock(returncode=0, stdout="")),
        ):
            apply_k8s(
                deployment=deployment,
                components=[],
                apps=[_fake_app("wip-kb")],
                tree=tree,
                install_dir=tmp_path,
            )

        # Full-tree path: recursive apply with prune, exactly as before.
        full_apply = mock_run.call_args_list[-1].args[0]
        assert "-R" in full_apply
        assert "--prune" in full_apply


# ────────────────────────────────────────────────────────────────────
# _apply_and_persist_mutation forwarding
# ────────────────────────────────────────────────────────────────────


class TestScopeForwarding:
    def _run(self, deployment: Deployment, scope: list[str] | None) -> MagicMock:
        from wip_deploy.cli import _apply_and_persist_mutation

        from ._kube import unit_cluster

        if deployment.spec.platform.k8s is not None:
            deployment.spec.platform.k8s.kube = unit_cluster()
        result = MagicMock(healthy=True, post_install_skipped=[])
        with (
            patch("wip_deploy.cli._validate_or_exit"),
            patch("wip_deploy.cli._ensure_secrets_via_spec"),
            patch("wip_deploy.cli._render_tree"),
            patch("wip_deploy.cli._persist_deployment"),
            patch("wip_deploy.cli.apply_k8s", return_value=result) as mock_apply,
            patch("wip_deploy.cli.apply_compose", return_value=result),
        ):
            _apply_and_persist_mutation(
                deployment, [], [], Path("/tmp/x"), "test", services_scope=scope,
            )
        return mock_apply

    def test_nonempty_scope_is_forwarded_on_k8s(self) -> None:
        mock_apply = self._run(_k8s_deployment(apps=["wip-kb"]), ["wip-kb"])
        assert mock_apply.call_args.kwargs["services_scope"] == ["wip-kb"]

    def test_empty_scope_is_forwarded_on_k8s(self) -> None:
        """The empty scope is a config-only verb's (group-map,
        app-namespace): it deletes nothing, so it is forwarded and applies
        the shared files alone instead of the whole tree with prune.
        remove-app, which deletes, selects the full tree itself
        (removes_workloads)."""
        mock_apply = self._run(_k8s_deployment(apps=[]), [])
        assert mock_apply.call_args.kwargs["services_scope"] == []

    def test_none_scope_falls_back_to_full_tree_on_k8s(self) -> None:
        mock_apply = self._run(_k8s_deployment(apps=[]), None)
        assert "services_scope" not in mock_apply.call_args.kwargs


def test_every_top_level_manifest_is_shared(tmp_path: Path) -> None:
    """The key file (api-keys-secret.yaml) carries a new app's key and its
    namespace reservations; a fixed list of shared files once left it out,
    so an app added on k8s ran with a key no service knew."""
    _write_install_dir(tmp_path, {"wip-kb": "services"})
    (tmp_path / "some-future-file.yaml").write_text("{}\n")
    (tmp_path / "deployment.deployer-state").write_text("{}\n")
    with patch("wip_deploy.apply._kubectl_run") as mock_run:
        _kubectl_apply_scoped(tmp_path, "ns", ["wip-kb"])
    applied = _applied_files(mock_run)
    assert applied[0] == "namespace.yaml"
    assert "api-keys-secret.yaml" in applied
    assert "some-future-file.yaml" in applied
    assert "deployment.deployer-state" not in applied
    assert applied[-1] == "wip-kb.yaml"


class TestScopedApplyWaitsForTheFrontDoor:
    """A scoped apply applies wip-caddy (the renderer's front door: every
    app's route is in its Caddyfile), so it waits for it beside its own
    services, never for other services; a full apply waits for it too."""

    def _rollouts(self, tmp_path: Path, scope: list[str] | None) -> list[str]:
        deployment = _k8s_deployment(apps=["wip-kb"])
        deployment.spec.apply.wait = True
        tree = _synthetic_tree({"wip-kb": "services"})
        with (
            patch("wip_deploy.apply.shutil.which", return_value="/usr/bin/kubectl"),
            patch("wip_deploy.apply._kubectl_run"),
            patch("wip_deploy.apply.subprocess.run") as run,
        ):
            apply_k8s(
                deployment=deployment, components=[], apps=[_fake_app("wip-kb")],
                tree=tree, install_dir=tmp_path, services_scope=scope,
            )
        return [c.args[0][5] for c in run.call_args_list if c.args[0][:3] == ["kubectl", "rollout", "status"]]

    def test_a_scoped_apply_waits_for_its_services_and_the_front_door(self, tmp_path: Path) -> None:
        assert self._rollouts(tmp_path, ["wip-kb"]) == ["deployment/wip-wip-kb", "deployment/wip-caddy"]

    def test_a_full_apply_waits_for_the_front_door(self, tmp_path: Path) -> None:
        assert "deployment/wip-caddy" in self._rollouts(tmp_path, None)
