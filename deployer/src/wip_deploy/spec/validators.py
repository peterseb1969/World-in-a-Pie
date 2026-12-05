"""Cross-cutting validators that span Deployment + Components + Apps.

Pydantic model validators on `Deployment` and `Component` handle
constraints visible from a single model. The validators here need to see
the Deployment together with the discovered Component / App manifests —
they run after discovery, not on model construction.

Each validator raises `ValidationError` on failure. The `validate_all`
helper collects errors for a single report pass.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

from wip_deploy.spec.activation import is_component_active
from wip_deploy.spec.app import App
from wip_deploy.spec.component import Component
from wip_deploy.spec.deployment import APP_EDGE_MODULE, AppRef, Deployment

# ────────────────────────────────────────────────────────────────────


class ValidationError(Exception):
    """One cross-cutting validation failure."""


@dataclass
class ValidationReport:
    errors: list[ValidationError] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def raise_if_errors(self) -> None:
        if self.errors:
            joined = "\n  - ".join(str(e) for e in self.errors)
            raise ValidationError(f"validation failed:\n  - {joined}")


# ────────────────────────────────────────────────────────────────────
# Individual validators (each returns list[ValidationError])
# ────────────────────────────────────────────────────────────────────


def _validate_modules_exist(
    deployment: Deployment, components: list[Component]
) -> list[ValidationError]:
    """Every name in modules.optional must correspond to an optional
    Component manifest on disk."""
    known_optional = {
        c.metadata.name for c in components if c.metadata.category == "optional"
    }
    errs: list[ValidationError] = []
    for mod in deployment.spec.modules.optional:
        if mod not in known_optional:
            errs.append(
                ValidationError(
                    f"modules.optional references unknown component {mod!r} "
                    f"(known optional components: {sorted(known_optional)})"
                )
            )
    return errs


def _validate_app_edge_prerequisites(deployment: Deployment) -> list[ValidationError]:
    """The app edge needs the auth gateway (it runs forward_auth per
    attachment). As an optional module its activation is its name in modules.optional alone, so the
    requirement is enforced here, loudly, rather than by silently not
    rendering a module the operator asked for."""
    spec = deployment.spec
    if APP_EDGE_MODULE not in spec.modules.optional:
        return []
    if spec.auth.gateway:
        return []
    return [ValidationError(
        f"module {APP_EDGE_MODULE!r} needs the auth gateway (auth.gateway is off); "
        f"remove it (`wip-deploy remove-module {APP_EDGE_MODULE}`, or "
        f"`--remove {APP_EDGE_MODULE}` on install) or turn the gateway on"
    )]


def _validate_apps_exist(
    deployment: Deployment, apps: list[App]
) -> list[ValidationError]:
    """Every entry in deployment.spec.apps must have a manifest on disk."""
    known_apps = {a.metadata.name for a in apps}
    errs: list[ValidationError] = []
    for ref in deployment.spec.apps:
        if ref.name not in known_apps:
            errs.append(
                ValidationError(
                    f"spec.apps references unknown app {ref.name!r} "
                    f"(known apps: {sorted(known_apps)})"
                )
            )
    return errs


def _validate_oidc_clients_require_oidc(
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
) -> list[ValidationError]:
    """Any ACTIVE component or enabled app with an oidc_client requires
    OIDC auth. Inactive components are ignored (they don't contribute to
    this deployment)."""
    if deployment.spec.auth.mode in ("oidc", "hybrid"):
        return []

    errs: list[ValidationError] = []
    for comp in components:
        if not is_component_active(comp, deployment):
            continue
        if comp.spec.oidc_client is not None:
            errs.append(
                ValidationError(
                    f"component {comp.metadata.name!r} declares an oidc_client "
                    f"but auth.mode={deployment.spec.auth.mode!r}"
                )
            )

    enabled_apps = {ref.name for ref in deployment.spec.apps if ref.enabled}
    for app in apps:
        if app.metadata.name in enabled_apps and app.spec.oidc_client is not None:
            errs.append(
                ValidationError(
                    f"app {app.metadata.name!r} declares an oidc_client "
                    f"but auth.mode={deployment.spec.auth.mode!r}"
                )
            )
    return errs


def _validate_depends_on_resolvable(
    components: list[Component], apps: list[App]
) -> list[ValidationError]:
    """Every name in a component/app's depends_on must name a real component
    or app."""
    all_names = {c.metadata.name for c in components} | {a.metadata.name for a in apps}
    errs: list[ValidationError] = []
    for comp in components:
        for dep in comp.spec.depends_on:
            if dep not in all_names:
                errs.append(
                    ValidationError(
                        f"component {comp.metadata.name!r} depends_on unknown "
                        f"component {dep!r}"
                    )
                )
    for app in apps:
        for dep in app.spec.depends_on:
            if dep not in all_names:
                errs.append(
                    ValidationError(
                        f"app {app.metadata.name!r} depends_on unknown "
                        f"component {dep!r}"
                    )
                )
    return errs


def _validate_env_from_component_resolvable(
    components: list[Component], apps: list[App]
) -> list[ValidationError]:
    """Every from_component* reference must name a discovered component."""
    all_names = {c.metadata.name for c in components} | {a.metadata.name for a in apps}
    errs: list[ValidationError] = []
    owners: list[Component | App] = [*components, *apps]
    for owner in owners:
        for env_var in [*owner.spec.env.required, *owner.spec.env.optional]:
            for ref in (
                env_var.source.from_component,
                env_var.source.from_component_host,
                env_var.source.from_component_port,
            ):
                if ref is not None and ref not in all_names:
                    errs.append(
                        ValidationError(
                            f"{owner.metadata.name!r} env {env_var.name!r} "
                            f"references unknown component {ref!r}"
                        )
                    )
    return errs


def _spec_context_paths() -> set[str]:
    """Every dotted path `from_spec` can name: the string leaves of SpecContext."""
    import dataclasses
    import typing

    from wip_deploy.config_gen import spec_context

    paths: set[str] = set()

    def walk(cls: type, prefix: str) -> None:
        hints = typing.get_type_hints(cls, vars(spec_context))
        for f in dataclasses.fields(cls):
            hint = hints[f.name]
            path = f"{prefix}{f.name}"
            if isinstance(hint, type) and dataclasses.is_dataclass(hint):
                walk(hint, f"{path}.")
            else:
                paths.add(path)

    walk(spec_context.SpecContext, "")
    return paths


def _validate_from_spec_paths(
    deployment: Deployment, components: list[Component], apps: list[App]
) -> list[ValidationError]:
    """Every `from_spec` of an active component or enabled app names a value
    the spec context provides. Left to the render, an unknown path raised
    KeyError there, a traceback. An owner this install does not render is not
    judged: its manifest may target another deployer's spec context."""
    known = _spec_context_paths()
    enabled = {r.name for r in deployment.spec.apps if r.enabled}
    owners: list[Component | App] = [
        *(c for c in components if is_component_active(c, deployment)),
        *(a for a in apps if a.metadata.name in enabled),
    ]
    return [
        ValidationError(
            f"{owner.metadata.name!r} env {env_var.name!r} reads from_spec "
            f"{env_var.source.from_spec!r}, which the spec context does not provide"
        )
        for owner in owners
        for env_var in (*owner.spec.env.required, *owner.spec.env.optional)
        if env_var.source.from_spec is not None and env_var.source.from_spec not in known
    ]


