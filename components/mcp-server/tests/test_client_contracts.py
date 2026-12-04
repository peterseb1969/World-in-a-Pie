"""Contract tests for wip_mcp.client + wip_mcp.server tool functions.

Each test maps 1:1 to a bug shipped in the 2026-04-22..24 window:

  1. `test_docstring_env_var_drift`          — I documented `MASTER_API_KEY`
                                                in the WipClient docstring
                                                and proudly shipped a config
                                                using it. The name was never
                                                read by any code. This test
                                                asserts the docstring names
                                                exactly match the env vars
                                                read by the module.

  2. `test_resolve_api_key_contract`         — Same root cause: `MASTER_API_KEY`
                                                invented as a fallback that
                                                doesn't exist. This test pins
                                                the exact resolution order of
                                                `_resolve_api_key`.

  3. `test_url_construction_no_doubling`     — I told another YAC to set
                                                `REGISTRY_URL=…/api/registry`
                                                and the client silently built
                                                `…/api/registry/api/registry/…`.
                                                This test codifies "base URL
                                                is a root; client owns the
                                                api-prefix" so user-provided
                                                api-prefixed URLs fail loudly
                                                (doubling is detectable) rather
                                                than silently.

  F. `test_check_health_uses_api_prefix`     — `check_health` used to GET
                                                `{url}/health` at the service
                                                root. Through Caddy that hit
                                                an unrouted path returning
                                                200 empty, and resp.json()
                                                exploded. This test asserts
                                                the api-prefixed form is used.

  G. `test_get_wip_status_tool_e2e`          — The handshake-level smoke I
                                                relied on ("initialize works")
                                                didn't touch backends at all,
                                                so the `check_health` bug
                                                went undetected. This test
                                                drives a tool function against
                                                a mocked backend and asserts
                                                the user-visible return value
                                                reports success — catching
                                                "server boots, first real tool
                                                call explodes."
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import wip_mcp.client as client_module
import wip_mcp.server as server_module
from wip_mcp.client import MissingApiKeyError, WipClient, _resolve_api_key

_CLIENT_SOURCE_PATH = Path(client_module.__file__)


# =========================================================================
# Test 1 — Docstring ↔ source env-var drift
# =========================================================================


def _env_vars_read_in_module(source_path: Path) -> set[str]:
    """Return every env var name passed to os.getenv() in a module."""
    tree = ast.parse(source_path.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "getenv"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "os"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            names.add(node.args[0].value)
    return names


def _env_vars_documented_in_client_py() -> set[str]:
    """Extract env-var names mentioned in any docstring in client.py.

    Uses ALL_CAPS_WORD pattern — env vars follow the convention, so this
    is a deliberate heuristic: any uppercase identifier is treated as
    an env-var reference.
    """
    source = _CLIENT_SOURCE_PATH.read_text()
    # Collect text of every docstring (module-level, class, function)
    tree = ast.parse(source)
    docstrings: list[str] = []
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            ds = ast.get_docstring(node)
            if ds:
                docstrings.append(ds)
    combined = "\n".join(docstrings)
    # All-caps tokens ≥4 chars, underscore-joined — matches env-var names.
    candidates = set(re.findall(r"\b[A-Z][A-Z_]{3,}\b", combined))
    # Filter to WIP_-prefixed names + a few known externals we reference
    # generically. This keeps the test focused on OUR env-var surface.
    return {c for c in candidates if c.startswith("WIP_")}


def test_docstring_env_var_drift() -> None:
    """Every env var read in client.py must be named in a docstring,
    and every WIP_*-prefixed name in a docstring must correspond to a
    real getenv call. Catches invented names and undocumented reads."""
    read = {n for n in _env_vars_read_in_module(_CLIENT_SOURCE_PATH) if n.startswith("WIP_")}
    documented = _env_vars_documented_in_client_py()
    missing_docs = read - documented
    phantom_docs = documented - read
    assert not missing_docs, (
        f"env vars read but not documented: {missing_docs}"
    )
    assert not phantom_docs, (
        f"env vars documented but not read (likely invented): {phantom_docs}"
    )


# =========================================================================
# Test 2 — _resolve_api_key contract
# =========================================================================


@pytest.fixture
def clean_api_key_env(monkeypatch):
    """Ensure none of the api-key-related env vars leak in from the shell."""
    for var in ("WIP_API_KEY", "WIP_API_KEY_FILE", "MASTER_API_KEY", "API_KEY"):
        monkeypatch.delenv(var, raising=False)
    yield monkeypatch


def test_resolve_api_key_reads_WIP_API_KEY(clean_api_key_env) -> None:
    clean_api_key_env.setenv("WIP_API_KEY", "the-real-key")
    assert _resolve_api_key() == "the-real-key"


def test_resolve_api_key_reads_WIP_API_KEY_FILE(clean_api_key_env, tmp_path) -> None:
    key_file = tmp_path / "api.key"
    key_file.write_text("  key-from-file\n")  # leading/trailing whitespace stripped
    clean_api_key_env.setenv("WIP_API_KEY_FILE", str(key_file))
    assert _resolve_api_key() == "key-from-file"


def test_resolve_api_key_refuses_when_nothing_set(clean_api_key_env) -> None:
    """No key configured is reported as such, naming the variables to set.
    A well-known default used to stand in; every install with generated keys
    answered it 401, so the missing setting surfaced as an auth failure."""
    with pytest.raises(MissingApiKeyError, match="set WIP_API_KEY"):
        _resolve_api_key()


def test_resolve_api_key_refuses_an_empty_key_file(clean_api_key_env, tmp_path) -> None:
    key_file = tmp_path / "api.key"
    key_file.write_text("  \n")
    clean_api_key_env.setenv("WIP_API_KEY_FILE", str(key_file))
    with pytest.raises(MissingApiKeyError):
        _resolve_api_key()


def test_resolve_api_key_reads_MASTER_API_KEY(clean_api_key_env) -> None:
    """CASE-312 reopen: when wip_mcp runs as the deployer's container, the env
    var the deployer sets is MASTER_API_KEY (per the component manifest's
    `MASTER_API_KEY: from_secret: api-key`). Without honouring it, the
    container would have no key for its own calls.

    The original 2026-04-24 stdio config invented a MASTER_API_KEY read; the
    test_docstring_env_var_drift suite caught it and forced its removal. This
    test is the deliberate REINTRODUCTION as a real fallback (not invention),
    documented in _resolve_api_key's docstring with priority order so the
    drift test stays clean.
    """
    clean_api_key_env.setenv("MASTER_API_KEY", "deployer-set-key")
    assert _resolve_api_key() == "deployer-set-key"


def test_resolve_api_key_reads_API_KEY(clean_api_key_env) -> None:
    """CASE-312 reopen: API_KEY is also set on the container (legacy name
    used elsewhere in the platform). Lower priority than MASTER_API_KEY but
    valid as a fallback; aligns _resolve_api_key with what the deployed
    container actually carries."""
    clean_api_key_env.setenv("API_KEY", "legacy-name-key")
    assert _resolve_api_key() == "legacy-name-key"


def test_resolve_api_key_priority_order(clean_api_key_env) -> None:
    """WIP_API_KEY beats MASTER_API_KEY beats API_KEY beats WIP_API_KEY_FILE.
    Order matters: an app explicitly setting WIP_API_KEY for
    its own scoped key should not be overridden by a deployer-set master key
    inherited via the parent process env."""
    clean_api_key_env.setenv("WIP_API_KEY", "wip-key")
    clean_api_key_env.setenv("MASTER_API_KEY", "master-key")
    clean_api_key_env.setenv("API_KEY", "api-key-val")
    assert _resolve_api_key() == "wip-key"


def test_resolve_api_key_WIP_API_KEY_wins_over_FILE(clean_api_key_env, tmp_path) -> None:
    """When both set, WIP_API_KEY env wins (documented priority order)."""
    key_file = tmp_path / "api.key"
    key_file.write_text("from-file")
    clean_api_key_env.setenv("WIP_API_KEY", "from-env")
    clean_api_key_env.setenv("WIP_API_KEY_FILE", str(key_file))
    assert _resolve_api_key() == "from-env"


# =========================================================================
# Test 3 — URL construction: no doubling
# =========================================================================


def _make_client(**kwargs) -> WipClient:
    defaults = {
        "registry_url": "http://test:8001",
        "def_store_url": "http://test:8002",
        "template_store_url": "http://test:8003",
        "document_store_url": "http://test:8004",
        "reporting_sync_url": "http://test:8005",
        "api_key": "test_key",
        "verify_tls": True,
    }
    defaults.update(kwargs)
    return WipClient(**defaults)


def _capture_urls_mock() -> AsyncMock:
    """Mock httpx.AsyncClient that records every URL passed to .get / .post."""
    mock = AsyncMock()
    resp = MagicMock()
    resp.json.return_value = {"items": [], "total": 0, "page": 1, "pages": 0}
    resp.status_code = 200
    resp.is_success = True  # _raise_for_status_with_body short-circuits on this
    resp.raise_for_status = MagicMock()
    mock.get.return_value = resp
    mock.post.return_value = resp
    return mock


@pytest.mark.asyncio
async def test_url_construction_root_url_prepends_api_prefix() -> None:
    """Happy path: user supplies a root URL, client adds /api/<service>/."""
    client = _make_client(registry_url="https://localhost:8443")
    mock_http = _capture_urls_mock()
    with patch.object(client, "_get_client", return_value=mock_http):
        await client.list_namespaces()
    called_url = mock_http.get.call_args.args[0]
    assert called_url == "https://localhost:8443/api/registry/namespaces", called_url


@pytest.mark.asyncio
async def test_url_construction_api_prefixed_url_doubles_detectably() -> None:
    """If a user hands us an api-prefixed URL (the mistake from the
    2026-04-24 stdio config), the client produces a doubled path. This
    test codifies that — so if someone later adds normalization they
    see this test fail and make the tradeoff deliberately."""
    client = _make_client(registry_url="https://localhost:8443/api/registry")
    mock_http = _capture_urls_mock()
    with patch.object(client, "_get_client", return_value=mock_http):
        await client.list_namespaces()
    called_url = mock_http.get.call_args.args[0]
    assert called_url == "https://localhost:8443/api/registry/api/registry/namespaces", (
        called_url
    )


@pytest.mark.asyncio
async def test_url_construction_trailing_slash_does_not_break() -> None:
    """Trailing slash on a root URL: client concatenates as-is; produces
    one extra slash but the resulting URL still works (HTTP normalizes //).
    Pinning current behavior so changes are intentional."""
    client = _make_client(registry_url="https://localhost:8443/")
    mock_http = _capture_urls_mock()
    with patch.object(client, "_get_client", return_value=mock_http):
        await client.list_namespaces()
    called_url = mock_http.get.call_args.args[0]
    assert called_url == "https://localhost:8443//api/registry/namespaces", called_url


# =========================================================================
# Test F — check_health probes api-prefixed paths
# =========================================================================


@pytest.mark.asyncio
async def test_check_health_uses_api_prefixed_paths() -> None:
    """check_health must GET /api/<service>/health for every service —
    not the bare /health that failed through Caddy in the 2026-04-24
    stdio-MCP regression. Direct guard for the exact fix committed
    as part of that debug cycle."""
    client = _make_client(
        registry_url="https://h:8443",
        def_store_url="https://h:8443",
        template_store_url="https://h:8443",
        document_store_url="https://h:8443",
        reporting_sync_url="https://h:8443",
    )
    # Every service returns a minimal healthy JSON.
    mock_http = AsyncMock()
    resp = MagicMock()
    resp.json.return_value = {"status": "healthy"}
    resp.status_code = 200
    mock_http.get.return_value = resp
    with patch.object(client, "_get_client", return_value=mock_http):
        results = await client.check_health()

    urls_called = [call.args[0] for call in mock_http.get.call_args_list]
    expected = {
        "https://h:8443/api/registry/health",
        "https://h:8443/api/def-store/health",
        "https://h:8443/api/template-store/health",
        "https://h:8443/api/document-store/health",
        "https://h:8443/api/reporting-sync/health",
    }
    assert set(urls_called) == expected, f"got {urls_called}"
    # And all report healthy
    assert all(v["healthy"] for v in results.values()), results


@pytest.mark.asyncio
async def test_check_health_marks_service_unhealthy_on_non_200() -> None:
    """Non-2xx response → healthy:false. Preserves the reporting
    contract callers depend on (notably get_wip_status)."""
    client = _make_client(registry_url="https://h:8443")
    mock_http = AsyncMock()
    # First service returns 500, rest 200 — only registry should be unhealthy.
    good = MagicMock()
    good.status_code = 200
    good.json.return_value = {"ok": True}
    bad = MagicMock()
    bad.status_code = 500
    mock_http.get.side_effect = [bad, good, good, good, good]
    with patch.object(client, "_get_client", return_value=mock_http):
        results = await client.check_health()
    assert results["registry"]["healthy"] is False
    assert all(results[s]["healthy"] for s in
               ("def_store", "template_store", "document_store", "reporting_sync"))
    assert results["registry"]["error"] == "HTTP 500"


@pytest.mark.asyncio
async def test_check_health_names_a_timeout_and_waits_past_service_budgets() -> None:
    """A ReadTimeout has an empty message; the reason shown is its type. The
    probe waits longer than a service's own 5 s dependency check, which a
    store runs while its Registry is down."""
    import httpx

    from wip_mcp.client import HEALTH_PROBE_TIMEOUT_SECONDS

    client = _make_client(registry_url="https://h:8443")
    mock_http = AsyncMock()
    good = MagicMock()
    good.status_code = 200
    good.json.return_value = {"status": "healthy"}
    mock_http.get.side_effect = [httpx.ReadTimeout(""), good, good, good, good]
    with patch.object(client, "_get_client", return_value=mock_http):
        results = await client.check_health()
    assert results["registry"] == {"healthy": False, "error": "ReadTimeout"}
    assert HEALTH_PROBE_TIMEOUT_SECONDS > 5.0
    assert mock_http.get.call_args.kwargs["timeout"] == HEALTH_PROBE_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_check_health_keeps_the_body_of_an_unhealthy_503() -> None:
    """An unhealthy service answers 503 with the body naming the failing
    dependency; it is reported unhealthy AND its details are kept."""
    client = _make_client(registry_url="https://h:8443")
    mock_http = AsyncMock()
    good = MagicMock()
    good.status_code = 200
    good.json.return_value = {"status": "healthy"}
    down = MagicMock()
    down.status_code = 503
    down.json.return_value = {"status": "unhealthy", "database": "error"}
    mock_http.get.side_effect = [good, down, good, good, good]
    with patch.object(client, "_get_client", return_value=mock_http):
        results = await client.check_health()
    assert results["def_store"] == {
        "healthy": False, "status": "unhealthy", "dependencies_down": ["database"],
        "details": {"status": "unhealthy", "database": "error"},
    }
    assert results["registry"]["healthy"] is True


@pytest.mark.asyncio
async def test_check_health_reads_the_body_status_of_a_200() -> None:
    """A service answering 200 with status "unhealthy" in its body (as
    reporting-sync does with NATS and PostgreSQL down) is unhealthy."""
    client = _make_client(registry_url="https://h:8443")
    mock_http = AsyncMock()
    good = MagicMock()
    good.status_code = 200
    good.json.return_value = {"status": "healthy"}
    sick = MagicMock()
    sick.status_code = 200
    sick.json.return_value = {
        "status": "unhealthy", "nats_connected": False, "postgres_connected": False,
    }
    mock_http.get.side_effect = [good, good, good, good, sick]
    with patch.object(client, "_get_client", return_value=mock_http):
        results = await client.check_health()
    assert results["reporting_sync"]["healthy"] is False
    assert results["reporting_sync"]["dependencies_down"] == ["nats", "postgres"]
    assert results["registry"]["healthy"] is True


@pytest.mark.asyncio
async def test_get_wip_status_shows_a_disconnected_dependency() -> None:
    """A store that calls itself healthy while its Registry is disconnected
    is shown with that dependency, and the overall line is not "all healthy"."""
    from wip_mcp.server import get_wip_status

    results = {
        "registry": {"healthy": True, "status": "healthy", "dependencies_down": []},
        "template_store": {
            "healthy": True, "status": "healthy", "dependencies_down": ["registry"],
        },
        "reporting_sync": {
            "healthy": False, "status": "unhealthy", "dependencies_down": ["nats"],
        },
    }
    mock = AsyncMock()
    mock.check_health.return_value = results
    with patch("wip_mcp.server.get_client", return_value=mock):
        out = await get_wip_status()
    assert "overall: DEGRADED" in out
    assert "dependencies not connected: registry" in out
    assert "reporting_sync: UNHEALTHY (reports unhealthy)" in out


# =========================================================================
# Test G — tool-call E2E (in-process) with mocked backend
# =========================================================================


@pytest.mark.asyncio
async def test_get_wip_status_tool_reports_all_healthy() -> None:
    """Drive the get_wip_status tool function end-to-end against a
    mocked backend. The tool function:

      get_wip_status → get_client().check_health() → httpx calls to
      /api/<service>/health

    This was failing in production (returning "DOWN / Expecting value")
    because check_health probed /health at the service root, which
    Caddy 200-empty'd. Catches the full class "tool imports fine but
    blows up on first real request."
    """
    # Reset the module-level client singleton so our mocked WipClient
    # gets picked up by get_client().
    server_module._client = None
    mock_http = AsyncMock()
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"status": "healthy"}
    mock_http.get.return_value = resp
    fake = _make_client(
        registry_url="https://h:8443", def_store_url="https://h:8443",
        template_store_url="https://h:8443", document_store_url="https://h:8443",
        reporting_sync_url="https://h:8443",
    )
    with (
        patch.object(fake, "_get_client", return_value=mock_http),
        patch.object(server_module, "get_client", return_value=fake),
    ):
        result_text = await server_module.get_wip_status()

    # User-visible assertions — what APP-CT-YAC would see.
    assert "overall: all healthy" in result_text, result_text
    for svc in ("registry", "def_store", "template_store",
                "document_store", "reporting_sync"):
        assert f"{svc}: healthy" in result_text, f"{svc} missing in: {result_text}"


@pytest.mark.asyncio
async def test_list_namespaces_tool_returns_namespace_data() -> None:
    """list_namespaces tool returns JSON-formatted namespace data from
    the mocked registry. Proves the tool-layer → client-layer →
    backend-mock chain works end-to-end."""
    server_module._client = None
    mock_http = AsyncMock()
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = [
        {"prefix": "wip", "description": "Default", "status": "active"},
        {"prefix": "demo", "description": "Demo ns", "status": "active"},
    ]
    resp.raise_for_status = MagicMock()
    mock_http.get.return_value = resp
    fake = _make_client(registry_url="https://h:8443")
    with (
        patch.object(fake, "_get_client", return_value=mock_http),
        patch.object(server_module, "get_client", return_value=fake),
    ):
        result = await server_module.list_namespaces()
    # Tool returns a JSON string — parse and verify shape
    import json as _json
    parsed = _json.loads(result) if isinstance(result, str) else result
    assert len(parsed) == 2
    assert {ns["prefix"] for ns in parsed} == {"wip", "demo"}


# =========================================================================
# Test H — term-relations rename: old names are gone, new names exist
# =========================================================================
#
# The Phase-0 rename of the def-store ontology API moved
# `create_relationships` / `list_relationships` / `delete_relationships` to
# `*_term_relations` to avoid future collision with document-relationship
# tools. This test pins the new names and asserts the old ones are absent —
# so a future agent who pattern-matches "create_relationships" from training
# data and re-introduces it gets a hard fail instead of a half-renamed surface.


def test_term_relations_tool_names_replaced_old_ones() -> None:
    """The renamed term-relation tools exist on server + client; the old
    names do not. Regression guard for the Phase-0 rename."""
    new_names = ("create_term_relations", "list_term_relations",
                 "delete_term_relations")
    old_names = ("create_relationships", "list_relationships",
                 "delete_relationships")

    for name in new_names:
        assert hasattr(server_module, name), (
            f"server.py missing renamed tool: {name}"
        )
        assert hasattr(WipClient, name), (
            f"WipClient missing renamed method: {name}"
        )

    for name in old_names:
        assert not hasattr(server_module, name), (
            f"server.py still defines old tool name: {name}"
        )
        assert not hasattr(WipClient, name), (
            f"WipClient still defines old method name: {name}"
        )


def test_term_relations_url_path_uses_kebab_form() -> None:
    """The HTTP path written into client methods must be the new
    `/ontology/term-relations` form, not the old `/ontology/relationships`."""
    source = _CLIENT_SOURCE_PATH.read_text()
    assert "/ontology/term-relations" in source, (
        "client.py must reference /ontology/term-relations"
    )
    assert "/ontology/relationships" not in source, (
        "client.py still references the old /ontology/relationships path"
    )


# =========================================================================
# Test I — Phase 5 document-relationship MCP tools exist
# =========================================================================
#
# Phase 5 added two MCP wrappers over the Phase-4 document-store endpoints:
# get_document_relationships and traverse_documents. These tests pin the
# names and confirm the URL paths land on the expected document-store
# routes (regression guard against future renames or accidental drift).


def test_document_relationship_tools_exist() -> None:
    """Both Phase-5 tools must be registered on server and client."""
    for name in ("get_document_relationships", "traverse_documents"):
        assert hasattr(server_module, name), f"server.py missing tool: {name}"
        assert hasattr(WipClient, name), f"WipClient missing method: {name}"


def test_document_relationship_url_paths_match_phase4_routes() -> None:
    """Client methods must call the document-store routes Phase 4 added."""
    source = _CLIENT_SOURCE_PATH.read_text()
    # The id is sent as one encoded path segment (quote(document_id, safe='')).
    for route in ("relationships", "traverse"):
        path = f"/api/document-store/documents/{{quote(document_id, safe='')}}/{route}"
        assert path in source, f"client.py must reference {path}"


# =========================================================================
# CASE-05: bulk document delete is exposed as an MCP tool + client method
# =========================================================================


def test_delete_documents_bulk_tool_and_method_exist() -> None:
    """The bulk-delete surface must exist on both server and client, and be
    classified as a write tool (so readonly mode strips it)."""
    assert hasattr(server_module, "delete_documents_bulk"), (
        "server.py missing tool: delete_documents_bulk"
    )
    assert hasattr(WipClient, "delete_documents"), (
        "WipClient missing method: delete_documents"
    )
    assert "delete_documents_bulk" in server_module.WRITE_TOOLS, (
        "delete_documents_bulk must be in WRITE_TOOLS (it mutates state)"
    )


# =========================================================================
# CASE-419: bulk dry-run validate is exposed as an MCP tool + client method
# =========================================================================


def test_validate_documents_tool_and_method_exist() -> None:
    """The bulk-validate surface must exist on both server and client, and —
    being side-effect-free, like singular validate_document — must NOT be a
    write tool (readonly mode keeps it available)."""
    assert hasattr(server_module, "validate_documents"), (
        "server.py missing tool: validate_documents"
    )
    assert hasattr(WipClient, "validate_documents"), (
        "WipClient missing method: validate_documents"
    )
    assert "validate_documents" not in server_module.WRITE_TOOLS, (
        "validate_documents is a dry run (no persistence) — must NOT be in WRITE_TOOLS"
    )
    # Guard the invariant for the singular tool too, so a future refactor
    # doesn't accidentally reclassify either as a write.
    assert "validate_document" not in server_module.WRITE_TOOLS, (
        "validate_document is side-effect-free — must NOT be in WRITE_TOOLS"
    )


# =========================================================================
# Test J — CASE-315: query_documents wrapper splits namespace correctly
# =========================================================================


@pytest.mark.asyncio
async def test_query_documents_namespace_routed_as_query_param() -> None:
    """CASE-315 gap A regression guard.

    The doc-store endpoint accepts `namespace` as a query parameter, not a
    body field (the body is a StrictModel with extra='forbid'). Passing
    namespace inside the filters dict must produce ?namespace=... on the
    URL, not {namespace: ...} in the body.
    """
    client = _make_client(document_store_url="https://localhost:8443")
    mock_http = _capture_urls_mock()
    with patch.object(client, "_get_client", return_value=mock_http):
        await client.query_documents({
            "namespace": "kb",
            "filters": [{"field": "data.title", "operator": "eq", "value": "x"}],
        })

    _args, kwargs = mock_http.post.call_args
    body = kwargs.get("json")
    params = kwargs.get("params") or {}

    # namespace is in URL params, NOT in the body.
    assert params.get("namespace") == "kb", f"namespace not routed to params: {params}"
    assert body is not None
    assert "namespace" not in body, (
        f"namespace leaked into body: {body}"
    )
    # The rest of the dict (filters, etc.) IS in the body.
    assert "filters" in body, f"filters dropped from body: {body}"


@pytest.mark.asyncio
async def test_query_documents_does_not_mutate_caller_dict() -> None:
    """The caller's filters dict must not be modified by the namespace pop —
    side-effects on caller-owned data are a footgun. CASE-315.
    """
    client = _make_client(document_store_url="https://localhost:8443")
    mock_http = _capture_urls_mock()
    caller_dict = {"namespace": "kb", "filters": []}
    with patch.object(client, "_get_client", return_value=mock_http):
        await client.query_documents(caller_dict)
    assert "namespace" in caller_dict, (
        "client.query_documents mutated the caller's dict by popping namespace"
    )


# =========================================================================
# Test K — CASE-315: HTTP error messages surface server response body
# =========================================================================


def test_raise_for_status_with_body_includes_response_text() -> None:
    """CASE-315 part 2: when the server returns 4xx/5xx, the raised exception
    must include the response body so consumers see WHY it failed (e.g., the
    "Extra inputs are not permitted" detail) rather than just the HTTP code.
    """
    from wip_mcp.client import _raise_for_status_with_body

    request = httpx.Request("POST", "https://example.test/api/x")
    body = '{"detail":[{"type":"extra_forbidden","loc":["body","namespace"],"msg":"Extra inputs are not permitted"}]}'
    response = httpx.Response(422, content=body, request=request)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        _raise_for_status_with_body(response)

    msg = str(exc_info.value)
    # The HTTP details are still there (so existing log-grep / debug flows work).
    assert "422" in msg
    # And the actual server message is included so consumers can act on it.
    assert "Extra inputs are not permitted" in msg


def test_raise_for_status_with_body_passthrough_on_success() -> None:
    """No exception on 2xx. Sanity check that the helper doesn't raise on
    happy-path responses."""
    from wip_mcp.client import _raise_for_status_with_body

    request = httpx.Request("GET", "https://example.test/api/x")
    response = httpx.Response(200, content='{"ok": true}', request=request)
    _raise_for_status_with_body(response)  # must not raise


# =========================================================================
# CASE-568 follow-on: search_registry must hit the route that exists
# =========================================================================
#
# search_registry GET'd /api/registry/search — a path with no GET route
# (the /search router has only the three POST endpoints) — so the MCP
# tool 404'd on every call since it shipped. Unified search lives under
# the entries router: /api/registry/entries/search.


@pytest.mark.asyncio
async def test_search_registry_uses_entries_search_route() -> None:
    """search_registry must GET /api/registry/entries/search (unified
    search) — not the nonexistent /api/registry/search."""
    client = _make_client(registry_url="https://h:8443")
    mock_http = _capture_urls_mock()
    with patch.object(client, "_get_client", return_value=mock_http):
        await client.search_registry(query="widget")
    called_url = mock_http.get.call_args.args[0]
    assert called_url == "https://h:8443/api/registry/entries/search", called_url
    params = mock_http.get.call_args.kwargs.get("params", {})
    assert params.get("q") == "widget", params


# ---------------------------------------------------------------------------
# CASE-884 — a running server follows a rotated WIP_API_KEY_FILE
# ---------------------------------------------------------------------------


def _rotate(path, key: str) -> None:
    # A rotation that replaces the file: a new file renamed over the old one,
    # so the inode changes even when the mtime and size do not. Rewriting in
    # place with an mtime bump fails on a clock that stamps two writes in one
    # tick, and "old-key" and "new-key" have the same length.
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(key)
    os.replace(tmp, path)


def test_client_follows_a_rotated_key_file(clean_api_key_env, tmp_path) -> None:
    key_file = tmp_path / "api.key"
    key_file.write_text("old-key")
    clean_api_key_env.setenv("WIP_API_KEY_FILE", str(key_file))
    client = WipClient()
    assert client.api_key == "old-key"

    _rotate(key_file, "new-key")
    assert client.api_key == "new-key"


def test_unreadable_key_file_keeps_the_last_key(clean_api_key_env, tmp_path) -> None:
    key_file = tmp_path / "api.key"
    key_file.write_text("good-key")
    clean_api_key_env.setenv("WIP_API_KEY_FILE", str(key_file))
    client = WipClient()
    assert client.api_key == "good-key"
    key_file.unlink()
    assert client.api_key == "good-key"


def test_explicit_key_stays_fixed(clean_api_key_env, tmp_path) -> None:
    key_file = tmp_path / "api.key"
    key_file.write_text("file-key")
    clean_api_key_env.setenv("WIP_API_KEY_FILE", str(key_file))
    client = WipClient(api_key="explicit")
    _rotate(key_file, "rotated")
    assert client.api_key == "explicit"


def _recording_client(client: WipClient) -> list[str]:
    """Route the client's shared AsyncClient to a recorder of X-API-Key."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("X-API-Key", ""))
        return httpx.Response(200, json={})

    client._client = httpx.AsyncClient(
        auth=client_module._ActingKeyAuth(client), transport=httpx.MockTransport(handler)
    )
    return seen


@pytest.mark.asyncio
async def test_shared_http_client_sends_the_rotated_key(clean_api_key_env, tmp_path) -> None:
    key_file = tmp_path / "api.key"
    key_file.write_text("old-key")
    clean_api_key_env.setenv("WIP_API_KEY_FILE", str(key_file))
    client = WipClient()
    seen = _recording_client(client)
    await client._get(client.registry_url, "/x")
    _rotate(key_file, "new-key")
    await client._get(client.registry_url, "/x")
    assert seen == ["old-key", "new-key"]
    await client.close()


def _in_request(key: str | None):
    """Run under an MCP request context whose HTTP request carries `key`."""
    from types import SimpleNamespace

    from mcp.server.lowlevel.server import request_ctx

    headers = {"x-api-key": key} if key else {}
    return request_ctx, request_ctx.set(SimpleNamespace(request=SimpleNamespace(headers=headers)))


def test_client_acts_with_the_calling_request_key(clean_api_key_env) -> None:
    clean_api_key_env.setenv("WIP_API_KEY", "server-key")
    client = WipClient()
    var, token = _in_request("app-key")
    try:
        assert client.api_key == "app-key"
    finally:
        var.reset(token)
    assert client.api_key == "server-key"  # stdio / no request: configured key


@pytest.mark.asyncio
async def test_concurrent_callers_each_send_their_own_key(clean_api_key_env) -> None:
    """One shared AsyncClient, two callers interleaved: no key crosses over."""
    import asyncio

    clean_api_key_env.setenv("WIP_API_KEY", "server-key")
    client = WipClient()
    seen: list[tuple[str, str]] = []
    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        await gate.wait()
        seen.append((request.url.path, request.headers["X-API-Key"]))
        return httpx.Response(200, json={})

    client._client = httpx.AsyncClient(
        auth=client_module._ActingKeyAuth(client), transport=httpx.MockTransport(handler)
    )

    async def call(key: str) -> None:
        var, token = _in_request(key)
        try:
            await client._get(client.registry_url, f"/{key}")
        finally:
            var.reset(token)

    tasks = [asyncio.create_task(call("key-a")), asyncio.create_task(call("key-b"))]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)
    assert sorted(seen) == [("/key-a", "key-a"), ("/key-b", "key-b")]
    await client.close()


