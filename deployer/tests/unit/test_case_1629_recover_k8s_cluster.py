"""`recover-state` on k8s finds the install's cluster and reads what the tree cannot show.

The cluster is the one whose namespace runs the tree's workloads, searched for
in every context of the kubeconfig files ($KUBECONFIG, ~/.kube); none or several, or a named
context that does not run them, is refused, and the shell's current context
gets no preference. From that cluster the verb reads the TLS mode (the TLS
Secret's certificate) and which of the tree's ranges are node, pod and Service
ranges. kubectl is faked; the certificates are real (openssl).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

import wip_deploy.cli as cli
from wip_deploy import kube
from wip_deploy import recover_state as rs
from wip_deploy.secrets import ensure_secrets
from wip_deploy.secrets_backend import FileSecretBackend
from wip_deploy.spec.deployment import K8sCluster

REPO_ROOT = Path(__file__).parent.parent.parent.parent.resolve()
WORKLOADS = {"wip-registry", "wip-mongodb"}
runner = CliRunner()
# The unit conftest answers every cluster check with one UID; the search tests
# fake kubectl itself (kube._run) and need the real check on top of it.
_REAL_CLUSTER_UID = kube.cluster_uid


# ── finding the cluster ───────────────────────────────────────────────


def _kubeconfig(path: Path, *contexts: str) -> str:
    path.write_text(json.dumps({
        "apiVersion": "v1", "kind": "Config",
        "contexts": [{"name": c, "context": {"cluster": c, "user": c}} for c in contexts],
    }))
    return str(path)


def _fake_kubectl(
    monkeypatch: pytest.MonkeyPatch, clusters: dict[tuple[str, str], tuple[str, set[str]] | None],
) -> None:
    """(kubeconfig, context) -> (cluster uid, workloads its namespace runs),
    or None for a context that does not answer."""

    def run(argv: list[str], kubeconfig: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        def done(out: str, code: int = 0) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, code, out, "")

        if argv[1:3] == ["config", "get-contexts"]:
            return done("\n".join(c for (k, c) in clusters if k == kubeconfig))
        entry = clusters.get((kubeconfig, argv[argv.index("--context") + 1]))
        if entry is None:
            return done("", 1)
        uid, running = entry
        if "kube-system" in argv:
            return done(uid)
        return done(" ".join(sorted(running)))

    monkeypatch.setattr(kube, "_run", run)
    monkeypatch.setattr(kube, "cluster_uid", _REAL_CLUSTER_UID)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("KUBECONFIG", raising=False)
    (tmp_path / ".kube" / "cache").mkdir(parents=True)
    return tmp_path


def test_every_kubeconfig_on_the_host_is_a_candidate(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kube_dir = home / ".kube"
    default = _kubeconfig(kube_dir / "config", "a")
    other = _kubeconfig(kube_dir / "k3s.yaml", "b")
    (kube_dir / "notes.txt").write_text("not a kubeconfig")
    extra = _kubeconfig(home / "elsewhere.yaml", "c")
    monkeypatch.setenv("KUBECONFIG", extra)

    assert kube.kubeconfig_files() == [extra, default, other]


def test_the_cluster_running_the_install_is_found_whatever_the_current_context(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default = _kubeconfig(home / ".kube" / "config", "busy", "dead")
    k3s = _kubeconfig(home / ".kube" / "k3s.yaml", "k3s")
    _fake_kubectl(monkeypatch, {
        (default, "busy"): ("uid-busy", {"something-else"}),
        (default, "dead"): None,
        (k3s, "k3s"): ("uid-k3s", WORKLOADS | {"wip-caddy"}),
    })

    search = kube.find_install_cluster("wip-k3s", WORKLOADS)

    assert search.found == [K8sCluster(kubeconfig=k3s, context="k3s", cluster_uid="uid-k3s")]
    assert search.searched == 3
    assert search.unreachable == [f"context 'dead' ({default})"]


def test_one_cluster_behind_two_contexts_is_one_cluster(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default = _kubeconfig(home / ".kube" / "config", "one", "alias")
    _fake_kubectl(monkeypatch, {
        (default, "one"): ("uid-1", WORKLOADS), (default, "alias"): ("uid-1", WORKLOADS),
    })

    assert [c.context for c in kube.find_install_cluster("ns", WORKLOADS).found] == ["one"]


def test_a_namespace_missing_one_workload_is_not_the_install(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default = _kubeconfig(home / ".kube" / "config", "half")
    _fake_kubectl(monkeypatch, {(default, "half"): ("uid-1", {"wip-registry"})})

    assert kube.find_install_cluster("ns", WORKLOADS).found == []


def _cluster(name: str) -> K8sCluster:
    return K8sCluster(kubeconfig=f"/k/{name}", context=name, cluster_uid=f"uid-{name}")


@pytest.mark.parametrize("found", [[], [_cluster("a"), _cluster("b")]])
def test_no_cluster_or_several_is_refused(monkeypatch: pytest.MonkeyPatch, found: list[K8sCluster]) -> None:
    monkeypatch.setattr(kube, "find_install_cluster", lambda ns, w: kube.ClusterSearch(found=found, searched=2))

    with pytest.raises(typer.Exit) as e:
        cli._recover_cluster_or_exit("ns", WORKLOADS, kube_context=None, kubeconfig=None)
    assert e.value.exit_code == 2


def test_a_named_context_that_does_not_run_the_install_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kube, "record", lambda ctx, kc: _cluster(ctx))
    monkeypatch.setattr(kube, "runs_workloads", lambda cluster, ns, w, timeout=30: False)

    with pytest.raises(typer.Exit) as e:
        cli._recover_cluster_or_exit("ns", WORKLOADS, kube_context="wrong", kubeconfig=None)
    assert e.value.exit_code == 2


# ── what the cluster shows ────────────────────────────────────────────


K3S = rs.ClusterFacts(
    node_ips=["192.168.1.61"], pod_cidrs=["10.42.0.0/24"],
    pod_ips=["10.42.0.153", "192.168.1.61"], service_ips=["10.43.0.10"],
)


def _view(*ranges: str) -> rs.TreeView:
    return rs.TreeView(target="k8s", services={}, config={}, cluster_ranges=list(ranges))


def test_each_range_takes_the_kind_whose_addresses_it_holds() -> None:
    inf = rs.Inference()

    rs.infer_from_cluster(_view("10.42.0.0/16", "10.43.0.0/16", "192.168.1.61/32"), inf, K3S, None)

    assert inf.flags["cluster_cidrs"] == [
        "pods=10.42.0.0/16", "services=10.43.0.0/16", "nodes=192.168.1.61/32",
    ]


def test_pod_addresses_place_a_range_when_the_nodes_carry_no_pod_cidr() -> None:
    facts = rs.ClusterFacts(node_ips=["10.0.0.5"], pod_ips=["10.1.7.9"], service_ips=["10.152.183.1"])
    inf = rs.Inference()

    rs.infer_from_cluster(_view("10.1.0.0/16"), inf, facts, None)

    assert inf.flags["cluster_cidrs"] == ["pods=10.1.0.0/16"]


@pytest.mark.parametrize("cidr", ["172.16.0.0/12", "0.0.0.0/0"])
def test_a_range_with_no_kind_or_several_is_named_not_guessed(cidr: str) -> None:
    inf = rs.Inference()

    rs.infer_from_cluster(_view("10.43.0.0/16", cidr), inf, K3S, None)

    assert inf.flags["cluster_cidrs"] == ["services=10.43.0.0/16"]
    assert any(cidr in line for line in inf.undetermined)


def _cert(tmp_path: Path, subject: str, *, issuer_subject: str | None = None) -> str:
    """A PEM certificate for `subject`; self-issued unless `issuer_subject` names a CA."""
    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    if issuer_subject is None:
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-keyout", str(key), "-out", str(crt), "-subj", subject,
        ], check=True, capture_output=True)
        return crt.read_text()
    ca_key, ca_crt, csr = tmp_path / "ca-k.pem", tmp_path / "ca-c.pem", tmp_path / "r.csr"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(ca_key), "-out", str(ca_crt), "-subj", issuer_subject,
    ], check=True, capture_output=True)
    subprocess.run([
        "openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key), "-out", str(csr), "-subj", subject,
    ], check=True, capture_output=True)
    subprocess.run([
        "openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
        "-CAcreateserial", "-days", "1", "-out", str(crt),
    ], check=True, capture_output=True)
    return crt.read_text()


def _tls(facts: rs.ClusterFacts, hostname: str = "wip.example.org") -> rs.Inference:
    inf = rs.Inference()
    rs.infer_from_cluster(_view(), inf, facts, hostname)
    return inf


def test_the_deployers_own_certificate_reads_as_self_signed(tmp_path: Path) -> None:
    inf = _tls(rs.ClusterFacts(tls_cert=_cert(tmp_path, "/CN=wip.example.org")))

    assert inf.flags["tls"] == "self-signed"


def test_a_certificate_issued_by_someone_else_reads_as_external(tmp_path: Path) -> None:
    inf = _tls(rs.ClusterFacts(tls_cert=_cert(tmp_path, "/CN=wip.example.org", issuer_subject="/CN=Corp CA")))

    assert inf.flags["tls"] == "external"


def test_a_self_issued_certificate_for_another_name_reads_as_external(tmp_path: Path) -> None:
    inf = _tls(rs.ClusterFacts(tls_cert=_cert(tmp_path, "/CN=other.example.org")))

    assert inf.flags["tls"] == "external"


def test_an_unreadable_tls_secret_leaves_the_mode_named(tmp_path: Path) -> None:
    inf = _tls(rs.ClusterFacts(tls_cert=None))

    assert "tls" not in inf.flags
    assert any(line.startswith("network.tls") for line in inf.undetermined)


# ── the verb ──────────────────────────────────────────────────────────


RANGES = ["pods=10.42.0.0/16", "services=10.43.0.0/16", "nodes=192.168.1.61/32"]


def _k8s_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facts: rs.ClusterFacts,
) -> tuple[Path, Any, list[tuple[str, set[str]]]]:
    """A rendered k8s install (external TLS, three cluster ranges) whose
    cluster is found as context 'k3s' and shows `facts`."""
    folder = tmp_path / "install"
    original, components, apps = cli._recover_assemble(
        {"target": "k8s", "namespace": "rs-k8s", "hostname": "wip.example.org",
         "registry": "ghcr.io/example", "tag": "20261205a", "tls": "external",
         "add": ["app-edge"], "apps": ["wip-kb"], "cluster_cidrs": RANGES},
        name="rs", root=REPO_ROOT, folder=folder, secrets_location=str(folder / "secrets"),
    )
    secrets = ensure_secrets(original, components, apps, FileSecretBackend(folder / "secrets"))
    cli._render_tree(original, components, apps, secrets, repo_root=REPO_ROOT).write(folder)
    searched: list[tuple[str, set[str]]] = []

    def find(ns: str, workloads: set[str]) -> kube.ClusterSearch:
        searched.append((ns, workloads))
        return kube.ClusterSearch(found=[_cluster("k3s")], searched=1)

    monkeypatch.setattr(kube, "find_install_cluster", find)
    monkeypatch.setattr(kube, "select", lambda c, namespace, mutating: None)
    monkeypatch.setattr(rs, "read_cluster", lambda ns, secret: facts)
    monkeypatch.setattr(cli, "read_live_secrets", lambda ns: None)
    return folder, original, searched


def _recover_k8s(folder: Path, *extra: str) -> Any:
    return runner.invoke(cli.app, [
        "recover-state", "--name", "rs", "--install-dir", str(folder),
        "--repo-root", str(REPO_ROOT), *extra,
    ])


def test_a_k8s_install_is_recovered_with_no_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts = rs.ClusterFacts(
        node_ips=["192.168.1.61"], pod_cidrs=["10.42.0.0/24"], service_ips=["10.43.0.10"],
        tls_cert=_cert(tmp_path, "/CN=wip.example.org", issuer_subject="/CN=Corp CA"),
    )
    folder, original, searched = _k8s_install(tmp_path, monkeypatch, facts)

    result = _recover_k8s(folder, "--write")

    assert result.exit_code == 0, result.output
    assert searched and searched[0][0] == "rs-k8s"
    assert {"wip-registry", "wip-wip-kb"} <= searched[0][1]
    state: dict[str, Any] = json.loads((folder / "deployment.deployer-state").read_text())
    k8s = state["deployment"]["spec"]["platform"]["k8s"]
    assert k8s["kube"]["context"] == "k3s"
    assert state["deployment"]["spec"]["network"]["tls"] == "external"  # not the default
    assert k8s["cluster_ranges"] == original.spec.platform.k8s.model_dump(mode="json")["cluster_ranges"]


def test_ranges_the_cluster_cannot_place_block_the_write_even_with_accept_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A cluster that shows nothing (no node access, no pods or Services seen):
    # written, the state would drop the egress exceptions the files carry.
    folder, _, _ = _k8s_install(tmp_path, monkeypatch, rs.ClusterFacts())

    refused = _recover_k8s(folder, "--tls", "external", "--write", "--accept-diff")
    passed = _recover_k8s(
        folder, "--tls", "external", *[f"--cluster-cidr={r}" for r in RANGES], "--write",
    )

    assert refused.exit_code == 1, refused.output
    assert "cluster_ranges" in refused.output
    assert passed.exit_code == 0, passed.output


def test_an_unread_tls_mode_blocks_the_write_until_tls_is_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts = rs.ClusterFacts(
        node_ips=["192.168.1.61"], pod_cidrs=["10.42.0.0/24"], service_ips=["10.43.0.10"],
    )
    folder, _, _ = _k8s_install(tmp_path, monkeypatch, facts)

    dry = _recover_k8s(folder)
    refused = _recover_k8s(folder, "--write", "--accept-diff")
    written_when_refused = (folder / "deployment.deployer-state").exists()
    passed = _recover_k8s(folder, "--tls", "external", "--write")

    assert dry.exit_code == 0, dry.output
    assert refused.exit_code == 1
    assert "--tls" in refused.output
    assert not written_when_refused
    assert passed.exit_code == 0, passed.output


def test_diff_dir_holds_the_whole_diff_readable_by_the_owner_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_running_runtime", lambda _name: "podman")
    folder = tmp_path / "install"
    deployment, components, apps = cli._recover_assemble(
        {"target": "compose", "hostname": "wip.example.org", "registry": "ghcr.io/example"},
        name="rs", root=REPO_ROOT, folder=folder, secrets_location=str(folder / "secrets"),
    )
    secrets = ensure_secrets(deployment, components, apps, FileSecretBackend(folder / "secrets"))
    cli._render_tree(deployment, components, apps, secrets, repo_root=REPO_ROOT).write(folder)
    compose = folder / "docker-compose.yaml"
    compose.write_text(compose.read_text().replace("WIP_VARIANT:", "OLD_RENDERER_LINE: x\n      WIP_VARIANT:", 1))
    diffs = tmp_path / "diffs"

    result = runner.invoke(cli.app, [
        "recover-state", "--name", "rs", "--install-dir", str(folder),
        "--repo-root", str(REPO_ROOT), "--diff-dir", str(diffs),
    ])

    assert result.exit_code == 1, result.output
    diff = diffs / "docker-compose.yaml.diff"
    assert "-      OLD_RENDERER_LINE: x" in diff.read_text()
    assert diff.stat().st_mode & 0o777 == 0o600
    assert diffs.stat().st_mode & 0o777 == 0o700
    assert not (folder / "deployment.deployer-state").exists()
