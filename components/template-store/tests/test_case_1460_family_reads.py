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
`counts_scope: "readable"`, to anyone else. The readable counts are
cross-checked against that same judgement: a namespace the list names but the
caller cannot read is not counted, and a list naming nothing readable leaves
the document count unknown (-1) rather than 0. The delete guards keep counting
every child.

Keys (tests/conftest.py, grants answered as declared): `test_wip_reader_key`
reads `wip` only; `test_wip_admin_key` administers `wip` only. Neither can
read `xns-closed`, where the hidden templates live.
`test_xns_reader_key` writes `wip` and reads `xns-closed`, so it counts two
namespaces without write on the template's own.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from template_store.api import templates as templates_api
from template_store.main import app
from template_store.services.dependency_service import DependencyService
from wip_auth import permissions

API = "/api/template-store/templates"
READER = {"X-API-Key": "test_wip_reader_key"}
WIP_ADMIN = {"X-API-Key": "test_wip_admin_key"}
XNS_ONLY = {"X-API-Key": "test_xns_only_key"}  # reads 'xns-closed' only
XNS_READER = {"X-API-Key": "test_xns_reader_key"}  # writes 'wip', reads 'xns-closed'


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
    """The two permission sources disagree about 'xns-closed': read on it still
    holds (only a locked namespace answers "none"), while the accessible-
    namespaces list the caller gets does not name it. The Registry names
    archived namespaces today (registry api/grants.py), so this states the skew
    between the two 30s caches rather than a rule of the Registry."""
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
    counted = AsyncMock(return_value=0)
    with patch.object(DependencyService, "_get_document_count", counted):
        deps = (await client.get(f"{API}/{parent}/dependencies", headers=XNS_ONLY)).json()
    assert [c["value"] for c in deps["child_templates"]] == ["ARC_CHILD"]
    assert deps["child_template_count"] == 1
    # the names are judged by can_read and survive; the count came from the
    # list, which named nothing readable here, so nothing was counted and the
    # documents stay unknown rather than 0
    assert counted.await_count == 0
    assert deps["document_count"] == -1


@pytest.mark.asyncio
async def test_an_access_list_naming_nothing_readable_is_an_unknown_count(
    client, auth_headers, monkeypatch,
):
    """The accessible-namespaces list and can_read are separate caches. A list
    that names nothing the caller can read sums to nothing, and nothing is not
    "no documents"."""
    parent = await _template(client, auth_headers, "wip", "SCOPE_EMPTY_PARENT")
    monkeypatch.setattr(
        permissions, "_fetch_accessible_from_registry", AsyncMock(return_value=[]),
    )
    permissions.clear_permission_cache()

    counted = AsyncMock(return_value=0)
    with patch.object(DependencyService, "_get_document_count", counted):
        deps = (await client.get(f"{API}/{parent}/dependencies", headers=READER)).json()

    assert deps["counts_scope"] == "readable"
    assert deps["document_count"] == -1
    assert deps["has_dependencies"] is None
    assert deps["can_deactivate"] is False
    assert counted.await_count == 0
    # the blame is the disagreement between the two sources, not Document Store
    assert "read check" in deps["warning_message"]
    assert "Document Store" not in deps["warning_message"]


@pytest.mark.asyncio
async def test_documents_are_counted_only_in_namespaces_can_read_admits(
    client, auth_headers, monkeypatch,
):
    """A list still naming a namespace the caller has lost must not widen the
    count past what the names are filtered by."""
    parent = await _template(client, auth_headers, "wip", "SCOPE_CROSS_PARENT")
    monkeypatch.setattr(
        permissions, "_fetch_accessible_from_registry",
        AsyncMock(return_value=["wip", "xns-closed"]),
    )
    permissions.clear_permission_cache()

    counted = AsyncMock(return_value=3)
    with patch.object(DependencyService, "_get_document_count", counted):
        deps = (await client.get(f"{API}/{parent}/dependencies", headers=READER)).json()

    assert [c.kwargs.get("namespace") for c in counted.await_args_list] == ["wip"]
    assert deps["document_count"] == 3


@pytest.mark.asyncio
async def test_one_namespace_that_did_not_answer_is_named_and_the_total_unknown(
    client, auth_headers,
):
    """A partial sum would understate what depends on the template, so a
    namespace that did not answer leaves the count at -1 and is named."""
    parent = await _template(client, auth_headers, "xns-closed", "SCOPE_PARTIAL_PARENT")

    async def count(template_id, *, namespace=None, **kwargs):
        if namespace == "xns-closed":
            raise RuntimeError("connection refused")
        return 5

    counted = AsyncMock(side_effect=count)
    with patch.object(DependencyService, "_get_document_count", counted):
        deps = (await client.get(f"{API}/{parent}/dependencies", headers=XNS_READER)).json()

    assert deps["counts_scope"] == "readable"
    assert sorted(c.kwargs.get("namespace") for c in counted.await_args_list) == ["wip", "xns-closed"]
    assert deps["document_count"] == -1
    assert deps["has_dependencies"] is None
    assert deps["can_deactivate"] is False
    assert "xns-closed" in deps["warning_message"]
    assert "5 document" not in deps["warning_message"]


@pytest.mark.asyncio
async def test_the_namespace_checks_run_at_once_and_filter_the_same_way(
    client, auth_headers, monkeypatch,
):
    """One can_read per namespace, all of them together: each check waits while
    another is in flight, which a namespace-by-namespace loop cannot show."""
    fam = await _family(client, auth_headers)  # children in 'wip' and 'xns-closed'
    in_flight = 0
    peak = 0

    async def racing(identity, ns):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return ns == "wip"

    monkeypatch.setattr(templates_api, "can_read", racing)
    with patch.object(DependencyService, "_get_document_count", AsyncMock(return_value=2)):
        deps = (await client.get(f"{API}/{fam['parent']}/dependencies", headers=READER)).json()
    assert deps["child_template_count"] == 1
    assert [c["value"] for c in deps["child_templates"]] == ["FAM_SEEN"]
    assert peak == 2, "the two namespaces were asked one after the other"

    peak = 0
    children = await client.get(f"{API}/{fam['parent']}/children", headers=READER)
    assert _values(children) == {"FAM_SEEN"}
    assert peak == 2, "the two namespaces were asked one after the other"


def test_the_served_contract_explains_the_named_children_against_the_count():
    props = app.openapi()["components"]["schemas"]["TemplateDependencies"]["properties"]
    assert "10" in props["child_templates"]["description"]
    assert "child_templates" in props["child_template_count"]["description"]
    assert "counts_scope" in props["child_template_count"]["description"]
