"""Deployment spec model — the top-level user-intent object.

The Deployment is constructed internally from CLI flags + preset +
environment. It is validated by Pydantic and passed through config
generators and renderers. It is not a stable user-facing file format.

`wip-deploy show-spec` prints it; every apply records it in the install's
`deployment.deployer-state`, which `redeploy` and the other verbs that act
on an existing install load again (`install` builds it afresh from flags).
There is no file a user writes or loads by hand, and the schema
(`api_version: wip.dev/v1`) has no stability promise.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from wip_deploy.spec._base import WIPModel
from wip_deploy.spec.component import NamespaceAccess, NamespaceSettings

# ────────────────────────────────────────────────────────────────────
# Top-level ids
# ────────────────────────────────────────────────────────────────────


Target = Literal["compose", "k8s", "dev"]

# The container runtime the compose/dev path drives. Recorded with the
# install so every later verb drives the same runtime (see wip_deploy.runtime);
# the k8s target drives the cluster, not a local runtime, and never reads it.
Runtime = Literal["podman", "docker"]

# Security posture, NOT topology: arms the services' production-safety
# guards (WIP_VARIANT=prod refuses to start on known-default secrets).
# Deliberately never derived from target — compose/k8s are routinely
# local-dev shapes; only explicit operator intent may assert prod.
Variant = Literal["dev", "prod"]

# What `spec.log_level` accepts: the five levels `WIP_LOG_LEVEL` names. The seven
# services that call `wip_auth.configure_logging()` read that var.
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class DeploymentMetadata(WIPModel):
    name: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9-]*$")
    created_at: datetime = Field(default_factory=datetime.now)


# ────────────────────────────────────────────────────────────────────
# Modules / apps
# ────────────────────────────────────────────────────────────────────


class ModulesSpec(WIPModel):
    """Optional components to include.

    Core components (registry, def-store, template-store, document-store)
    and required infrastructure (mongodb) are normally always active.
    Valid `optional` values are names of components with
    `category=optional` in their manifest.
    """

    optional: list[str] = Field(default_factory=list)

    @field_validator("optional")
    @classmethod
    def _normalize_and_dedupe(cls, v: list[str]) -> list[str]:
        # Preserve order but remove duplicates.
        seen: set[str] = set()
        out: list[str] = []
        for mod in v:
            if mod not in seen:
                seen.add(mod)
                out.append(mod)
        return out


# The optional module that serves apps attached through the Registry's API.
# Named here, in the spec layer, because the validator, the key and policy
# derivations and the saved-spec migration all decide on it.
APP_EDGE_MODULE = "app-edge"


class AddedNamespace(WIPModel):
    """A namespace the operator gives an app on this install only, beyond
    what its manifest declares (`wip-deploy app-namespace add`). Reserved for
    the app with these settings; the app's key holds `admin` on it."""

    name: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    settings: NamespaceSettings = Field(default_factory=NamespaceSettings)

    @field_validator("name")
    @classmethod
    def not_wip(cls, v: str) -> str:
        if v == "wip":
            raise ValueError("the 'wip' namespace belongs to the platform")
        return v


class AppRef(WIPModel):
    """Reference to an app by name. The app's manifest is resolved from
    `apps/<name>/wip-app.yaml` at discovery time.

    `namespaces` and `namespace_access` are this install's additions to what
    the manifest declares: an operator decision for one install, made with
    `wip-deploy app-namespace`, never written into the shared manifest."""

    name: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9-]*$")
    enabled: bool = True
    # The operator lets this app hold the install's master key. Its manifest's
    # privileged_key only asks for it: the manifest is written by the app's
    # author, so the grant is this install's (`--privileged-app`, `add-app
    # --privileged`), and an app asking without it is refused at validation.
    privileged: bool = False
    namespaces: list[AddedNamespace] = Field(default_factory=list)
    namespace_access: list[NamespaceAccess] = Field(default_factory=list)

    @model_validator(mode="after")
    def each_namespace_once(self) -> AppRef:
        names = [n.name for n in self.namespaces] + [a.namespace for a in self.namespace_access]
        if len(names) != len(set(names)):
            raise ValueError(f"app {self.name!r}: a namespace is added twice: {names}")
        return self