def _validate_required_env_targets_active(
    deployment: Deployment, components: list[Component], apps: list[App]
) -> list[ValidationError]:
    """A REQUIRED env var of an active owner must reference an active
    component or enabled app: the design assigns this to validation, and left
    to env resolution it surfaced as a traceback (an optional var whose
    target is inactive is simply left unset)."""
    enabled = {r.name for r in deployment.spec.apps if r.enabled}
    active = {c.metadata.name for c in components if is_component_active(c, deployment)} | enabled
    owners: list[Component | App] = [
        *(c for c in components if is_component_active(c, deployment)),
        *(a for a in apps if a.metadata.name in enabled),
    ]
    errs: list[ValidationError] = []
    for owner in owners:
        for env_var in owner.spec.env.required:
            src = env_var.source
            for ref in (src.from_component, src.from_component_host, src.from_component_port):
                if ref is not None and ref not in active:
                    errs.append(ValidationError(
                        f"{owner.metadata.name!r} requires env {env_var.name!r} from "
                        f"{ref!r}, which this install does not run; enable it, or make "
                        "the var optional"
                    ))
    return errs


def _validate_oidc_client_ids_unique(
    components: list[Component], apps: list[App], deployment: Deployment
) -> list[ValidationError]:
    """Dex static client IDs must be unique across all active components/apps."""
    enabled_apps = {ref.name for ref in deployment.spec.apps if ref.enabled}

    client_ids: dict[str, str] = {}  # client_id -> owner_name
    errs: list[ValidationError] = []

    for comp in components:
        if not is_component_active(comp, deployment):
            continue
        if comp.spec.oidc_client is None:
            continue
        cid = comp.spec.oidc_client.client_id
        if cid in client_ids:
            errs.append(
                ValidationError(
                    f"duplicate OIDC client_id {cid!r} "
                    f"(claimed by {client_ids[cid]!r} and {comp.metadata.name!r})"
                )
            )
        else:
            client_ids[cid] = comp.metadata.name

    for app in apps:
        if app.metadata.name not in enabled_apps:
            continue
        if app.spec.oidc_client is None:
            continue
        cid = app.spec.oidc_client.client_id
        if cid in client_ids:
            errs.append(
                ValidationError(
                    f"duplicate OIDC client_id {cid!r} "
                    f"(claimed by {client_ids[cid]!r} and app {app.metadata.name!r})"
                )
            )
        else:
            client_ids[cid] = app.metadata.name

    return errs


