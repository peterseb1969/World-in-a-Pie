"""Rebuild an install's lost saved spec from its rendered tree.

Every verb after `install` loads `deployment.deployer-state`. When that file is
gone while the stack still runs, `wip-deploy recover-state` builds a candidate
spec from what the rendered files show, lets the operator's flags override any
of it, renders the candidate in memory and compares the result with the files
on disk. This module reads the tree, infers the spec from it and compares; the
verb in cli.py drives it and writes nothing but the state file.

What the tree cannot show is named, never guessed silently: when the spec was
made, how long applies wait, whether a Dex password was generated or supplied,
and apps the spec lists as disabled. On k8s the cluster is the one whose
namespace runs the tree's workloads, and the TLS mode and the kinds of the
cluster ranges are read from that cluster (`read_cluster`, `infer_from_cluster`).
"""

from __future__ import annotations

import base64
import ipaddress
import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from wip_deploy import __version__
from wip_deploy.config_gen.api_keys import (
    API_KEYS_RENDER_PATH,
    APP_KEY_PREFIX,
    CANARY_KEY_NAME,
    FEDERATED_GROUPS_RENDER_PATH,
)
from wip_deploy.config_gen.namespaces import RESERVATIONS_RENDER_PATH
from wip_deploy.config_gen.spec_context import _AUTH_MODE_TO_WIP_AUTH_MODE
from wip_deploy.presets import get_preset
from wip_deploy.spec import Deployment
from wip_deploy.spec.app import App
from wip_deploy.spec.component import Component
from wip_deploy.spec.deployment import DexConnector

COMPOSE_FILE = "docker-compose.yaml"
K8S_NAMESPACE_FILE = "namespace.yaml"

# A file every render writes beside the tree: which deployer and checkout
# rendered it. kubectl's recursive apply reads only json, yaml and yml, so a
# name without an extension stays out of a k8s apply.
RENDER_STAMP = "render-stamp"

# What a comparison leaves out: the dev target's copies of the source it
# builds from (they follow the checkout, not the spec), the secret store, and
# the stamp, which names the checkout rather than the install.
_NOT_COMPARED = ("build-contexts/", "secrets/")

# Where the config files a spec part can be read back from live in a
# compose or dev tree, and their keys in the k8s Secrets.
_COMPOSE_CONFIG = {
    "api-keys.json": API_KEYS_RENDER_PATH,
    "namespace-reservations.json": RESERVATIONS_RENDER_PATH,
    "federated-groups.json": FEDERATED_GROUPS_RENDER_PATH,
    "dex.yaml": "config/dex/config.yaml",
    "Caddyfile": "config/caddy/Caddyfile",
}
_K8S_CONFIG_KEYS = {
    "api-keys.json": "api-keys.json",
    "namespace-reservations.json": "namespace-reservations.json",
    "federated-groups.json": "federated-groups.json",
    "config.yaml": "dex.yaml",
}

_WIP_AUTH_MODE_TO_AUTH_MODE = {v: k for k, v in _AUTH_MODE_TO_WIP_AUTH_MODE.items()}
_CONTROLLER_DEFAULT_NAMESPACE = {"nginx": "ingress", "traefik": "kube-system"}
_BASE_PRESET = "standard"


class RecoverError(Exception):
    """The install folder holds no tree this verb can read."""


@dataclass
class Service:
    """One service as the tree renders it."""

    image: str = ""
    built: bool = False
    mounts: list[tuple[str, str]] = field(default_factory=list)  # (host, container)
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class TreeView:
    """What a rendered tree says, in one shape for every target."""

    target: str  # "compose", "dev" or "k8s"
    services: dict[str, Service]
    config: dict[str, str]  # config file (logical name) -> text
    namespace: str | None = None
    ingress: dict[str, Any] = field(default_factory=dict)
    storage_class: str | None = None
    controller_namespace: str | None = None
    cluster_ranges: list[str] = field(default_factory=list)
    workloads: set[str] = field(default_factory=set)  # k8s Deployment/StatefulSet names