# ────────────────────────────────────────────────────────────────────
# Auth
# ────────────────────────────────────────────────────────────────────


class DexUser(WIPModel):
    """A Dex static user. `groups` becomes the token's groups claim, so a
    user can hold several authorization groups at once.

    `password` says where the user's password comes from. `generated` (the
    default): the deployer generates it on the first apply and keeps it.
    `supplied`: the operator supplies its bcrypt hash (an existing user
    brought over from a hand-written Dex config keeps their password), the
    deployer never generates one, and no plaintext exists."""

    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    username: str = Field(min_length=1)
    groups: list[str] = Field(min_length=1)
    password: Literal["generated", "supplied"] = "generated"

    @model_validator(mode="before")
    @classmethod
    def _single_group_spelling(cls, data: Any) -> Any:
        # Specs saved before users could hold several groups carry a single
        # `group` string; they load as a one-element `groups` list.
        if isinstance(data, dict) and "group" in data:
            if "groups" in data:
                raise ValueError("declare either 'group' or 'groups', not both")
            data = dict(data)
            data["groups"] = [data.pop("group")]
        return data

    @field_validator("groups")
    @classmethod
    def _groups(cls, groups: list[str]) -> list[str]:
        out: list[str] = []
        for group in groups:
            if not group.strip():
                raise ValueError("group names must be non-empty")
            if group not in out:
                out.append(group)
        return out


def email_key(email: str) -> str:
    """The form two users' emails are compared in: in lower case."""
    return email.lower()


def username_key(username: str) -> str:
    """The form two usernames are compared in: in lower case. A username
    names a secret file, and on a file system that ignores case (macOS) two
    spellings are one file."""
    return username.lower()


def _default_dex_users() -> list[DexUser]:
    return [
        DexUser(email="admin@wip.local", username="admin", groups=[ADMIN_GROUP]),
        DexUser(email="editor@wip.local", username="editor", groups=["wip-editors"]),
        DexUser(email="viewer@wip.local", username="viewer", groups=["wip-viewers"]),
    ]


# The deployer adds a key of this name to every install (the canary, see
# config_gen/api_keys.py), so a spec may not declare one itself.
CANARY_KEY_NAME = "wip-canary"
APP_EDGE_KEY_NAME = "wip-app-edge"
# Every key the deployer provisions itself. A spec key may take none of these
# names: the key file would name a key twice, and the Registry refuses the
# whole file, importing none of it.
SYSTEM_KEY_NAMES = (CANARY_KEY_NAME, APP_EDGE_KEY_NAME)
# The name every service gives the install's master key
# (WIP_AUTH_LEGACY_API_KEY; wip_auth.config). A key-file key of this name
# would replace the master key's record, so no spec key may take it.
MASTER_KEY_NAME = "legacy"


class SpecAPIKey(WIPModel):
    """A declaratively provisioned API key (agents, external tools).

    Rendered into the install's key file, which only the Registry reads
    (WIP_REGISTRY_KEY_FILE): the plaintext lives in the install's secret
    backend under `<name>-api-key` (generated on first apply, stable
    thereafter). The Registry imports the key, its scope (`namespaces`) and
    its `grants` into its own records, and every service asks the Registry
    for the key's permissions. Because the file is re-imported, a
    spec-declared key and the grants it declares come back after a Mongo
    rebuild, unlike a runtime key created via POST /api-keys (whose
    plaintext is server-generated and unrecoverable once the api_keys
    collection is rebuilt). A key that declares no `grants` comes back
    without access: its grants were made through the API and go with the
    database, unless a system backup restores them.
    """

    name: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9-]*$")
    namespaces: list[str] = Field(min_length=1)
    """The namespaces the key may act in. With `grants` declared it reads each
    of them; without, it holds only what the API grants it."""
    grants: dict[str, Literal["read", "write", "admin"]] | None = None
    """Grants per namespace, within `namespaces`. Declared (`{}` included),
    the key file owns the key's grants: read on each of `namespaces`, these
    at their level, and the API can neither change them nor add others.
    None (not declared) leaves the key's grants to the API: the file grants
    nothing, and the Registry keeps what the API sets."""
    owner: str = "system"
    groups: list[str] = Field(default_factory=list)
    """Authorization groups. Never wip-admins or wip-services: a key in
    either acts on every namespace and is never scoped, and a spec key always
    carries `namespaces`. The Registry refuses a key file holding such a key."""

    @property
    def secret_name(self) -> str:
        return f"{self.name}-api-key"

    @field_validator("groups")
    @classmethod
    def _no_privileged_group(cls, groups: list[str]) -> list[str]:
        held = sorted(set(groups) & set(RESERVED_GROUPS))
        if held:
            raise ValueError(
                f"groups {held}: a key in wip-admins or wip-services acts on "
                "every namespace and is never scoped, and a spec key always "
                "carries `namespaces`; drop the group and give the key grants"
            )
        return groups

    @model_validator(mode="after")
    def grants_within_namespaces(self) -> SpecAPIKey:
        outside = sorted(set(self.grants or {}) - set(self.namespaces))
        if outside:
            raise ValueError(
                f"api key {self.name!r}: grants on namespaces outside its "
                f"read scope: {outside} (add them to `namespaces` too)"
            )
        return self


