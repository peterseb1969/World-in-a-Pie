"""A template's family is told only as far as the caller can read.

/children, /descendants and /dependencies gate read on the template asked
about. What they return comes from every namespace: a template of a
namespace the caller cannot read, extending one they can (a shared `wip`
template, the usual pattern), was listed with its whole definition, or named.
Each route now returns only templates in namespaces the caller can read,
judged per namespace as the door judges the template asked about, so an
archived namespace the caller reads counts. /dependencies names only
readable children to every caller; it gives the counts a deactivation is
judged by (every namespace) only to a caller who may deactivate the template
(write on its namespace), and visible-only counts, marked
`counts_scope: "readable"`, to anyone else. The delete guards keep counting
every child.

Keys (tests/conftest.py, grants answered as declared): `test_wip_reader_key`
reads `wip` only; `test_wip_admin_key` administers `wip` only. Neither can
read `xns-closed`, where the hidden templates live.
"""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from template_store.services.dependency_service import DependencyService
from wip_auth import permissions

API = "/api/template-store/templates"
READER = {"X-API-Key": "test_wip_reader_key"}
WIP_ADMIN = {"X-API-Key": "test_wip_admin_key"}
XNS_ONLY = {"X-API-Key": "test_xns_only_key"}  # reads 'xns-closed' only


async def _template(client: AsyncClient, headers: dict, namespace: str, value: str,
                    extends: str | None = None, fields: list | None = None) -> str:
    # a child declares only its own fields: each template's is named after it
    own = value.lower()
    item: dict = {"namespace": namespace, "value": value, "label": value,
                  "fields": fields or [{"name": own, "label": value, "type": "string"}]}
    if extends:
        item["extends"] = extends
        item["extends_version"] = 1
    r = await client.post(API, headers=headers, json=[item])
    result = r.json()["results"][0]
    assert result["status"] in ("created", "updated"), result
    return result["id"]


async def _family(client: AsyncClient, auth_headers: dict) -> dict[str, str]:
    """`wip` PARENT, extended by a readable child in `wip` and a hidden one in
    `xns-closed`; the hidden one is extended by a readable grandchild."""
    parent = await _template(client, auth_headers, "wip", "FAM_PARENT")
    return {
        "parent": parent,
        "seen": await _template(client, auth_headers, "wip", "FAM_SEEN", parent),
        "hidden": (hidden := await _template(client, auth_headers, "xns-closed", "FAM_HIDDEN", parent)),
        "grandchild": await _template(client, auth_headers, "wip", "FAM_GRAND", hidden),
    }


def _values(resp) -> set[str]:
    assert resp.status_code == 200, resp.text
    return {t["value"] for t in resp.json()["items"]}


@pytest.mark.asyncio
async def test_children_leave_out_a_child_the_caller_cannot_read(client, auth_headers):
    fam = await _family(client, auth_headers)
    reader = await client.get(f"{API}/{fam['parent']}/children", headers=READER)
    assert _values(reader) == {"FAM_SEEN"}
    assert reader.json()["total"] == 1
    # an administrator still sees both
    assert _values(await client.get(f"{API}/{fam['parent']}/children", headers=auth_headers)) == {
        "FAM_SEEN", "FAM_HIDDEN",
    }


@pytest.mark.asyncio
async def test_descendants_leave_out_hidden_ones_and_still_find_what_lies_below_them(
    client, auth_headers,
):
    fam = await _family(client, auth_headers)
    reader = await client.get(f"{API}/{fam['parent']}/descendants", headers=READER)
    # the readable grandchild under the hidden child is the caller's to see
    assert _values(reader) == {"FAM_SEEN", "FAM_GRAND"}


@pytest.mark.asyncio
async def test_descendants_list_each_template_once_not_each_version(client, auth_headers):
    fam = await _family(client, auth_headers)
    # a second version of the readable child
    await _template(client, auth_headers, "wip", "FAM_SEEN", fam["parent"], fields=[
        {"name": "fam_seen", "label": "FAM_SEEN", "type": "string"},
        {"name": "extra", "label": "Extra", "type": "string"},
    ])
    resp = await client.get(f"{API}/{fam['parent']}/descendants", headers=auth_headers)
    items = resp.json()["items"]
    assert sorted(t["value"] for t in items) == ["FAM_GRAND", "FAM_HIDDEN", "FAM_SEEN"]
    assert resp.json()["total"] == 3
    # the latest version, as /children gives
    assert {t["value"]: t["version"] for t in items}["FAM_SEEN"] == 2