def _validate_app_labels_unique(deployment: Deployment, apps: list[App]) -> list[ValidationError]:
    """Each enabled app's label names its origin, <label>.<hostname>: two
    apps cannot share one."""
    enabled = {ref.name for ref in deployment.spec.apps if ref.enabled}
    owners: dict[str, str] = {}
    errs: list[ValidationError] = []
    for app in apps:
        if app.metadata.name not in enabled:
            continue
        label = app.app_metadata.label
        if label in owners:
            errs.append(ValidationError(
                f"apps {owners[label]!r} and {app.metadata.name!r} both have label {label!r}; "
                f"each app is served on its own origin, {label}.<hostname>"
            ))
        else:
            owners[label] = app.metadata.name
    return errs


# Names the renderers give a service of their own, outside the component
# list: the public Caddy (compose service `caddy`, k8s `services/caddy.yaml`).
RESERVED_SERVICE_NAMES = frozenset({"caddy"})


def _validate_app_names_free(
    deployment: Deployment, components: list[Component], apps: list[App],
) -> list[ValidationError]:
    """An enabled app's name is its service's name on every target (the
    compose service key, the k8s Service and its file), so it cannot be a
    component's or the front door's: the renderer would silently replace
    one with the other."""
    enabled = {ref.name for ref in deployment.spec.apps if ref.enabled}
    taken = {c.metadata.name for c in components} | RESERVED_SERVICE_NAMES
    return [
        ValidationError(
            f"app {app.metadata.name!r} has the name of "
            f"{'the front door' if app.metadata.name in RESERVED_SERVICE_NAMES else 'a component'}; "
            "rename the app — its service would replace that one"
        )
        for app in apps
        if app.metadata.name in enabled and app.metadata.name in taken
    ]


# ────────────────────────────────────────────────────────────────────
# Orchestrator
# ────────────────────────────────────────────────────────────────────


def _validate_images_resolvable(
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
) -> list[ValidationError]:
    """For pull-based targets (compose, k8s), every active component with a
    short-name image MUST have a registry set.

    Short-name images (no `/` in `image.name`) are rewritten to
    `{registry}/{name}:{tag}` at render time. Without a registry, the
    compose file would contain bare tags like `registry:v2.0.0` which
    fail to pull from Docker Hub. Catching this up front beats waiting
    for a confusing `manifest unknown` from podman-compose.

    The dev target builds components and source-bound apps from source, so
    there the guard covers only the apps opted into their published image
    (`--app-from-registry`) without a checkout: those pull like compose's.
    """
    errors: list[ValidationError] = []
    target = deployment.spec.target
    if deployment.spec.images.registry is not None:
        return errors
    if target == "dev":
        return _dev_registry_images_resolvable(deployment, apps)
    if target not in ("compose", "k8s"):
        return errors

    enabled_app_names = {a.name for a in deployment.spec.apps if a.enabled}
    owners: list[Component | App] = []
    for c in components:
        if is_component_active(c, deployment):
            owners.append(c)
    for a in apps:
        if a.metadata.name in enabled_app_names:
            owners.append(a)

    unresolved: list[str] = []
    for owner in owners:
        if "/" not in owner.spec.image.name:
            unresolved.append(owner.metadata.name)

    if unresolved:
        names = ", ".join(sorted(unresolved))
        errors.append(ValidationError(
            f"target={target!r} needs pre-built images, but no --registry "
            f"was specified and these components use short-name images: "
            f"{names}. Fix: pass --registry <host> (e.g. "
            f"--registry ghcr.io/peterseb1969) to resolve them against a "
            f"published registry, OR use --target dev --dev-mode simple "
            f"to build from local source."
        ))
    return errors


