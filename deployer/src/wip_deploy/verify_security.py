"""Pre-exposure security verification for a wip-deploy install (CASE-445).

Successor to the retired v1 `scripts/security/production-check.sh`
(CASE-383): that script validated the v1 deployment shape (repo-root
`.env`, hand-maintained Caddyfile) which no longer exists. This module
reads what a v2 install actually is — the persisted deployer-state, the
rendered artifacts, and the secret backend under
`~/.wip-deploy/<name>/` — and answers one question: is this install
safe to expose beyond the local machine?

Pattern from check_app.py: pure-function checks over concrete inputs,
structured CheckResult rows, the CLI renders them as a ✓/✗ list. No
check mutates anything; the whole module is read-only.

### What's checked

  1. **Secret backend permissions** — the secrets dir itself 0700, every
     file in it 0600, plus the install's `.env` if present. Group/other
     bits on any of these leak credentials to local users.

  2. **API key strength** — the `api-key` secret must not be the
     publicly documented dev default and must not be trivially short.
     This is the deploy-side counterpart of the in-service
     WIP_VARIANT=prod startup guard: the guard refuses to *start* on the
     default key, this check catches it *before* exposure.

  3. **TLS mode vs hostname sanity** — a Caddy-internal (self-signed) CA
     on a public hostname means every visitor gets certificate warnings
     and no transport trust. The reverse direction (letsencrypt on a
     non-public hostname) is already rejected at spec validation.

  4. **Variant vs exposure** — `variant` arms the services' prod-mode
     startup guards and is explicit operator intent, never derived from
     the target. A public-shaped install (letsencrypt TLS or a public
     hostname) still at `variant: dev` runs with every startup guard
     disarmed — exactly the mismatch a pre-exposure check must catch.

  5. **Published host ports** — datastore and admin ports (MongoDB,
     PostgreSQL, NATS client/monitor, Garage RPC/admin) published to the
     host bypass Caddy and its auth entirely. The rendered compose file
     is the ground truth for what is actually published.

  6. **Security headers on public installs** — a letsencrypt install
     should send Strict-Transport-Security. The renderer emits the
     hardening-header block for letsencrypt installs (CASE-691), so a
     failure here means the rendered Caddyfile predates that and needs
     a re-render; LAN-shaped installs (tls=internal) pass with a note.
     On k8s wip-caddy runs the same Caddyfile behind the ingress
     controller, so its ConfigMap is checked the same way.

  7. **NATS requires authentication** — the rendered NATS config must
     define per-service users (an install rendered before NATS
     authentication accepts anonymous clients: any workload could read,
     forge or delete platform events) and keep the unauthenticated
     monitoring endpoint on 127.0.0.1.

  8. **MongoDB requires authentication** — MongoDB must start through the
     rendered start script, which serves with `--auth` and per-client
     users. An install rendered before that runs MongoDB without
     authentication: any workload could read and write every database.

  9. **The key file only in the Registry** — the rendered key file holds
     every app key's plaintext. Only the Registry reads it (it imports the
     keys into its own records), so only the Registry's container may mount
     its directory. A render from before the file moved keeps it in the
     shared auth directory, mounted into every service; that fails with a
     re-render hint.

  10. **MongoDB without server-side JavaScript** — the serving mongod
     runs with --noscripting: no WIP query needs $where or $function.

  "Not applicable" is the install's call (its target, its modules), never
  the conclusion from a missing file: a compose install whose rendered
  file is missing fails with a re-render hint.

### What's NOT checked

  - Live service health — that's `wip-deploy status`. The one health
    answer read here is the Registry's report of its key-file import
    (check 14), which says whether the install's keys took effect.
  - The k8s secret backend and k8s port exposure — file-backend and
    compose-shaped checks report "not applicable" on k8s installs
    rather than guessing at cluster state.
  - PostgreSQL authentication config: its credentials are rendered per
    install and the service roles are probed live (check 12).

### Live checks (`--live`, opt-in)

  The checks above read files. With `--live` the command also sends
  requests to the running install through its public base URL:

  11. **Anonymous requests refused** — one read-only, credential-less
     request per protected route group of every active service must get a
     JSON 401/403/404, and the admin key's same request must not get a
     404 (the route exists — otherwise the refusal proves nothing); each
     service's health probe must answer 200 without a key. An HTML answer
     is the SPA fallback for an unserved route and counts as a failure,
     not a refusal.

  12. **reporting-sync on unprivileged roles** — with the install's
     api-key, reporting-sync's status must report
     postgres_service_roles_ok = true.

  13. **Authenticated callers without permission refused** — the install's
     canary key (authenticates, authorized for nothing) must be refused
     by one privileged and one namespace-scoped route per active service,
     with a JSON 403/404. A 401 means the service does not know the canary,
     which would make every refusal meaningless, so it is a failure. The
     admin key sends the same request and must reach the handler, which
     proves the route exists. Write routes are probed with a body that
     fails validation where the permission check answers first. One does
     not: the Registry's namespace upsert parses its body first, so its
     probe sends a valid one (`{}`) and, if that route's permission check
     were missing, would create the namespace `wip-canary-probe` — the
     failure says so. The canary must also see no namespace and no
     Registry entry in `wip`.

  14. **The Registry imported the key file** — the Registry's health must
     say its last pass imported the install's key file. A refused file
     (a key named twice) imports none of it, and a pass that failed
     partway may have applied some: either way the previous keys keep
     serving and the apply reported success. A pass not yet finished, and
     a Registry that does not report it, also fail: neither shows the file
     took effect. Runs first.

"""

from __future__ import annotations

import ipaddress
import re
import socket
import stat
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from wip_deploy.check_app import CheckResult
from wip_deploy.config_gen.api_keys import API_KEYS_RENDER_PATH, KEY_FILE_CONTAINER_DIR
from wip_deploy.spec import Deployment
from wip_deploy.spec.deployment import NetworkSpec

# The publicly documented dev key. Deliberately duplicated from
# libs/wip-auth (wip_auth.security.DEFAULT_API_KEY) rather than imported:
# the deployer does not depend on wip-auth, and the value is frozen by
# being documented — if it ever changes, the docs change with it.
_DEFAULT_DEV_API_KEY = "dev_master_key_for_testing"

# Below this length a random key has too little entropy to matter.
# `wip-deploy install` generates token_urlsafe(16) → 22 chars.
_MIN_API_KEY_LENGTH = 16