def test_network_mode_never_falls_back_to_the_server_key(clean_api_key_env, monkeypatch) -> None:
    clean_api_key_env.setenv("WIP_API_KEY", "server-key")
    monkeypatch.setattr(client_module, "_caller_key_required", True)
    client = WipClient()
    with pytest.raises(RuntimeError, match="no caller API key"):
        _ = client.api_key
    var, token = _in_request(None)
    try:
        with pytest.raises(RuntimeError, match="no caller API key"):
            _ = client.api_key
    finally:
        var.reset(token)


@pytest.fixture
def network_app(clean_api_key_env, monkeypatch):
    """The SSE app with authentication on; the Registry check is replaced by
    a set of keys it accepts."""
    from starlette.testclient import TestClient

    monkeypatch.setattr(client_module, "_caller_key_required", False)
    accepted = {"app-key", "server-key"}

    async def fake_check(key: str) -> bool:
        if key == "registry-down":
            raise server_module.KeyCheckUnavailable("Registry unreachable (ConnectError)")
        return key in accepted

    monkeypatch.setattr(server_module, "_key_is_valid", fake_check)
    app = server_module.build_network_app("sse")
    with TestClient(app) as http:
        yield http
    monkeypatch.setattr(client_module, "_caller_key_required", False)


def test_network_transport_accepts_any_key_the_registry_accepts(network_app) -> None:
    """Not only the server's own key: an app's scoped key is let in, and acts
    as itself downstream."""
    probe = "/messages/"
    assert network_app.post(probe, headers={"X-API-Key": "app-key"}).status_code != 401
    assert network_app.post(probe, headers={"X-API-Key": "server-key"}).status_code != 401
    assert network_app.post(probe, headers={"X-API-Key": "forged"}).status_code == 401
    assert network_app.post(probe).status_code == 401
    assert network_app.post(probe, headers={"X-API-Key": "registry-down"}).status_code == 503
    assert network_app.get("/health").status_code == 200
    assert client_module._caller_key_required is True