@dataclass
class Inference:
    """A spec as the tree shows it.

    `flags` are the keyword arguments `install` builds a spec from; `parts`
    are what later verbs add and no install flag sets (Dex users, declared
    keys, app namespaces). `sources` says where each flag was read, and
    `undetermined` names what the tree cannot show.
    """

    flags: dict[str, Any] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    parts: dict[str, Any] = field(default_factory=dict)
    undetermined: list[str] = field(default_factory=list)
    repo_root: Path | None = None

    def set(self, flag: str, value: Any, source: str) -> None:
        self.flags[flag] = value
        self.sources[flag] = source


# ────────────────────────────────────────────────────────────────────
# Reading a tree
# ────────────────────────────────────────────────────────────────────


def load_disk_files(install_dir: Path) -> dict[str, str]:
    """Every readable text file of the rendered tree, by relative path."""
    files: dict[str, str] = {}
    for path in sorted(install_dir.rglob("*")):
        rel = path.relative_to(install_dir).as_posix()
        if not path.is_file() or rel.startswith(_NOT_COMPARED):
            continue
        try:
            files[rel] = path.read_text()
        except (OSError, UnicodeDecodeError):
            continue
    return files


def read_tree(files: dict[str, str]) -> TreeView:
    """The tree's view, from its files by relative path."""
    if COMPOSE_FILE in files:
        return _read_compose(files)
    if K8S_NAMESPACE_FILE in files:
        return _read_k8s(files)
    raise RecoverError(
        f"no {COMPOSE_FILE} and no {K8S_NAMESPACE_FILE}: this folder holds no "
        "rendered install"
    )


def _read_compose(files: dict[str, str]) -> TreeView:
    doc = yaml.safe_load(files[COMPOSE_FILE]) or {}
    services = {
        name: _compose_service(svc) for name, svc in (doc.get("services") or {}).items()
    }
    dev = any(_source_root(host, ctr) for s in services.values() for host, ctr in s.mounts)
    config = {name: files[path] for name, path in _COMPOSE_CONFIG.items() if path in files}
    return TreeView(target="dev" if dev else "compose", services=services, config=config)


def _compose_service(svc: dict[str, Any]) -> Service:
    raw_env = svc.get("environment") or {}
    if isinstance(raw_env, list):
        raw_env = dict(item.partition("=")[::2] for item in raw_env)
    return Service(
        image=str(svc.get("image") or ""),
        built="build" in svc,
        mounts=[m for m in (_mount(v) for v in svc.get("volumes") or []) if m],
        env={k: "" if v is None else str(v) for k, v in raw_env.items()},
    )


def _mount(volume: Any) -> tuple[str, str] | None:
    """A bind mount as (host path, container path); None for anything else."""
    if isinstance(volume, dict):
        if volume.get("type") == "bind":
            return str(volume.get("source")), str(volume.get("target"))
        return None
    parts = str(volume).split(":")
    if len(parts) >= 2 and parts[0].startswith("/"):
        return parts[0], parts[1]
    return None


def _source_root(host: str, container: str) -> Path | None:
    """The checkout a dev service mounts its source from, else None."""
    path = Path(host)
    if container == "/app/src" and path.name == "src" and path.parent.parent.name == "components":
        return path.parent.parent.parent
    return None


def _k8s_docs(files: dict[str, str]) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for rel, text in files.items():
        if not rel.endswith((".yaml", ".yml")):
            continue
        try:
            docs.extend(d for d in yaml.safe_load_all(text) if isinstance(d, dict))
        except yaml.YAMLError:
            continue
    return docs


def _read_k8s(files: dict[str, str]) -> TreeView:
    view = TreeView(target="k8s", services={}, config={})
    for doc in _k8s_docs(files):
        reader = _K8S_READERS.get(str(doc.get("kind")))
        if reader is not None:
            reader(view, doc)
    return view