# A hostname lookup answers within this, or counts as not resolving.
_DNS_TIMEOUT_SECONDS = 5.0

# Container ports that must never be published to the host on an
# exposed install: reaching them bypasses Caddy and every auth layer.
_SENSITIVE_CONTAINER_PORTS = {
    27017: "MongoDB",
    5432: "PostgreSQL",
    4222: "NATS client",
    8222: "NATS monitor",
    3901: "Garage RPC",
    3903: "Garage admin",
}

# Hostname shapes that mean "not reachable from the internet": mDNS,
# RFC 6762-adjacent private TLDs, dotless single-label names, loopback,
# and RFC 1918 / link-local addresses.
_PRIVATE_HOST_SUFFIXES = (".local", ".internal", ".lan", ".home.arpa", ".test")


@dataclass(frozen=True)
class SecurityReport:
    """All security checks for one install, plus a roll-up."""

    install_dir: Path
    results: list[CheckResult]

    @property
    def ok(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed]


# ────────────────────────────────────────────────────────────────────
# Hostname classification
# ────────────────────────────────────────────────────────────────────


def is_public_hostname(hostname: str) -> bool:
    """True when the hostname plausibly resolves on the public internet.

    Mirrors (inverted) the spec's letsencrypt_requires_public_hostname
    heuristic and extends it: loopback, private/link-local IPs, private
    TLD suffixes, and dotless single-label names all count as private.
    Anything else — a dotted DNS name or a global IP — counts as public.
    """
    h = hostname.strip().lower().rstrip(".")
    # Every *.localhost name is loopback (RFC 6761), and the dev default.
    if not h or h == "localhost" or h.endswith(".localhost"):
        return False
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        pass
    else:
        return addr.is_global
    if h.endswith(_PRIVATE_HOST_SUFFIXES):
        return False
    return "." in h


def _resolves_private_only(hostname: str) -> bool | None:
    """Resolve `hostname` and report whether it lives entirely off the
    public internet.

    - True  → resolves, and EVERY address is non-globally-routable
      (RFC 1918, CGNAT 100.64/10, ULA, link-local, loopback — all
      `is_global == False`, the same test `is_public_hostname` uses on
      IP literals).
    - False → resolves and at least one address is globally routable.
    - None  → does not resolve from this host.

    A read-only DNS lookup. Deliberately confined to the verify tool (an
    online, run-before-exposure check) and never used in spec validation,
    which must stay deterministic and offline.
    """
    # getaddrinfo has no timeout of its own: bounded here, like the HTTP
    # clients of the live checks. A lookup that does not answer in time is
    # "does not resolve" (None), which the caller treats as public.
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        infos = pool.submit(socket.getaddrinfo, hostname, None).result(timeout=_DNS_TIMEOUT_SECONDS)
    except (OSError, UnicodeError, FuturesTimeout):
        return None
    finally:
        pool.shutdown(wait=False)
    addrs = []
    for info in infos:
        try:
            addrs.append(ipaddress.ip_address(info[4][0]))
        except ValueError:
            continue
    if not addrs:
        return None
    return all(not a.is_global for a in addrs)


# ────────────────────────────────────────────────────────────────────
# Individual checks — pure functions over concrete inputs
# ────────────────────────────────────────────────────────────────────


def _mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _secrets_dir(install_dir: Path, deployment: Deployment) -> Path:
    """The file backend's directory; `location` may be unset in the spec."""
    location = deployment.spec.secrets.location
    if location:
        return Path(location).expanduser()
    return install_dir / "secrets"


def check_secret_permissions(install_dir: Path, deployment: Deployment) -> CheckResult:
    """Secrets dir 0700, every secret file 0600, `.env` 0600 if present."""
    name = "secret file permissions"
    backend = deployment.spec.secrets.backend
    if backend != "file":
        return CheckResult(name, True, f"not applicable (secret backend: {backend})")

    secrets_dir = _secrets_dir(install_dir, deployment)
    if not secrets_dir.is_dir():
        return CheckResult(
            name,
            False,
            f"secret backend directory missing: {secrets_dir}",
            fix_hint="re-run `wip-deploy install` to materialize the secret backend",
        )

    offenders: list[str] = []
    dir_mode = _mode_of(secrets_dir)
    if dir_mode & 0o077:
        offenders.append(f"{secrets_dir}/ is {dir_mode:04o} (want 0700)")
    for f in sorted(secrets_dir.iterdir()):
        if not f.is_file():
            continue
        f_mode = _mode_of(f)
        if f_mode & 0o077:
            offenders.append(f"{f.name} is {f_mode:04o} (want 0600)")

    env_file = install_dir / ".env"
    if env_file.is_file():
        env_mode = _mode_of(env_file)
        if env_mode & 0o077:
            offenders.append(f".env is {env_mode:04o} (want 0600)")

    # The rendered config-file API keys carry plaintext, but the file is
    # bind-mounted into containers that run as non-root users, so it is
    # 0644 by design (see FileEntry): on Linux 0600 makes it unreadable
    # inside them. Other host users are kept out by the install
    # directory, which must therefore be 0700; the file itself must not
    # be writable by them.
    api_keys_file = install_dir / API_KEYS_RENDER_PATH
    if api_keys_file.is_file():
        install_mode = _mode_of(install_dir)
        if install_mode & 0o077:
            offenders.append(
                f"{install_dir}/ is {install_mode:04o} (want 0700 — it guards "
                f"{API_KEYS_RENDER_PATH}, which the Registry must read)"
            )
        ak_mode = _mode_of(api_keys_file)
        if ak_mode & 0o022:
            offenders.append(
                f"{API_KEYS_RENDER_PATH} is {ak_mode:04o} (writable by others)"
            )

    if offenders:
        return CheckResult(
            name,
            False,
            "; ".join(offenders),
            fix_hint=(
                f"chmod 700 {secrets_dir} && chmod 600 {secrets_dir}/*\n"
                "Group/other-readable secrets are readable by every local user."
            ),
        )
    return CheckResult(name, True, f"dir 0700, files 0600 under {secrets_dir}")