# Groups that bypass namespace authorization. Only local Dex users and API
# keys ever hold them: a login federated through a connector can neither
# bring them from its identity provider nor be mapped to them. The same set
# as wip_auth.groups.PRIVILEGED_GROUPS, copied because wip-deploy does not
# depend on wip-auth; a deployer test pins the two together. Code that means
# the admin group names ADMIN_GROUP rather than spelling it.
ADMIN_GROUP = "wip-admins"
SERVICES_GROUP = "wip-services"
RESERVED_GROUPS = (ADMIN_GROUP, SERVICES_GROUP)

# Dex's static-password connector. Its users are the install's local users.
LOCAL_CONNECTOR_ID = "local"

# Config keys the deployer owns on every connector: the redirect URI is
# derived from the issuer, and the secret comes from the secret backend.
_DERIVED_CONNECTOR_KEYS = ("redirectURI",)


def _check_group_name(group: str) -> str:
    if not group or not all(ch.isalnum() or ch in "._-" for ch in group):
        raise ValueError(f"group {group!r}: use letters, digits, '.', '_' or '-'")
    return group


class DexConnector(WIPModel):
    """An external identity provider Dex federates logins from.

    `type` and `config` are Dex's own connector schema
    (https://dexidp.io/docs/connectors/), passed through as declared,
    except for what the deployer owns: `redirectURI` is derived from the
    issuer (`<issuer>/callback`), and the secret lives in the install's
    secret backend under `secret_name`, supplied by the operator and
    written into `config[secret_key]` at render time. It is never
    generated: a made-up client secret would only fail at the provider.
    """

    id: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    # Dex type names: oidc, github, atlassian-crowd, mockCallback, …
    type: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9-]*$")
    name: str = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=dict)
    secret_key: str | None = "clientSecret"
    """The config key Dex reads the secret from (`clientSecret` for OAuth
    and OIDC connectors, `bindPW` for LDAP); None for a connector that
    takes no secret."""

    @property
    def secret_name(self) -> str:
        return f"dex-connector-{self.id}"

    @model_validator(mode="after")
    def deployer_owned_keys(self) -> DexConnector:
        if self.id == LOCAL_CONNECTOR_ID:
            raise ValueError(
                f"connector id {LOCAL_CONNECTOR_ID!r} is Dex's local-user "
                "connector; choose another id"
            )
        owned = [k for k in (*_DERIVED_CONNECTOR_KEYS, self.secret_key) if k and k in self.config]
        if owned:
            raise ValueError(
                f"connector {self.id!r}: config may not set {owned} — the "
                "redirect URI is derived from the issuer and the secret "
                f"comes from the secret backend ({self.secret_name})"
            )
        return self


