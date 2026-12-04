"""A Registry that goes silent mid-batch is refused per item, not as a 503.

Provenance: CASE-1410. Template create, update and delete re-raised a
RegistryUnavailableError, so a batch that had already written items 1 and 2
answered 503 — the status the platform documents as "the request was refused
before anything was written". A caller that retried the batch on that 503
re-applied writes it had already made. The outage is now this item's answer and
every later item's, inside the 200, with the fields document-store already
stamps for it (`registry_error`, `details.rule: registry_unavailable`), and it
is asked of the Registry once per batch. A 503 from these routes now means what
it says: nothing was written.

An item meets the outage at its registration or at its reference gates, and the
batch must latch either way: the gates used to wrap the outage in a
TemplateError, which the item handlers read as this item's refusal, so the
remaining items each paid another timeout and answered under a different rule
than the one these routes promise.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest
from httpx import AsyncClient

from template_store.models.template import Template
from template_store.services import template_service
from template_store.services.inbound_gate import InboundGate
from template_store.services.reference_validator import get_reference_validator
from template_store.services.registry_client import RegistryClient
from wip_auth.registry_client import RegistryUnavailableError

API = "/api/template-store/templates"


def _declaration(
    value: str, label: str | None = None, namespace: str = "wip",
) -> dict[str, Any]:
    return {
        "namespace": namespace, "value": value, "label": label or value,
        "identity_fields": ["code"],
        "fields": [{"name": "code", "label": "Code", "type": "string", "mandatory": True}],
    }


def _referencing(value: str) -> dict[str, Any]:
    """A template naming a terminology, so the write's first Registry call is
    the gate placing that reference rather than the item's registration."""
    declaration = _declaration(value)
    declaration["fields"] = [
        {"name": "code", "label": "Code", "type": "string", "mandatory": True},
        {"name": "status", "label": "Status", "type": "term", "terminology_ref": "COUNTRY"},
    ]
    return declaration


async def _create(client: AsyncClient, headers: dict, *values: str) -> list[dict]:
    resp = await client.post(
        API, headers=headers, json=[_declaration(v) for v in values],
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


async def _exists(template_id: str) -> bool:
    return await Template.find_one({"template_id": template_id}) is not None


async def _written(value: str, namespace: str = "wip") -> bool:
    return await Template.find({"namespace": namespace, "value": value}).count() > 0


def _silent_registry(monkeypatch) -> list[str]:
    """Make the Registry stop answering from now on, and record what it was
    asked anyway.

    A Registry that goes silent fails each call the way its client reports it:
    an entry lookup dies on the transport, so the failure lands on the write's
    reference gate — the first Registry call of the item — rather than on the
    item's registration, which the outage-per-item tests above inject.
    """
    asked: list[str] = []

    async def lookup_entry_namespaces(
        self: RegistryClient, entry_ids: list[str], raise_on_error: bool = False,
    ) -> dict[str, str]:
        asked.append("lookup_entry_namespaces")
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(RegistryClient, "lookup_entry_namespaces", lookup_entry_namespaces)
    return asked


def _silent_namespace(monkeypatch, prefix: str) -> list[str]:
    """The Registry answers every call except the settings lookup of ``prefix``,
    which is how a write into (or into a reference of) that namespace starts its
    isolation check. The failure is the one the client reports for a Registry
    that did not answer it."""
    asked: list[str] = []
    real = RegistryClient.get_namespace

    async def get_namespace(
        self: RegistryClient, namespace: str,
    ) -> dict[str, Any] | None:
        if namespace == prefix:
            asked.append(namespace)
            raise RegistryUnavailableError(
                f"Registry unreachable looking up namespace {namespace}: connection refused",
                "namespace lookup",
            )
        return await real(self, namespace)

    # The validator holds a namespace's settings for a few seconds; a copy left
    # by an earlier test would answer where this test needs the outage.
    get_reference_validator().forget_namespace(prefix)
    monkeypatch.setattr(RegistryClient, "get_namespace", get_namespace)
    return asked


@pytest.fixture
def registry(monkeypatch):
    """The in-process Registry client, with its entry calls counted."""
    client = template_service.get_registry_client()
    counted: dict[str, int] = {"register": 0, "deactivate": 0, "reactivate": 0}

    def fail_on(method: str, key: str, nth: int) -> None:
        """Fail the nth call of ``method`` with an outage; count every call."""
        real = getattr(client, method)

        async def call(*args: Any, **kwargs: Any) -> Any:
            counted[key] += 1
            if counted[key] == nth:
                raise RegistryUnavailableError(f"Registry unavailable ({method}): HTTP 503")
            return await real(*args, **kwargs)

        monkeypatch.setattr(client, method, call)

    client.fail_on = fail_on  # type: ignore[attr-defined]
    client.counted = counted  # type: ignore[attr-defined]
    return client


def _outage_rows(results: list[dict]) -> list[dict]:
    return [r for r in results if r.get("details") == {"rule": "registry_unavailable"}]


@pytest.mark.asyncio
async def test_an_outage_at_the_second_template_refuses_it_and_the_rest(
    client: AsyncClient, auth_headers: dict, registry,
):
    """Item 1 is written and stays written; items 2 and 3 are refused in the
    body of a 200, because a 503 here would claim nothing had been done."""
    registry.fail_on("register_template", "register", 2)

    resp = await client.post(API, headers=auth_headers, json=[
        _declaration(f"C1410_OK_{n}") for n in (1, 2, 3)
    ])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["status"] for r in body["results"]] == ["created", "error", "error"], body
    assert [r["error_code"] for r in body["results"][1:]] == ["registry_error"] * 2
    assert len(_outage_rows(body["results"])) == 2
    assert (body["succeeded"], body["failed"]) == (1, 2)

    assert await _exists(body["results"][0]["id"]) is True
    assert not await _exists(body["results"][1]["id"])
    assert not await _exists(body["results"][2]["id"])


