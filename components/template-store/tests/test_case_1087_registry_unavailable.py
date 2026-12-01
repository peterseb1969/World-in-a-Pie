"""A Registry that does not answer is never read as "no such template".

Provenance: CASE-1087. Resolving a template write's `extends` raised
EntityNotFoundError when the Registry was unreachable, the same as a genuine
miss, so the write fell through to the by-value lookups as if the parent were
unknown to the Registry. An outage now refuses the write, named as an outage;
on a bulk create it is reported per item, since what the batch wrote before the
outage stands.
"""

from unittest.mock import patch

import pytest
from httpx import AsyncClient

from template_store.services.reference_validator import (
    RegistryUnavailableError as ValidatorRegistryUnavailableError,
)
from wip_auth import RegistryUnavailableError

_PATCH_TARGET = "template_store.services.template_service.resolve_entity_id"


def test_the_service_uses_the_platform_class():
    assert ValidatorRegistryUnavailableError is RegistryUnavailableError


@pytest.mark.asyncio
async def test_extends_outage_refuses_the_write(client: AsyncClient, auth_headers: dict):
    async def unavailable(*_args, **_kwargs):
        raise RegistryUnavailableError("Registry unavailable (resolve): HTTP 500")

    with patch(_PATCH_TARGET, side_effect=unavailable):
        resp = await client.post(
            "/api/template-store/templates",
            headers=auth_headers,
            json=[{
                "namespace": "wip",
                "value": "OUTAGE_CHILD",
                "label": "child",
                "extends": "SOME_PARENT",
                "extends_version": 1,
                "identity_fields": ["k"],
                "fields": [{"name": "k", "label": "K", "type": "string", "mandatory": True}],
            }],
        )
    # The write is refused and the outage is named as one, never as a missing
    # parent. A bulk create carries it on the item, not on the status: the
    # items before it are committed, so 503 could not be true of this response.
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["failed"] == 1, body
    row = body["results"][0]
    assert row["status"] == "error", row
    assert row["error_code"] == "registry_error", row
    assert row["details"] == {"rule": "registry_unavailable"}, row
    after = await client.get(
        "/api/template-store/templates/by-value/OUTAGE_CHILD",
        headers=auth_headers, params={"namespace": "wip"},
    )
    assert after.status_code == 404, after.text
