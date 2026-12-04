"""WIP_LOG_LEVEL reaches a rendered install.

`configure_logging()` reads WIP_LOG_LEVEL, and before this case no deployment
path set it: the level the release note named was inert in every rendered
install. These tests pin the chain — spec default, BuildInputs plumbing, state
round-trip (redeploy loads the persisted spec), and the rendered env for the
services that call `configure_logging()` against the REAL manifests.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.config_gen import Literal, make_spec_context, resolve_all_env
from wip_deploy.spec import Deployment

# The components whose startup calls wip_auth.configure_logging(), which is what
# reads WIP_LOG_LEVEL. Keep in lockstep with the configure_logging call sites.
LEVEL_CONSUMERS = [
    "registry",
    "def-store",
    "template-store",
    "document-store",
    "reporting-sync",
    "ingest-gateway",
    "auth-gateway",
]


def _with_log_level(deployment: Deployment, level: str | None) -> Deployment:
    spec = deployment.spec.model_copy(update={"log_level": level})
    return deployment.model_copy(update={"spec": spec})


def _render(deployment: Deployment, real_discovery) -> dict:  # type: ignore[no-untyped-arg]
    ctx = make_spec_context(deployment, real_discovery.components)
    return resolve_all_env(
        deployment, real_discovery.components, real_discovery.apps, ctx
    )


def test_spec_log_level_defaults_to_unset(compose_deployment: Deployment) -> None:
    assert compose_deployment.spec.log_level is None


def test_build_inputs_plumb_log_level_to_spec() -> None:
    debug = build_deployment(
        BuildInputs(log_level="DEBUG", compose_data_dir=Path("/tmp/d"))
    )
    assert debug.spec.log_level == "DEBUG"
    default = build_deployment(BuildInputs(compose_data_dir=Path("/tmp/d")))
    assert default.spec.log_level is None


def test_log_level_survives_state_round_trip(compose_deployment: Deployment) -> None:
    """Redeploy/rebuild re-load the persisted deployer-state spec — the level
    must survive serialization, or a redeploy would silently drop it."""
    named = _with_log_level(compose_deployment, "WARNING")
    reloaded = Deployment.model_validate(named.model_dump(mode="json"))
    assert reloaded.spec.log_level == "WARNING"


def test_named_level_renders_for_every_consumer(
    maximal_compose_deployment: Deployment, real_discovery
) -> None:
    named = _with_log_level(maximal_compose_deployment, "DEBUG")
    env = _render(named, real_discovery)
    for name in LEVEL_CONSUMERS:
        assert name in env, f"{name} not active in maximal deployment"
        assert env[name].optional.get("WIP_LOG_LEVEL") == Literal("DEBUG"), (
            f"{name} rendered without WIP_LOG_LEVEL — the level knob would be "
            f"inert for it"
        )


def test_unset_level_renders_empty_so_each_service_keeps_its_default(
    maximal_compose_deployment: Deployment, real_discovery
) -> None:
    env = _render(maximal_compose_deployment, real_discovery)
    for name in LEVEL_CONSUMERS:
        assert env[name].optional.get("WIP_LOG_LEVEL") == Literal("")


def test_k8s_target_carries_the_level_too(
    maximal_k8s_deployment: Deployment, real_discovery
) -> None:
    """Both renderers consume the same resolve_all_env output — pin the
    k8s-shaped deployment as well so per-target drift can't creep in."""
    named = _with_log_level(maximal_k8s_deployment, "ERROR")
    env = _render(named, real_discovery)
    for name in LEVEL_CONSUMERS:
        assert env[name].optional.get("WIP_LOG_LEVEL") == Literal("ERROR")


def test_an_unknown_level_is_refused() -> None:
    with pytest.raises(ValidationError):
        build_deployment(
            BuildInputs(log_level="chatty", compose_data_dir=Path("/tmp/d"))
        )