def check_api_key_strength(install_dir: Path, deployment: Deployment) -> CheckResult:
    """The `api-key` secret is not the documented dev default, not trivial."""
    name = "API key strength"
    backend = deployment.spec.secrets.backend
    if backend != "file":
        return CheckResult(name, True, f"not applicable (secret backend: {backend})")

    key_file = _secrets_dir(install_dir, deployment) / "api-key"
    if not key_file.is_file():
        return CheckResult(
            name,
            False,
            f"api-key secret missing: {key_file}",
            fix_hint="re-run `wip-deploy install` to generate the api-key secret",
        )

    key = key_file.read_text().strip()
    if key == _DEFAULT_DEV_API_KEY:
        return CheckResult(
            name,
            False,
            "api-key is the publicly documented dev default",
            fix_hint=(
                "This key appears in the repo's docs — anyone can use it.\n"
                "Replace the api-key secret with a random value and redeploy\n"
                "(`wip-deploy redeploy` — restart alone does not re-read secrets)."
            ),
        )
    if len(key) < _MIN_API_KEY_LENGTH:
        return CheckResult(
            name,
            False,
            f"api-key is only {len(key)} chars (want >= {_MIN_API_KEY_LENGTH})",
            fix_hint="replace with a generated key, e.g. python3 -c "
            '"import secrets; print(secrets.token_urlsafe(16))"',
        )
    return CheckResult(name, True, f"random key present ({len(key)} chars)")


def check_tls_hostname_sanity(network: NetworkSpec) -> CheckResult:
    """A self-signed/internal CA on a public hostname is a broken promise."""
    name = "TLS mode vs hostname"
    public = is_public_hostname(network.hostname)
    if network.tls in ("internal", "self-signed") and public:
        # Public-SHAPED, but resolve before failing: a name that resolves
        # only into private space (VPN/LAN — e.g. a Tailscale/WireGuard
        # CGNAT address, or a split-horizon DNS name pointing at an RFC 1918
        # host) is not actually internet-exposed, so a self-signed CA is
        # fine. Only global-resolving (or unresolvable) names are the real
        # broken promise.
        resolves_private = _resolves_private_only(network.hostname)
        if resolves_private is True:
            return CheckResult(
                name,
                True,
                f"tls={network.tls}, hostname {network.hostname!r} "
                f"(public-shaped but resolves privately — VPN/LAN only)",
            )
        detail = f"tls={network.tls} with public hostname {network.hostname!r}"
        if resolves_private is None:
            detail += " (could not resolve from this host — treating as public)"
        return CheckResult(
            name,
            False,
            detail,
            fix_hint=(
                "A public hostname behind a self-signed CA gives every visitor\n"
                "certificate warnings and no transport trust. Reinstall with\n"
                "--tls letsencrypt, or use a private hostname if this is LAN-only."
            ),
        )
    return CheckResult(
        name,
        True,
        f"tls={network.tls}, hostname {network.hostname!r} "
        f"({'public' if public else 'private'})",
    )


def check_variant_exposure(deployment: Deployment) -> CheckResult:
    """A public-shaped install must run variant=prod (armed startup guards)."""
    name = "variant vs exposure"
    network = deployment.spec.network
    variant = deployment.spec.variant
    public_shaped = network.tls == "letsencrypt" or is_public_hostname(network.hostname)
    if public_shaped and variant != "prod":
        return CheckResult(
            name,
            False,
            f"public-shaped install (tls={network.tls}, "
            f"hostname {network.hostname!r}) still at variant={variant!r}",
            fix_hint=(
                "variant=dev leaves every in-service prod-mode startup guard\n"
                "disarmed. Variant is explicit operator intent — re-run\n"
                "`wip-deploy install --variant prod` (persists in the install's\n"
                "state; redeploy/rebuild keep it)."
            ),
        )
    if variant == "prod":
        return CheckResult(name, True, "variant=prod — startup guards armed")
    return CheckResult(
        name, True, f"variant=dev on a private-shaped install ({network.hostname!r})"
    )


def check_published_ports(install_dir: Path, deployment: Deployment) -> CheckResult:
    """No datastore/admin container port published to the host."""
    name = "published host ports"
    compose_yaml = install_dir / "docker-compose.yaml"
    if deployment.spec.target == "k8s":
        return CheckResult(name, True, "not applicable (k8s install: no compose file)")
    if not compose_yaml.is_file():
        return _render_missing(name, compose_yaml)

    try:
        compose = yaml.safe_load(compose_yaml.read_text())
    except yaml.YAMLError as exc:
        return CheckResult(name, False, f"could not parse {compose_yaml}: {exc}")

    sensitive: list[str] = []
    published: list[str] = []
    for svc_name, svc in ((compose or {}).get("services") or {}).items():
        for entry in svc.get("ports") or []:
            # Compose short syntax: [HOST_IP:]HOST_PORT:CONTAINER_PORT[/proto],
            # or a bare CONTAINER_PORT (published to an ephemeral host port —
            # still host-reachable). Long syntax: {published: N, target: M}.
            if isinstance(entry, dict):
                host_port = entry.get("published") or "auto"
                container_port = entry.get("target")
            else:
                parts = str(entry).split("/")[0].rsplit(":", 2)
                host_port = parts[-2] if len(parts) >= 2 else "auto"
                container_port = parts[-1]
            try:
                container_num = int(str(container_port))
            except (TypeError, ValueError):
                continue
            desc = f"{svc_name}: host {host_port} → container {container_num}"
            if container_num in _SENSITIVE_CONTAINER_PORTS:
                sensitive.append(f"{desc} ({_SENSITIVE_CONTAINER_PORTS[container_num]})")
            else:
                published.append(desc)

    if sensitive:
        return CheckResult(
            name,
            False,
            "; ".join(sensitive),
            fix_hint=(
                "These ports bypass Caddy and every auth layer when reached\n"
                "directly. Remove the host mapping from the deployment spec\n"
                "and reinstall; reach the service through Caddy instead."
            ),
        )
    summary = "; ".join(published) if published else "none"
    return CheckResult(name, True, f"no datastore/admin ports on the host (published: {summary})")


def _render_missing(name: str, path: Path) -> CheckResult:
    """A compose or dev install whose rendered file is missing: the check
    could not look, so it fails — "not applicable" is the target's call."""
    return CheckResult(
        name, False, f"rendered file missing: {path}",
        fix_hint="re-render the install: `wip-deploy redeploy --name <install>`",
    )


class _RenderMissing(Exception):
    """A rendered file a check needs is not on disk."""


