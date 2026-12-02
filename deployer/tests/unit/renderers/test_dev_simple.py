"""Tests for render_dev_simple — the dev-mode renderer.

Dev mode is compose-shaped output with three key differences:
  - `build:` contexts replace image pulls
  - Source mounts inject `components/<name>/src` into containers
  - Python services (uvicorn-based) get `--reload` for hot reload
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from wip_deploy.config_gen import make_spec_context, resolve_all_env
from wip_deploy.discovery import Discovery, discover
from wip_deploy.renderers import render_dev_simple
from wip_deploy.renderers.dev_simple import (
    UVICORN_LAUNCHER_CONTAINER_PATH,
    UVICORN_LAUNCHER_RENDER_PATH,
    _render_dev_compose_yaml,
)
from wip_deploy.secrets import ensure_secrets
from wip_deploy.secrets_backend import FileSecretBackend, ResolvedSecrets
from wip_deploy.spec import (
    AppRef,
    AuthSpec,
    Deployment,
    DeploymentMetadata,
    DeploymentSpec,
    DevPlatform,
    ImagesSpec,
    NetworkSpec,
    PlatformSpec,
    SecretsSpec,
)

REPO_ROOT = Path(__file__).parent.parent.parent.parent.parent.resolve()


@pytest.fixture(scope="session")
def real_discovery() -> Discovery:
    return discover(REPO_ROOT)


def _dev_deployment(
    *,
    modules: list[str] | None = None,
    apps: list[str] | None = None,
    source_mount: bool = True,
    app_sources: dict[str, Path] | None = None,
    apps_from_registry: list[str] | None = None,
    hostname: str = "wip.localhost",
) -> Deployment:
    return Deployment(
        metadata=DeploymentMetadata(name="dev-test"),
        spec=DeploymentSpec(
            target="dev",
            modules={"optional": modules or ["mcp-server"]},  # type: ignore[arg-type]
            apps=[AppRef(name=n) for n in (apps or [])],
            auth=AuthSpec(mode="oidc", gateway=True),
            network=NetworkSpec(hostname=hostname),
            images=ImagesSpec(tag="dev"),
            platform=PlatformSpec(
                dev=DevPlatform(
                    mode="simple",
                    source_mount=source_mount,
                    app_sources=app_sources or {},
                    apps_from_registry=apps_from_registry or [],
                )
            ),
            secrets=SecretsSpec(backend="file", location="/tmp/s"),
        ),
    )


def _secrets(
    tmp_path: Path, deployment: Deployment, discovery: Discovery
) -> ResolvedSecrets:
    return ensure_secrets(
        deployment,
        discovery.components,
        discovery.apps,
        FileSecretBackend(tmp_path / "secrets"),
    )


# ────────────────────────────────────────────────────────────────────
# Tree shape
# ────────────────────────────────────────────────────────────────────


class TestTreeShape:
    def test_emits_compose_file_set(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        d = _dev_deployment()
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        paths = {str(p) for p in tree.paths()}
        # Core compose file set — materialized build-contexts/* paths
        # live alongside but we don't enumerate them here (tests for
        # the bake behavior are under TestBuildContext).
        assert {
            "docker-compose.yaml",
            ".env",
            "config/caddy/Caddyfile",
            "config/dex/config.yaml",
        } <= paths

    def test_env_file_is_0600(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        d = _dev_deployment()
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        assert tree.files[Path(".env")].mode == 0o600


# ────────────────────────────────────────────────────────────────────
# Build contexts
# ────────────────────────────────────────────────────────────────────


class TestBuildContext:
    def _compose_doc(
        self, tmp_path: Path, discovery: Discovery, **overrides: object
    ) -> dict:  # type: ignore[type-arg]
        d = _dev_deployment(**overrides)  # type: ignore[arg-type]
        s = _secrets(tmp_path, d, discovery)
        tree = render_dev_simple(
            d, discovery.components, discovery.apps, s, repo_root=REPO_ROOT,
        )
        return yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)

    def test_python_service_gets_build_block(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        doc = self._compose_doc(tmp_path, real_discovery)
        reg = doc["services"]["registry"]
        assert "build" in reg
        # Auth services now get a materialized per-component build
        # context under ./build-contexts/<name>/ so wip-auth gets baked
        # into the dev image (mirrors production build-release.sh).
        assert reg["build"]["context"] == "./build-contexts/registry"
        # Still tags the image for tidy `podman images`
        assert reg["image"] == "registry:dev-dev-test"  # per install (CASE-1225)

    def test_infrastructure_components_use_image_not_build(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """MongoDB has no build_context — keeps the upstream image pull."""
        doc = self._compose_doc(tmp_path, real_discovery)
        mongo = doc["services"]["mongodb"]
        assert "build" not in mongo
        assert mongo["image"] == "docker.io/library/mongo:7"

    def test_auth_service_build_context_bakes_wip_auth(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """Services that import wip_auth need it baked into the dev
        image. The materialized build context under
        build-contexts/<name>/ contains the wip-auth source, and the
        patched Dockerfile installs it."""
        d = _dev_deployment(modules=["reporting-sync"])
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        paths = {str(p) for p in tree.paths()}
        # wip-auth source materialized under the service's build context
        assert "build-contexts/registry/wip-auth/pyproject.toml" in paths
        # Dockerfile patched with wip-auth install
        dockerfile = tree.files[Path("build-contexts/registry/Dockerfile")].content
        assert "COPY wip-auth /tmp/wip-auth" in dockerfile
        assert "pip install --no-cache-dir /tmp/wip-auth" in dockerfile

    def test_spec_gated_services_build_under_the_api_constraints(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """The five services whose specs are committed under schemas/
        install FastAPI and pydantic under the repo's constraints-api.txt
        (their Dockerfiles COPY it). The file lives at the repo root, so
        the dev render must place it in each build context, or the build
        fails on the COPY."""
        d = _dev_deployment(modules=["reporting-sync"])
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        pins = (REPO_ROOT / "constraints-api.txt").read_text()
        for name in ("registry", "def-store", "template-store", "document-store", "reporting-sync"):
            ctx = f"build-contexts/{name}"
            dockerfile = tree.files[Path(f"{ctx}/Dockerfile")].content
            assert "COPY constraints-api.txt ." in dockerfile, name
            assert "ENV PIP_CONSTRAINT=/app/constraints-api.txt" in dockerfile, name
            # before the requirements install, so it constrains that install
            assert dockerfile.index("PIP_CONSTRAINT") < dockerfile.index(
                "pip install --no-cache-dir -r requirements-docker.txt"
            ), name
            assert tree.files[Path(f"{ctx}/constraints-api.txt")].content == pins, name

    def test_router_caddyfile_rendered_and_mounted(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """wip-router needs its generated Caddyfile written to the tree
        AND bind-mounted into the container. Without either, wip-router
        boots with the stock caddy default Caddyfile (listens on :80,
        serves static files) and every /api/* request returns 502.
        """
        d = _dev_deployment()
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        paths = {str(p) for p in tree.paths()}
        assert "config/router/Caddyfile" in paths

        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        router = doc["services"]["router"]
        mounts = router.get("volumes", [])
        assert any(
            m.endswith("config/router/Caddyfile:/etc/caddy/Caddyfile:ro")
            for m in mounts
        ), f"router has no Caddyfile mount: {mounts}"

    def test_app_in_apps_from_registry_uses_registry_image(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """CASE-355: apps explicitly opted into the registry-image fallback
        via `apps_from_registry` get the registry image, no build block.
        Pre-CASE-355 this was the silent default for any app without
        --app-source; now it requires an explicit opt-in."""
        d = _dev_deployment(
            apps=["react-console"],
            apps_from_registry=["react-console"],
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        assert "build" not in rc
        assert "image" in rc

    def test_app_without_source_and_not_in_apps_from_registry_raises(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """CASE-355: enabling an app with no --app-source and no
        --app-from-registry opt-in raises a render-time error rather
        than silently using a cached/registry image. The error message
        names the three remediation paths so the operator can fix it."""
        d = _dev_deployment(apps=["react-console"])  # no source, no opt-in
        s = _secrets(tmp_path, d, real_discovery)
        with pytest.raises(ValueError, match="'react-console' is enabled but has no source"):
            render_dev_simple(
                d, real_discovery.components, real_discovery.apps, s,
                repo_root=REPO_ROOT,
            )

    def test_app_source_override_emits_build_and_mount(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """CASE-55: --app-source NAME=PATH directs the dev renderer to
        build the app locally from PATH + mount PATH at /app for live
        code reflection.
        """
        fake_app = tmp_path / "fake-rc-checkout"
        fake_app.mkdir()
        (fake_app / "Dockerfile").write_text("FROM node:20\n")
        d = _dev_deployment(
            apps=["react-console"],
            app_sources={"react-console": fake_app},
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        assert "build" in rc
        assert rc["build"]["context"] == str(fake_app)
        # No Dockerfile.dev in this fake repo → fallback to default.
        assert "dockerfile" not in rc["build"]
        # Source mount of the app dir so edits on host reflect in container.
        mounts = rc.get("volumes", [])
        assert any(m.startswith(f"{fake_app}:/app") for m in mounts), mounts

    def test_app_source_override_adds_node_modules_shadow(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """CASE-55 follow-up: --app-source must add a named
        node_modules volume shadowing /app/node_modules so host-installed
        node_modules (wrong platform on Mac) don't leak into the
        container, and the container's own install doesn't clobber
        the host's. Named (not anonymous) because anonymous volumes
        are scoped to `podman-compose run --rm` containers — a
        one-off npm ci into the service container via `run` wouldn't
        persist to the main service container."""
        fake_app = tmp_path / "fake-rc-checkout-nodemods"
        fake_app.mkdir()
        (fake_app / "Dockerfile").write_text("FROM node:20\n")
        d = _dev_deployment(
            apps=["react-console"],
            app_sources={"react-console": fake_app},
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        mounts = rc.get("volumes", [])
        assert f"{fake_app}:/app:rw" in mounts
        assert "react-console-node-modules:/app/node_modules" in mounts
        # And the named volume must be declared at the top level.
        assert "react-console-node-modules" in doc.get("volumes", {})

    def test_app_source_override_routes_to_dev_port(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """CASE-55 follow-up: when an app manifest declares a `dev`
        port and --app-source is set for that app, Caddy should route
        /apps/<name>/* to the dev port (Vite on 5174 for RC) instead
        of the prod port (3011 for RC). Without this, browser hits
        Express which has nothing to serve in dev mode.
        """
        fake_app = tmp_path / "fake-rc-checkout-dev-port"
        fake_app.mkdir()
        (fake_app / "Dockerfile").write_text("FROM node:20\n")
        d = _dev_deployment(
            apps=["react-console"],
            app_sources={"react-console": fake_app},
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        caddyfile = tree.files[Path("config/caddy/Caddyfile")].content
        # rc's site (its own origin) must target the dev port (5174), not
        # the prod :3011.
        site = caddyfile[caddyfile.index("\nrc.wip.localhost:"):]
        rc_block = site[site.index("    handle {\n"):][:700]
        assert "reverse_proxy wip-react-console:5174" in rc_block, rc_block
        assert "wip-react-console:3011" not in rc_block, rc_block

    def test_no_override_uses_prod_port_even_with_dev_port_declared(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """An app opted into the registry-image fallback (CASE-355) uses
        the prod port, NOT the dev port — the `dev` port declaration in
        the manifest only applies when --app-source is active."""
        d = _dev_deployment(
            apps=["react-console"],
            apps_from_registry=["react-console"],
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        caddyfile = tree.files[Path("config/caddy/Caddyfile")].content
        site = caddyfile[caddyfile.index("\nrc.wip.localhost:"):]
        rc_block = site[site.index("    handle {\n"):][:700]
        assert "reverse_proxy wip-react-console:3011" in rc_block

    def test_app_source_override_forces_node_env_development(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """CASE-55 follow-up: manifests can declare NODE_ENV=production
        as a literal (correct for prod images), but with --app-source the
        container runs `npm run dev` and needs devDependencies. The
        renderer must override NODE_ENV to development so `npm ci` inside
        the container installs dev deps (vite, concurrently, etc.)."""
        fake_app = tmp_path / "fake-rc-checkout-node-env"
        fake_app.mkdir()
        (fake_app / "Dockerfile").write_text("FROM node:20\n")
        d = _dev_deployment(
            apps=["react-console"],
            app_sources={"react-console": fake_app},
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        assert rc["environment"]["NODE_ENV"] == "development"

    def test_app_source_override_sets_no_base_path(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """An app is served at the root of its own origin: the dev loop tells
        Vite no base path, so its default `/` matches what Caddy serves."""
        fake_app = tmp_path / "fake-rc-checkout-vite-base"
        fake_app.mkdir()
        (fake_app / "Dockerfile").write_text("FROM node:20\n")
        d = _dev_deployment(
            apps=["react-console"],
            app_sources={"react-console": fake_app},
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        env = doc["services"]["react-console"]["environment"]
        assert "APP_BASE_PATH" not in env and "VITE_BASE_PATH" not in env

    def test_on_an_app_origin_vite_allows_the_apps_own_host(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """The Vite dev server refuses hosts it does not allow (localhost and
        IPs by default). Every request reaches the app as rc.<hostname>, and
        Vite takes one host (seen refused live on wip-pi, CASE-1061)."""
        fake_app = tmp_path / "fake-rc-checkout-app-origin"
        fake_app.mkdir()
        (fake_app / "Dockerfile").write_text("FROM node:20\n")
        d = _dev_deployment(
            apps=["react-console"],
            app_sources={"react-console": fake_app},
            hostname="wip-pi.internal",
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        assert rc["environment"]["__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS"] == "rc.wip-pi.internal"

    def test_no_override_does_not_add_vite_allowed_host(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """A registry image serves a production build, not the Vite dev
        server: no allowed-hosts variable."""
        d = _dev_deployment(
            apps=["react-console"],
            apps_from_registry=["react-console"],
            hostname="wip-pi.internal",
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        assert "__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS" not in rc["environment"]

    def test_no_override_does_not_add_vite_base_path(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """An app on the registry-image fallback (CASE-355 opt-in) must
        not have VITE_BASE_PATH injected — the registry image bakes its
        own base path, and adding one could conflict."""
        d = _dev_deployment(
            apps=["react-console"],
            apps_from_registry=["react-console"],
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        assert "VITE_BASE_PATH" not in rc["environment"]

    def test_no_override_preserves_manifest_node_env(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """An app on the registry-image fallback (CASE-355 opt-in)
        preserves the manifest's NODE_ENV literal (production for RC) —
        only --app-source containers force NODE_ENV=development."""
        d = _dev_deployment(
            apps=["react-console"],
            apps_from_registry=["react-console"],
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        assert rc["environment"]["NODE_ENV"] == "production"

    def test_app_source_override_prefers_dockerfile_dev_when_present(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """CASE-55: when <PATH>/Dockerfile.dev exists, the renderer uses
        it instead of Dockerfile. Lets the app define its own dev-mode
        command (e.g., `npm run dev`) without baking that into the
        renderer."""
        fake_app = tmp_path / "fake-rc-checkout-with-dockerfile-dev"
        fake_app.mkdir()
        (fake_app / "Dockerfile").write_text("FROM node:20\n")
        (fake_app / "Dockerfile.dev").write_text("FROM node:20\nCMD [\"npm\",\"run\",\"dev\"]\n")
        d = _dev_deployment(
            apps=["react-console"],
            app_sources={"react-console": fake_app},
        )
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        rc = doc["services"]["react-console"]
        assert rc["build"]["dockerfile"] == "Dockerfile.dev"

    def test_document_store_bakes_wip_archive_in_addition(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """document-store uses wip-archive (the BackupEngine's archive
        format + remap library) in addition to wip-auth — both need to
        bake in."""
        d = _dev_deployment(modules=["reporting-sync"])
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s,
            repo_root=REPO_ROOT,
        )
        dockerfile = tree.files[Path("build-contexts/document-store/Dockerfile")].content
        assert "COPY wip-archive /tmp/wip-archive" in dockerfile
        assert "pip install --no-cache-dir /tmp/wip-archive" in dockerfile


# ────────────────────────────────────────────────────────────────────
# Source mounts
# ────────────────────────────────────────────────────────────────────


class TestSourceMounts:
    def _compose_doc(
        self, tmp_path: Path, discovery: Discovery, **overrides: object
    ) -> dict:  # type: ignore[type-arg]
        d = _dev_deployment(**overrides)  # type: ignore[arg-type]
        s = _secrets(tmp_path, d, discovery)
        tree = render_dev_simple(
            d, discovery.components, discovery.apps, s, repo_root=REPO_ROOT,
        )
        return yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)

    def test_python_service_gets_source_mount(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        doc = self._compose_doc(tmp_path, real_discovery)
        reg = doc["services"]["registry"]
        mounts = reg.get("volumes", [])
        assert any(
            m.endswith("components/registry/src:/app/src:ro") for m in mounts
        )

    def test_source_mount_disabled_via_flag(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        doc = self._compose_doc(tmp_path, real_discovery, source_mount=False)
        reg = doc["services"]["registry"]
        mounts = reg.get("volumes", [])
        assert not any(":/app/src" in m for m in mounts)

    def test_infrastructure_has_no_source_mount(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        doc = self._compose_doc(tmp_path, real_discovery)
        mongo = doc["services"]["mongodb"]
        mounts = mongo.get("volumes", [])
        assert not any(":/app/src" in m for m in mounts)


# ────────────────────────────────────────────────────────────────────
# --reload
# ────────────────────────────────────────────────────────────────────


class TestHotReload:
    def _compose_doc(
        self, tmp_path: Path, discovery: Discovery, **overrides: object
    ) -> dict:  # type: ignore[type-arg]
        d = _dev_deployment(**overrides)  # type: ignore[arg-type]
        s = _secrets(tmp_path, d, discovery)
        tree = render_dev_simple(
            d, discovery.components, discovery.apps, s, repo_root=REPO_ROOT,
        )
        return yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)

    def test_uvicorn_command_gets_reload(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        doc = self._compose_doc(tmp_path, real_discovery)
        reg = doc["services"]["registry"]
        # entrypoint holds the binary, command holds args incl. --reload.
        assert reg["entrypoint"] == ["python"]
        assert reg["command"][0] == UVICORN_LAUNCHER_CONTAINER_PATH
        assert "--reload" in reg["command"]

    def test_uvicorn_runs_under_respawning_launcher(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """Plain `uvicorn --reload` restarts its worker only on a file change:
        a worker that died left the supervisor holding the socket, every
        request hung, and the container never exited for its restart policy.
        Every uvicorn service runs through the launcher, which is rendered
        into the install dir and mounted read-only; the rest of the argv is
        uvicorn's, unchanged."""
        d = _dev_deployment()
        s = _secrets(tmp_path, d, real_discovery)
        tree = render_dev_simple(
            d, real_discovery.components, real_discovery.apps, s, repo_root=REPO_ROOT,
        )
        launcher = tree.files[Path(UVICORN_LAUNCHER_RENDER_PATH)].content
        assert "class RespawningReload" in launcher
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        mount = f"./{UVICORN_LAUNCHER_RENDER_PATH}:{UVICORN_LAUNCHER_CONTAINER_PATH}:ro"
        uvicorn_services = {
            name: svc for name, svc in doc["services"].items()
            if svc.get("command", [None])[0] == UVICORN_LAUNCHER_CONTAINER_PATH
        }
        assert "document-store" in uvicorn_services
        for name, svc in uvicorn_services.items():
            assert svc["entrypoint"] == ["python"], name
            assert mount in svc["volumes"], name
        ds = uvicorn_services["document-store"]["command"]
        assert ds[1:4] == ["document_store.main:app", "--host", "0.0.0.0"]
        assert not any(mount in svc.get("volumes", []) for name, svc in doc["services"].items()
                       if name not in uvicorn_services)

    def test_non_uvicorn_command_unchanged(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """Dex runs `dex serve ...` — no --reload appended."""
        doc = self._compose_doc(tmp_path, real_discovery)
        dex = doc["services"]["dex"]
        assert dex["entrypoint"] == ["dex"]
        assert "--reload" not in dex["command"]

    def test_mcp_server_python_module_unchanged(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """mcp-server uses `python -m wip_mcp --http` — not uvicorn-based,
        so no --reload (python -m has its own semantics)."""
        doc = self._compose_doc(
            tmp_path, real_discovery, modules=["mcp-server"]
        )
        mcp = doc["services"]["mcp-server"]
        assert mcp["entrypoint"] == ["python"]
        assert "--reload" not in mcp["command"]

    def test_uvicorn_service_forces_watchfiles_polling(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """CASE-523: uvicorn --reload services get WATCHFILES_FORCE_POLLING=1 so the
        reload watcher polls across the macOS podman bind mount — native inotify
        doesn't propagate, which otherwise makes --reload a silent no-op."""
        doc = self._compose_doc(tmp_path, real_discovery)
        reg = doc["services"]["registry"]
        assert reg["environment"]["WATCHFILES_FORCE_POLLING"] == "1"

    def test_non_uvicorn_service_no_watchfiles_polling(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """The polling var is scoped to the uvicorn path — dex (dex serve) and
        mcp-server (python -m) don't get it."""
        doc = self._compose_doc(tmp_path, real_discovery)
        dex = doc["services"]["dex"]
        assert "WATCHFILES_FORCE_POLLING" not in dex.get("environment", {})


# ────────────────────────────────────────────────────────────────────
# Target validation
# ────────────────────────────────────────────────────────────────────


class TestTargetValidation:
    def test_rejects_non_dev_target(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        from wip_deploy.spec import ComposePlatform
        d = Deployment(
            metadata=DeploymentMetadata(name="bad"),
            spec=DeploymentSpec(
                target="compose",
                modules={"optional": ["mcp-server"]},  # type: ignore[arg-type]
                apps=[],
                auth=AuthSpec(mode="oidc", gateway=True),
                network=NetworkSpec(hostname="wip.localhost"),
                images=ImagesSpec(),
                platform=PlatformSpec(compose=ComposePlatform(data_dir=tmp_path)),
                secrets=SecretsSpec(backend="file", location="/tmp/s"),
            ),
        )
        s = _secrets(tmp_path, d, real_discovery)
        with pytest.raises(ValueError, match="target=dev"):
            render_dev_simple(
                d, real_discovery.components, real_discovery.apps, s,
                repo_root=REPO_ROOT,
            )

    def test_rejects_unknown_dev_mode_at_the_spec_layer(self) -> None:
        """A Tilt dev loop was planned and never built, so "tilt" is no longer a
        dev mode: the spec refuses it outright rather than letting an
        unrenderable value sit in a deployment until the renderer trips over it.
        `simple` is the only mode."""
        with pytest.raises(ValueError):
            DevPlatform(mode="tilt")

        assert DevPlatform().mode == "simple"

        # The renderer keeps a defensive `dev_plat is None or mode != "simple"`
        # check, but neither branch is reachable through a valid spec: a bad mode
        # fails the Literal above, and a missing platform.dev fails the
        # DeploymentSpec validator ("target='dev' requires platform.dev"). It
        # stays as belt-and-braces, not as a behaviour worth pinning here.


# ────────────────────────────────────────────────────────────────────
# CASE-301: dev target bind-mounts libs/wip-auth/src so library edits
# propagate via `restart` instead of forcing a full `wip-deploy install`.
# ────────────────────────────────────────────────────────────────────


class TestWipArchiveBindMount:
    """libs/wip-archive needs the same treatment wip-auth already had.

    Without it, wip-auth edits propagated on a restart while archive-library
    edits silently did not: the service kept running the copy pip-installed at
    image build, and the only symptom was behaviour that did not match the
    source in front of you. Found the hard way — a restore mode calling a
    library function added the same day failed with AttributeError against a
    container whose library copy was days old.
    """

    def _compose_doc(
        self, tmp_path: Path, discovery: Discovery, **overrides: object
    ) -> dict:  # type: ignore[type-arg]
        d = _dev_deployment(**overrides)  # type: ignore[arg-type]
        s = _secrets(tmp_path, d, discovery)
        tree = render_dev_simple(
            d, discovery.components, discovery.apps, s, repo_root=REPO_ROOT,
        )
        return yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)

    def test_archive_service_mounts_the_library_source(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        doc = self._compose_doc(tmp_path, real_discovery)
        target = "/app/libs/wip-archive/src"
        mounts = [
            v for v in doc["services"]["document-store"].get("volumes", [])
            if target in v
        ]
        assert mounts, (
            "document-store imports wip_archive and should mount it; volumes "
            f"were {doc['services']['document-store'].get('volumes')}"
        )
        assert mounts[0].endswith(f"{target}:ro")
        assert "libs/wip-archive/src" in mounts[0]

    def test_pythonpath_puts_the_mount_before_site_packages(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        # The mount alone is not enough: the image also pip-installs the
        # toolkit, and site-packages wins unless the mount comes first.
        doc = self._compose_doc(tmp_path, real_discovery)
        parts = doc["services"]["document-store"]["environment"]["PYTHONPATH"].split(":")
        assert "/app/libs/wip-archive/src" in parts
        assert parts.index("/app/libs/wip-archive/src") < parts.index("/app/src")

    def test_a_non_archive_service_does_not_get_the_mount(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        # Only document-store imports the library; mounting it everywhere
        # would imply a dependency that does not exist.
        doc = self._compose_doc(tmp_path, real_discovery)
        registry = doc["services"]["registry"]
        assert not [
            v for v in registry.get("volumes", []) if "wip-archive" in v
        ]
        assert "/app/libs/wip-archive/src" not in registry["environment"]["PYTHONPATH"]

    def test_wip_auth_still_comes_first(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        # Regression guard for the change itself: adding the archive-lib entry
        # must not displace wip-auth from the front of PYTHONPATH.
        doc = self._compose_doc(tmp_path, real_discovery)
        parts = doc["services"]["document-store"]["environment"]["PYTHONPATH"].split(":")
        assert parts[0] == "/app/libs/wip-auth/src"


class TestWipAuthBindMount:
    def _compose_doc(
        self, tmp_path: Path, discovery: Discovery, **overrides: object
    ) -> dict:  # type: ignore[type-arg]
        d = _dev_deployment(**overrides)  # type: ignore[arg-type]
        s = _secrets(tmp_path, d, discovery)
        tree = render_dev_simple(
            d, discovery.components, discovery.apps, s, repo_root=REPO_ROOT,
        )
        return yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)

    def test_auth_service_mounts_wip_auth_source(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """Each component in _AUTH_SERVICES gets a bind-mount of
        libs/wip-auth/src to /app/libs/wip-auth/src in dev mode. Without
        this, edits to libs/wip-auth/ would only land via a full
        `wip-deploy install` (build-context refresh + image rebuild)."""
        doc = self._compose_doc(tmp_path, real_discovery)
        reg = doc["services"]["registry"]
        wip_auth_src_target = "/app/libs/wip-auth/src"
        mounts = [v for v in reg.get("volumes", []) if wip_auth_src_target in v]
        assert mounts, (
            f"registry should mount libs/wip-auth/src into "
            f"{wip_auth_src_target}; volumes were {reg.get('volumes')}"
        )
        # Source path is read-only and points at the repo's libs/wip-auth/src
        assert mounts[0].endswith(f"{wip_auth_src_target}:ro")
        assert "libs/wip-auth/src" in mounts[0]

    def test_auth_service_pythonpath_prepends_wip_auth(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """The bind-mount alone isn't enough — PYTHONPATH must put the
        bind-mounted path FIRST so it shadows the build-baked
        site-packages copy. Otherwise edits would still be ignored
        because Python finds wip_auth in site-packages first."""
        doc = self._compose_doc(tmp_path, real_discovery)
        env = doc["services"]["registry"]["environment"]
        assert "PYTHONPATH" in env
        # The wip-auth path must come first so it shadows site-packages.
        parts = env["PYTHONPATH"].split(":")
        assert parts[0] == "/app/libs/wip-auth/src", (
            f"PYTHONPATH first entry should be /app/libs/wip-auth/src; "
            f"got {env['PYTHONPATH']!r}"
        )
        assert "/app/src" in parts

    def test_non_auth_service_does_not_get_wip_auth_mount(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """Non-Python components (mongodb, dex, etc.) don't import
        wip_auth and should not get the bind-mount or PYTHONPATH override."""
        doc = self._compose_doc(tmp_path, real_discovery)
        mongo = doc["services"]["mongodb"]
        wip_auth_volumes = [
            v for v in mongo.get("volumes", []) if "wip-auth" in v
        ]
        assert not wip_auth_volumes
        # mongo doesn't get a PYTHONPATH override (not in _AUTH_SERVICES)
        assert "PYTHONPATH" not in mongo.get("environment", {})

    def test_source_mount_disabled_skips_wip_auth_too(
        self, tmp_path: Path, real_discovery: Discovery
    ) -> None:
        """When --source-mount=false, neither the component source nor
        the wip-auth source gets bind-mounted. The PYTHONPATH override
        is still emitted (it's harmless when no bind-mount is present
        — Python falls through to site-packages). This matches the
        symmetry of the existing source_mount behavior for
        components/<svc>/src."""
        doc = self._compose_doc(tmp_path, real_discovery, source_mount=False)
        reg = doc["services"]["registry"]
        # No source mounts at all
        for v in reg.get("volumes", []):
            assert "/app/src" not in v
            assert "/app/libs/wip-auth/src" not in v


# ────────────────────────────────────────────────────────────────────
# build_args plumbing (CASE-488)
# ────────────────────────────────────────────────────────────────────


class TestBuildArgs:
    """image.build_args must reach the rendered compose build.args.

    _dev_service_block plumbs build_args at three sites: the build_context
    branch (dev_simple.py:371-372), the --app-source branch (:384-385), and
    the _resolve_build_context fallback (:392-393). Before CASE-488 none were
    tested. CASE-472's dev build-stamp delivery rides the --app-source branch,
    so that one is load-bearing.

    Each test uses a fresh discover() — it mutates build_args, so it must not
    touch the session-scoped real_discovery fixture.
    """

    def test_build_args_in_build_context_branch(self, tmp_path: Path) -> None:
        disc = discover(REPO_ROOT)
        registry = next(c for c in disc.components if c.metadata.name == "registry")
        registry.spec.image.build_args = {"VITE_X": "y"}
        d = _dev_deployment()
        s = _secrets(tmp_path, d, disc)
        tree = render_dev_simple(
            d, disc.components, disc.apps, s, repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        assert doc["services"]["registry"]["build"]["args"] == {"VITE_X": "y"}

    def test_build_args_in_app_source_branch(self, tmp_path: Path) -> None:
        # The exact path CASE-472's dev build-stamp delivery uses.
        disc = discover(REPO_ROOT)
        rc = next(a for a in disc.apps if a.metadata.name == "react-console")
        rc.spec.image.build_args = {"VITE_BUILD_STAMP": "2026-06-20T00:00:00Z"}
        fake_app = tmp_path / "fake-rc-checkout"
        fake_app.mkdir()
        (fake_app / "Dockerfile").write_text("FROM node:20\n")
        d = _dev_deployment(
            apps=["react-console"], app_sources={"react-console": fake_app},
        )
        s = _secrets(tmp_path, d, disc)
        tree = render_dev_simple(
            d, disc.components, disc.apps, s, repo_root=REPO_ROOT,
        )
        doc = yaml.safe_load(tree.files[Path("docker-compose.yaml")].content)
        assert doc["services"]["react-console"]["build"]["args"] == {
            "VITE_BUILD_STAMP": "2026-06-20T00:00:00Z"
        }

    def test_build_args_in_resolve_build_context_fallback(
        self, tmp_path: Path
    ) -> None:
        # The fallback branch (:392-393) is NOT reachable through
        # render_dev_simple — the materialize loop puts every active
        # build-context component into build_context_paths (branch 1). Exercise
        # it directly via _render_dev_compose_yaml with an empty
        # build_context_paths, forcing the build-context registry component down
        # the else/_resolve_build_context path.
        disc = discover(REPO_ROOT)
        registry = next(c for c in disc.components if c.metadata.name == "registry")
        registry.spec.image.build_args = {"VITE_X": "y"}
        d = _dev_deployment()
        s = _secrets(tmp_path, d, disc)
        ctx = make_spec_context(d, disc.components)
        resolved_env = resolve_all_env(
            d, disc.components, disc.apps, ctx,
            collected_secrets=set(s.values.keys()),
        )
        yaml_text = _render_dev_compose_yaml(
            d, disc.components, disc.apps, resolved_env, REPO_ROOT,
            source_mount=False, build_context_paths={}, app_sources={},
            dex_conf=None, secrets=s,
        )
        reg = yaml.safe_load(yaml_text)["services"]["registry"]
        # Reached branch 3: context from _resolve_build_context, not a
        # materialized build_context_paths entry.
        assert reg["build"]["context"].endswith("/components/registry")
        assert reg["build"]["args"] == {"VITE_X": "y"}
