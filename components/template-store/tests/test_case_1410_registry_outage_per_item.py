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
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient

from template_store.models.template import Template
from template_store.services import template_service
from wip_auth.registry_client import RegistryUnavailableError

API = "/api/template-store/templates"


def _declaration(value: str, label: str | None = None) -> dict[str, Any]:
    return {
        "namespace": "wip", "value": value, "label": label or value,
        "identity_fields": ["code"],
        "fields": [{"name": "code", "label": "Code", "type": "string", "mandatory": True}],
    }


async def _create(client: AsyncClient, headers: dict, *values: str) -> list[dict]:
    resp = await client.post(
        API, headers=headers, json=[_declaration(v) for v in values],
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


async def _exists(template_id: str) -> bool:
    return await Template.find_one({"template_id": template_id}) is not None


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