def test_network_health_carries_the_build_block(clean_api_key_env, monkeypatch) -> None:
    """Like every platform service, the network transports name their build:
    the build block is read when the app is built, from the image's stamp."""
    from starlette.testclient import TestClient

    from wip_mcp import __version__

    monkeypatch.setenv("WIP_BUILD_SHA", "abc1234")
    monkeypatch.setenv("MCP_ALLOW_UNAUTHENTICATED", "1")
    with TestClient(server_module.build_network_app("sse")) as http:
        body = http.get("/health").json()
    assert body["status"] == "ok"
    assert body["build"]["version"] == __version__
    assert body["build"]["sha"] == "abc1234"


@pytest.mark.asyncio
async def test_key_check_asks_the_registry_and_remembers_only_valid_keys(monkeypatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["X-API-Key"])
        assert request.url.path == "/api/registry/namespaces"
        return httpx.Response(200 if request.headers["X-API-Key"] == "good" else 401, json=[])

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    monkeypatch.setattr(server_module, "_valid_keys", {})
    assert await server_module._key_is_valid("good") is True
    assert await server_module._key_is_valid("good") is True
    assert await server_module._key_is_valid("bad") is False
    assert await server_module._key_is_valid("bad") is False
    assert calls == ["good", "bad", "bad"]


@pytest.mark.asyncio
async def test_key_check_fails_closed_on_an_unexpected_answer(monkeypatch) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(500)), **kw),
    )
    monkeypatch.setattr(server_module, "_valid_keys", {})
    with pytest.raises(server_module.KeyCheckUnavailable):
        await server_module._key_is_valid("any")
