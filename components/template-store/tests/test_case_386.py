"""Tests for CASE-386 — template-store endpoint permission-enforcement.

CASE-386 added `check_namespace_permission` to the 11 template-store
endpoints that previously skipped it (sibling of CASE-384's def-store /
document-store work). These tests verify two things per endpoint:

1. Admin-passthrough — a gate asks the Registry, and the Registry answers an
   administrator admin, so the new gates must be transparent to admin callers
   (regression protection: we didn't break the happy path).
2. Gate-wiring — the endpoint actually calls into the auth layer. We patch
   `wip_auth.permissions.resolve_permission` to answer "none" everywhere; a
   wired door asks about the template's namespace and reveals nothing of it.

The denial *logic* is covered by CASE-351's Registry-side tests; here we only
assert the API endpoints call into the auth layer at the right point.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from httpx import AsyncClient

BASE = "/api/template-store/templates"


async def _seed(client: AsyncClient, auth_headers: dict, value: str) -> str:
    """Create a minimal template in the wip namespace; return its template_id."""
    resp = await client.post(
        BASE,
        json=[{"namespace": "wip", "value": value, "label": f"{value} label"}],
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["results"][0]["id"]


# Each spec: (label, callable(client, headers, tid, value) -> response).
# One spec per newly-gated endpoint.
def _specs():
    async def get_template(c, h, tid, v):
        return await c.get(f"{BASE}/{tid}", headers=h)

    async def get_template_raw(c, h, tid, v):
        return await c.get(f"{BASE}/{tid}/raw", headers=h)

    async def get_template_by_value_raw(c, h, tid, v):
        return await c.get(f"{BASE}/by-value/{v}/raw", params={"namespace": "wip"}, headers=h)

    async def get_template_by_value_and_version(c, h, tid, v):
        return await c.get(f"{BASE}/by-value/{v}/versions/1", headers=h)

    async def update_templates(c, h, tid, v):
        return await c.put(BASE, json=[{"template_id": tid, "label": "updated"}], headers=h)

    async def get_template_dependencies(c, h, tid, v):
        return await c.get(f"{BASE}/{tid}/dependencies", headers=h)

    async def delete_templates(c, h, tid, v):
        return await c.request("DELETE", BASE, json=[{"id": tid}], headers=h)

    async def validate_template(c, h, tid, v):
        return await c.post(f"{BASE}/{tid}/validate", headers=h)

    async def cascade_template(c, h, tid, v):
        return await c.post(f"{BASE}/{tid}/cascade", headers=h)

    async def get_template_children(c, h, tid, v):
        return await c.get(f"{BASE}/{tid}/children", headers=h)

    async def get_template_descendants(c, h, tid, v):
        return await c.get(f"{BASE}/{tid}/descendants", headers=h)

    async def get_namespace_template_stamp(c, h, tid, v):
        # The stamp reveals namespace existence + template activity, so it is
        # grant-gated like any other namespaced read (quality-audit
        # permission-enforcement finding).
        return await c.get(f"{BASE}/stamp", params={"namespace": "wip"}, headers=h)

    return [
        ("get_template", get_template),
        ("get_template_raw", get_template_raw),
        ("get_template_by_value_raw", get_template_by_value_raw),
        ("get_template_by_value_and_version", get_template_by_value_and_version),
        ("update_templates", update_templates),
        ("get_template_dependencies", get_template_dependencies),
        ("delete_templates", delete_templates),
        ("validate_template", validate_template),
        ("cascade_template", cascade_template),
        ("get_template_children", get_template_children),
        ("get_template_descendants", get_template_descendants),
        ("get_namespace_template_stamp", get_namespace_template_stamp),
    ]


SPECS = _specs()
_IDS = [label for label, _ in SPECS]


@pytest.mark.parametrize("label,call", SPECS, ids=_IDS)
@pytest.mark.asyncio
async def test_admin_passthrough(label, call, client: AsyncClient, auth_headers: dict):
    """Admin keys pass the new gate — the Registry answers an administrator
    admin — so every endpoint CASE-386 gated still returns 200 for an admin
    caller."""
    value = f"CASE386_ADMIN_{label.upper()}"
    tid = await _seed(client, auth_headers, value)

    resp = await call(client, auth_headers, tid, value)
    assert resp.status_code == 200, f"{label}: {resp.status_code} {resp.text}"


@pytest.mark.parametrize("label,call", SPECS, ids=_IDS)
@pytest.mark.asyncio
async def test_gate_is_wired(label, call, client: AsyncClient, auth_headers: dict):
    """The endpoint asks the auth layer about the template's namespace, and
    for a caller who cannot see it reveals nothing of the template.

    `wip_auth.permissions.resolve_permission` — the one place every gate
    asks — is patched to answer "none" for every namespace, so an
    administrator's own standing cannot hide a missing gate. A wired door then
    answers as for an id that names nothing: a 404, an empty list, a not_found
    validation or a per-item error, never the template itself.
    """
    value = f"CASE386_WIRED_{label.upper()}"
    tid = await _seed(client, auth_headers, value)
    asked: list[str] = []

    async def invisible(identity, namespace):
        asked.append(namespace)
        return "none"

    with patch("wip_auth.permissions.resolve_permission", side_effect=invisible):
        resp = await call(client, auth_headers, tid, value)
    assert "wip" in asked, f"{label} never asked about the template's namespace"
    assert f"{value} label" not in resp.text, f"{label} revealed the template: {resp.text}"
    body = resp.json()
    if resp.status_code == 200 and isinstance(body, dict) and "results" in body:
        assert all(r["status"] == "error" for r in body["results"]), f"{label} wrote: {body}"
