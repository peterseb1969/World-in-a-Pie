"""A file's restriction enforced from what it names, not how it is spelled.

Provenance: CASE-1275 (eecee8d0 R1, R2, and the R5/R6 lows).

- A row stored before restrictions held canonical ids — or restored from an
  older archive — used to match no template at all, refusing the very template
  the entry named. Enforcement now resolves what is stored on every use, and
  writes nothing back: the validation doors are dry runs.
- Re-uploading stored bytes returns that file; if it carries a different
  restriction from the one asked for, the upload says so instead of reporting
  success.
- The candidate what-if door no longer refuses restricted files for a
  placeholder template id: a definition of a brand-new template has no
  canonical id to compare against, and says the check was not made. It asks
  the template store only when the data holds a file value, and a template
  the caller may not reference answers as a placeholder does.
"""

from unittest.mock import patch

import pytest

from document_store.models.file import File
from tests.test_files import _insert_file, auth_headers, file_client  # noqa: F401 — fixtures

CANDIDATE = "/api/document-store/validation/validate-candidate"


def _person_id() -> str:
    from .conftest import SAMPLE_TEMPLATES

    return SAMPLE_TEMPLATES["PERSON"]["template_id"]


def _candidate(template_id: str) -> dict:
    return {
        "template_id": template_id, "value": "CANDIDATE_1275", "label": "C",
        "version": 1, "status": "active", "namespace": "wip", "identity_fields": [],
        "fields": [{"name": "f", "label": "f", "type": "file"}], "rules": [],
    }


async def _validate(client, headers, file_id: str, template_id: str | None = None) -> dict:
    with patch(
        "document_store.services.file_storage_client.is_file_storage_enabled", return_value=True
    ):
        resp = await client.post(CANDIDATE, headers=headers, json={
            "namespace": "wip",
            "template_definition": _candidate(template_id or _person_id()),
            "documents": [{"f": file_id}],
        })
    assert resp.status_code == 200, resp.text
    return resp.json()["results"][0]["validation"]


@pytest.mark.asyncio
async def test_a_row_that_still_holds_a_template_value_is_enforced_by_its_file(
    file_client, auth_headers  # noqa: F811
):
    legacy = await _insert_file(allowed_templates=["PERSON"])

    result = await _validate(file_client, auth_headers, legacy.file_id)

    assert [e["code"] for e in result["errors"]] == []
    # A dry run persists nothing: the row keeps the spelling it holds.
    stored = await File.find_one({"file_id": legacy.file_id})
    assert stored.allowed_templates == ["PERSON"]


@pytest.mark.asyncio
async def test_a_value_that_names_no_template_matches_nothing(
    file_client, auth_headers  # noqa: F811
):
    """An entry the Registry cannot resolve stays as it is: it then names no
    template, so the file remains restricted instead of opening up."""
    restricted = await _insert_file(allowed_templates=["NO_SUCH_TEMPLATE"])

    result = await _validate(file_client, auth_headers, restricted.file_id)

    assert [e["code"] for e in result["errors"]] == ["invalid_file"]
    stored = await File.find_one({"file_id": restricted.file_id})
    assert stored.allowed_templates == ["NO_SUCH_TEMPLATE"]


@pytest.mark.asyncio
async def test_a_placeholder_candidate_reports_the_restriction_check_as_not_made(
    file_client, auth_headers  # noqa: F811
):
    restricted = await _insert_file(allowed_templates=[_person_id()])

    result = await _validate(file_client, auth_headers, restricted.file_id, template_id="candidate")

    assert [e["code"] for e in result["errors"]] == []
    assert any("allowed_templates" in w for w in result["warnings"]), result["warnings"]


@pytest.mark.asyncio
async def test_re_uploading_stored_bytes_with_another_restriction_is_refused(
    file_client, auth_headers  # noqa: F811
):
    from document_store.services import file_service as mod

    stored = await _insert_file(allowed_templates=["tpl-a"])

    # Not addressed, or addressed exactly as stored: the file comes back.
    await mod._refuse_unmet_restriction(stored, None)
    await mod._refuse_unmet_restriction(stored, ["tpl-a"])

    with pytest.raises(mod.FileServiceError) as refused:
        await mod._refuse_unmet_restriction(stored, ["tpl-b"])
    assert refused.value.code == "invalid_state"
    assert (refused.value.details or {}).get("rule") == "restriction_mismatch"
    assert stored.file_id in str(refused.value)


