"""A bare document reference narrows by target_templates over every bearer.

The Registry lists at most 20 candidates. A value that more than 20 entries
carry (other templates' documents register it in their identity synonyms)
used to fail as ambiguous even when the field's target_templates left one
document: narrowing ran only inside the listed 20, and a truncated answer
was never accepted. Now a truncated answer is asked again with the field's
templates, and the decision is made on that complete answer.

The fake Registry below answers as /lookup/candidates does: matches in
creation order, `template_ids` applied before the count and the limit.
"""

import uuid
from typing import Any

import pytest

from document_store.models.document import Document, DocumentStatus

TARGET = "T-COUNTRY"
OTHER = "T-SALE"


class _Registry:
    """Bearers of one value, oldest first: (entry_id, template_id)."""

    def __init__(self, bearers: list[tuple[str, str]]):
        self.bearers = bearers
        self.calls: list[list[str] | None] = []

    async def resolve_candidates(
        self, namespace: str, entity_type: str, value: str,
        limit: int = 20, template_ids: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        self.calls.append(template_ids)
        match = [b for b in self.bearers if template_ids is None or b[1] in template_ids]
        return [{"entry_id": e, "matched_composite_key": {"country": value}} for e, _ in match[:limit]], len(match)


async def _bearer(template_id: str) -> tuple[str, str]:
    document_id = str(uuid.uuid4())
    await Document(
        namespace="wip", document_id=document_id, template_id=template_id,
        template_value=template_id.removeprefix("T-"), template_version=1,
        identity_hash=document_id, version=1, data={}, status=DocumentStatus.ACTIVE,
    ).insert()
    return document_id, template_id


async def _resolve(monkeypatch, bearers: list[tuple[str, str]]) -> tuple[Any, list[dict[str, Any]], _Registry]:
    from document_store.services import registry_client
    from document_store.services.validation_service import ValidationService

    registry = _Registry(bearers)
    monkeypatch.setattr(registry_client, "get_registry_client", lambda: registry)

    async def allowed(self, target_templates, namespace):
        return {TARGET}

    monkeypatch.setattr(ValidationService, "_allowed_template_ids", allowed)
    doc, candidates = await ValidationService()._resolve_bare_document_reference(
        "Japan", "wip", ["COUNTRY"],
    )
    return doc, candidates, registry


@pytest.mark.asyncio
async def test_the_target_resolves_when_twenty_other_documents_carry_the_value(client, monkeypatch):
    target = await _bearer(TARGET)
    others = [await _bearer(OTHER) for _ in range(20)]

    doc, candidates, registry = await _resolve(monkeypatch, [target, *others])

    assert candidates == []
    assert doc.document_id == target[0]
    assert registry.calls == [None, [TARGET]]


@pytest.mark.asyncio
async def test_the_target_resolves_when_it_is_younger_than_the_listed_bearers(client, monkeypatch):
    others = [await _bearer(OTHER) for _ in range(25)]
    target = await _bearer(TARGET)

    doc, candidates, _ = await _resolve(monkeypatch, [*others, target])

    assert candidates == []
    assert doc.document_id == target[0]


@pytest.mark.asyncio
async def test_two_documents_of_the_target_template_stay_ambiguous(client, monkeypatch):
    first = await _bearer(TARGET)
    others = [await _bearer(OTHER) for _ in range(22)]
    second = await _bearer(TARGET)

    doc, candidates, _ = await _resolve(monkeypatch, [first, *others, second])

    assert doc is None
    assert [c["document_id"] for c in candidates] == [first[0], second[0]]


@pytest.mark.asyncio
async def test_an_untruncated_answer_asks_the_registry_once(client, monkeypatch):
    target = await _bearer(TARGET)
    others = [await _bearer(OTHER) for _ in range(5)]

    doc, _, registry = await _resolve(monkeypatch, [target, *others])

    assert doc.document_id == target[0]
    assert registry.calls == [None]
