"""The gate on an unresolvable template answers the calling door's own miss.

_gate_unresolvable takes the door's miss text because the doors' misses differ:
GET /{template_id} builds its miss from the request (for a key that resolves in
one namespace that is "Could not resolve template_id …", otherwise "Template not
found") and GET /by-value/{value}/versions/{version} answers "Template version
not found". The branch for a template whose stored form the second lookup did not
find answered "Template not found" whatever the door passed.

Provenance: CASE-1499 (review of 73b29b96, R3).
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from template_store.api import templates as templates_api
from template_store.services.errors import TemplateUnresolvable
from wip_auth.models import UserIdentity

CALLER = UserIdentity(user_id="u", username="u", auth_method="api_key")
HIDDEN_NS = "xns-closed"
DOOR_MISSES = [
    "Template not found",
    "Could not resolve template_id 'GATE_1499' in namespace 'wip'",
    "Template version not found",
]


def _unresolvable() -> TemplateUnresolvable:
    return TemplateUnresolvable("the parent is gone", "missing_parent")


def _closed_off() -> patch:
    """The caller reads every namespace but HIDDEN_NS."""

    async def permission(_identity, namespace):
        return "none" if namespace == HIDDEN_NS else "read"

    return patch("wip_auth.permissions.resolve_permission", side_effect=permission)


@pytest.mark.asyncio
@pytest.mark.parametrize("not_found", DOOR_MISSES)
async def test_a_template_whose_stored_form_is_not_found_answers_the_door_miss(not_found: str):
    with patch.object(templates_api, "require_current_identity", return_value=CALLER), \
            pytest.raises(HTTPException) as raised:
        await templates_api._gate_unresolvable(_unresolvable(), None, not_found)

    assert raised.value.status_code == 404
    assert raised.value.detail == not_found


@pytest.mark.asyncio
@pytest.mark.parametrize("not_found", DOOR_MISSES)
async def test_a_template_in_an_unreadable_namespace_answers_the_door_miss(not_found: str):
    raw = SimpleNamespace(namespace=HIDDEN_NS)
    with patch.object(templates_api, "require_current_identity", return_value=CALLER), \
            _closed_off(), \
            pytest.raises(HTTPException) as raised:
        await templates_api._gate_unresolvable(_unresolvable(), raw, not_found)

    assert raised.value.status_code == 404
    assert raised.value.detail == not_found


@pytest.mark.asyncio
async def test_a_readable_template_still_gets_the_unresolvable_answer():
    raw = SimpleNamespace(namespace="wip")
    with patch.object(templates_api, "require_current_identity", return_value=CALLER), \
            _closed_off(), \
            pytest.raises(TemplateUnresolvable):
        await templates_api._gate_unresolvable(_unresolvable(), raw, "Template not found")