@pytest.mark.asyncio
async def test_an_entry_naming_several_templates_is_reported_as_ambiguous(auth_headers):  # noqa: F811
    """Not "name no template": the name is there, several times, and nothing
    picks one."""
    from unittest.mock import AsyncMock

    from document_store.services import file_service as mod
    from wip_auth.resolve import AmbiguousEntityError

    error = AmbiguousEntityError(
        "PERSON", "template", [{"entry_id": "tpl-1"}, {"entry_id": "tpl-2"}], 2,
    )

    async def fake_resolve(raw_ids, entity_type, namespace, *args, **kwargs):
        kwargs["ambiguous"]["PERSON"] = error
        return {}

    with (
        patch.object(mod, "resolve_entity_ids", new=AsyncMock(side_effect=fake_resolve)),
        pytest.raises(mod.FileServiceError) as refused,
    ):
        await mod.resolve_allowed_templates(["PERSON"], "wip")

    message = str(refused.value)
    assert "ambiguous" in message and "PERSON" in message
    assert "name no template" not in message


@pytest.mark.asyncio
async def test_a_row_holding_values_is_enforced_by_its_resolved_id_and_left_unchanged(
    file_client  # noqa: F811
):
    """Reading the restriction resolves what the row holds and writes nothing
    back: the validation doors that read it are dry runs."""
    from unittest.mock import AsyncMock

    import document_store.services.file_service as mod

    legacy = await _insert_file(allowed_templates=["PERSON"])

    async def fake_resolve(wanted, entity_type, namespace, *, bypass_cache=False, strict=True):
        return {"PERSON": "resolved-id"}

    with patch.object(mod, "resolve_entity_ids", new=AsyncMock(side_effect=fake_resolve)):
        assert await mod.stored_allowed_templates(legacy) == ["resolved-id"]
        assert await mod._restriction_refusal(legacy, "resolved-id", True) is None
        assert await mod._restriction_refusal(legacy, "other-id", True) is not None

    stored = await File.find_one({"file_id": legacy.file_id})
    assert stored.allowed_templates == ["PERSON"]
    assert legacy.allowed_templates == ["PERSON"]


@pytest.mark.asyncio
async def test_a_row_already_holding_ids_is_resolved_once(file_client):  # noqa: F811
    from unittest.mock import AsyncMock

    import document_store.services.file_service as mod

    current = await _insert_file(allowed_templates=[_person_id()])

    async def fake_resolve(wanted, entity_type, namespace, *, bypass_cache=False, strict=True):
        return {e: e for e in wanted}

    resolver = AsyncMock(side_effect=fake_resolve)
    with patch.object(mod, "resolve_entity_ids", new=resolver):
        assert await mod.stored_allowed_templates(current) == [_person_id()]

    assert resolver.await_count == 1


# ── The candidate door asks about its template only for a file value ────


def _candidate_with_text(template_id: str) -> dict:
    definition = _candidate(template_id)
    definition["fields"] = [*definition["fields"], {"name": "s", "label": "s", "type": "string"}]
    return definition


