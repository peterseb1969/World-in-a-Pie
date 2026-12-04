"""A redirect a service builds through the edge carries the client's scheme.

FastAPI answers a path with a trailing slash that matches no route with a 307 to
the path without it. Starlette builds that Location as an absolute URL from the
request as the service sees it — behind wip-caddy the request is the plain-http
hop the edge dials, so the answer named http:// on a port that speaks only https,
and a client following it failed where the same request without the slash worked.

uvicorn takes the scheme from X-Forwarded-Proto, which the edge already sends
(Caddy sets it to the incoming scheme; on k8s wip-caddy sets it to https
explicitly, `config_gen/caddy.py`), but only from a peer listed in
FORWARDED_ALLOW_IPS. That defaults to loopback and no manifest set it, so every
service ignored the header. The deployer now hands it to every uvicorn-launched
service (CASE-1570).

The value is `*`, not the edge's address: a rendered install gives its containers
no static address, so wip-caddy's is assigned at each start, and on k8s the ingress
controller's pods are unknown at render time — a range could miss the one peer that
matters, and miss silently. See spec_context.FWARDED_ALLOW_IPS for what a forged
header can reach here.

It travels as a variable because uvicorn reads it through uvicorn.Config as well
as the command line: mcp-server's entry point and the dev reload launcher build
the server that way, where a flag in the manifest command would not arrive.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from wip_deploy.config_gen import make_spec_context, resolve_from_spec
from wip_deploy.discovery import Discovery, discover
from wip_deploy.renderers import render_compose, render_dev_simple, render_k8s

from .test_compose import REPO_ROOT, _minimal_compose
from .test_compose import _secrets as _compose_secrets
from .test_dev_simple import _dev_deployment
from .test_k8s import _k8s_deployment
from .test_k8s import _secrets as _k8s_secrets

# Everything the optional Python services need, so one render covers all eight:
# reporting-sync and ingest-gateway are optional modules, mcp-server rides with
# them, and auth-gateway activates with the gateway.
FULL_MODULES = ["reporting-sync", "ingest-gateway", "garage", "mcp-server"]


@pytest.fixture(scope="module")
def discovery() -> Discovery:
    return discover(REPO_ROOT)


def _uvicorn_services(discovery: Discovery) -> set[str]:
    """The components that run uvicorn in their container, read from their
    manifests: the ones the `uvicorn` binary starts, plus the services that
    build a `uvicorn.Config` in their own entry point."""
    found = set()
    for c in discovery.components:
        command = c.spec.command or []
        if command[:1] == ["uvicorn"] or command[:2] == ["python", "-m"]:
            found.add(c.metadata.name)
    return found


def test_the_uvicorn_services_are_found(discovery):
    assert _uvicorn_services(discovery) == {
        "registry",
        "def-store",
        "template-store",
        "document-store",
        "reporting-sync",
        "ingest-gateway",
        "auth-gateway",
        "mcp-server",
    }


def test_the_manifests_read_the_value_the_spec_context_provides(discovery):
    ctx = make_spec_context(_minimal_compose(modules=FULL_MODULES), discovery.components)
    by_name = {c.metadata.name: c for c in discovery.components}
    for name in sorted(_uvicorn_services(discovery)):
        sources = [
            ev.source.from_spec
            for ev in (*by_name[name].spec.env.required, *by_name[name].spec.env.optional)
            if ev.name == "FORWARDED_ALLOW_IPS"
        ]
        assert len(sources) == 1, name
        assert resolve_from_spec(sources[0], ctx) == "*", name


def _compose_env(tree, name: str) -> dict[str, str]:
    compose = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
    return compose["services"][name].get("environment", {})


def _k8s_env(tree, name: str) -> dict[str, str]:
    docs = yaml.safe_load_all(tree.files[Path(f"services/{name}.yaml")].content)
    deployment = next(x for x in docs if x and x["kind"] == "Deployment")
    return {
        e["name"]: e.get("value")
        for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    }


def test_compose_services_get_the_variable(discovery, tmp_path):
    d = _minimal_compose(modules=FULL_MODULES)
    tree = render_compose(d, discovery.components, discovery.apps, _compose_secrets(tmp_path, d, discovery))
    for name in sorted(_uvicorn_services(discovery)):
        assert _compose_env(tree, name).get("FORWARDED_ALLOW_IPS") == "*", name


def test_dev_services_get_the_variable(discovery, tmp_path):
    d = _dev_deployment(modules=FULL_MODULES)
    secrets = _compose_secrets(tmp_path, d, discovery)
    tree = render_dev_simple(
        d, discovery.components, discovery.apps, secrets, repo_root=REPO_ROOT
    )
    for name in sorted(_uvicorn_services(discovery)):
        assert _compose_env(tree, name).get("FORWARDED_ALLOW_IPS") == "*", name


def test_k8s_services_get_it_though_the_pod_ranges_are_known(discovery, tmp_path):
    """The edge's peer on k8s is a pod, but the variable is not the pod ranges:
    which address a CNI presents is not fixed, and a range that misses the edge
    leaves the redirect wrong without saying so. WIP_TRUSTED_PROXIES, which is
    about the client's address rather than the scheme of a redirect, keeps the
    narrower answer."""
    from wip_deploy.spec.deployment import K8sClusterRanges

    d = _k8s_deployment(modules=FULL_MODULES)
    assert d.spec.platform.k8s is not None
    d.spec.platform.k8s.cluster_ranges = K8sClusterRanges(
        pods=["10.42.0.0/16"], services=["10.43.0.0/16"]
    )
    tree = render_k8s(d, discovery.components, discovery.apps, _k8s_secrets(tmp_path, d, discovery))
    for name in sorted(_uvicorn_services(discovery)):
        env = _k8s_env(tree, name)
        assert env.get("FORWARDED_ALLOW_IPS") == "*", name
        assert env.get("WIP_TRUSTED_PROXIES") == "10.42.0.0/16", name