def _dev_registry_images_resolvable(
    deployment: Deployment, apps: list[App]
) -> list[ValidationError]:
    """A dev install with no registry: the enabled apps it runs from their
    published image must not have short-name images, which would render as
    bare `<name>:<tag>` that pulls nothing published."""
    dev = deployment.spec.platform.dev
    if dev is None:
        return []
    enabled = {a.name for a in deployment.spec.apps if a.enabled}
    pulled = set(dev.apps_from_registry) - set(dev.app_sources)
    unresolved = sorted(
        a.metadata.name for a in apps
        if a.metadata.name in enabled & pulled and "/" not in a.spec.image.name
    )
    if not unresolved:
        return []
    return [ValidationError(
        "target='dev' runs these apps from their published image "
        "(--app-from-registry), but this install names no image registry, so "
        f"they would render as bare short names that pull nothing published: "
        f"{', '.join(unresolved)}. Fix: give the install its registry with "
        "`wip-deploy install … --registry <host> --reconcile`, or run the app "
        "from a checkout with --app-source."
    )]


def _validate_dev_app_bindings(
    deployment: Deployment, apps: list[App]
) -> list[ValidationError]:
    """A dev app is bound to a checkout or opted into its published image,
    never both: dev builds from the checkout, so the opt-in would name nothing."""
    dev = deployment.spec.platform.dev
    if deployment.spec.target != "dev" or dev is None:
        return []
    install = deployment.metadata.name
    manifests = {a.metadata.name: a for a in apps}
    errors: list[ValidationError] = []
    for name in sorted(set(dev.apps_from_registry) & set(dev.app_sources)):
        ref = next((r for r in deployment.spec.apps if r.name == name), None)
        if ref is None:
            # The install runs no such app, so there is no reference for the
            # removal to drop and nothing it takes with it.
            sequence = (
                f"`wip-deploy remove-app {name} --name {install}`, then "
                f"`wip-deploy add-app {name} --app-from-registry --name "
                f"{install}`."
            )
        else:
            # The manifest decides what the re-add carries: an app that asks
            # for the master key has no key of its own, so its re-add names the
            # grant and says nothing about a key — and the image tag the
            # install pinned goes with the reference the removal drops.
            holds_master = (
                manifests.get(name) is not None
                and manifests[name].spec.privileged_key
            )
            flags = ["--app-from-registry"]
            if holds_master:
                flags.append("--privileged")
            tag = deployment.spec.images.tag_overrides.get(name)
            if tag is not None:
                flags.append(f"--tag {shlex.quote(tag)}")
            sequence = _re_add_advice(
                ref, install, flags, key_replaced=not holds_master
            )
        errors.append(ValidationError(
            f"app {name!r} is bound to a checkout (--app-source) and opted into "
            "its published image (--app-from-registry); dev builds from the "
            "checkout, so the opt-in names nothing. On a verb that takes both "
            "flags (install, render, validate, show-spec), pass only one of the "
            "two. On this install, keep the checkout with "
            f"`wip-deploy add-app {name} --app-source <path-to-checkout> --name "
            f"{install}`, or follow published images: {sequence}"
        ))
    return errors


def _validate_namespace_reservations(
    deployment: Deployment, apps: list[App]
) -> list[ValidationError]:
    """Enabled apps' namespace reservations agree: one owner per namespace,
    one reservation per ID prefix (config_gen/namespaces.py)."""
    from wip_deploy.config_gen.namespaces import reservation_conflicts

    return [ValidationError(e) for e in reservation_conflicts(deployment, apps)]


def _validate_app_key_names(
    deployment: Deployment, apps: list[App]
) -> list[ValidationError]:
    """A spec-declared key must not take the name of an app's derived key:
    one name would stand for two keys."""
    from wip_deploy.config_gen.api_keys import app_api_keys

    derived = {k.name: k.owner for k in app_api_keys(deployment, apps)}
    return [
        ValidationError(
            f"auth.api_keys declares {k.name!r}, the name of the key derived for "
            f"{derived[k.name].removeprefix('app:')}; rename the declared key"
        )
        for k in deployment.spec.auth.api_keys
        if k.name in derived
    ]


