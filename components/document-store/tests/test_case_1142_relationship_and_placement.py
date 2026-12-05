"""Two write-path gaps.

1. PATCH (and migrate) run the relationship constraints create runs: an edge
   whose source_ref is re-pointed into another namespace is refused with
   cross_namespace_relationship, as POST refuses it.
2. The outbound reference gate gets a template's or terminology's namespace
   from validation, which resolved it, instead of depending on the Registry
   placing the id. (A retired template's entry stays active, so the Registry
   places it; the change matters for an entry the Registry does not place,
   which a strict source would otherwise refuse.)
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from document_store.services.reference_validator import ReferenceValidationError, ReferenceValidator

from .conftest import SAMPLE_TEMPLATES
from .test_reference_gate_lookups import _FakeRegistry, _validator

API = "/api/document-store"


async def _create(client, auth_headers, template, data, namespace="wip") -> dict:
    # The templates live in "wip": an item in another namespace names them
    # "wip:VALUE" (a bare value resolves in the item's own namespace).
    resp = await client.post(f"{API}/documents", headers=auth_headers, json=[{
        "namespace": namespace, "template_id": f"wip:{template}", "data": data,
    }])
    assert resp.status_code == 200, resp.text
    return resp.json()["results"][0]


async def _patch(client, auth_headers, doc_id, body) -> dict:
    resp = await client.patch(f"{API}/documents", headers=auth_headers,
                              json=[{"document_id": doc_id, "patch": body}])
    assert resp.status_code == 200, resp.text
    return resp.json()["results"][0]


@pytest.fixture
def edge_identity_without_source(monkeypatch):
    """An edge type whose identity does not include source_ref, so PATCH may
    change it (the platform's own edge types make it identity, which hides
    the gap)."""
    tpl = next(t for t in SAMPLE_TEMPLATES.values() if t.get("value") == "EXPERIMENT_INPUT")
    monkeypatch.setitem(tpl, "identity_fields", ["role"])
    return tpl


# ---------------------------------------------------------------------------
# 1. PATCH runs the relationship constraints
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_patch_cannot_move_an_edges_source_into_another_namespace(
    client: AsyncClient, auth_headers: dict, edge_identity_without_source,
):
    exp = await _create(client, auth_headers, "EXPERIMENT", {"experiment_id": "EXP-1142", "name": "e"})
    exp2 = await _create(client, auth_headers, "EXPERIMENT", {"experiment_id": "EXP-1142b", "name": "e2"})
    mol = await _create(client, auth_headers, "MOLECULE", {"molecule_id": "MOL-1142", "name": "m"})
    foreign = await _create(client, auth_headers, "EXPERIMENT",
                            {"experiment_id": "EXP-1142-OTHER"}, namespace="other-ns")
    if foreign["status"] != "created":
        pytest.skip(f"test fixture does not support namespace 'other-ns': {foreign}")
    edge = await _create(client, auth_headers, "EXPERIMENT_INPUT", {
        "source_ref": exp["document_id"], "target_ref": mol["document_id"], "role": "r-1142",
    })
    assert edge["status"] == "created", edge

    moved = await _patch(client, auth_headers, edge["document_id"],
                         {"source_ref": foreign["document_id"]})
    assert moved["status"] == "error", moved
    assert moved["error_code"] == "cross_namespace_relationship"
    assert "source_ref" in moved["error"]

    # Re-pointing to a source in the edge's own namespace is an ordinary update.
    ok = await _patch(client, auth_headers, edge["document_id"], {"source_ref": exp2["document_id"]})
    assert ok["status"] == "updated", ok


# ---------------------------------------------------------------------------
# 2. The outbound gate has the namespace of what validation resolved
# ---------------------------------------------------------------------------

STRICT = {"isolation_mode": "strict", "allowed_external_refs": []}
UNPLACED_TEMPLATE = [{"field_path": "kind", "reference_type": "template",
                      "resolved": {"template_id": "T-unplaced"}}]


@pytest.mark.asyncio
async def test_a_referent_nothing_places_is_refused_by_a_strict_source():
    # Neither validation nor the Registry says where it lives, so it cannot
    # be shown to be inside the namespace: a strict source refuses it.
    reg = _FakeRegistry(STRICT, placed={})
    with pytest.raises(ReferenceValidationError) as refused:
        await _validator(reg).validate_document_references(
            document_namespace="appns", template_namespace="appns",
            document_references=UNPLACED_TEMPLATE,
        )
    assert refused.value.violations[0]["entity_id"] == "T-unplaced"
    assert refused.value.violations[0]["rule"] == "unresolved_reference"
    assert refused.value.rule == "unresolved_reference"


@pytest.mark.asyncio
async def test_with_validations_namespace_the_strict_allow_list_applies():
    reg = _FakeRegistry(STRICT, placed={})
    with pytest.raises(ReferenceValidationError) as refused:
        await _validator(reg).validate_document_references(
            document_namespace="appns", template_namespace="appns",
            document_references=UNPLACED_TEMPLATE,
            placements={"T-unplaced": "elsewhere"},
        )
    assert refused.value.violations[0]["namespace"] == "elsewhere"
    assert reg.lookups == []  # nothing left for the Registry to place


@pytest.mark.asyncio
async def test_template_and_terminology_resolution_record_their_namespace():
    from document_store.services.validation_service import ValidationResult, ValidationService

    service = ValidationService()
    result = ValidationResult()
    templates = AsyncMock()
    templates.get_template.return_value = {"template_id": "T-1", "value": "T", "version": 2,
                                           "namespace": "shared", "status": "inactive"}
    terminologies = AsyncMock()
    terminologies.get_terminology.return_value = {"terminology_id": "TL-1", "value": "TL",
                                                  "namespace": "vocab", "status": "active"}
    with patch("document_store.services.validation_service.get_template_store_client",
               return_value=templates), \
         patch("document_store.services.validation_service.get_def_store_client",
               return_value=terminologies), \
         patch("document_store.services.validation_service.gate_refuses",
               AsyncMock(return_value=False)):
        assert await service._resolve_template_reference("T", result, "kind")
        assert await service._resolve_terminology_reference("TL", result, "vocab")
    assert result.referent_namespaces == {"T-1": "shared", "TL-1": "vocab"}


@pytest.mark.asyncio
async def test_create_hands_validations_namespaces_to_the_gate():
    from types import SimpleNamespace

    from document_store.services.document_service import DocumentService

    captured = {}

    class _Recorder(ReferenceValidator):
        async def validate_document_references(self, **kwargs):
            captured.update(kwargs)

    vr = SimpleNamespace(template_namespace="appns", term_references=[], file_references=[],
                         references=UNPLACED_TEMPLATE, identity_values={},
                         referent_namespaces={"T-unplaced": "elsewhere"})
    with patch("document_store.services.document_service.get_reference_validator",
               return_value=_Recorder()):
        await DocumentService()._check_new_references("appns", "TPL", vr, placements={"x": "y"})
    assert captured["placements"] == {"x": "y", "T-unplaced": "elsewhere"}


@pytest.mark.asyncio
async def test_migrate_refuses_an_edge_whose_source_lies_in_another_namespace(
    client: AsyncClient, auth_headers: dict,
):
    """An edge carrying a foreign source (written before the rule, or landed
    by a restore) is not re-pinned as if it were valid."""
    import copy

    from document_store.models.document import Document

    from .conftest import VERSIONED_TEMPLATE_OVERRIDES

    exp = await _create(client, auth_headers, "EXPERIMENT", {"experiment_id": "EXP-1142m", "name": "e"})
    mol = await _create(client, auth_headers, "MOLECULE", {"molecule_id": "MOL-1142m", "name": "m"})
    foreign = await _create(client, auth_headers, "EXPERIMENT",
                            {"experiment_id": "EXP-1142m-OTHER"}, namespace="other-ns")
    if foreign["status"] != "created":
        pytest.skip(f"test fixture does not support namespace 'other-ns': {foreign}")
    edge = await _create(client, auth_headers, "EXPERIMENT_INPUT", {
        "source_ref": exp["document_id"], "target_ref": mol["document_id"], "role": "m",
    })
    assert edge["status"] == "created", edge
    # Plant the foreign source the API now refuses.
    row = await Document.find_one({"document_id": edge["document_id"]})
    await row.set({"data.source_ref": foreign["document_id"]})

    tpl = next(t for t in SAMPLE_TEMPLATES.values() if t.get("value") == "EXPERIMENT_INPUT")
    v2 = copy.deepcopy(tpl)
    v2["version"] = 2
    v2["fields"].append({"name": "note", "label": "Note", "type": "string", "mandatory": False})
    VERSIONED_TEMPLATE_OVERRIDES[(tpl["template_id"], 2)] = v2
    try:
        resp = await client.post(f"{API}/documents/migrate", params={"namespace": "wip"},
                                 headers=auth_headers, json={
            "template_id": "wip:EXPERIMENT_INPUT", "from_version": 1, "to_version": 2, "dry_run": True,
        })
    finally:
        VERSIONED_TEMPLATE_OVERRIDES.clear()
    assert resp.status_code == 200, resp.text
    [item] = [r for r in resp.json()["results"] if r["document_id"] == edge["document_id"]]
    assert item["status"] == "error" and item["error_code"] == "cross_namespace_relationship", item


@pytest.mark.asyncio
async def test_an_unchanged_patch_of_an_edge_with_a_foreign_source_is_refused(
    client: AsyncClient, auth_headers: dict, edge_identity_without_source,
):
    """The relationship check runs before PATCH's no-op detection: an edge
    whose stored source lies in another namespace is not reported
    "unchanged" as if it were acceptable."""
    from document_store.models.document import Document

    exp = await _create(client, auth_headers, "EXPERIMENT", {"experiment_id": "EXP-1282p", "name": "e"})
    mol = await _create(client, auth_headers, "MOLECULE", {"molecule_id": "MOL-1282p", "name": "m"})
    foreign = await _create(client, auth_headers, "EXPERIMENT",
                            {"experiment_id": "EXP-1282p-OTHER"}, namespace="other-ns")
    if foreign["status"] != "created":
        pytest.skip(f"test fixture does not support namespace 'other-ns': {foreign}")
    edge = await _create(client, auth_headers, "EXPERIMENT_INPUT", {
        "source_ref": exp["document_id"], "target_ref": mol["document_id"], "role": "r-1282",
    })
    assert edge["status"] == "created", edge
    # Plant the foreign source the API now refuses, in the data and in the
    # resolved references alike, so the stored edge is exactly what a PATCH
    # that changes nothing re-validates to.
    row = await Document.find_one({"document_id": edge["document_id"]})
    src = await Document.find_one({"document_id": foreign["document_id"]})
    references = [dict(r) for r in row.references]
    for ref in references:
        if ref["field_path"] == "source_ref":
            ref["lookup_value"] = src.document_id
            ref["resolved"] = {
                **ref["resolved"], "document_id": src.document_id,
                "identity_hash": src.identity_hash, "template_id": src.template_id,
                "version": src.version, "namespace": src.namespace,
            }
    await row.set({"data.source_ref": src.document_id, "references": references})

    same = await _patch(client, auth_headers, edge["document_id"], {"role": "r-1282"})
    assert same["status"] == "error", same
    assert same["error_code"] == "cross_namespace_relationship"


@pytest.mark.asyncio
async def test_patch_hands_validations_namespaces_to_the_gate():
    from types import SimpleNamespace

    from document_store.services.document_service import DocumentService

    captured = {}

    class _Recorder(ReferenceValidator):
        async def validate_document_references(self, **kwargs):
            captured.update(kwargs)

    current = SimpleNamespace(template_id="TPL", template_version=1, namespace="appns")
    vr = SimpleNamespace(template_namespace="appns", term_references=[], file_references=[],
                         references=UNPLACED_TEMPLATE,
                         referent_namespaces={"T-unplaced": "elsewhere"})
    with patch("document_store.services.document_service.get_reference_validator",
               return_value=_Recorder()), \
         patch.object(DocumentService, "_relationship_refusal", AsyncMock(return_value=None)):
        await DocumentService()._check_patch_references(current, vr)
    assert captured["placements"] == {"T-unplaced": "elsewhere"}
    assert captured["previous"] is current


@pytest.mark.asyncio
async def test_migrate_runs_the_reference_gates(client: AsyncClient, auth_headers: dict):
    """A re-pin is a write: the reference gates run on it, as on create and
    PATCH, and a refusal is the item's reference_violation."""
    import copy

    from .conftest import VERSIONED_TEMPLATE_OVERRIDES

    mol = await _create(client, auth_headers, "MOLECULE", {"molecule_id": "MOL-1282m", "name": "m"})
    assert mol["status"] == "created", mol

    class _Refuses(ReferenceValidator):
        async def validate_document_references(self, **kwargs):
            raise ReferenceValidationError("refused", violations=[{"type": "term", "entity_id": "x"}])

    tpl = next(t for t in SAMPLE_TEMPLATES.values() if t.get("value") == "MOLECULE")
    v2 = copy.deepcopy(tpl)
    v2["version"] = 2
    v2["fields"].append({"name": "note", "label": "Note", "type": "string", "mandatory": False})
    VERSIONED_TEMPLATE_OVERRIDES[(tpl["template_id"], 2)] = v2
    try:
        with patch("document_store.services.document_service.get_reference_validator",
                   return_value=_Refuses()):
            resp = await client.post(f"{API}/documents/migrate", params={"namespace": "wip"},
                                     headers=auth_headers, json={
                "template_id": "wip:MOLECULE", "from_version": 1, "to_version": 2, "dry_run": True,
            })
    finally:
        VERSIONED_TEMPLATE_OVERRIDES.clear()
    assert resp.status_code == 200, resp.text
    [item] = [r for r in resp.json()["results"] if r["document_id"] == mol["document_id"]]
    assert item["status"] == "error" and item["error_code"] == "reference_violation", item