@pytest.mark.asyncio
async def test_a_candidate_without_file_values_does_not_ask_the_template_store(
    file_client, auth_headers  # noqa: F811
):
    """A template-store outage cannot fail a candidate whose documents hold no
    file: whether its template_id names a stored template matters only to a
    file's restriction."""
    from unittest.mock import AsyncMock

    from document_store.services import validation_service as mod
    from document_store.services.template_store_client import TemplateStoreError

    store = AsyncMock()
    store.get_template_resolved = AsyncMock(side_effect=TemplateStoreError("down", unavailable=True))
    with (
        patch.object(mod, "get_template_store_client", return_value=store),
        patch("document_store.services.file_storage_client.is_file_storage_enabled",
              return_value=True),
    ):
        resp = await file_client.post(CANDIDATE, headers=auth_headers, json={
            "namespace": "wip",
            "template_definition": _candidate_with_text(_person_id()),
            "documents": [{"s": "x"}],
        })

    assert resp.status_code == 200, resp.text
    validation = resp.json()["results"][0]["validation"]
    assert validation["errors"] == []
    assert not any("allowed_templates" in w for w in validation["warnings"])
    store.get_template_resolved.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_template_the_caller_may_not_reference_answers_as_a_placeholder(
    file_client, auth_headers  # noqa: F811
):
    """A candidate declaring the id of a template in a namespace the inbound
    gate refuses gets the placeholder's answer: no comparison, the same
    warning, so whether the warning appears says nothing about the id."""
    from document_store.services import validation_service as mod

    restricted = await _insert_file(allowed_templates=["some-other-template-id"])

    checked = await _validate(file_client, auth_headers, restricted.file_id)
    assert [e["code"] for e in checked["errors"]] == ["invalid_file"]

    async def refuses(namespace, entity_id):
        return entity_id == _person_id()

    with patch.object(mod, "gate_refuses", new=refuses):
        hidden = await _validate(file_client, auth_headers, restricted.file_id)
    placeholder = await _validate(
        file_client, auth_headers, restricted.file_id, template_id="candidate",
    )

    assert hidden["errors"] == placeholder["errors"] == []
    assert hidden["warnings"] == placeholder["warnings"]
    assert any("allowed_templates" in w for w in hidden["warnings"]), hidden["warnings"]


# ── The upload route's answers (CASE-1519) ──────────────────────────────


def _registry_client(http) -> None:
    """A Registry that mints FILE-1519 for the first upload and answers the
    second, of the same bytes, with the entry it already holds."""
    from unittest.mock import AsyncMock, MagicMock

    answers = []
    for status in ("created", "already_exists"):
        answer = MagicMock(status_code=200)
        answer.json.return_value = {"results": [{"status": status, "registry_id": "FILE-1519"}]}
        answers.append(answer)
    client = AsyncMock()
    client.post = AsyncMock(side_effect=answers)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    http.return_value = client


@pytest.mark.asyncio
async def test_the_upload_route_answers_a_restriction_mismatch_with_its_rule(
    file_client, auth_headers  # noqa: F811
):
    """The 409 body carries details.rule, so a caller can tell this refusal
    from another 409 and reuse the file the message names."""
    from unittest.mock import AsyncMock

    from tests.test_case_1153_allowed_templates import _KNOWN, FILES

    async def resolve(raw_ids, entity_type, namespace, *args, **kwargs):
        # The upload resolves what it is asked to store; the comparison with
        # the stored file reads its restriction (a read, so cached is allowed).
        return {r: _KNOWN[r] for r in raw_ids if r in _KNOWN}

    with patch("document_store.services.file_service.httpx.AsyncClient") as http, \
            patch("document_store.services.file_service.resolve_entity_ids", side_effect=resolve), \
            patch("document_store.services.file_service.entity_visible", AsyncMock(return_value=True)):
        _registry_client(http)
        first = await file_client.post(FILES, headers=auth_headers,
                                       files={"file": ("a.txt", b"same bytes", "text/plain")},
                                       data={"namespace": "wip", "allowed_templates": "REPORT"})
        again = await file_client.post(FILES, headers=auth_headers,
                                       files={"file": ("a.txt", b"same bytes", "text/plain")},
                                       data={"namespace": "wip", "allowed_templates": "wip:INVOICE"})

    assert first.status_code == 200, first.text
    assert again.status_code == 409, again.text
    detail = again.json()["detail"]
    assert detail["error_code"] == "invalid_state"
    assert detail["details"] == {"rule": "restriction_mismatch"}
    assert first.json()["file_id"] in detail["message"]


@pytest.mark.asyncio
async def test_an_upload_whose_custom_is_nested_too_deeply_is_refused(
    file_client, auth_headers  # noqa: F811
):
    from tests.test_case_1153_allowed_templates import FILES

    depth = 100_000
    resp = await file_client.post(FILES, headers=auth_headers,
                                  files={"file": ("deep.txt", b"deep", "text/plain")},
                                  data={"namespace": "wip", "custom": '{"a":' + "[" * depth + "]" * depth + "}"})

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "custom is nested too deeply"
