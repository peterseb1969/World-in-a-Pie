"""Terminology imports report what is stored, and a CSV with other headers
imports through a column_mapping.

- An ontology import into an existing terminology reported the label it would
  have given a new one (the file's title, or the requested label), though the
  stored label was left as it was. It reports the stored label now.
- A terminology CSV had to name its columns value, label, … . An optional
  column_mapping ({csv_column: term_field}) names other headers onto those
  fields, as document import's does; a mapping it cannot apply is refused
  before anything is written.
"""

import pytest
from httpx import AsyncClient

from .test_case_775_obo_prefix_detection import _graph

IMPORT = "/api/def-store/import-export/import"


@pytest.mark.asyncio
async def test_ontology_import_into_an_existing_terminology_reports_its_stored_label(
    client: AsyncClient, auth_headers: dict,
):
    created = await client.post(
        "/api/def-store/terminologies", headers=auth_headers,
        json=[{"value": "CASE1636_GO", "label": "Stored label", "namespace": "wip"}],
    )
    assert created.json()["results"][0]["status"] == "created", created.text
    graph = _graph("GO", "pato")
    graph["graphs"][0]["meta"] = {"title": "PATO - the Phenotype And Trait Ontology"}

    resp = await client.post(
        "/api/def-store/import-export/import-ontology", headers=auth_headers,
        params={"namespace": "wip", "terminology_value": "CASE1636_GO",
                "terminology_label": "Requested label"},
        json=graph,
    )

    assert resp.status_code == 200, resp.text
    terminology = resp.json()["terminology"]
    assert (terminology["status"], terminology["label"]) == ("exists", "Stored label")


async def _csv_import(client: AsyncClient, headers: dict, value: str, csv: str, mapping=None):
    body = {"terminology_value": value, "terminology_label": value, "csv_content": csv}
    if mapping is not None:
        body["column_mapping"] = mapping
    return await client.post(IMPORT, headers=headers, params={"format": "csv", "namespace": "wip"},
                             json=body)


@pytest.mark.asyncio
async def test_csv_import_reads_other_headers_through_column_mapping(
    client: AsyncClient, auth_headers: dict,
):
    resp = await _csv_import(
        client, auth_headers, "CASE1636_COUNTRY",
        "Name,Code,description\nGermany,DE,Bundesrepublik\nFrance,FR,\n",
        {"Code": "value", "Name": "label"},
    )

    assert resp.status_code == 200, resp.text
    terms = await client.get(
        f"/api/def-store/terminologies/{resp.json()['terminology']['terminology_id']}/terms",
        headers=auth_headers,
    )
    by_value = {t["value"]: t for t in terms.json()["items"]}
    assert by_value["DE"]["label"] == "Germany"
    assert by_value["DE"]["description"] == "Bundesrepublik"  # an unmapped column keeps its name
    assert by_value["FR"]["label"] == "France"


@pytest.mark.asyncio
@pytest.mark.parametrize("mapping", [
    {"Code": "code"},                   # not a term field
    {"Code": "label", "Name": "label"},  # two columns for one field
    {"Kode": "label"},                  # a column the CSV does not have
    ["Code"],                           # not an object
], ids=["unknown-field", "repeated-field", "missing-column", "not-an-object"])
async def test_csv_column_mapping_it_cannot_apply_is_refused(
    client: AsyncClient, auth_headers: dict, mapping,
):
    """Each mapping here would import (or, the last, fail as a server error)
    without its own check: the CSV has a value column, so only the mapping
    check refuses it."""
    resp = await _csv_import(
        client, auth_headers, "CASE1636_REFUSED", "value,Name,Code\nde,Germany,DE\n", mapping,
    )

    assert resp.status_code == 400, resp.text
    listed = await client.get(
        "/api/def-store/terminologies", headers=auth_headers,
        params={"namespace": "wip", "value": "CASE1636_REFUSED"},
    )
    assert all(t["value"] != "CASE1636_REFUSED" for t in listed.json()["items"])
