"""CASE-1422 — the sync_strategy spread is best-effort, never the write's undo.

The spread to the template's other versions runs after the write that set the
strategy has landed. A failure there used to answer the caller with an error for
a write that had happened, and drop TEMPLATE_UPDATED, leaving the versions
disagreeing with nothing said about it. Now:

- the write answers as itself (updated, with its event published — a draft
  excepted, since drafts announce nothing until activation) and the failed
  spread is a warning naming the versions left behind;
- the spread is idempotent, so a later write naming the strategy realigns them,
  and a repeat of the stored config repairs the versions left behind on either
  door — saying what it aligned, moving the aligned rows' change stamp and
  publishing one TEMPLATE_UPDATED so the consumers caching the strategy drop it;
- a spread that succeeds and aligns nothing adds no warning and publishes nothing.
"""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from template_store.models.template import Template
from template_store.services.document_store_client import set_document_store_client
from template_store.services.nats_client import EventType

from .test_case_711_guardrails import TEMPLATES, _payload, _post, _StubDocStore

CODE = {"name": "code", "label": "Code", "type": "string", "mandatory": True}
NOTE = {"name": "note", "label": "Note", "type": "string", "mandatory": False}

_SPREAD_DOWN = RuntimeError("the store refused the update")
_PUBLISH = "template_store.services.template_service.publish_template_event"


@pytest.fixture(autouse=True)
def _doc_store():
    set_document_store_client(_StubDocStore(stats={
        "total_live_docs": 0, "docs_per_version": {}, "field_nonempty_counts": {},
    }))
    yield
    set_document_store_client(None)


async def _strategies(template_id: str) -> dict[int, str]:
    rows = await Template.find({"template_id": template_id}).to_list()
    return {t.version: (t.reporting.sync_strategy if t.reporting else "latest_only") for t in rows}


async def _stamps(template_id: str) -> dict[int, object]:
    rows = await Template.find({"template_id": template_id}).to_list()
    return {t.version: t.updated_at for t in rows}


async def _two_versions(client: AsyncClient, auth_headers: dict, value: str) -> str:
    result = await _post(client, auth_headers, [
        _payload(value, fields=[CODE], reporting={"sync_strategy": "all_versions"}),
        _payload(value, fields=[CODE, NOTE], reporting={"sync_strategy": "all_versions"}),
    ])
    return result["results"][0]["id"]


async def _leave_a_gap(client: AsyncClient, auth_headers: dict, tid: str) -> None:
    """v2 → latest_only with the spread failing, so v1 is left on all_versions."""
    with patch("template_store.services.template_service.TemplateService._one_sync_strategy",
               new=AsyncMock(side_effect=_SPREAD_DOWN)):
        await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])
    assert await _strategies(tid) == {1: "all_versions", 2: "latest_only"}


@pytest.mark.asyncio
async def test_a_failed_spread_reports_the_write_that_landed(client: AsyncClient, auth_headers: dict):
    tid = await _two_versions(client, auth_headers, "SPREAD1_1422")

    with (
        patch("template_store.services.template_service.TemplateService._one_sync_strategy",
              new=AsyncMock(side_effect=_SPREAD_DOWN)),
        patch("template_store.services.template_service.publish_template_event",
              new=AsyncMock()),
    ):
        resp = await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])

    assert resp.status_code == 200, resp.text
    item = resp.json()["results"][0]
    assert item["status"] == "updated", item
    assert not item.get("error_code"), item
    assert [w for w in item["warnings"] if "may not have reached all" in w], item
    # The in-place change stands; only the sibling is left behind.
    assert await _strategies(tid) == {1: "all_versions", 2: "latest_only"}


@pytest.mark.asyncio
async def test_a_failed_spread_still_publishes_the_update_event(client: AsyncClient, auth_headers: dict):
    tid = await _two_versions(client, auth_headers, "SPREAD2_1422")

    with (
        patch("template_store.services.template_service.TemplateService._one_sync_strategy",
              new=AsyncMock(side_effect=_SPREAD_DOWN)),
        patch("template_store.services.template_service.publish_template_event",
              new=AsyncMock()) as publish,
    ):
        await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])

    publish.assert_awaited_once()
    assert publish.await_args.args[0] == EventType.TEMPLATE_UPDATED
    assert publish.await_args.args[1]["version"] == 2