def check_key_file_mounts(install_dir: Path, deployment: Deployment) -> CheckResult:
    """Only the Registry's container holds the key file's plaintexts: every
    other service resolves keys through the Registry."""
    name = "key file only in the Registry"
    compose_yaml = install_dir / "docker-compose.yaml"
    if deployment.spec.target == "k8s":
        return CheckResult(name, True, "not applicable (k8s install: no compose file)")
    if not compose_yaml.is_file():
        return _render_missing(name, compose_yaml)
    legacy = install_dir / "config" / "auth" / "api-keys.json"
    if legacy.is_file():
        return CheckResult(
            name,
            False,
            "config/auth/api-keys.json exists: a render from before the key file moved, "
            "mounted into every service that reads the auth config",
            fix_hint="re-render the install: `wip-deploy redeploy --name <install>`",
        )
    try:
        compose = yaml.safe_load(compose_yaml.read_text())
    except yaml.YAMLError as exc:
        return CheckResult(name, False, f"could not parse {compose_yaml}: {exc}")
    mounting = sorted(
        svc_name
        for svc_name, svc in ((compose or {}).get("services") or {}).items()
        if any(
            str(v).split(":")[1:2] == [KEY_FILE_CONTAINER_DIR]
            for v in (svc.get("volumes") or [])
        )
    )
    others = [s for s in mounting if s != "registry" and not s.endswith("-registry")]
    if others:
        return CheckResult(
            name,
            False,
            f"the key file is mounted into {', '.join(others)}",
            fix_hint="re-render the install; only the Registry's manifest may declare "
            "WIP_REGISTRY_KEY_FILE",
        )
    return CheckResult(name, True, f"mounted only into {', '.join(mounting) or 'nothing'}")


def _rendered_caddyfile(install_dir: Path, deployment: Deployment) -> str:
    """The front door's rendered Caddyfile. On k8s wip-caddy runs the same
    Caddyfile behind the ingress controller (whichever one: nginx or
    Traefik), from its ConfigMap in services/caddy.yaml."""
    if deployment.spec.target != "k8s":
        path = install_dir / "config" / "caddy" / "Caddyfile"
        if not path.is_file():
            raise _RenderMissing(str(path))
        return path.read_text()
    path = install_dir / "services" / "caddy.yaml"
    if not path.is_file():
        raise _RenderMissing(str(path))
    for doc in yaml.safe_load_all(path.read_text()):
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap":
            text = (doc.get("data") or {}).get("Caddyfile")
            if text:
                return str(text)
    raise _RenderMissing(f"{path} (no Caddyfile ConfigMap)")


def check_caddy_security_headers(install_dir: Path, deployment: Deployment) -> CheckResult:
    """Public (letsencrypt) installs should send Strict-Transport-Security."""
    name = "security headers (Caddyfile)"
    network = deployment.spec.network
    if network.tls != "letsencrypt":
        return CheckResult(
            name,
            True,
            f"LAN-shaped install (tls={network.tls}) — HSTS applies to public installs",
        )

    try:
        text = _rendered_caddyfile(install_dir, deployment)
    except (_RenderMissing, yaml.YAMLError) as exc:
        return CheckResult(
            name,
            False,
            f"rendered Caddyfile missing or unreadable: {exc}",
            fix_hint="re-render the install: `wip-deploy redeploy --name <install>`",
        )
    if re.search(r"Strict-Transport-Security", text, re.IGNORECASE):
        return CheckResult(name, True, "Strict-Transport-Security present")
    return CheckResult(
        name,
        False,
        "public install without Strict-Transport-Security in the rendered Caddyfile",
        fix_hint=(
            "The renderer emits the hardening-header block for tls=letsencrypt\n"
            "installs since CASE-691 — this Caddyfile predates that. Re-render\n"
            "with `wip-deploy install` (current deployer) and re-run this check."
        ),
    )


def _rendered_nats_conf(install_dir: Path, deployment: Deployment) -> tuple[bool, str | None]:
    """(NATS deployed?, its rendered config) from the install's files."""
    if deployment.spec.target == "k8s":
        if not (install_dir / "infrastructure" / "nats.yaml").is_file():
            return False, None
        configmaps = install_dir / "configmaps.yaml"
        if configmaps.is_file():
            for doc in yaml.safe_load_all(configmaps.read_text()):
                if doc and doc.get("metadata", {}).get("name") == "wip-nats-config":
                    return True, (doc.get("data") or {}).get("nats.conf")
        return True, None
    compose_yaml = install_dir / "docker-compose.yaml"
    if not compose_yaml.is_file():
        raise _RenderMissing(str(compose_yaml))
    services = (yaml.safe_load(compose_yaml.read_text()) or {}).get("services") or {}
    if "nats" not in services:
        return False, None
    conf = install_dir / "config" / "nats" / "nats.conf"
    return True, conf.read_text() if conf.is_file() else None


def check_nats_authentication(install_dir: Path, deployment: Deployment) -> CheckResult:
    """NATS refuses anonymous clients and keeps its monitor on localhost."""
    name = "NATS authentication"
    try:
        deployed, conf = _rendered_nats_conf(install_dir, deployment)
    except yaml.YAMLError as exc:
        return CheckResult(name, False, f"could not parse the rendered manifests: {exc}")
    except _RenderMissing as exc:
        return _render_missing(name, Path(str(exc)))
    if not deployed:
        return CheckResult(name, True, "not applicable (NATS not deployed)")
    fix_hint = (
        "This install was rendered before NATS required authentication, so\n"
        "any workload that reaches NATS can read, forge or delete platform\n"
        "events. Re-render it with the current deployer: `wip-deploy redeploy\n"
        "--name <install>`."
    )
    if conf is None or "authorization" not in conf:
        return CheckResult(name, False, "NATS accepts anonymous clients (no authorization in its config)", fix_hint=fix_hint)
    if "http: 127.0.0.1:" not in conf:
        return CheckResult(name, False, "NATS monitoring endpoint is not bound to 127.0.0.1", fix_hint=fix_hint)
    users = len(re.findall(r"^\s*\{ user: ", conf, re.MULTILINE))
    if users == 0:
        return CheckResult(
            name, False, "NATS defines no user: its authorization block is empty",
            fix_hint=fix_hint,
        )
    return CheckResult(name, True, f"{users} authenticated NATS users; monitor on 127.0.0.1")