@pytest.mark.asyncio
async def test_the_latched_outage_is_asked_of_the_registry_once(
    client: AsyncClient, auth_headers: dict, registry,
):
    """An outage is one answer per batch: the items after it are refused
    without each waiting out its own Registry timeout."""
    registry.fail_on("register_template", "register", 1)
    body = (await client.post(API, headers=auth_headers, json=[
        _declaration(f"C1410_ONCE_{n}") for n in (1, 2, 3, 4)
    ])).json()
    assert [r["status"] for r in body["results"]] == ["error"] * 4
    assert registry.counted["register"] == 1, registry.counted


@pytest.mark.asyncio
async def test_a_delete_batch_keeps_what_it_deleted_and_refuses_the_rest(
    client: AsyncClient, auth_headers: dict, registry,
):
    created = await _create(client, auth_headers, "C1410_DEL_A", "C1410_DEL_B")
    registry.fail_on("deactivate_entries", "deactivate", 2)

    resp = await client.request(
        "DELETE", API, headers=auth_headers,
        json=[{"id": r["id"], "version": 1} for r in created],
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["status"] for r in body["results"]] == ["deleted", "error"], body
    assert body["results"][1]["error_code"] == "registry_error"
    assert body["results"][1]["details"] == {"rule": "registry_unavailable"}
    # The first template really is retired; the second is untouched.
    assert (await Template.find_one({"template_id": created[0]["id"]})).status == "inactive"
    assert (await Template.find_one({"template_id": created[1]["id"]})).status == "active"


@pytest.mark.asyncio
async def test_an_update_batch_reports_the_outage_on_the_item_not_the_status(
    client: AsyncClient, auth_headers: dict, registry,
):
    """A revival the Registry cannot record is that item's refusal; the batch
    still answers 200 and nothing is written for the refused items."""
    created = await _create(client, auth_headers, "C1410_UPD_A", "C1410_UPD_B")
    for item in created:
        assert await template_service.TemplateService.delete_template(
            item["id"], version=1,
        ) is True
    registry.fail_on("reactivate_entries", "reactivate", 1)

    resp = await client.put(API, headers=auth_headers, json=[
        {"template_id": item["id"], "label": "Revived"} for item in created
    ])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["status"] for r in body["results"]] == ["error", "error"], body
    assert all(r["error_code"] == "registry_error" for r in body["results"])
    assert registry.counted["reactivate"] == 1, registry.counted
    for item in created:
        versions = await Template.find({"template_id": item["id"]}).to_list()
        assert [v.version for v in versions] == [1], versions
        assert versions[0].status == "inactive"


@pytest.mark.asyncio
async def test_an_outage_before_the_batch_starts_is_still_a_503(
    client: AsyncClient, auth_headers: dict,
):
    """The pre-write stage resolves the batch's identifiers with nothing
    written yet: an outage there keeps the whole-request 503 the convention
    reserves for "nothing was done — retry"."""
    async def down(*_args: Any, **_kwargs: Any) -> Any:
        raise RegistryUnavailableError("Registry unavailable (resolve): HTTP 503")

    with patch("template_store.api.templates.resolve_bulk_ids", side_effect=down):
        resp = await client.request(
            "DELETE", API, headers=auth_headers, json=[{"id": "C1410_NEVER", "version": 1}],
        )
    assert resp.status_code == 503, resp.text
    assert resp.json()["error_code"] == "registry_unavailable"