@pytest.mark.asyncio
async def test_a_failed_spread_on_a_new_version_still_versions_and_publishes(
    client: AsyncClient, auth_headers: dict,
):
    first = (await _post(client, auth_headers, [_payload("SPREAD3_1422", fields=[CODE])]))["results"][0]

    with (
        patch("template_store.services.template_service.TemplateService._one_sync_strategy",
              new=AsyncMock(side_effect=_SPREAD_DOWN)),
        patch("template_store.services.template_service.publish_template_event",
              new=AsyncMock()) as publish,
    ):
        result = await _post(client, auth_headers, [
            _payload("SPREAD3_1422", fields=[CODE, NOTE], reporting={"sync_strategy": "all_versions"}),
        ])

    item = result["results"][0]
    assert item["status"] == "updated", item
    assert item["is_new_version"] is True
    assert [w for w in item["warnings"] if "may not have reached all" in w], item
    assert publish.await_args.args[0] == EventType.TEMPLATE_UPDATED
    assert await _strategies(first["id"]) == {1: "latest_only", 2: "all_versions"}


@pytest.mark.asyncio
async def test_a_later_write_naming_the_strategy_realigns_the_left_behind_version(
    client: AsyncClient, auth_headers: dict,
):
    tid = await _two_versions(client, auth_headers, "SPREAD4_1422")
    await _leave_a_gap(client, auth_headers, tid)

    # The same write again: nothing to change on v2, but the strategy is still
    # enforced for the template, and the answer names what it aligned.
    resp = await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
    ])

    item = resp.json()["results"][0]
    assert item["status"] == "unchanged", item
    assert [w for w in item["warnings"] if "was applied to 1 other version" in w], item
    assert await _strategies(tid) == {1: "latest_only", 2: "latest_only"}


@pytest.mark.asyncio
async def test_the_noop_repair_moves_the_stamp_of_the_versions_it_aligned(
    client: AsyncClient, auth_headers: dict,
):
    """The repair is a write to v1, so v1's stamp moves: the document store
    caches a template version until the namespace stamp (count:max(updated_at))
    moves, and would otherwise go on hashing v1 by the strategy it read before.
    v2 was not touched, so its stamp stands."""
    tid = await _two_versions(client, auth_headers, "SPREAD6_1422")
    await _leave_a_gap(client, auth_headers, tid)
    before = await _stamps(tid)

    await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
    ])

    after = await _stamps(tid)
    assert after[1] > before[1], after
    assert after[2] == before[2], after


@pytest.mark.asyncio
async def test_the_noop_repair_publishes_one_update_event(client: AsyncClient, auth_headers: dict):
    """reporting-sync clears its template cache on template events only, so a
    repair that published nothing leaves it syncing the aligned version with the
    strategy it cached before."""
    tid = await _two_versions(client, auth_headers, "SPREAD7_1422")
    await _leave_a_gap(client, auth_headers, tid)

    with patch(_PUBLISH, new=AsyncMock()) as publish:
        resp = await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])

    item = resp.json()["results"][0]
    assert item["status"] == "unchanged", item
    publish.assert_awaited_once()
    assert publish.await_args.args[0] == EventType.TEMPLATE_UPDATED
    payload = publish.await_args.args[1]
    assert payload["template_id"] == tid
    # The event carries the strategy the siblings were aligned to.
    assert payload["reporting"]["sync_strategy"] == "latest_only"


@pytest.mark.asyncio
async def test_a_noop_that_aligned_nothing_stamps_nothing_and_publishes_nothing(
    client: AsyncClient, auth_headers: dict,
):
    tid = await _two_versions(client, auth_headers, "SPREAD8_1422")
    await _leave_a_gap(client, auth_headers, tid)
    await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
    ])
    before = await _stamps(tid)

    with patch(_PUBLISH, new=AsyncMock()) as publish:
        resp = await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])

    item = resp.json()["results"][0]
    assert item["status"] == "unchanged", item
    assert not item.get("warnings"), item
    publish.assert_not_awaited()
    assert await _stamps(tid) == before