def _rendered_mongodb_entrypoint(install_dir: Path, deployment: Deployment) -> tuple[bool, str | None]:
    """(MongoDB deployed?, its rendered start script) from the install's files."""
    if deployment.spec.target == "k8s":
        if not (install_dir / "infrastructure" / "mongodb.yaml").is_file():
            return False, None
        configmaps = install_dir / "configmaps.yaml"
        if configmaps.is_file():
            for doc in yaml.safe_load_all(configmaps.read_text()):
                if doc and doc.get("metadata", {}).get("name") == "wip-mongodb-entrypoint":
                    return True, (doc.get("data") or {}).get("entrypoint.sh")
        return True, None
    compose_yaml = install_dir / "docker-compose.yaml"
    if not compose_yaml.is_file():
        raise _RenderMissing(str(compose_yaml))
    services = (yaml.safe_load(compose_yaml.read_text()) or {}).get("services") or {}
    if "mongodb" not in services:
        return False, None
    script = install_dir / "config" / "mongodb" / "entrypoint.sh"
    return True, script.read_text() if script.is_file() else None


def check_mongodb_authentication(install_dir: Path, deployment: Deployment) -> CheckResult:
    """MongoDB serves with --auth and per-client users."""
    name = "MongoDB authentication"
    try:
        deployed, script = _rendered_mongodb_entrypoint(install_dir, deployment)
    except yaml.YAMLError as exc:
        return CheckResult(name, False, f"could not parse the rendered manifests: {exc}")
    except _RenderMissing as exc:
        return _render_missing(name, Path(str(exc)))
    if not deployed:
        return CheckResult(name, True, "not applicable (MongoDB not deployed)")
    if script is None or "exec mongod --auth" not in script:
        return CheckResult(
            name,
            False,
            "MongoDB accepts anonymous clients (no authenticated start script)",
            fix_hint=(
                "This install was rendered before MongoDB required authentication,\n"
                "so any workload that reaches MongoDB can read and write every\n"
                "database. Re-render it with the current deployer: `wip-deploy\n"
                "redeploy --name <install>` (users are created on MongoDB's next start)."
            ),
        )
    users = re.findall(r'"user": "([^"]+)"', script)
    return CheckResult(name, True, f"{len(users)} MongoDB users ({', '.join(sorted(users))})")


def check_mongodb_scripting(install_dir: Path, deployment: Deployment) -> CheckResult:
    """The serving MongoDB runs no server-side JavaScript (--noscripting).

    No WIP query needs $where, $function or $accumulator, so a mongod that
    can run them only adds what a filter that slipped past validation could
    execute on the database every service shares."""
    name = "MongoDB server-side JavaScript"
    try:
        deployed, script = _rendered_mongodb_entrypoint(install_dir, deployment)
    except yaml.YAMLError as exc:
        return CheckResult(name, False, f"could not parse the rendered manifests: {exc}")
    except _RenderMissing as exc:
        return _render_missing(name, Path(str(exc)))
    if not deployed:
        return CheckResult(name, True, "not applicable (MongoDB not deployed)")
    serving = [
        line for line in (script or "").splitlines() if line.strip().startswith("exec mongod")
    ]
    if not serving or not all("--noscripting" in line.split() for line in serving):
        return CheckResult(
            name,
            False,
            "MongoDB serves with server-side JavaScript enabled",
            fix_hint=(
                "This install was rendered before MongoDB was started with\n"
                "--noscripting, so $where and $function can run JavaScript on it.\n"
                "Re-render it with the current deployer: `wip-deploy redeploy\n"
                "--name <install>` (MongoDB restarts once)."
            ),
        )
    return CheckResult(name, True, "serving mongod runs with --noscripting")


# ────────────────────────────────────────────────────────────────────
# Top-level entry
# ────────────────────────────────────────────────────────────────────


def verify_security(install_dir: Path, deployment: Deployment) -> SecurityReport:
    """Run every pre-exposure check against one install. Read-only."""
    network = deployment.spec.network
    results = [
        check_secret_permissions(install_dir, deployment),
        check_api_key_strength(install_dir, deployment),
        check_tls_hostname_sanity(network),
        check_variant_exposure(deployment),
        check_published_ports(install_dir, deployment),
        check_key_file_mounts(install_dir, deployment),
        check_caddy_security_headers(install_dir, deployment),
        check_nats_authentication(install_dir, deployment),
        check_mongodb_authentication(install_dir, deployment),
        check_mongodb_scripting(install_dir, deployment),
    ]
    return SecurityReport(install_dir=install_dir, results=results)


# ────────────────────────────────────────────────────────────────────
# Live checks (opt-in: `wip-deploy verify --security --live`)
# ────────────────────────────────────────────────────────────────────
#
# The checks above read files; these send requests to the running install
# through its public base URL. A guarantee that every WIP service refuses
# a request without credentials is only verified by asking — reading the
# rendered artifacts cannot show that a service forgot its auth layer.


@dataclass(frozen=True)
class LiveProbe:
    component: str
    method: str
    path: str
    body: dict[str, Any] | None = None


# One representative request per route group that must refuse anonymous
# callers. Read-only requests only: a probe must stay harmless even against
# an install whose authentication is broken, so nothing here writes or
# deletes.
ANONYMOUS_PROBES: tuple[LiveProbe, ...] = (
    LiveProbe("registry", "GET", "/api/registry/namespaces"),
    LiveProbe("def-store", "GET", "/api/def-store/terminologies"),
    LiveProbe("template-store", "GET", "/api/template-store/templates"),
    LiveProbe("document-store", "GET", "/api/document-store/documents"),
    LiveProbe("document-store", "GET", "/api/document-store/files"),
    LiveProbe("reporting-sync", "GET", "/api/reporting-sync/status"),
    LiveProbe("reporting-sync", "GET", "/api/reporting-sync/metrics"),
    LiveProbe("reporting-sync", "GET", "/api/reporting-sync/tables"),
    LiveProbe("reporting-sync", "GET", "/api/reporting-sync/namespace/wip/views"),
    LiveProbe("reporting-sync", "POST", "/api/reporting-sync/query", {"sql": "SELECT 1"}),
    LiveProbe("reporting-sync", "POST", "/api/reporting-sync/search", {"query": "x"}),
    LiveProbe("ingest-gateway", "GET", "/api/ingest-gateway/status"),
    LiveProbe("ingest-gateway", "GET", "/api/ingest-gateway/metrics"),
)