def _re_add_flags(deployment: Deployment, ref: AppRef) -> list[str]:
    """The `add-app` options that restore this install's reference for `ref`.

    A dev app needs its source back or it has nothing to build, so a bound
    checkout is named as `--app-source` — quoted, since the path is whatever
    the operator pointed at — and a registry opt-in as `--app-from-registry`.
    A `--tag` rides along only where it can take effect: against a dev
    checkout it names an image the renderer never builds (`add-app` refuses
    that pairing outright)."""
    dev = deployment.spec.platform.dev
    checkout = dev.app_sources.get(ref.name) if dev is not None else None
    flags: list[str] = []
    if checkout is not None:
        flags.append(f"--app-source {shlex.quote(str(checkout))}")
    elif dev is not None and ref.name in dev.apps_from_registry:
        flags.append("--app-from-registry")
    tag = deployment.spec.images.tag_overrides.get(ref.name)
    if tag is not None and checkout is None:
        flags.append(f"--tag {shlex.quote(tag)}")
    return flags


def _namespace_grant_calls(ref: AppRef, install: str) -> list[str]:
    """One `app-namespace add` per namespace this install gave `ref`.

    Owned namespaces are written as owned: naming the same namespace with
    `--access` would give read or write where the app had admin."""
    return [
        f"wip-deploy app-namespace add {ref.name} {n.name} --name {install}"
        for n in ref.namespaces
    ] + [
        f"wip-deploy app-namespace add {ref.name} {a.namespace}"
        f" --access {a.permission} --name {install}"
        for a in ref.namespace_access
    ]


def _re_add_advice(
    ref: AppRef, install: str, flags: list[str], *, key_replaced: bool = True,
) -> str:
    """The sequence that drops this app reference and puts it back, and the list
    of what the removal takes with it, spelled with this install's own values so
    every command in it runs as typed.

    When the app holds namespaces on the install, the `app-namespace list`
    capture leads the sequence: a refusal that prints this runs while the
    reference is still there, and the removal takes it. `remove-app` drops the
    whole `AppRef` and `add-app` puts back only what it is given, so `flags`
    names what has to be given again. The namespaces cannot go there:
    `add-app` takes no namespace option and `app-namespace add` refuses an app
    the install does not run, so they are re-applied after it.

    `key_replaced` says whether the app has a key of its own: `remove-app`
    takes that key out of the key file and mints a new one on the re-add, while
    an app that holds the install's master key keeps it."""
    grants = _namespace_grant_calls(ref, install)
    re_add = " ".join(
        ["wip-deploy", "add-app", ref.name, *flags, f"--name {install}"]
    )
    steps = f"`wip-deploy remove-app {ref.name} --name {install}`, then `{re_add}`"
    if grants:
        steps = (
            f"first `wip-deploy app-namespace list {ref.name} --name {install}`,"
            " to write down what the app's key reaches and where each grant came"
            " from (the `--description` and `--setting` values an owned namespace"
            " was reserved with are not in that output, they are in this"
            f" install's saved spec), then {steps}"
        )
    advice = (
        f"{steps}. The removal drops the whole app reference, so the app comes"
        " back bare"
    )
    if key_replaced:
        advice += (
            ": its key is replaced (the old value is revoked and a new one"
            " minted)"
        )
    else:
        advice += (
            ": it runs on the install's master key, which the removal leaves"
            " in place"
        )
    if not flags and not grants:
        return advice + ", and this install had put nothing else on the reference."
    advice += ", and what this install had put on it has to be named again:"
    if flags:
        advice += " the re-add above carries " + " and ".join(
            f"`{flag}`" for flag in flags
        ) + "."
    if grants:
        advice += (
            " `add-app` takes no namespace option, so each namespace is given"
            " back by its own call after the re-add — "
            + ", ".join(f"`{call}`" for call in grants)
            + "."
        )
    return advice


def _stale_grant_advice(deployment: Deployment, ref: AppRef, install: str) -> str:
    """The sequence that drops a stale grant.

    A stale grant is one the app's manifest does not ask for, so the app runs
    on a key of its own and the re-add carries no `--privileged`."""
    return _re_add_advice(ref, install, _re_add_flags(deployment, ref))