@pytest.mark.asyncio
async def test_a_seed_repost_on_the_upsert_door_repairs_the_left_behind_version(
    client: AsyncClient, auth_headers: dict,
):
    """The release note's promise covers POST /templates too: a bootstrap re-run
    of an unchanged body that names the strategy closes the gap and says so."""
    v2 = _payload("SPREAD9_1422", fields=[CODE, NOTE], reporting={"sync_strategy": "latest_only"})
    tid = (await _post(client, auth_headers, [
        _payload("SPREAD9_1422", fields=[CODE], reporting={"sync_strategy": "all_versions"}),
    ]))["results"][0]["id"]
    with patch("template_store.services.template_service.TemplateService._one_sync_strategy",
               new=AsyncMock(side_effect=_SPREAD_DOWN)):
        first = (await _post(client, auth_headers, [v2]))["results"][0]
    assert first["status"] == "updated", first
    assert await _strategies(tid) == {1: "all_versions", 2: "latest_only"}

    with patch(_PUBLISH, new=AsyncMock()) as publish:
        repost = (await _post(client, auth_headers, [v2]))["results"][0]

    assert repost["status"] == "unchanged", repost
    assert repost["version"] == 2
    assert [w for w in repost["warnings"] if "was applied to 1 other version" in w], repost
    assert await _strategies(tid) == {1: "latest_only", 2: "latest_only"}
    publish.assert_awaited_once()
    assert publish.await_args.args[0] == EventType.TEMPLATE_UPDATED


@pytest.mark.asyncio
async def test_a_spread_that_succeeds_says_nothing(client: AsyncClient, auth_headers: dict):
    tid = await _two_versions(client, auth_headers, "SPREAD5_1422")
    assert await _strategies(tid) == {1: "all_versions", 2: "all_versions"}

    result = await _post(client, auth_headers, [
        _payload("SPREAD5_1422", fields=[CODE, NOTE, {**NOTE, "name": "extra"}],
                 reporting={"sync_strategy": "latest_only"}),
    ])
    assert not result["results"][0].get("warnings"), result["results"][0]

    # A repeat of the stored config on an aligned template stays silent too.
    resp = await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
    ])
    item = resp.json()["results"][0]
    assert item["status"] == "unchanged", item
    assert not item.get("warnings"), item


@pytest.mark.asyncio
async def test_an_in_place_reporting_change_on_a_draft_announces_nothing(
    client: AsyncClient, auth_headers: dict,
):
    """A draft is not in service: every spread path holds the create path's draft
    rule, and activation is what announces the template."""
    tid = (await _post(client, auth_headers, [
        _payload("SPREAD10_1422", fields=[CODE],
                 reporting={"sync_strategy": "all_versions"}, status="draft"),
    ]))["results"][0]["id"]
    assert (await Template.find_one({"template_id": tid, "version": 1})).status == "draft"

    with patch(_PUBLISH, new=AsyncMock()) as publish:
        item = (await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])).json()["results"][0]

    assert item["status"] == "updated", item
    # The write stands on its own; only its announcement is withheld.
    assert await _strategies(tid) == {1: "latest_only"}
    publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_same_in_place_reporting_change_on_an_active_template_announces_once(
    client: AsyncClient, auth_headers: dict,
):
    """A draft is the only thing that silences this path: an active template's
    reporting change keeps its event."""
    tid = (await _post(client, auth_headers, [
        _payload("SPREAD11_1422", fields=[CODE], reporting={"sync_strategy": "all_versions"}),
    ]))["results"][0]["id"]

    with patch(_PUBLISH, new=AsyncMock()) as publish:
        item = (await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])).json()["results"][0]

    assert item["status"] == "updated", item
    publish.assert_awaited_once()
    assert publish.await_args.args[0] == EventType.TEMPLATE_UPDATED


@pytest.mark.asyncio
async def test_the_failure_warning_claims_only_what_it_knows(
    client: AsyncClient, auth_headers: dict,
):
    """The spread is two writes — align the siblings that carry a reporting
    config, then give the strategy to the versions that carry none — so a failure
    can leave the first one landed. The warning cannot claim none of it spread."""
    tid = await _two_versions(client, auth_headers, "SPREAD12_1422")

    with (
        patch("template_store.services.template_service.TemplateService._one_sync_strategy",
              new=AsyncMock(side_effect=_SPREAD_DOWN)),
        patch(_PUBLISH, new=AsyncMock()),
    ):
        resp = await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])

    warnings = [
        w for w in resp.json()["results"][0]["warnings"]
        if "is set on version" in w
    ]
    assert len(warnings) == 1, resp.json()["results"][0]
    assert "may not have reached all of its other versions" in warnings[0], warnings
    assert "could not be propagated" not in warnings[0], warnings