@pytest.mark.asyncio
async def test_a_reader_gets_counts_and_names_of_readable_dependents_only(client, auth_headers):
    fam = await _family(client, auth_headers)
    counted = AsyncMock(return_value=4)
    with patch.object(DependencyService, "_get_document_count", counted):
        resp = await client.get(f"{API}/{fam['parent']}/dependencies", headers=READER)
    assert resp.status_code == 200, resp.text
    deps = resp.json()
    assert deps["counts_scope"] == "readable"
    assert deps["child_template_count"] == 1
    assert [c["value"] for c in deps["child_templates"]] == ["FAM_SEEN"]
    assert "FAM_HIDDEN" not in resp.text and fam["hidden"] not in resp.text
    # documents counted in the caller's namespaces only, one count each
    assert [c.kwargs.get("namespace") for c in counted.await_args_list] == ["wip"]
    assert deps["document_count"] == 4
    # partial counts never claim a deactivation would go through
    assert deps["can_deactivate"] is False


@pytest.mark.asyncio
async def test_a_caller_who_may_deactivate_gets_every_count_but_only_readable_names(
    client, auth_headers,
):
    fam = await _family(client, auth_headers)
    counted = AsyncMock(return_value=7)
    with patch.object(DependencyService, "_get_document_count", counted):
        resp = await client.get(f"{API}/{fam['parent']}/dependencies", headers=WIP_ADMIN)
    deps = resp.json()
    assert deps["counts_scope"] == "all"
    # the hidden child is counted, as the deactivation is judged by it ...
    assert deps["child_template_count"] == 2
    # ... but not named: the writer cannot read its namespace
    assert [c["value"] for c in deps["child_templates"]] == ["FAM_SEEN"]
    assert "FAM_HIDDEN" not in resp.text and fam["hidden"] not in resp.text
    assert [c.kwargs.get("namespace") for c in counted.await_args_list] == [None]
    assert deps["document_count"] == 7
    assert deps["can_deactivate"] is False  # it has children


@pytest.mark.asyncio
async def test_a_child_hidden_from_the_deleter_still_blocks_the_delete(client, auth_headers):
    parent = await _template(client, auth_headers, "wip", "FAM_LONE_PARENT")
    await _template(client, auth_headers, "xns-closed", "FAM_LONE_HIDDEN", parent)
    with patch.object(DependencyService, "_get_document_count", AsyncMock(return_value=0)):
        resp = await client.request(
            "DELETE", API, headers=WIP_ADMIN, json=[{"id": parent, "version": 1}],
        )
    result = resp.json()["results"][0]
    assert result["status"] == "error", result
    assert result["details"] == {"rule": "has_children"}


@pytest.fixture
def xns_closed_archived(monkeypatch):
    """'xns-closed' archived, as the Registry answers it: read on it still
    holds (only a locked namespace answers "none"), but the accessible-
    namespaces list a non-administrator gets names active namespaces only
    (registry api/grants.py, the non-superadmin branch)."""
    answer = permissions._fetch_accessible_from_registry

    async def active_only(identity):
        return [ns for ns in await answer(identity) if ns != "xns-closed"]

    monkeypatch.setattr(permissions, "_fetch_accessible_from_registry", active_only)
    permissions.clear_permission_cache()


@pytest.mark.asyncio
async def test_a_reader_of_an_archived_namespace_still_gets_its_family(
    client, auth_headers, xns_closed_archived,
):
    parent = await _template(client, auth_headers, "xns-closed", "ARC_PARENT")
    child = await _template(client, auth_headers, "xns-closed", "ARC_CHILD", parent)
    await _template(client, auth_headers, "xns-closed", "ARC_GRAND", child)
    assert _values(await client.get(f"{API}/{parent}/children", headers=XNS_ONLY)) == {"ARC_CHILD"}
    assert _values(await client.get(f"{API}/{parent}/descendants", headers=XNS_ONLY)) == {
        "ARC_CHILD", "ARC_GRAND",
    }
    with patch.object(DependencyService, "_get_document_count", AsyncMock(return_value=0)):
        deps = (await client.get(f"{API}/{parent}/dependencies", headers=XNS_ONLY)).json()
    assert [c["value"] for c in deps["child_templates"]] == ["ARC_CHILD"]
    assert deps["child_template_count"] == 1