# Health probes stay public: a monitor without a key must still reach them.
PUBLIC_PROBES: tuple[LiveProbe, ...] = tuple(
    LiveProbe(svc, "GET", f"/api/{svc}/health")
    for svc in (
        "registry", "def-store", "template-store", "document-store",
        "reporting-sync", "ingest-gateway",
    )
)

_REFUSED = (401, 403, 404)


def _is_json(response: Any) -> bool:
    return str(response.headers.get("content-type", "")).startswith("application/json")


def _route_missing(client: Any, base_url: str, probe: LiveProbe, admin_key: str | None) -> str | None:
    """Why a refusal of ``probe`` proves nothing — its route answers the
    admin key with 404 too — or None. Every anonymous probe is read-only, so
    the control is harmless."""
    if admin_key is None:
        return None  # reported once by the caller
    try:
        control = client.request(
            probe.method, f"{base_url}{probe.path}", json=probe.body,
            headers={"X-API-Key": admin_key},
        )
    except Exception as e:
        return f"control request with the admin key failed ({e})"
    if control.status_code == 404 or not _is_json(control):
        return (
            f"the admin key gets {control.status_code} too — the route is not served "
            "by this install, so the refusal proves nothing"
        )
    return None


# What the Registry's health says about its last key-file pass, when it is not
# "imported". Each one means a change in the file has not taken effect.
_KEY_FILE_STATES = {
    "refused": (
        "the Registry refused the key file at its last import: no key change in it "
        "took effect, and keys removed or narrowed keep their old grants. The "
        "Registry's log names why (`Key file not imported`)."
    ),
    "failed": (
        "the Registry's last key-file import failed partway: some of the file may "
        "be applied and some not. The Registry's log has the error."
    ),
    "not_configured": (
        "the Registry has no key file path, so it imports none of this install's "
        "keys — its container predates the render; re-apply the install"
    ),
    "pending": "the Registry has not finished a key-file import yet — run verify again",
}


def check_key_file_imported(base_url: str, client: Any) -> CheckResult:
    """The Registry took the install's key file at its last import.

    A refused file (a key named twice, a malformed entry) imports nothing:
    the previous import keeps serving, so the Registry stays healthy and every
    apply reports success, while no key added, removed or narrowed since took
    effect. The Registry's public health answer says what its last pass did;
    its log says why. Only "imported" passes: a pass that failed or has not
    finished, and a Registry that does not answer the question, cannot show
    the file took effect.
    """
    name = "the Registry imported the key file"
    try:
        resp = client.get(f"{base_url}/api/registry/health")
    except Exception as e:  # noqa: BLE001 — any transport failure is a finding
        return CheckResult(name, False, f"the Registry's health did not answer ({type(e).__name__})")
    if resp.status_code != 200:
        return CheckResult(name, False, f"the Registry's health answered {resp.status_code}")
    try:
        state = resp.json().get("key_file_import")
    except ValueError:
        return CheckResult(name, False, "the Registry's health answer is not JSON")
    if state == "imported":
        return CheckResult(name, True, "imported")
    return CheckResult(name, False, _KEY_FILE_STATES.get(
        state,
        "this Registry does not say whether it imported the key file (its image "
        "predates the answer), so the import cannot be confirmed — roll the "
        "Registry to an image that reports it",
    ))


def check_anonymous_refusal(
    base_url: str, active: set[str], client: Any, admin_key: str | None = None,
) -> CheckResult:
    """Every probed route refuses a request without credentials; health
    probes answer without one.

    A refusal must be a JSON 401/403/404, and it counts only beside a
    control: the admin key sends the same request and must not get a 404,
    which proves the route exists. Without the control a route missing
    from the deployed image (a JSON 404 from its service) would pass as
    "refused". A 200 with an HTML body is the single-page-app fallback
    answering a route the install does not serve — it says nothing about
    authentication, so it counts as a failure rather than as a refusal.
    """
    problems: list[str] = []
    probed = 0
    if admin_key is None:
        problems.append(
            "no admin key: a refusal cannot be paired with a request that proves "
            "the route exists, so none counts"
        )
    for probe in ANONYMOUS_PROBES:
        if probe.component not in active:
            continue
        probed += 1
        try:
            resp = client.request(probe.method, f"{base_url}{probe.path}", json=probe.body)
        except Exception as e:  # any transport failure is a finding
            problems.append(f"{probe.method} {probe.path}: request failed ({e})")
            continue
        if resp.status_code in _REFUSED and _is_json(resp):
            missing = _route_missing(client, base_url, probe, admin_key)
            if missing:
                problems.append(f"{probe.method} {probe.path}: {missing}")
            continue
        kind = "served without credentials" if resp.status_code < 300 and _is_json(resp) else (
            "not served by this install (non-JSON answer)" if not _is_json(resp)
            else "not a refusal"
        )
        problems.append(f"{probe.method} {probe.path}: {resp.status_code} — {kind}")

    for probe in PUBLIC_PROBES:
        if probe.component not in active:
            continue
        probed += 1
        try:
            resp = client.request(probe.method, f"{base_url}{probe.path}")
        except Exception as e:
            problems.append(f"{probe.method} {probe.path}: request failed ({e})")
            continue
        if not (resp.status_code == 200 and _is_json(resp)):
            problems.append(
                f"{probe.method} {probe.path}: {resp.status_code} — health probe "
                "must answer without credentials"
            )

    if probed == 0:
        return CheckResult(
            name="anonymous requests refused",
            passed=False,
            message="no probes ran — no probed component is active on this install",
        )
    if problems:
        return CheckResult(
            name="anonymous requests refused",
            passed=False,
            message=f"{len(problems)} of {probed} probes failed",
            fix_hint="\n".join(problems),
        )
    return CheckResult(
        name="anonymous requests refused",
        passed=True,
        message=f"{probed} probes: protected routes refuse, health probes answer",
    )