class GroupMapping(WIPModel):
    """Grants a WIP group to users who log in through a connector.

    Matches the token's email exactly or by domain. Local users get their
    group from their own declaration, so mappings never apply to them.
    """

    email: str | None = Field(default=None, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    email_domain: str | None = Field(default=None, pattern=r"^[^@\s]+\.[^@\s]+$")
    group: str

    @field_validator("group")
    @classmethod
    def _group(cls, group: str) -> str:
        _check_group_name(group)
        if group in RESERVED_GROUPS:
            raise ValueError(
                f"group {group!r} is reserved for local users: a federated "
                "login is never mapped to it"
            )
        return group

    @model_validator(mode="after")
    def one_matcher(self) -> GroupMapping:
        if (self.email is None) == (self.email_domain is None):
            raise ValueError("a group mapping matches exactly one of email or email_domain")
        return self


class AuthSpec(WIPModel):
    mode: Literal["oidc", "api-key-only", "hybrid"]
    gateway: bool
    """If True, the auth-gateway component sits in the request path for
    auth-required routes. Implementation differs per target but the
    guarantee is the same (Theme 7)."""
    users: list[DexUser] = Field(default_factory=_default_dex_users)
    session_ttl: str = "15m"
    api_keys: list[SpecAPIKey] = Field(default_factory=list)
    """Declaratively provisioned config-file API keys — see SpecAPIKey."""
    connectors: list[DexConnector] = Field(default_factory=list)
    """External identity providers Dex federates logins from."""
    group_mappings: list[GroupMapping] = Field(default_factory=list)
    """WIP groups granted to federated users, by email or email domain."""

    @model_validator(mode="after")
    def federation_shape(self) -> AuthSpec:
        ids = [c.id for c in self.connectors]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate connector ids: {dupes}")
        if self.connectors and self.mode == "api-key-only":
            raise ValueError(
                "auth.connectors requires auth.mode ∈ {oidc, hybrid}: Dex is "
                "not running in api-key-only"
            )
        if self.group_mappings and not self.connectors:
            raise ValueError(
                "auth.group_mappings apply to federated logins only; declare a "
                "connector first"
            )
        return self

    @model_validator(mode="after")
    def users_unique(self) -> AuthSpec:
        """One Dex user per username and per email, both compared without
        case. A username names the user's password secret and Dex user id,
        and Dex identifies static users by email."""
        names = [username_key(u.username) for u in self.users]
        dupes = sorted({u.username for u in self.users if names.count(username_key(u.username)) > 1})
        if dupes:
            raise ValueError(f"duplicate usernames (compared without case): {dupes}")
        emails = [email_key(u.email) for u in self.users]
        dupes = sorted({u.email for u in self.users if emails.count(email_key(u.email)) > 1})
        if dupes:
            raise ValueError(f"duplicate emails (compared without case): {dupes}")
        return self

    @model_validator(mode="after")
    def api_key_names_unique(self) -> AuthSpec:
        names = [k.name for k in self.api_keys]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate api key names: {dupes}")
        reserved = sorted(set(names) & set(SYSTEM_KEY_NAMES))
        if reserved:
            raise ValueError(
                f"api key name(s) {reserved} reserved: the deployer provisions "
                "a key of that name itself"
            )
        if MASTER_KEY_NAME in names:
            raise ValueError(
                f"api key name {MASTER_KEY_NAME!r} reserved: it is the master "
                "key's name, which a key of the key file would replace"
            )
        return self

    @model_validator(mode="after")
    def gateway_requires_oidc(self) -> AuthSpec:
        if self.gateway and self.mode == "api-key-only":
            raise ValueError(
                "auth.gateway=True requires auth.mode ∈ {oidc, hybrid}; "
                "got api-key-only — the gateway authenticates Dex sessions, "
                "and api-key-only runs no Dex. Pass --no-auth-gateway, or "
                "--auth-mode oidc|hybrid."
            )
        return self

    @model_validator(mode="after")
    def users_required_for_oidc(self) -> AuthSpec:
        if self.mode in ("oidc", "hybrid") and not self.users:
            raise ValueError(
                f"auth.mode={self.mode} requires at least one Dex user"
            )
        return self


# ────────────────────────────────────────────────────────────────────
# Network
# ────────────────────────────────────────────────────────────────────


TLSMode = Literal["internal", "letsencrypt", "external", "self-signed"]
# Every app, deployer or attached, is served at the root of its own origin,
# https://<label>.<hostname>[:port], with a session of its own handed over by
# the gateway (auth_gateway/app_origins.py), so an app can neither receive
# nor use the visitor's session anywhere else.


def app_origins_problem(hostname: str) -> str | None:
    """Why app origins cannot work under `hostname`, or None when they can.

    An app origin's session is renewed in a frame on the app's origin that
    calls WIP's origin, and the browser sends WIP's SameSite=Lax session
    cookie only when the two are the same site (registrable domain). A
    hostname without a dot (`localhost`) or an IP address has no registrable
    part of its own: `aa.localhost` is then another site than `localhost`,
    the cookie stays home, and every renewal reads as a logout.
    """
    import ipaddress

    host = hostname.strip().rstrip(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
        return (
            f"hostname {hostname!r} is an IP address: app origins need a name with a "
            "dot, such as wip.localhost (every *.localhost resolves to this machine)"
        )
    except ValueError:
        pass
    if "." not in host:
        return (
            f"hostname {hostname!r} has no dot, so <app>.{host} and {host} are different "
            "sites and the app session cannot be renewed; use a name with a dot, such as "
            "wip.localhost (every *.localhost resolves to this machine)"
        )
    return None


class NetworkSpec(WIPModel):
    hostname: str = Field(min_length=1)
    tls: TLSMode = "internal"
    https_port: int = Field(default=8443, ge=1, le=65535)

    @model_validator(mode="after")
    def letsencrypt_requires_public_hostname(self) -> NetworkSpec:
        if self.tls == "letsencrypt":
            h = self.hostname.lower().rstrip(".")
            if (
                h in ("localhost", "127.0.0.1", "::1")
                or h.endswith((".local", ".localhost"))
            ):
                raise ValueError(
                    f"tls=letsencrypt requires a public hostname; "
                    f"got {self.hostname!r}"
                )
        return self


# ────────────────────────────────────────────────────────────────────
# Images
# ────────────────────────────────────────────────────────────────────


class ImagesSpec(WIPModel):
    """How component images are sourced.

    `registry=None` means build-from-source where a `build_context` is
    declared in the component manifest, and pull-by-name otherwise. Set
    a registry to pull all images by `{registry}/{name}:{tag}`.

    Tag resolution (CASE-438) is centralized in
    `config_gen.images.image_ref`. Precedence for WIP-built (short-name)
    images: `tag_overrides[name]` > an app's manifest pin > `tag` (when
    set, it beats a component's manifest pin) > a component's manifest pin
    (`spec.image.tag`) > `latest`. `tag=None` means "no deployment-wide tag
    specified" — manifest pins apply. Fully-qualified images (mongo, postgres, dex…) ignore `tag`
    (their pins are upstream version numbers, not WIP release tags) but
    honor an explicit `tag_overrides` entry.
    """

    registry: str | None = None
    tag: str | None = None
    tag_overrides: dict[str, str] = Field(default_factory=dict)
    pull_policy: Literal["always", "if-not-present"] = "if-not-present"

    @field_validator("registry")
    @classmethod
    def _registry_is_an_image_prefix(cls, value: str | None) -> str | None:
        # Images are `{registry}/{name}:{tag}`. A URL scheme or a trailing
        # slash makes that an invalid image reference, which would only
        # surface as every pod failing to pull. A port is not a scheme:
        # `localhost:5000/x` is a valid prefix.
        if value is None:
            return None
        # The suggestion must be a value this validator accepts: spaces go
        # first (so a slash before a space is still trailing once the space
        # is gone), then every scheme, then the trailing slashes.
        cleaned = "".join(value.split())
        while "://" in cleaned:
            cleaned = cleaned.split("://", 1)[1]
        cleaned = cleaned.rstrip("/")
        if cleaned != value:
            problem = (
                f"registry {value!r} is not an image prefix — images are "
                f"<registry>/<name>:<tag>, so no URL scheme, trailing slash or "
                f"spaces"
            )
            if not cleaned:
                raise ValueError(f"{problem}, and nothing is left without them")
            raise ValueError(f"{problem}: use {cleaned!r}")
        if not cleaned:
            raise ValueError("registry must not be empty; omit it to build or pull by name")
        return value


# ────────────────────────────────────────────────────────────────────
# Platform (per-target)
# ────────────────────────────────────────────────────────────────────


class ComposePlatform(WIPModel):
    """The compose target's recorded block — read by no renderer.

    Storage renders as named volumes (`<install>_wip-<component>-<storage>`) in
    the container engine's volume path, and nothing consumes either field here;
    there is no `--platform-variant` flag at all. `data_dir` stays required
    because every saved compose spec already carries it and these models forbid
    unknown keys, so removing the field would make an existing install's state
    unreadable. The CLI refuses an explicit `--data-dir` rather than accept a
    path that reaches nothing.
    """

    data_dir: Path
    platform_variant: Literal["default", "pi4", "windows"] = "default"


class K8sClusterRanges(WIPModel):
    """The cluster's own address ranges, which the deployer cannot discover
    without cluster access. The app edge reaches attached apps anywhere
    (`ipBlock` 0.0.0.0/0 and ::/0); these ranges are excepted from that, so it
    cannot reach the cluster's control plane, kubelets, or pod and Service
    addresses through it. Attached apps in other namespaces stay reachable
    through the edge's namespace rule.

    `nodes` are the cluster's OWN node addresses (e.g. 192.168.1.20/32), never
    a LAN it shares with other machines: the edge's blocklist also refuses an
    upstream inside them, which would refuse an app another cluster on the
    same LAN serves through a NodePort.
    """

    pods: list[str] = Field(default_factory=list)
    services: list[str] = Field(default_factory=list)
    nodes: list[str] = Field(default_factory=list)

    @field_validator("pods", "services", "nodes")
    @classmethod
    def _networks(cls, v: list[str]) -> list[str]:
        import ipaddress

        out = []
        for cidr in v:
            try:
                net = ipaddress.ip_network(cidr, strict=True)
            except ValueError as e:
                raise ValueError(f"{cidr!r} is not a network address with a prefix length: {e}") from e
            # The edge and the Registry compare an address in its IPv4 form,
            # so an IPv4-mapped IPv6 range would never match anything.
            mapped = getattr(net.network_address, "ipv4_mapped", None)
            if mapped is not None:
                hint = f" (write {mapped}/{net.prefixlen - 96})" if net.prefixlen >= 96 else ""
                raise ValueError(f"{cidr!r} is an IPv4-mapped IPv6 range; give it as IPv4{hint}")
            out.append(str(net))
        return out

    def all(self) -> list[str]:
        return [*self.pods, *self.services, *self.nodes]


class K8sCluster(WIPModel):
    """The cluster an install lives on, recorded when it is installed or
    pinned. Every kubectl call runs with this kubeconfig and context, never
    the shell's, and a verb first checks that the context still reaches the
    same cluster.

    The cluster is identified by the UID of its `kube-system` namespace,
    which is created with the cluster and never changes. A server URL cannot
    tell clusters apart: local clusters (kind, k3d, minikube, MicroK8s) and
    tunnels all serve on 127.0.0.1, and a rebuilt cluster comes back on the
    same address.
    """

    # KUBECONFIG as resolved when recorded: one path, or several joined with
    # the OS path separator, exactly as kubectl reads the variable.
    kubeconfig: str = Field(min_length=1)
    context: str = Field(min_length=1)
    cluster_uid: str = Field(min_length=1)


class K8sPlatform(WIPModel):
    # A new install gets build.py's DEFAULT_* values, not the storage and
    # ingress defaults here. A spec saved by v2.1.0 has no ingress_controller
    # and ran on nginx, so that default must stay nginx; the other two are
    # always saved and only keep it company.
    namespace: str = Field(default="wip", pattern=r"^[a-z][a-z0-9-]*$")
    storage_class: str = "rook-ceph-block"
    ingress_class: str = "nginx"
    # The ingress controller in front of the install. It only terminates TLS
    # for the hostname and hands every request to wip-caddy, the public
    # Caddy compose runs too: all routing, forward_auth and header stripping
    # live there. The flavour picks the few annotations the one Ingress
    # carries (body size, timeouts, buffering, HTTPS only).
    ingress_controller: Literal["nginx", "traefik"] = "nginx"
    # The namespace the controller's pods run in, for the NetworkPolicy that
    # lets them reach wip-caddy. None: the flavour's usual one ("ingress",
    # MicroK8s's nginx addon; "kube-system", k3s's Traefik).
    ingress_namespace: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]*$")
    tls_secret_name: str = "wip-tls"
    # The cluster's own pod, Service and node ranges (K8sClusterRanges). Empty:
    # the app edge can reach the cluster's control plane, and the CLI warns.
    cluster_ranges: K8sClusterRanges = Field(default_factory=K8sClusterRanges)

    def controller_namespace(self) -> str:
        if self.ingress_namespace:
            return self.ingress_namespace
        return {"nginx": "ingress", "traefik": "kube-system"}[self.ingress_controller]
    # ndots written into every pod's /etc/resolv.conf. kubelet's default is 5,
    # which means any name with fewer than 5 dots is tried against the three
    # search domains BEFORE being tried as written. Inter-service URLs are
    # rendered as `wip-<name>.<ns>.svc.cluster.local` — four dots — so the
    # default costs three NXDOMAIN round trips (x2, since glibc queries A and
    # AAAA in parallel) before the real lookup, i.e. 8 queries where 2 suffice.
    # At 1, a name that already carries a dot is tried as written first, and
    # bare shortnames still resolve through the search list. Set to None to
    # emit no dnsConfig at all and inherit whatever kubelet defaults to.
    pod_dns_ndots: int | None = 1
    # The cluster this install lives on (K8sCluster). None: an install made
    # before the record existed; it refuses every verb that changes the
    # cluster until `redeploy --kube-context` pins it.
    kube: K8sCluster | None = None


class DevPlatform(WIPModel):
    # Only "simple" exists. A Tilt-based dev loop was planned and never built;
    # the option is removed rather than left as a default that no renderer honours.
    mode: Literal["simple"] = "simple"
    source_mount: bool = True
    # CLI-provided map of app_name → local build-context path for
    # hot-reload dev. Apps not in this dict, AND not in
    # apps_from_registry, trip the CASE-355 loud-fail at render
    # time. Populated from `--app-source NAME=PATH` (repeatable).
    # CASE-55: lets app developers iterate against a full WIP stack
    # without a push → rebuild → redeploy round-trip.
    app_sources: dict[str, Path] = Field(default_factory=dict)
    # CLI-provided list of app names that should use the registry image
    # in dev mode despite no local source. The explicit opt-in for the
    # mixed-mode use case CASE-355 P2 named: most apps from local source,
    # one or two from the registry image (e.g., a stable app you don't
    # iterate on this session). Populated from `--app-from-registry NAME`
    # (repeatable). Without this, dev installs fail loud on missing
    # source rather than silently shipping a cached/registry copy.
    apps_from_registry: list[str] = Field(default_factory=list)


class PlatformSpec(WIPModel):
    """Discriminated by DeploymentSpec.target; only the matching block is
    consulted. DeploymentSpec validates that the required block is set."""

    compose: ComposePlatform | None = None
    k8s: K8sPlatform | None = None
    dev: DevPlatform | None = None


# ────────────────────────────────────────────────────────────────────
# Secrets
# ────────────────────────────────────────────────────────────────────


class SecretsSpec(WIPModel):
    """How secrets are resolved. The spec never carries secret values.

    - `file`: generate on first install, persist to a directory — the
      only backend implemented
    - `k8s-secret`, `sops`: reserved names; every render/install refuses
      them (`_ensure_secrets_via_spec`)
    """

    backend: Literal["file", "k8s-secret", "sops"]
    location: str | None = None


# ────────────────────────────────────────────────────────────────────
# Apply
# ────────────────────────────────────────────────────────────────────


class ApplySpec(WIPModel):
    """Controls what happens after the platform has been told to bring
    the deployment up.

    `wait=True` (default) polls for every component's healthcheck to
    succeed (and for platform-level readiness) before returning; a wait
    that runs out fails the apply. `install --no-wait` skips the wait for
    that one run and is never saved. `install --wait-timeout N` sets
    `timeout_seconds`, which is saved: it is the install's own pace, used by
    every later apply. It also bounds each post-install hook and each Garage
    provisioning call, every one from its own start, so an apply can run
    longer than `timeout_seconds` in all."""

    wait: bool = True
    timeout_seconds: int = Field(default=300, ge=1)


# ────────────────────────────────────────────────────────────────────
# Deployment (top)
# ────────────────────────────────────────────────────────────────────


class DeploymentSpec(WIPModel):
    target: Target
    # The container runtime the compose/dev path drives (see wip_deploy.runtime).
    # Defaults to podman: an install saved before the field existed was made
    # with podman, the only runtime then.
    runtime: Runtime = "podman"
    variant: Variant = "dev"
    # The level the backend services log at, rendered as WIP_LOG_LEVEL for the
    # seven services that call `wip_auth.configure_logging()`. None leaves the
    # var unset, so each service keeps its own default (INFO; DEBUG where a
    # debug setting is on).
    log_level: LogLevel | None = None
    modules: ModulesSpec = Field(default_factory=ModulesSpec)
    apps: list[AppRef] = Field(default_factory=list)
    auth: AuthSpec
    network: NetworkSpec
    images: ImagesSpec = Field(default_factory=ImagesSpec)
    platform: PlatformSpec
    secrets: SecretsSpec
    apply: ApplySpec = Field(default_factory=ApplySpec)

    @model_validator(mode="after")
    def platform_block_matches_target(self) -> DeploymentSpec:
        block = getattr(self.platform, self.target)
        if block is None:
            raise ValueError(
                f"target={self.target!r} requires platform.{self.target} "
                f"to be set"
            )
        return self

    @model_validator(mode="after")
    def unique_app_names(self) -> DeploymentSpec:
        names = [a.name for a in self.apps]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate app names in deployment: {names}")
        return self

    @model_validator(mode="after")
    def secrets_backend_matches_target(self) -> DeploymentSpec:
        # k8s-secret backend only makes sense with k8s target.
        if self.secrets.backend == "k8s-secret" and self.target != "k8s":
            raise ValueError(
                f"secrets.backend='k8s-secret' requires target='k8s'; "
                f"got target={self.target!r}"
            )
        return self

    @model_validator(mode="after")
    def self_signed_requires_k8s(self) -> DeploymentSpec:
        # Auto-generated self-signed certs are k8s-only. Compose's
        # `internal` mode already gives Caddy-managed self-signed; dev
        # uses `internal` for the same reason. Only k8s needs an
        # external cert source, hence the new mode.
        if self.network.tls == "self-signed" and self.target != "k8s":
            raise ValueError(
                f"tls='self-signed' requires target='k8s' (compose/dev "
                f"use tls='internal' for Caddy-managed self-signed certs); "
                f"got target={self.target!r}"
            )
        return self

    @model_validator(mode="after")
    def external_tls_requires_k8s(self) -> DeploymentSpec:
        # On k8s the ingress controller terminates TLS and wip-caddy speaks
        # plain HTTP behind it. Compose and dev have no such front: wip-caddy
        # is the public listener, and `tls off` (what this mode rendered
        # there) is not a directive Caddy 2 accepts, so wip-caddy never
        # started. Serving plain HTTP behind someone else's TLS proxy would be
        # a feature of its own, with its own forwarded-header trust.
        if self.network.tls == "external" and self.target != "k8s":
            raise ValueError(
                f"tls='external' requires target='k8s' (compose/dev terminate "
                f"TLS in wip-caddy: use tls='internal' or tls='letsencrypt'); "
                f"got target={self.target!r}"
            )
        return self

    @model_validator(mode="after")
    def apps_need_a_dotted_hostname(self) -> DeploymentSpec:
        # Every app is served on its own origin under the hostname, so an
        # install that serves apps (its own, or attached ones through the
        # app edge) needs a hostname app origins work under.
        serves_apps = any(a.enabled for a in self.apps) or "app-edge" in self.modules.optional
        problem = app_origins_problem(self.network.hostname) if serves_apps else None
        if problem:
            raise ValueError(f"apps are served on origins of their own: {problem}")
        return self


class Deployment(WIPModel):
    api_version: Literal["wip.dev/v1"] = "wip.dev/v1"
    kind: Literal["Deployment"] = "Deployment"
    metadata: DeploymentMetadata
    spec: DeploymentSpec