def _k8s_workload(view: TreeView, doc: dict[str, Any]) -> None:
    meta = doc.get("metadata") or {}
    if meta.get("name"):
        view.workloads.add(str(meta["name"]))
    name = (meta.get("labels") or {}).get("app.kubernetes.io/name") or meta.get("name", "")
    pod = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
    container = (pod.get("containers") or [{}])[0]
    view.services[name] = Service(
        image=str(container.get("image") or ""),
        env={e["name"]: str(e["value"]) for e in container.get("env") or [] if "value" in e},
    )
    for claim in (doc.get("spec") or {}).get("volumeClaimTemplates") or []:
        view.storage_class = (claim.get("spec") or {}).get("storageClassName") or view.storage_class


def _k8s_claim(view: TreeView, doc: dict[str, Any]) -> None:
    view.storage_class = (doc.get("spec") or {}).get("storageClassName") or view.storage_class


def _k8s_config(view: TreeView, doc: dict[str, Any]) -> None:
    data = doc.get("stringData") or doc.get("data") or {}
    for key, logical in _K8S_CONFIG_KEYS.items():
        if key in data:
            view.config[logical] = str(data[key])


def _k8s_namespace(view: TreeView, doc: dict[str, Any]) -> None:
    view.namespace = (doc.get("metadata") or {}).get("name")


def _k8s_ingress(view: TreeView, doc: dict[str, Any]) -> None:
    spec = doc.get("spec") or {}
    tls = (spec.get("tls") or [{}])[0]
    view.ingress = {
        "class": spec.get("ingressClassName"),
        "host": ((spec.get("rules") or [{}])[0]).get("host"),
        "tls_secret": tls.get("secretName"),
        "annotations": (doc.get("metadata") or {}).get("annotations") or {},
    }


def _k8s_policy(view: TreeView, doc: dict[str, Any]) -> None:
    name = (doc.get("metadata") or {}).get("name")
    spec = doc.get("spec") or {}
    if name == "allow-ingress-controller":
        for rule in spec.get("ingress") or []:
            for peer in rule.get("from") or []:
                labels = (peer.get("namespaceSelector") or {}).get("matchLabels") or {}
                view.controller_namespace = labels.get("kubernetes.io/metadata.name") or view.controller_namespace
    if name == "app-edge-egress":
        for rule in spec.get("egress") or []:
            for peer in rule.get("to") or []:
                view.cluster_ranges.extend((peer.get("ipBlock") or {}).get("except") or [])


_K8S_READERS = {
    "Deployment": _k8s_workload,
    "StatefulSet": _k8s_workload,
    "PersistentVolumeClaim": _k8s_claim,
    "Secret": _k8s_config,
    "ConfigMap": _k8s_config,
    "Namespace": _k8s_namespace,
    "Ingress": _k8s_ingress,
    "NetworkPolicy": _k8s_policy,
}


# ────────────────────────────────────────────────────────────────────
# Inference
# ────────────────────────────────────────────────────────────────────


def infer(view: TreeView, components: list[Component], apps: list[App]) -> Inference:
    """The spec the tree shows: install's flags and the parts later verbs add."""
    inf = Inference()
    inf.set("target", view.target, COMPOSE_FILE if view.target != "k8s" else K8S_NAMESPACE_FILE)
    inf.repo_root = source_checkout(view)
    if inf.repo_root is not None:
        # Compared like a field: a dev install runs the source it mounts, so a
        # candidate that mounts another checkout would move the install there.
        inf.parts["source_checkout"] = str(inf.repo_root)
    _infer_network(view, inf)
    _infer_auth(view, inf)
    _infer_modules(view, components, inf)
    _infer_apps(view, apps, inf)
    _infer_images(view, components, apps, inf)
    _infer_tls(view, inf)
    if view.target == "k8s":
        _infer_k8s(view, inf)
    _infer_parts(view, apps, inf)
    inf.undetermined.extend([
        "metadata.created_at: when the spec was made (recorded as now)",
        "apply.timeout_seconds: how long applies wait (the install default "
        "unless --wait-timeout is passed)",
        "auth.users[].password: whether a Dex password was generated or "
        "supplied (recorded as generated)",
        "apps the spec listed as disabled: a disabled app renders nothing",
    ])
    return inf