async def _migrate_with(client: AsyncClient, auth_headers: dict, validator, molecule_id: str,
                        target: dict | None = None) -> dict:
    """Dry-run migrate MOLECULE v1 to version 2, with this reference validator;
    the result item of the molecule created here. ``target`` is the version 2
    to migrate to; the default is version 1 plus one optional string field."""
    import copy

    from .conftest import VERSIONED_TEMPLATE_OVERRIDES

    mol = await _create(client, auth_headers, "MOLECULE", {"molecule_id": molecule_id, "name": "m"})
    assert mol["status"] == "created", mol
    tpl = next(t for t in SAMPLE_TEMPLATES.values() if t.get("value") == "MOLECULE")
    if target is not None:
        v2 = target
    else:
        v2 = copy.deepcopy(tpl)
        v2["version"] = 2
        v2["fields"].append({"name": "note", "label": "Note", "type": "string", "mandatory": False})
    VERSIONED_TEMPLATE_OVERRIDES[(tpl["template_id"], 2)] = v2
    try:
        with patch("document_store.services.document_service.get_reference_validator",
                   return_value=validator):
            resp = await client.post(f"{API}/documents/migrate", params={"namespace": "wip"},
                                     headers=auth_headers, json={
                "template_id": "wip:MOLECULE", "from_version": 1, "to_version": 2, "dry_run": True,
            })
    finally:
        VERSIONED_TEMPLATE_OVERRIDES.clear()
    assert resp.status_code == 200, resp.text
    [item] = [r for r in resp.json()["results"] if r["document_id"] == mol["document_id"]]
    return item