def check_reporting_roles(
    base_url: str, admin_key: str | None, active: set[str], client: Any
) -> CheckResult:
    """reporting-sync serves on its unprivileged PostgreSQL roles."""
    name = "reporting-sync runs on unprivileged PostgreSQL roles"
    if "reporting-sync" not in active:
        return CheckResult(name=name, passed=True, message="not applicable (reporting-sync not active)")
    if not admin_key:
        return CheckResult(
            name=name,
            passed=False,
            message="could not read the install's api-key to ask reporting-sync",
            fix_hint="Pass --api-key-file with the install's admin key.",
        )
    try:
        resp = client.get(
            f"{base_url}/api/reporting-sync/status", headers={"X-API-Key": admin_key}
        )
    except Exception as e:
        return CheckResult(name=name, passed=False, message=f"request failed: {e}")
    if resp.status_code != 200 or not _is_json(resp):
        return CheckResult(
            name=name, passed=False,
            message=f"/api/reporting-sync/status answered {resp.status_code}",
        )
    roles_ok = resp.json().get("postgres_service_roles_ok")
    if roles_ok is True:
        return CheckResult(name=name, passed=True, message="postgres_service_roles_ok = true")
    return CheckResult(
        name=name,
        passed=False,
        message=f"postgres_service_roles_ok = {roles_ok!r}",
        fix_hint=(
            "Re-render the install (wip-deploy) so the role passwords exist, and "
            "check the reporting-sync startup log for the provisioning error."
        ),
    )


@dataclass(frozen=True)
class AuthzProbe:
    """A request the canary must be refused and the admin key must pass.

    `admin_status` is what the admin key gets when it reaches the handler:
    200 for a read, 422 for a write sent with an invalid body.

    `canary_body` replaces `body` for the canary on a route that checks
    permission inside its handler: there an invalid body is answered 422
    before any check runs, for every key, so the canary must send a valid
    one. `written` names what such a request creates if the route wrongly
    admits the canary.
    """

    component: str
    method: str
    path: str
    admin_status: int
    body: Any = None
    canary_body: Any = None
    written: str | None = None


# Not a valid body for any write route: an admin request gets 422 and
# writes nothing, a canary request must be refused before validation.
_INVALID_BODY = "canary-probe"

AUTHZ_PROBES: tuple[AuthzProbe, ...] = (
    # Privileged routes.
    AuthzProbe("registry", "POST", "/api/registry/entries/register", 422, _INVALID_BODY),
    AuthzProbe("registry", "POST", "/api/registry/api-keys", 422, _INVALID_BODY),
    # The upsert admits a key holding a namespace reservation, so it checks
    # permission in its handler, after the body is validated.
    AuthzProbe(
        "registry", "PUT", "/api/registry/namespaces/wip-canary-probe", 422, _INVALID_BODY,
        canary_body={}, written="namespace 'wip-canary-probe'",
    ),
    AuthzProbe("def-store", "GET", "/api/def-store/health/events", 200),
    AuthzProbe("template-store", "GET", "/api/template-store/health/events", 200),
    AuthzProbe("document-store", "GET", "/api/document-store/health/events", 200),
    AuthzProbe("reporting-sync", "GET", "/api/reporting-sync/metrics", 200),
    # Namespace-scoped reads of a namespace the canary has no access to.
    AuthzProbe("def-store", "GET", "/api/def-store/terminologies?namespace=wip", 200),
    AuthzProbe("template-store", "GET", "/api/template-store/templates?namespace=wip", 200),
    AuthzProbe("document-store", "GET", "/api/document-store/documents?namespace=wip", 200),
)


def check_authorization_refusal(
    base_url: str,
    active: set[str],
    canary_key: str | None,
    admin_key: str | None,
    client: Any,
) -> CheckResult:
    """The canary is refused everywhere it has no permission; the admin
    key passes the same requests.

    A canary answered 401 is not a refusal but an unknown key: the service
    has not loaded the canary (stale render, key file not mounted), and
    every probe on it would pass without testing anything.
    """
    name = "authenticated callers without permission refused"
    if not canary_key:
        return CheckResult(
            name=name,
            passed=False,
            message="could not read the install's canary key",
            fix_hint=(
                "Re-render the install (wip-deploy redeploy) so the canary is "
                "provisioned, or pass --canary-key-file."
            ),
        )
    if not admin_key:
        return CheckResult(
            name=name,
            passed=False,
            message="could not read the install's api-key for the positive controls",
            fix_hint="Pass --api-key-file with the install's admin key.",
        )

    canary = {"X-API-Key": canary_key}
    admin = {"X-API-Key": admin_key}
    problems: list[str] = []
    probed = 0

    def send(method: str, path: str, headers: dict[str, str], body: Any = None) -> Any:
        kwargs: dict[str, Any] = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        return client.request(method, f"{base_url}{path}", **kwargs)

    for probe in AUTHZ_PROBES:
        if probe.component not in active:
            continue
        probed += 1
        label = f"{probe.method} {probe.path}"
        try:
            canary_body = probe.body if probe.canary_body is None else probe.canary_body
            resp = send(probe.method, probe.path, canary, canary_body)
            control = send(probe.method, probe.path, admin, probe.body)
        except Exception as e:  # any transport failure is a finding
            problems.append(f"{label}: request failed ({e})")
            continue
        if resp.status_code == 401:
            problems.append(f"{label}: 401 — the service does not recognise the canary key")
        elif not (resp.status_code in (403, 404) and _is_json(resp)):
            hint = (
                f"; it may have written {probe.written}, remove it"
                if probe.written and resp.status_code < 300 else ""
            )
            problems.append(f"{label}: canary got {resp.status_code} — not a refusal{hint}")
        if control.status_code != probe.admin_status:
            problems.append(
                f"{label}: admin key got {control.status_code}, expected "
                f"{probe.admin_status} — the route did not reach its handler"
            )

    if "registry" in active:
        probed += 2
        try:
            mine = send("GET", "/api/registry/my/namespaces", canary)
            if mine.status_code != 200 or not _is_json(mine):
                problems.append(
                    f"GET /api/registry/my/namespaces: canary got {mine.status_code}"
                )
            elif mine.json():
                problems.append(
                    "GET /api/registry/my/namespaces: the canary can access "
                    f"{[ns.get('prefix') for ns in mine.json()]}"
                )
            path = "/api/registry/entries?namespace=wip&page_size=1"
            seen = send("GET", path, canary)
            total = send("GET", path, admin)
            if seen.status_code != 200:
                problems.append(f"GET {path}: canary got {seen.status_code}")
            elif seen.json().get("total") != 0:
                problems.append(f"GET {path}: the canary sees entries in 'wip'")
            if total.status_code != 200:
                problems.append(f"GET {path}: admin key got {total.status_code}")
            elif not total.json().get("total"):
                problems.append(f"GET {path}: admin key sees no entries in 'wip'")
        except Exception as e:
            problems.append(f"registry visibility checks: request failed ({e})")

    if probed == 0:
        return CheckResult(
            name=name,
            passed=False,
            message="no probes ran — no probed component is active on this install",
        )
    if problems:
        return CheckResult(
            name=name,
            passed=False,
            message=f"{len(problems)} problem(s) across {probed} probes",
            fix_hint="\n".join(problems),
        )
    return CheckResult(
        name=name,
        passed=True,
        message=f"{probed} probes: the canary is refused, the admin key passes",
    )