def _validate_privileged_apps(
    deployment: Deployment, apps: list[App]
) -> list[ValidationError]:
    """An app holds the install's master key only when the operator grants it.

    `privileged_key: true` is a line in a manifest the app's author writes,
    and the master key it unlocks is admin on every namespace. So the manifest
    only asks; the install grants, per app (`AppRef.privileged`, set by
    `--privileged-app` or `add-app --privileged`). An enabled app that asks
    without the grant is refused, and a grant to an app that does not ask is
    refused too, so a stale grant cannot sit in the spec waiting for a
    manifest to start asking. The grant flag only ever widens, so the stale
    grant's refusal names the remove-and-re-add that drops it — and what that
    sequence takes with it, since `remove-app` drops the whole `AppRef`: the
    app's key, and this install's own additions to the reference
    (`app-namespace` grants, a `--tag` override, the dev source binding),
    filled in with the values the spec holds."""
    manifests = {a.metadata.name: a for a in apps}
    install = deployment.metadata.name
    errors: list[ValidationError] = []
    for ref in deployment.spec.apps:
        app = manifests.get(ref.name)
        if not ref.enabled or app is None:
            continue
        if app.spec.privileged_key and not ref.privileged:
            errors.append(ValidationError(
                f"app {ref.name!r} declares privileged_key: it would hold the "
                "install's master key, admin on every namespace. Only the operator "
                f"grants that: `wip-deploy add-app {ref.name} --privileged --name "
                f"{install}`, or `--privileged-app {ref.name}` on install"
            ))
        elif ref.privileged and not app.spec.privileged_key:
            errors.append(ValidationError(
                f"app {ref.name!r} is granted the master key (privileged) but its "
                "manifest does not declare privileged_key: it runs with a key of "
                "its own, so the grant is stale. `--privileged` only grants, never "
                "revokes: remove the app and add it back without the flag — "
                + _stale_grant_advice(deployment, ref, install)
            ))
    return errors


def _validate_provisioned_key_names(
    deployment: Deployment, apps: list[App]
) -> list[ValidationError]:
    """A spec-declared key must not take the name of a key the deployer
    provisions itself (the app edge's, the canary). The names come from the
    keys config_gen builds, so a system key added there is reserved here
    without a list to keep in step. App keys are _validate_app_key_names'."""
    from wip_deploy.config_gen.api_keys import provisioned_api_keys

    system = {
        k.name: k.owner for k in provisioned_api_keys(deployment, apps)
        if not k.owner.startswith("app:")
    }
    return [
        ValidationError(
            f"auth.api_keys declares {k.name!r}, the name of a key wip-deploy "
            f"provisions itself ({system[k.name]}); rename the declared key"
        )
        for k in deployment.spec.auth.api_keys
        if k.name in system
    ]