@pytest.mark.asyncio
async def test_an_outage_at_the_inbound_gate_latches_the_batch(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    """The outage an item meets while it is written can arrive at a reference
    gate, not only at registration: the gate learns where a target lives from
    the Registry, and when the Registry stops answering that is the batch's
    outage — named as one, asked once, and refused on every later item."""
    assert await _written("C1410_GATE_B") is False
    asked = _silent_registry(monkeypatch)

    resp = await client.post(API, headers=auth_headers, json=[
        _referencing(f"C1410_GATE_{n}") for n in ("B", "C")
    ])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["status"] for r in body["results"]] == ["error", "error"], body
    assert [r["error_code"] for r in body["results"]] == ["registry_error"] * 2
    assert len(_outage_rows(body["results"])) == 2, body["results"]
    # Item 2 asked the gate, met the outage, and item 3 was refused with it
    # without the Registry being asked again.
    assert asked == ["lookup_entry_namespaces"], asked
    assert (body["succeeded"], body["failed"]) == (0, 2)
    assert await _written("C1410_GATE_B") is False
    assert await _written("C1410_GATE_C") is False


@pytest.mark.asyncio
async def test_an_outage_at_the_outbound_gate_latches_the_batch(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    """The other half of the same gate: the isolation check reads the template
    namespace's own settings. Item 1 is written in 'wip'; 'test-ns' then stops
    answering, so items 2 and 3 are refused with that outage inside the 200."""
    asked = _silent_namespace(monkeypatch, "test-ns")

    resp = await client.post(API, headers=auth_headers, json=[
        _declaration("C1410_ISO_A"),
        _declaration("C1410_ISO_B", namespace="test-ns"),
        _declaration("C1410_ISO_C", namespace="test-ns"),
    ])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["status"] for r in body["results"]] == ["created", "error", "error"], body
    assert len(_outage_rows(body["results"][1:])) == 2, body["results"]
    assert asked == ["test-ns"], asked
    assert (body["succeeded"], body["failed"]) == (1, 2)
    assert await _written("C1410_ISO_A") is True
    assert await _written("C1410_ISO_B", "test-ns") is False
    assert await _written("C1410_ISO_C", "test-ns") is False


@pytest.mark.asyncio
async def test_an_update_batch_latches_the_outage_its_gate_met(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    """``update_template`` runs the same isolation check before it writes a new
    version: an outage there refuses both items and writes no version, instead
    of one item answered as a plain refusal and the next paying its own
    timeout."""
    resp = await client.post(API, headers=auth_headers, json=[
        _declaration(f"C1410_UPG_{n}", namespace="test-ns") for n in ("A", "B")
    ])
    assert resp.status_code == 200, resp.text
    created = resp.json()["results"]
    assert [r["status"] for r in created] == ["created", "created"], created
    asked = _silent_namespace(monkeypatch, "test-ns")

    resp = await client.put(API, headers=auth_headers, json=[
        {"template_id": item["id"], "label": "Renamed"} for item in created
    ])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["status"] for r in body["results"]] == ["error", "error"], body
    assert [r["error_code"] for r in body["results"]] == ["registry_error"] * 2
    assert len(_outage_rows(body["results"])) == 2, body["results"]
    assert asked == ["test-ns"], asked
    for item in created:
        versions = await Template.find({"template_id": item["id"]}).to_list()
        assert [v.version for v in versions] == [1], versions
        assert versions[0].label == item["value"], versions


@pytest.mark.asyncio
async def test_the_inbound_gate_hands_an_outage_back_as_an_outage(monkeypatch):
    """The gate refuses a target it cannot clear either way, but the caller has
    to be able to tell "the namespace said no" from "nobody answered": only the
    second is the batch's outage, so the gate passes it on as the platform's
    outage error rather than as this item's refusal."""
    asked = _silent_namespace(monkeypatch, "test-ns")

    with pytest.raises(RegistryUnavailableError):
        await InboundGate("wip").refuses("test-ns", "0190b000-0000-7000-0000-000000000009")
    assert asked == ["test-ns"], asked


@pytest.mark.asyncio
async def test_a_route_without_items_answers_an_outage_at_the_gate_as_a_503(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    """Activation is where a draft's isolation check lands, and this route has
    no item list to carry the answer on: the outage is the request's answer,
    503 `registry_unavailable`, and the draft stays a draft."""
    created = await client.post(API, headers=auth_headers, json=[
        {**_declaration("C1410_ACT_DRAFT"), "status": "draft"},
    ])
    assert created.status_code == 200, created.text
    template_id = created.json()["results"][0]["id"]
    asked = _silent_namespace(monkeypatch, "wip")

    resp = await client.post(
        f"{API}/{template_id}/activate", headers=auth_headers,
        params={"namespace": "wip"},
    )
    assert resp.status_code == 503, resp.text
    assert resp.json()["error_code"] == "registry_unavailable"
    assert asked == ["wip"], asked
    row = await Template.find_one({"template_id": template_id})
    assert row is not None and row.status == "draft", row
