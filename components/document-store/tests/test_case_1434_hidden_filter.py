"""A template in a namespace the caller cannot read, named in a filter
parameter, answers exactly as a template that names nothing.

The Registry resolves with the service's access, so a filter door used to
resolve the hidden template to its id, filter the caller's documents by it
and answer 200 with an empty result, where an unknown template got a 404. By
``ns:VALUE`` and by canonical id alike. The filter doors now resolve with
``readable=True``: an entity in a namespace the caller cannot read is
answered as a miss.

The key is single-namespace ('wip'); 'xns-closed' is invisible to it.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from document_store.models.document import Document, DocumentStatus
from tests.conftest import SAMPLE_TEMPLATES
from tests.test_case_1414_bulk_hidden_qualified import APP_KEY, HIDDEN_NS, _hidden, _registry
from tests.test_files import file_client  # noqa: F401 — fixture

API = "/api/document-store/documents"

DOORS = {
    "list": lambda tid: ("GET", API, {"params": {"template_id": tid}}),
    "query": lambda tid: ("POST", f"{API}/query", {"json": {"template_id": tid}}),
    "by-identity": lambda tid: ("GET", f"{API}/by-identity/abc", {"params": {"template_id": tid}}),
    "impact-stats": lambda tid: ("GET", f"{API}/impact-stats", {"params": {"template_id": tid}}),
    "edge-type filter": lambda tid: ("GET", f"{API}/{{seed}}/relationships", {"params": {"template": tid}}),
}


async def _seed() -> str:
    """A document the key can read, so the relationships door reaches its filter."""
    entry = await _registry("/api/registry/entries/register", [{
        "namespace": "wip", "entity_type": "documents", "composite_key": {"probe": uuid.uuid4().hex},
    }])
    document_id = entry["registry_id"]
    await Document(
        namespace="wip", document_id=document_id,
        template_id=SAMPLE_TEMPLATES["PERSON"]["template_id"], template_value="PERSON",
        template_version=1, identity_hash=f"seed-{document_id}", version=1,
        data={"first_name": "Seed"}, status=DocumentStatus.ACTIVE,
    ).insert()
    return document_id


async def _call(client: AsyncClient, door: str, template: str, seed: str):
    method, url, kwargs = DOORS[door](template)
    return await client.request(method, url.format(seed=seed), headers=APP_KEY, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["qualified", "uuid"])
@pytest.mark.parametrize("door", list(DOORS))
async def test_a_hidden_template_as_a_filter_answers_as_an_unknown_one(
    file_client: AsyncClient, door: str, form: str,  # noqa: F811
):
    canonical, value = await _hidden("template")
    if form == "qualified":
        hidden_id = f"{HIDDEN_NS}:{value}"
        missing_id = f"{HIDDEN_NS}:NOPE_{uuid.uuid4().hex[:8].upper()}"
    else:
        hidden_id, missing_id = canonical, str(uuid.uuid4())

    seed = await _seed()
    hidden = await _call(file_client, door, hidden_id, seed)
    missing = await _call(file_client, door, missing_id, seed)

    assert missing.status_code == 404, missing.text  # the unknown one is refused
    if form == "qualified":
        assert canonical not in hidden.text, hidden.text  # the canonical id is not given away
    assert hidden.status_code == missing.status_code, (hidden.text, missing.text)
    assert hidden.text.replace(hidden_id, "<id>") == missing.text.replace(missing_id, "<id>")


# The would-be-write doors: validation checks data against a template, and an
# import creates documents of one. Each names the template as a reference the
# write would add, so the inbound gate's rule decides, and a template that
# rule hides must read as one that names nothing: the validation doors answered
# a hidden template with a 200 carrying `template_not_found`, migrate with a
# 404 naming its canonical id, and the import with a started job, where an
# unknown one got the resolver's 404.
WRITE_DOORS = {
    "validate": lambda tid: ("POST", "/api/document-store/validation/validate",
                             {"json": {"template_id": tid, "namespace": "wip", "data": {}}}),
    "validate-bulk": lambda tid: ("POST", "/api/document-store/validation/validate-bulk",
                                  {"json": {"template_id": tid, "namespace": "wip", "items": [{}]}}),
    "validate-candidate": lambda tid: ("POST", "/api/document-store/validation/validate-candidate",
                                       {"json": {"namespace": "wip", "template_definition": {"fields": []},
                                                 "sample_template_id": tid}}),
    "migrate": lambda tid: ("POST", "/api/document-store/documents/migrate", {
        "params": {"namespace": "wip"},
        "json": {"template_id": tid, "from_version": 1, "to_version": 2, "dry_run": True},
    }),
    "import": lambda tid: ("POST", "/api/document-store/import", {
        "data": {"template_id": tid, "namespace": "wip", "column_mapping": "{\"a\": \"first_name\"}"},
        "files": {"file": ("rows.csv", b"a\nx\n", "text/csv")},
    }),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["qualified", "uuid"])
@pytest.mark.parametrize("door", list(WRITE_DOORS))
async def test_a_hidden_template_on_a_write_door_answers_as_an_unknown_one(
    file_client: AsyncClient, door: str, form: str,  # noqa: F811
):
    canonical, value = await _hidden("template")
    if form == "qualified":
        hidden_id = f"{HIDDEN_NS}:{value}"
        missing_id = f"{HIDDEN_NS}:NOPE_{uuid.uuid4().hex[:8].upper()}"
    else:
        hidden_id, missing_id = canonical, str(uuid.uuid4())

    method, url, kwargs = WRITE_DOORS[door](hidden_id)
    hidden = await file_client.request(method, url, headers=APP_KEY, **kwargs)
    method, url, kwargs = WRITE_DOORS[door](missing_id)
    missing = await file_client.request(method, url, headers=APP_KEY, **kwargs)

    assert missing.status_code == 404, missing.text  # the unknown one is refused
    assert hidden.status_code == missing.status_code, (hidden.text, missing.text)
    assert hidden.text.replace(hidden_id, "<id>") == missing.text.replace(missing_id, "<id>")


# A file's allowed_templates names templates its documents may come from. The
# entries were resolved with the service's access, so a hidden template was
# accepted (and its id stored on the file) where an unknown one was refused.
@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["qualified", "uuid"])
async def test_a_hidden_template_in_allowed_templates_answers_as_an_unknown_one(
    file_client: AsyncClient, form: str,  # noqa: F811
):
    canonical, value = await _hidden("template")
    if form == "qualified":
        hidden_id = f"{HIDDEN_NS}:{value}"
        missing_id = f"{HIDDEN_NS}:NOPE_{uuid.uuid4().hex[:8].upper()}"
    else:
        hidden_id, missing_id = canonical, str(uuid.uuid4())

    async def upload(allowed: str):
        return await file_client.post(
            "/api/document-store/files", headers=APP_KEY,
            files={"file": (f"{uuid.uuid4().hex}.txt", uuid.uuid4().bytes, "text/plain")},
            data={"namespace": "wip", "allowed_templates": allowed},
        )

    hidden = await upload(hidden_id)
    missing = await upload(missing_id)

    assert missing.status_code == 400, missing.text  # the unknown one is refused
    assert hidden.status_code == missing.status_code, (hidden.text, missing.text)
    assert hidden.text.replace(hidden_id, "<id>") == missing.text.replace(missing_id, "<id>")