def _validate_app_operator_secrets(
    deployment: Deployment, components: list[Component], apps: list[App]
) -> list[ValidationError]:
    """An app's operator-supplied secret must not be one another owner uses.

    The manifest rule (App.reads_only_its_own_secrets) lets an app name any
    secret the operator supplies, and nothing about the name says whose it
    is: `supplied_by: operator` on `app-dnd-api-key` or `mongo-root-password`
    would hand the app that secret's value from the install's store. So the
    names the platform uses are refused here: the master key, every secret a
    component manifest names, every app key and declared key, another app's
    deployer-supplied secrets, and the families the deployer generates
    (NATS and MongoDB user passwords, Dex passwords and client secrets,
    Garage's), bcrypt companions included. Operator secrets shared between
    apps, such as an `anthropic-api-key`, stay allowed.
    """
    from wip_deploy.config_gen.api_keys import (
        APP_EDGE_KEY,
        CANARY_KEY,
        MASTER_KEY_SECRET,
        app_api_key,
    )
    from wip_deploy.config_gen.dex import (
        CLIENT_SECRET_PREFIX as DEX_CLIENT_PREFIX,
    )
    from wip_deploy.config_gen.dex import (
        PASSWORD_SECRET_PREFIX as DEX_PASSWORD_PREFIX,
    )
    from wip_deploy.config_gen.garage import GARAGE_SECRET_NAMES
    from wip_deploy.config_gen.mongodb import PASSWORD_SECRET_PREFIX as MONGO_PREFIX
    from wip_deploy.config_gen.mongodb import ROOT_PASSWORD_SECRET
    from wip_deploy.config_gen.nats import PASSWORD_SECRET_PREFIX as NATS_PREFIX
    from wip_deploy.secrets import BCRYPT_SUFFIX

    owners: dict[str, str] = {MASTER_KEY_SECRET: "the install's master key"}
    for name in (*GARAGE_SECRET_NAMES, ROOT_PASSWORD_SECRET):
        owners[name] = "a secret the deployer generates"
    # The keys' names one by one, not through effective_api_keys: that refuses
    # a name used twice, which _validate_app_key_names reports by name.
    for key in (*deployment.spec.auth.api_keys, APP_EDGE_KEY, CANARY_KEY):
        owners[key.secret_name] = "an API key of this install"
    for connector in deployment.spec.auth.connectors:
        if connector.secret_key:
            owners[connector.secret_name] = f"Dex connector {connector.id!r}"
    for c in components:
        for ev in (*c.spec.env.required, *c.spec.env.optional):
            # A component's operator-supplied secret is the operator's, shared
            # by design, exactly as an app's is below.
            if ev.source.from_secret is not None and ev.source.supplied_by != "operator":
                owners.setdefault(ev.source.from_secret, f"component {c.metadata.name!r}")
    for a in apps:
        app_key = app_api_key(a)
        if app_key is not None:
            owners[app_key.secret_name] = f"app {a.metadata.name!r}'s own key"
        for ev in (*a.spec.env.required, *a.spec.env.optional):
            if ev.source.from_secret is not None and ev.source.supplied_by != "operator":
                owners.setdefault(ev.source.from_secret, f"app {a.metadata.name!r}")
    generated = (NATS_PREFIX, MONGO_PREFIX, DEX_PASSWORD_PREFIX, DEX_CLIENT_PREFIX)

    def owner_of(secret: str) -> str | None:
        base = secret.removesuffix(BCRYPT_SUFFIX)
        if base in owners:
            return owners[base]
        if base.startswith(generated):
            return "a secret the deployer generates"
        return None

    enabled = {r.name for r in deployment.spec.apps if r.enabled}
    errs: list[ValidationError] = []
    for a in apps:
        if a.metadata.name not in enabled:
            continue
        for ev in a.spec.env.optional:
            secret = ev.source.from_secret
            if secret is None or ev.source.supplied_by != "operator":
                continue
            owner = owner_of(secret)
            if owner is not None:
                errs.append(ValidationError(
                    f"app {a.metadata.name!r}: {ev.name} names {secret!r} as an "
                    f"operator-supplied secret, but that is {owner}. An app may only "
                    "be handed a secret no other owner uses; give the operator's "
                    "secret a name of its own"
                ))
    return errs


def validate_all(
    deployment: Deployment,
    components: list[Component],
    apps: list[App],
) -> ValidationReport:
    """Run every cross-cutting validator. Collect all errors, don't stop at
    the first."""
    report = ValidationReport()
    report.errors.extend(_validate_modules_exist(deployment, components))
    report.errors.extend(_validate_app_edge_prerequisites(deployment))
    report.errors.extend(_validate_apps_exist(deployment, apps))
    report.errors.extend(
        _validate_oidc_clients_require_oidc(deployment, components, apps)
    )
    report.errors.extend(_validate_depends_on_resolvable(components, apps))
    report.errors.extend(_validate_env_from_component_resolvable(components, apps))
    report.errors.extend(_validate_required_env_targets_active(deployment, components, apps))
    report.errors.extend(_validate_from_spec_paths(deployment, components, apps))
    report.errors.extend(
        _validate_oidc_client_ids_unique(components, apps, deployment)
    )
    report.errors.extend(_validate_images_resolvable(deployment, components, apps))
    report.errors.extend(_validate_dev_app_bindings(deployment, apps))
    report.errors.extend(_validate_namespace_reservations(deployment, apps))
    report.errors.extend(_validate_app_key_names(deployment, apps))
    report.errors.extend(_validate_provisioned_key_names(deployment, apps))
    report.errors.extend(_validate_privileged_apps(deployment, apps))
    report.errors.extend(_validate_app_labels_unique(deployment, apps))
    report.errors.extend(_validate_app_names_free(deployment, components, apps))
    report.errors.extend(_validate_app_operator_secrets(deployment, components, apps))
    return report