@pytest.mark.asyncio
async def test_migrate_hands_the_stored_version_and_placements_to_the_gate(
    client: AsyncClient, auth_headers: dict,
):
    """The carry-over rests on these: the stored version as ``previous`` (a
    reference it holds is not re-checked) and validation's ``placements``."""
    import copy

    captured: dict = {}

    class _Recorder(ReferenceValidator):
        async def validate_document_references(self, **kwargs):
            captured.update(kwargs)

    # MOLECULE holds no reference, so validation would record no placement.
    # Version 2 renames name into a terminology reference: the molecule's
    # name resolves through a def-store that places it in "vocab".
    tpl = next(t for t in SAMPLE_TEMPLATES.values() if t.get("value") == "MOLECULE")
    target = copy.deepcopy(tpl)
    target["version"] = 2
    target["fields"] = [
        {"name": "molecule_id", "label": "Molecule ID", "type": "string", "mandatory": True},
        {"name": "origin", "label": "Origin", "type": "reference",
         "reference_type": "terminology", "mandatory": False},
    ]
    target["renames"] = {"origin": "name"}

    terminologies = AsyncMock()
    terminologies.get_terminology.return_value = {
        "terminology_id": "TL-1585", "value": "ORIGIN", "namespace": "vocab", "status": "active",
    }
    with patch("document_store.services.validation_service.get_def_store_client",
               return_value=terminologies), \
         patch("document_store.services.validation_service.gate_refuses",
               AsyncMock(return_value=False)):
        item = await _migrate_with(client, auth_headers, _Recorder(), "MOL-1585p", target=target)
    assert item["status"] != "error", item
    assert captured["previous"].document_id == item["document_id"]
    assert captured["previous"].version == 1
    assert captured["placements"] == {"TL-1585": "vocab"}


@pytest.mark.asyncio
async def test_migrate_refuses_the_item_when_the_gate_meets_an_outage(
    client: AsyncClient, auth_headers: dict,
):
    """Isolation that cannot be checked refuses the re-pin, as the outage."""
    from wip_auth.registry_client import RegistryUnavailableError

    class _Down(ReferenceValidator):
        async def validate_document_references(self, **kwargs):
            raise RegistryUnavailableError("HTTP 503", "reference namespace lookup")

    item = await _migrate_with(client, auth_headers, _Down(), "MOL-1546o")
    assert item["status"] == "error", item
    assert item["error_code"] == "registry_error", item
    assert item["details"]["rule"] == "registry_unavailable", item
