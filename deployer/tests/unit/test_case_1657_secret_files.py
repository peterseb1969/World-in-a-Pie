"""CASE-1657 — an operator secret delivered to a container as a file.

`{from_secret: <name>, supplied_by: operator, as_file: true}` on an optional
var gives the container the secret read-only at /etc/wip-files/<name> and
the var that path; wip-kb, react-console and wip-aa declare
NODE_EXTRA_CA_CERTS this way (extra-ca), wip-cooking does not. Absent secret: no var, no mount, no
file. Only the declaring containers mount it, and a new file restarts them
(config hash).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.discovery import Discovery, discover
from wip_deploy.renderers import render_compose, render_dev_simple, render_k8s
from wip_deploy.secrets import collect_required_secrets
from wip_deploy.secrets_backend import ResolvedSecrets
from wip_deploy.spec import AppRef, Deployment
from wip_deploy.spec.component import EnvSource

REPO_ROOT = Path(__file__).resolve().parents[3]
PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"
PATH = "/etc/wip-files/extra-ca"


@pytest.fixture(scope="module")
def discovery() -> Discovery:
    return discover(REPO_ROOT)


def _deployment(target: str) -> Deployment:
    d = build_deployment(BuildInputs(
        target=target,  # type: ignore[arg-type]
        variant="dev", hostname="wip.localhost", tls="internal",
        registry="ghcr.io/test", compose_data_dir=Path("/tmp/d"), k8s_namespace="wip-t",
    ))
    # wip-kb and react-console declare extra-ca; wip-cooking is the app that does not.
    d.spec.apps = [AppRef(name="wip-kb"), AppRef(name="react-console"), AppRef(name="wip-cooking")]
    if target == "dev":
        # Dev refuses an app with no source unless it runs the registry image.
        d.spec.platform.dev.apps_from_registry = ["wip-kb", "react-console", "wip-cooking"]  # type: ignore[union-attr]
    return d


def _secrets(d: Deployment, disc: Discovery, ca: str | None) -> ResolvedSecrets:
    values = {n: f"v-{n}" for n in collect_required_secrets(d, disc.components, disc.apps)}
    if ca is not None:
        values["extra-ca"] = ca
    return ResolvedSecrets(values=values)


def _compose(target: str, disc: Discovery, ca: str | None):
    d = _deployment(target)
    s = _secrets(d, disc, ca)
    tree = (
        render_compose(d, disc.components, disc.apps, s) if target == "compose"
        else render_dev_simple(d, disc.components, disc.apps, s, repo_root=REPO_ROOT)
    )
    services = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)["services"]
    return tree, services


def _k8s_workloads(disc: Discovery, ca: str | None) -> dict[str, dict]:
    d = _deployment("k8s")
    tree = render_k8s(d, disc.components, disc.apps, _secrets(d, disc, ca))
    return {
        doc["metadata"]["name"]: doc
        for f in tree.files.values()
        for doc in yaml.safe_load_all(f.content)
        if doc and doc.get("kind") in ("Deployment", "StatefulSet")
    }


def _k8s(disc: Discovery, ca: str | None) -> dict[str, dict]:
    return {name: w["spec"]["template"] for name, w in _k8s_workloads(disc, ca).items()}


class TestSpec:
    def test_a_file_must_be_an_operator_secret(self) -> None:
        with pytest.raises(ValidationError, match="as_file applies"):
            EnvSource(from_secret="extra-ca", as_file=True)
        with pytest.raises(ValidationError, match="as_file applies"):
            EnvSource(literal="x", as_file=True)
        assert EnvSource(from_secret="extra-ca", supplied_by="operator", as_file=True).as_file


@pytest.mark.parametrize("target", ["compose", "dev"])
class TestComposeAndDev:
    def test_absent_changes_nothing(self, target: str, discovery: Discovery) -> None:
        tree, services = _compose(target, discovery, None)
        kb = services["wip-kb"]
        assert "NODE_EXTRA_CA_CERTS" not in (kb.get("environment") or {})
        assert not any("wip-files" in v for v in kb.get("volumes") or [])
        assert Path("config/files/extra-ca") not in tree.files

    def test_present_is_a_readable_file_at_the_path(self, target: str, discovery: Discovery) -> None:
        tree, services = _compose(target, discovery, PEM)
        kb = services["wip-kb"]
        assert kb["environment"]["NODE_EXTRA_CA_CERTS"] == PATH
        assert f"./config/files/extra-ca:{PATH}:ro" in kb["volumes"]
        f = tree.files[Path("config/files/extra-ca")]
        assert f.content == PEM + "\n"
        assert f.mode == 0o644

    def test_the_file_stays_out_of_dotenv(self, target: str, discovery: Discovery) -> None:
        # .env serves ${VAR} interpolation; a multi-line PEM there breaks its parsing.
        tree, _ = _compose(target, discovery, PEM)
        dotenv = tree.files[Path(".env")].content
        assert "EXTRA_CA=" not in dotenv and "BEGIN CERTIFICATE" not in dotenv
        assert "API_KEY=" in dotenv

    def test_a_removed_secret_removes_its_file(self, target: str, discovery: Discovery) -> None:
        path = Path("config/files/extra-ca")
        absent, _ = _compose(target, discovery, None)
        assert path in absent.obsolete - set(absent.files)
        present, _ = _compose(target, discovery, PEM)
        assert path not in present.obsolete - set(present.files)

    def test_only_the_declaring_apps_get_it(self, target: str, discovery: Discovery) -> None:
        _, services = _compose(target, discovery, PEM)
        rc = services["react-console"]
        assert rc["environment"]["NODE_EXTRA_CA_CERTS"] == PATH
        assert f"./config/files/extra-ca:{PATH}:ro" in rc["volumes"]
        other = services["wip-cooking"]
        assert "NODE_EXTRA_CA_CERTS" not in (other.get("environment") or {})
        assert not any("wip-files" in v for v in other.get("volumes") or [])

    def test_a_new_file_restarts_the_app(self, target: str, discovery: Discovery) -> None:
        def label(ca: str) -> str:
            return _compose(target, discovery, ca)[1]["wip-kb"]["labels"]["wip.dev/config-hash"]
        assert label(PEM) != label(PEM.replace("MIIB", "MIIC"))


class TestK8s:
    def test_absent_changes_nothing(self, discovery: Discovery) -> None:
        kb = _k8s(discovery, None)["wip-wip-kb"]["spec"]
        assert not any(v["name"] == "secret-files" for v in kb.get("volumes") or [])
        env = {e["name"] for e in kb["containers"][0].get("env") or []}
        assert "NODE_EXTRA_CA_CERTS" not in env

    def test_present_mounts_only_its_own_key(self, discovery: Discovery) -> None:
        pods = _k8s(discovery, PEM)
        kb = pods["wip-wip-kb"]["spec"]
        vol = next(v for v in kb["volumes"] if v["name"] == "secret-files")
        assert vol["secret"] == {
            "secretName": "wip-secrets", "items": [{"key": "extra-ca", "path": "extra-ca"}],
        }
        mount = next(m for m in kb["containers"][0]["volumeMounts"] if m["name"] == "secret-files")
        assert mount == {"name": "secret-files", "mountPath": "/etc/wip-files", "readOnly": True}
        env = {e["name"]: e for e in kb["containers"][0]["env"]}
        assert env["NODE_EXTRA_CA_CERTS"] == {"name": "NODE_EXTRA_CA_CERTS", "value": PATH}
        other = pods["wip-wip-cooking"]["spec"]
        assert not any(v["name"] == "secret-files" for v in other.get("volumes") or [])
        assert "NODE_EXTRA_CA_CERTS" not in {e["name"] for e in other["containers"][0].get("env") or []}

    def test_a_declaring_statefulset_gets_it_too(self, discovery: Discovery) -> None:
        # react-console declares storage, so it renders as a StatefulSet.
        rc_workload = _k8s_workloads(discovery, PEM)["wip-react-console"]
        assert rc_workload["kind"] == "StatefulSet"
        rc = rc_workload["spec"]["template"]["spec"]
        vol = next(v for v in rc["volumes"] if v["name"] == "secret-files")
        assert vol["secret"] == {
            "secretName": "wip-secrets", "items": [{"key": "extra-ca", "path": "extra-ca"}],
        }
        mount = next(m for m in rc["containers"][0]["volumeMounts"] if m["name"] == "secret-files")
        assert mount == {"name": "secret-files", "mountPath": "/etc/wip-files", "readOnly": True}
        env = {e["name"]: e for e in rc["containers"][0]["env"]}
        assert env["NODE_EXTRA_CA_CERTS"] == {"name": "NODE_EXTRA_CA_CERTS", "value": PATH}

    def test_a_new_file_restarts_the_app(self, discovery: Discovery) -> None:
        def hash_of(ca: str) -> str:
            return _k8s(discovery, ca)["wip-wip-kb"]["metadata"]["annotations"]["wip.dev/config-hash"]
        assert hash_of(PEM) != hash_of(PEM.replace("MIIB", "MIIC"))