def verify_live(
    deployment: Deployment,
    active: set[str],
    admin_key: str | None,
    *,
    canary_key: str | None = None,
    app_keys: list[Any] | None = None,
    verify: bool | str = True,
    transport: Any = None,
) -> list[CheckResult]:
    """Run the live checks against the install's public base URL.

    ``app_keys`` (verify_app_keys.app_keys) adds one check per enabled app:
    its own key is refused outside its namespaces and passes inside them.
    """
    import httpx

    from wip_deploy.config_gen.spec_context import _public_base
    from wip_deploy.verify_app_keys import check_app_keys

    base_url = _public_base(deployment)
    # `verify` is the install's own trust anchor (tls_trust.trust_anchor): the
    # probes carry the master key, so they never go out unverified.
    with httpx.Client(
        transport=transport, verify=verify, timeout=10.0, follow_redirects=False
    ) as client:
        return [
            check_key_file_imported(base_url, client),
            check_anonymous_refusal(base_url, active, client, admin_key),
            check_reporting_roles(base_url, admin_key, active, client),
            check_authorization_refusal(base_url, active, canary_key, admin_key, client),
            *check_app_keys(base_url, app_keys or [], admin_key, active, client),
        ]


class RotationNotChecked(Exception):  # noqa: N818 - an outcome, not a fault of the rotation
    """The post-rotation probe could not ask the install over TLS: its
    certificate did not verify against the trust anchor
    (tls_trust.trust_anchor), the anchor file could not be loaded, or no
    attempt got an answer and the last failed in the TLS handshake. The
    rotation itself is done; only the check is missing, and the keys are never
    sent unverified to try again."""


def _in_chain(exc: BaseException, kind: type[BaseException]) -> bool:
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, kind):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _tls_failure(exc: BaseException) -> bool:
    """Whether an httpx error comes from TLS verification: an
    ssl.SSLCertVerificationError somewhere in its cause chain. Any other ssl
    error (a connection torn down mid-handshake while services restart) is
    retried like a failure to connect; the run ends as a TLS failure only when
    no attempt got an answer and the last one met this."""
    import ssl

    return _in_chain(exc, ssl.SSLCertVerificationError)


def check_key_rotation(
    deployment: Deployment,
    new_key: str,
    old_key: str | None,
    *,
    verify: bool | str = True,
    transport: Any = None,
    attempts: int = 30,
    delay_seconds: float = 2.0,
) -> list[str]:
    """Probe the install's public URL after a key rotation; return problems.

    The Registry validates every API key the install knows, so one
    authenticated read against it answers both questions: is the new key
    accepted (retried while restarted services come back), and is the old
    one refused. An empty list means both held.

    RotationNotChecked ("could not ask", not an answer) is raised when the
    trust anchor cannot be loaded, when the certificate does not verify while
    the new key is probed, or when no attempt at the new key got an answer and
    the last failed in the TLS handshake. Once the new key has been refused, a
    certificate failure on the old key's probe is listed as a problem instead:
    the refusal already fails the rotation.
    """
    import ssl
    import time

    import httpx

    from wip_deploy.config_gen.spec_context import _public_base

    url = f"{_public_base(deployment)}/api/registry/namespaces"
    problems: list[str] = []
    try:
        client_cm = httpx.Client(
            transport=transport, verify=verify, timeout=10.0, follow_redirects=False
        )
    except OSError as e:  # ssl.SSLError is one: an anchor file that holds no certificate
        raise RotationNotChecked(f"the install's trust anchor could not be loaded ({e})") from e
    last_error: list[BaseException] = []
    with client_cm as client:

        def status(key: str) -> int | None:
            try:
                return client.get(url, headers={"X-API-Key": key}).status_code
            except httpx.HTTPError as e:
                if _tls_failure(e):
                    raise RotationNotChecked(
                        f"the certificate at {url} did not verify against the "
                        f"install's trust anchor ({e})"
                    ) from e
                last_error[:] = [e]
                return None

        last_answer: int | None = None
        for attempt in range(attempts):
            last_error.clear()
            answer = status(new_key)
            if answer is not None:
                # Kept, not overwritten per attempt: the "not run" test below
                # reads "no attempt got an answer".
                last_answer = answer
            if answer == 200:
                break
            if attempt < attempts - 1:
                time.sleep(delay_seconds)
        if last_answer is None and last_error and _in_chain(last_error[0], ssl.SSLError):
            raise RotationNotChecked(
                f"no attempt at {url} got an answer; the last one failed in the "
                f"TLS handshake ({last_error[0]})"
            ) from last_error[0]
        if last_answer != 200:
            problems.append(
                f"the new key is not accepted at {url} "
                f"(last answer: {last_answer if last_answer is not None else 'no response'})"
            )
        if old_key:
            try:
                old_status = status(old_key)
            except RotationNotChecked as e:
                # An answer already found stays the answer: a refused new key
                # is a failed rotation whatever the old key's probe met.
                if not problems:
                    raise
                problems.append(f"the old key's refusal was not checked: {e}")
                return problems
            if old_status not in (401, 403):
                problems.append(
                    f"the old key is still answered {old_status} at {url} — "
                    "a service may still hold it"
                    if old_status is not None else
                    f"the old key got no response at {url}, so its refusal is unconfirmed"
                )
    return problems


def read_admin_key(install_dir: Path, deployment: Deployment) -> str | None:
    """The install's api-key from its file secret backend, if readable."""
    return _read_secret(install_dir, deployment, "api-key")


def read_canary_key(install_dir: Path, deployment: Deployment) -> str | None:
    """The install's canary key from its file secret backend, if readable."""
    from wip_deploy.config_gen.api_keys import CANARY_KEY

    return _read_secret(install_dir, deployment, CANARY_KEY.secret_name)


def _read_secret(install_dir: Path, deployment: Deployment, name: str) -> str | None:
    try:
        return (_secrets_dir(install_dir, deployment) / name).read_text().strip() or None
    except OSError:
        return None