def source_checkout(view: TreeView) -> Path | None:
    """The checkout a dev tree mounts its source from, else None."""
    for svc in view.services.values():
        for host, ctr in svc.mounts:
            root = _source_root(host, ctr)
            if root is not None:
                return root
    return None


def _registry_env(view: TreeView) -> dict[str, str]:
    svc = view.services.get("registry")
    return svc.env if svc is not None else {}


def _infer_network(view: TreeView, inf: Inference) -> None:
    issuer = _registry_env(view).get("WIP_AUTH_JWT_ISSUER_URL", "")
    url = urlparse(issuer)
    if url.hostname:
        inf.set("hostname", url.hostname, "the registry's WIP_AUTH_JWT_ISSUER_URL")
        port = url.port or 443
        inf.set("https_port", port, "the registry's WIP_AUTH_JWT_ISSUER_URL")
    elif view.ingress.get("host"):
        inf.set("hostname", view.ingress["host"], "the ingress rule")


def _infer_auth(view: TreeView, inf: Inference) -> None:
    env = _registry_env(view)
    mode = _WIP_AUTH_MODE_TO_AUTH_MODE.get(env.get("WIP_AUTH_MODE", ""))
    if mode is not None:
        inf.set("auth_mode", mode, "the registry's WIP_AUTH_MODE")
    inf.set("auth_gateway", "auth-gateway" in view.services, "whether an auth-gateway service runs")
    if env.get("WIP_VARIANT"):
        inf.set("variant", env["WIP_VARIANT"], "the registry's WIP_VARIANT")
    level = env.get("WIP_LOG_LEVEL") or None
    inf.set("log_level", level, "the registry's WIP_LOG_LEVEL")


def _infer_modules(view: TreeView, components: list[Component], inf: Inference) -> None:
    optional = {c.metadata.name for c in components if c.metadata.category == "optional"}
    running = optional & set(view.services)
    base = set(get_preset(_BASE_PRESET).get("modules", {}).get("optional", []))
    inf.set("add", sorted(running - base), "the services the tree runs")
    inf.set("remove", sorted(base - running), "the services the tree runs")


def _infer_apps(view: TreeView, apps: list[App], inf: Inference) -> None:
    present = [a for a in apps if a.metadata.name in view.services]
    inf.set("apps", [a.metadata.name for a in present], "the services the tree runs")
    inf.set(
        "privileged_apps",
        [a.metadata.name for a in present if a.spec.privileged_key],
        "the apps' manifests (privileged_key)",
    )
    if view.target != "dev":
        return
    sources: dict[str, Path] = {}
    from_registry: list[str] = []
    for app in present:
        svc = view.services[app.metadata.name]
        host = next((h for h, c in svc.mounts if c == "/app" or c.startswith("/app/")), None)
        if host is not None:
            sources[app.metadata.name] = Path(host)
        elif not svc.built:
            from_registry.append(app.metadata.name)
    inf.set("app_sources", sources, "the apps' source mounts")
    inf.set("apps_from_registry", from_registry, "the apps that run a pulled image")


def _split_image(image: str) -> tuple[str, str, str]:
    """(registry, name, tag) of an image reference; registry may be empty."""
    ref, _, tag = image.rpartition(":") if ":" in image.rsplit("/", 1)[-1] else (image, "", "")
    registry, _, name = ref.rpartition("/")
    return registry, name, tag


def _expected_tag(owner: Component | App, base: str | None) -> str:
    ref = owner.spec.image
    if "/" in ref.name:
        return ref.tag or "latest"
    if isinstance(owner, App) and ref.tag:
        return ref.tag
    return base or ref.tag or "latest"


def _overrides_for(
    observed: dict[str, tuple[Component | App, str]], base: str | None,
) -> dict[str, str]:
    return {
        name: tag for name, (owner, tag) in observed.items()
        if tag != _expected_tag(owner, base)
    }


