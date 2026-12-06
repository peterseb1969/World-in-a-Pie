"""A business key with an ambiguous identity value is refused as that ambiguity.

A reference given as the target's identity fields resolves those fields'
values like a write does. When one of them is ambiguous (a term name several
terms bear, a reference value several documents carry), the key used to be
read as naming nothing: reference_not_found sent the writer looking for a
missing document. It is now refused with the nested error's own code
(ambiguous_term, ambiguous_reference), the identity field it is in under
details.field, and its candidates; no document is looked up.

A key ambiguous under one target template is refused even when another
template matched: answering with that match would pick for the writer.

A nested value that is missing or invalid still names no document
(test_case_1161_business_key).
"""

from __future__ import annotations

from typing import Any

import pytest

from document_store.services import registry_client as rc
from document_store.services import validation_service as vs
from document_store.services.validation_service import ValidationService

from .test_case_1161_business_key import KEY, TEMPLATE, _Registry, _resolve, _wire, stages  # noqa: F401

CANDIDATES = [{"document_id": "d1"}, {"document_id": "d2"}]


def _ambiguous(monkeypatch, stage: str, code: str) -> None:
    """The named stage (as the ``stages`` fixture set it) also records
    ``code`` on the key's ``code`` field."""
    attribute = {"terms": "_validate_terms", "references": "_validate_references"}[stage]
    real = getattr(ValidationService, attribute)

    async def ambiguous(self, data, template, result, *args, **kwargs):
        await real(self, data, template, result, *args, **kwargs)
        result.add_error(code=code, message=f"'{data['code']}' is ambiguous", field="code",
                         details={"candidates": CANDIDATES})

    monkeypatch.setattr(ValidationService, attribute, ambiguous)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "code"), [
    ("terms", "ambiguous_term"),
    ("references", "ambiguous_reference"),
])
async def test_an_ambiguous_identity_value_is_the_keys_error(monkeypatch, stages, stage, code):  # noqa: F811
    _ambiguous(monkeypatch, stage, code)
    registry = _Registry("doc-1")
    _wire(monkeypatch, TEMPLATE, registry)

    doc, error = await _resolve()

    assert doc is None
    assert error["code"] == code
    assert error["details"] == {"value": KEY, "field": "code", "candidates": CANDIDATES}
    assert "'code'" in error["message"]
    assert registry.asked == []


class _TwoTemplates:
    """T1 is TEMPLATE; T2 has the same identity field."""

    async def get_template(self, template_id):
        return {**TEMPLATE, "template_id": template_id, "value": f"THING_{template_id}"}


@pytest.mark.asyncio
async def test_an_ambiguity_under_one_template_refuses_a_match_under_another(monkeypatch, stages):  # noqa: F811
    async def allowed(self, target_templates, namespace):
        return {"T1", "T2"}

    async def per_template(self, value, template_id, *args) -> tuple[Any, Any]:
        if template_id == "T1":
            return "doc-1", None
        return None, {"code": "ambiguous_reference", "message": "m",
                      "details": {"value": value, "field": "code", "candidates": CANDIDATES}}

    monkeypatch.setattr(ValidationService, "_allowed_template_ids", allowed)
    monkeypatch.setattr(ValidationService, "_business_key_document_id", per_template)
    monkeypatch.setattr(vs, "get_template_store_client", lambda: _TwoTemplates())
    monkeypatch.setattr(rc, "get_registry_client", lambda: _Registry())

    doc, error = await _resolve(targets=("THING_T1", "THING_T2"))
    assert doc is None
    assert error["code"] == "ambiguous_reference"
    assert error["details"]["field"] == "code"