def _infer_images(
    view: TreeView, components: list[Component], apps: list[App], inf: Inference,
) -> None:
    if view.target == "dev":
        return
    owners: dict[str, Component | App] = {c.metadata.name: c for c in components}
    owners.update({a.metadata.name: a for a in apps})
    observed = {
        name: (owners[name], _split_image(svc.image)[2])
        for name, svc in view.services.items() if name in owners and svc.image
    }
    built = [_split_image(svc.image) for name, svc in view.services.items()
             if name in owners and "/" not in owners[name].spec.image.name and svc.image]
    registries = sorted({reg for reg, _n, _t in built})
    inf.set("registry", registries[0] if len(registries) == 1 and registries[0] else None,
            "the images of WIP-built services")
    # The deployment-wide tag is the one that leaves the fewest services
    # needing a tag of their own; no tag at all wins a tie.
    candidates: list[str | None] = [None, *sorted({tag for _r, _n, tag in built if tag})]
    base = min(candidates, key=lambda b: len(_overrides_for(observed, b)))
    inf.set("tag", base, "the images of WIP-built services")
    inf.set("tag_overrides", _overrides_for(observed, base), "images that differ from that tag")


def _infer_tls(view: TreeView, inf: Inference) -> None:
    if view.target == "k8s":
        return  # self-signed and external render the same ingress: read from the cluster
    caddyfile = view.config.get("Caddyfile", "")
    tls = "internal" if "issuer internal" in caddyfile else "letsencrypt"
    inf.set("tls", tls, "the Caddyfile")


def _infer_k8s(view: TreeView, inf: Inference) -> None:
    if view.namespace:
        inf.set("namespace", view.namespace, K8S_NAMESPACE_FILE)
    if view.storage_class:
        inf.set("storage_class", view.storage_class, "the volume claims")
    ingress = view.ingress
    if ingress.get("class"):
        inf.set("ingress_class", ingress["class"], "the ingress")
    if ingress.get("tls_secret"):
        inf.set("tls_secret_name", ingress["tls_secret"], "the ingress")
    controller = "traefik" if any(k.startswith("traefik.") for k in ingress.get("annotations", {})) else "nginx"
    inf.set("ingress_controller", controller, "the ingress annotations")
    if view.controller_namespace and view.controller_namespace != _CONTROLLER_DEFAULT_NAMESPACE[controller]:
        inf.set("ingress_namespace", view.controller_namespace, "the allow-ingress-controller policy")
    if view.cluster_ranges:
        # Compared like a field (apply_parts does not apply it): a candidate
        # that renders the app-edge policy without one of these ranges would
        # open the app edge's egress to it at the next apply.
        inf.parts["cluster_ranges"] = sorted(set(view.cluster_ranges))


# ────────────────────────────────────────────────────────────────────
# Reading the cluster (k8s)
# ────────────────────────────────────────────────────────────────────


@dataclass
class ClusterFacts:
    """What the install's cluster shows that its tree does not."""

    node_ips: list[str] = field(default_factory=list)
    pod_cidrs: list[str] = field(default_factory=list)  # the nodes' podCIDRs
    pod_ips: list[str] = field(default_factory=list)  # the namespace's pods, host network left out
    service_ips: list[str] = field(default_factory=list)  # the namespace's Service ClusterIPs
    tls_cert: str | None = None  # PEM of the ingress's TLS Secret; None when it cannot be read


def read_cluster(namespace: str, tls_secret: str) -> ClusterFacts:
    """Read the facts from the cluster `kube.select` made the target. A read
    the cluster refuses (nodes are cluster-scoped) leaves its part empty."""
    from wip_deploy.kube import kubectl

    facts = ClusterFacts()
    for node in _kubectl_json(kubectl("get", "nodes", "-o", "json")).get("items", []):
        status, spec = node.get("status") or {}, node.get("spec") or {}
        facts.node_ips += [
            a["address"] for a in status.get("addresses") or [] if a.get("type") == "InternalIP"
        ]
        facts.pod_cidrs += spec.get("podCIDRs") or ([spec["podCIDR"]] if spec.get("podCIDR") else [])
    for pod in _kubectl_json(kubectl("-n", namespace, "get", "pods", "-o", "json")).get("items", []):
        ip = (pod.get("status") or {}).get("podIP")
        if ip and not (pod.get("spec") or {}).get("hostNetwork"):
            facts.pod_ips.append(ip)
    for svc in _kubectl_json(kubectl("-n", namespace, "get", "services", "-o", "json")).get("items", []):
        ip = (svc.get("spec") or {}).get("clusterIP")
        if ip and ip != "None":
            facts.service_ips.append(ip)
    secret = _kubectl_json(kubectl("-n", namespace, "get", "secret", tls_secret, "-o", "json"))
    crt = (secret.get("data") or {}).get("tls.crt")
    if crt:
        facts.tls_cert = base64.b64decode(crt).decode(errors="replace")
    return facts


def _kubectl_json(argv: list[str]) -> dict[str, Any]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}
    return doc if isinstance(doc, dict) else {}


def infer_from_cluster(
    view: TreeView, inf: Inference, facts: ClusterFacts, hostname: str | None,
) -> None:
    """Set what the cluster shows: the TLS mode and the kind of each range
    the tree's app-edge policy excludes. What it cannot show is named in
    `inf.undetermined`."""
    _infer_cluster_tls(inf, facts, hostname)
    _infer_cluster_ranges(view, inf, facts)


def _infer_cluster_tls(inf: Inference, facts: ClusterFacts, hostname: str | None) -> None:
    secret = inf.flags.get("tls_secret_name", "wip-tls")
    names = certificate_names(facts.tls_cert) if facts.tls_cert else None
    if names is None:
        inf.undetermined.append(
            f"network.tls: the {secret} Secret could not be read from the cluster "
            "(a write needs --tls)"
        )
        return
    subject, issuer = names
    if subject == issuer and hostname and _common_name(subject) == hostname:
        inf.set("tls", "self-signed", f"the {secret} Secret: issued by itself for {hostname}")
    else:
        inf.set("tls", "external", f"the {secret} Secret: issued by {issuer}, not by itself for {hostname}")


def certificate_names(pem: str) -> tuple[str, str] | None:
    """(subject, issuer) of a PEM certificate, or None when openssl cannot read it."""
    try:
        proc = subprocess.run(
            ["openssl", "x509", "-noout", "-subject", "-issuer", "-nameopt", "RFC2253"],
            input=pem, capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    names = dict(
        line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line
    )
    if proc.returncode != 0 or "subject" not in names or "issuer" not in names:
        return None
    return names["subject"].strip(), names["issuer"].strip()


def _common_name(name: str) -> str | None:
    for part in name.split(","):
        key, _, value = part.strip().partition("=")
        if key == "CN":
            return value
    return None


def _infer_cluster_ranges(view: TreeView, inf: Inference, facts: ClusterFacts) -> None:
    placed: list[str] = []
    unplaced: list[str] = []
    for cidr in sorted(set(view.cluster_ranges)):
        kinds = _range_kinds(cidr, facts)
        if len(kinds) == 1:
            placed.append(f"{kinds[0]}={cidr}")
        else:
            unplaced.append(cidr)
    if placed:
        inf.set(
            "cluster_cidrs", placed,
            "the cluster: its node addresses, pod addresses and Service IPs",
        )
    if unplaced:
        inf.undetermined.append(
            "platform.k8s.cluster_ranges: the cluster does not show which kind "
            f"{', '.join(unplaced)} is (pass every range as --cluster-cidr kind=CIDR)"
        )


def _range_kinds(cidr: str, facts: ClusterFacts) -> list[str]:
    """The kinds `cidr` holds: nodes (a node address), pods (a pod address,
    or a node's pod range it overlaps), services (a Service IP)."""
    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return []

    def inside(ip: str) -> bool:
        try:
            return ipaddress.ip_address(ip) in net
        except ValueError:
            return False

    def overlaps(other: str) -> bool:
        try:
            return net.overlaps(ipaddress.ip_network(other, strict=False))  # type: ignore[arg-type]
        except (ValueError, TypeError):
            return False

    nodes = set(facts.node_ips)
    kinds = []
    if any(inside(ip) for ip in nodes):
        kinds.append("nodes")
    if any(inside(ip) for ip in facts.pod_ips if ip not in nodes) or any(
        overlaps(c) for c in facts.pod_cidrs
    ):
        kinds.append("pods")
    if any(inside(ip) for ip in facts.service_ips):
        kinds.append("services")
    return kinds


def _infer_parts(view: TreeView, apps: list[App], inf: Inference) -> None:
    keys = _json(view.config.get("api-keys.json"), {}).get("keys", [])
    inf.parts["auth.api_keys"] = [_spec_key(k) for k in keys if _is_spec_key(k)]
    dex = yaml.safe_load(view.config.get("dex.yaml") or "") or {}
    if dex:
        inf.parts["auth.users"] = [
            {"email": u["email"], "username": u["username"], "groups": list(u.get("groups") or [])}
            for u in dex.get("staticPasswords") or []
        ]
        inf.parts["auth.session_ttl"] = (dex.get("expiry") or {}).get("idTokens", "15m")
        inf.parts["auth.connectors"] = [_connector(c) for c in dex.get("connectors") or []]
    groups = _json(view.config.get("federated-groups.json"), {})
    if groups:
        inf.parts["auth.group_mappings"] = list(groups.get("mappings") or [])
    reservations = _json(view.config.get("namespace-reservations.json"), {}).get("reservations", [])
    inf.parts["apps"] = {
        app.metadata.name: _app_additions(app, reservations, keys)
        for app in apps if app.metadata.name in view.services
    }


def _json(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def _is_spec_key(entry: dict[str, Any]) -> bool:
    owner = str(entry.get("owner", ""))
    return entry.get("name") != CANARY_KEY_NAME and not owner.startswith(("app:", "system:"))


def _spec_key(entry: dict[str, Any]) -> dict[str, Any]:
    key = {
        "name": entry["name"],
        "namespaces": list(entry.get("namespaces") or []),
        "owner": entry.get("owner", "system"),
        "groups": list(entry.get("groups") or []),
    }
    if "grants" in entry:
        key["grants"] = dict(entry["grants"])
    return key


# The config keys `connector add --secret-key` names for a connector's secret.
# An operator can declare another one: see `declare_connector_secrets`.
_CONNECTOR_SECRET_KEYS = ("clientSecret", "bindPW")


def _connector(c: dict[str, Any]) -> dict[str, Any]:
    """A rendered connector as the spec declares it: the render writes the
    secret's value into the config, the spec names only its key."""
    config = {k: v for k, v in (c.get("config") or {}).items() if k != "redirectURI"}
    secret_key = next((k for k in _CONNECTOR_SECRET_KEYS if k in config), None)
    if secret_key is not None:
        del config[secret_key]
    return {
        "id": c["id"],
        "type": c["type"],
        "name": c["name"],
        "config": config,
        "secret_key": secret_key,
    }


def declare_connector_secrets(deployment: Deployment, stored: Mapping[str, str]) -> list[str]:
    """Find the secret of each connector recovered without a secret key, by
    the value the store holds for it, and move it out of the config. Returns
    the ids of the connectors the store holds no secret for: they take none,
    or the store lost it.

    Raises RecoverError when the store holds a connector's secret and not
    exactly one config key has that value: the config may then hold a secret
    in plaintext, which the saved spec must not."""
    without: list[str] = []
    connectors = deployment.spec.auth.connectors
    for i, c in enumerate(connectors):
        if c.secret_key is not None:
            continue
        value = stored.get(c.secret_name)
        if value is None:
            without.append(c.id)
            continue
        keys = [k for k, v in c.config.items() if v == value]
        if len(keys) != 1:
            raise RecoverError(
                f"connector {c.id!r}: the store holds its secret ({c.secret_name}), but "
                f"{len(keys)} of its config keys ({', '.join(sorted(c.config))}) have that "
                "value, so the key Dex reads the secret from cannot be told and the "
                "config may hold a secret in plaintext"
            )
        connectors[i] = DexConnector(
            id=c.id, type=c.type, name=c.name, secret_key=keys[0],
            config={k: v for k, v in c.config.items() if k != keys[0]},
        )
    return without


def _app_additions(
    app: App, reservations: list[dict[str, Any]], keys: list[dict[str, Any]],
) -> dict[str, Any]:
    """The namespaces and access an install added to an app beyond its manifest."""
    own = {n.name for n in app.spec.namespaces}
    added = [
        {"name": r["prefix"], "settings": dict(r.get("settings") or {})}
        for r in reservations
        if r.get("app") == app.metadata.name and r.get("prefix") not in own
    ]
    owned = own | {a["name"] for a in added}
    declared = {a.namespace: a.permission for a in app.spec.namespace_access}
    key = next((k for k in keys if k.get("name") == f"{APP_KEY_PREFIX}{app.metadata.name}"), {})
    grants = key.get("grants") or {}
    access = [
        {"namespace": ns, "permission": grants.get(ns, "read")}
        for ns in key.get("namespaces") or []
        if ns not in owned and ns != "wip"
        and declared.get(ns) != grants.get(ns, "read")
    ]
    return {"namespaces": added, "namespace_access": access}


def apply_parts(deployment: Deployment, parts: dict[str, Any]) -> Deployment:
    """The deployment with the parts no install flag sets put in."""
    data = deployment.model_dump(mode="json")
    auth = data["spec"]["auth"]
    for dotted, value in parts.items():
        if dotted.startswith("auth."):
            auth[dotted.removeprefix("auth.")] = value
    additions = parts.get("apps", {})
    for ref in data["spec"]["apps"]:
        extra = additions.get(ref["name"])
        if extra:
            ref["namespaces"] = extra["namespaces"]
            ref["namespace_access"] = extra["namespace_access"]
    return Deployment.model_validate(data)


# ────────────────────────────────────────────────────────────────────
# Comparison
# ────────────────────────────────────────────────────────────────────


@dataclass
class Comparison:
    changed: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def matches(self) -> bool:
        return not self.changed and not self.missing


def compare(rendered: dict[str, str], disk: dict[str, str]) -> Comparison:
    """How the candidate's render differs from the files on disk."""
    result = Comparison()
    for rel, text in sorted(rendered.items()):
        if rel == RENDER_STAMP or rel.startswith(_NOT_COMPARED):
            continue
        if rel not in disk:
            result.missing.append(rel)
        elif disk[rel] != text:
            result.changed.append(rel)
    return result


def field_differences(on_disk: Inference, candidate: Inference) -> list[tuple[str, Any, Any]]:
    """The spec fields the candidate's render shows differently from the tree:
    (field, as the tree shows it, as the candidate renders it)."""
    out: list[tuple[str, Any, Any]] = []
    for name in sorted(set(on_disk.flags) | set(candidate.flags)):
        a, b = on_disk.flags.get(name), candidate.flags.get(name)
        if _normal(a) != _normal(b):
            out.append((name, a, b))
    for name in sorted(set(on_disk.parts) | set(candidate.parts)):
        a, b = on_disk.parts.get(name), candidate.parts.get(name)
        if _normal(a) != _normal(b):
            out.append((name, a, b))
    return out


def _normal(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, sort_keys=True))


# ────────────────────────────────────────────────────────────────────
# The render stamp
# ────────────────────────────────────────────────────────────────────


def render_stamp_text(repo_root: Path | None) -> str:
    """The stamp a render writes: the deployer version and the checkout's commit."""
    return f"wip-deploy {__version__}\ncommit {_commit(repo_root)}\n"


def stamped_commit(text: str | None) -> str | None:
    """The commit a stamp names, else None."""
    for line in (text or "").splitlines():
        if line.startswith("commit "):
            value = line.removeprefix("commit ").strip()
            return None if value == "unknown" else value
    return None


def _commit(repo_root: Path | None) -> str:
    if repo_root is None:
        return "unknown"
    try:
        head = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{head}+uncommitted" if dirty else head

