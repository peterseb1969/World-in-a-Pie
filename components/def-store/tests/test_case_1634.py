"""A terminology's names travel through CSV.

- The CSV export writes a `names` column (the JSON list a JSON export
  carries), and the CSV import reads it back: a round trip keeps every
  name, with its language.
- A `names` or `metadata` cell that is not JSON refuses the import, naming
  the term, and nothing is written (a metadata cell used to be dropped).
- `column_mapping` can name another header onto `names`.
"""

import pytest
from httpx import AsyncClient

from def_store.models.term import Term
from def_store.models.terminology import Terminology

API = "/api/def-store"


async def _terms_of(value):
    terminology = await Terminology.find_one({"value": value, "namespace": "wip"})
    if terminology is None:
        return None
    return {t.value: t for t in await Term.find({"terminology_id": terminology.terminology_id}).to_list()}


async def _import_csv(client, auth_headers, value, csv_content, **extra):
    return await client.post(
        f"{API}/import-export/import", headers=auth_headers,
        params={"namespace": "wip", "format": "csv"},
        json={"terminology_value": value, "terminology_label": value.title(),
              "csv_content": csv_content, **extra},
    )


@pytest.mark.asyncio
async def test_csv_round_trip_keeps_names(client: AsyncClient, auth_headers: dict):
    response = await client.post(
        f"{API}/terminologies", headers=auth_headers,
        json=[{"value": "PROBE_1634_SRC", "label": "Src", "namespace": "wip"}],
    )
    terminology_id = response.json()["results"][0]["id"]
    response = await client.post(
        f"{API}/terminologies/{terminology_id}/terms", headers=auth_headers,
        json=[
            {"value": "GO:0000278", "label": "mitotic cell cycle",
             "names": [{"value": "mitosis"}, {"value": "Mitose", "language": "de"}]},
            {"value": "GO:0007049", "label": "cell cycle"},
        ],
    )
    assert response.json()["succeeded"] == 2, response.text

    export = await client.get(
        f"{API}/import-export/export/{terminology_id}", headers=auth_headers,
        params={"format": "csv"},
    )
    assert export.status_code == 200, export.text
    response = await _import_csv(client, auth_headers, "PROBE_1634_DST", export.text)
    assert response.status_code == 200, response.text

    terms = await _terms_of("PROBE_1634_DST")
    assert {(n.value, n.language) for n in terms["GO:0000278"].names} == {("mitosis", None), ("Mitose", "de")}
    assert terms["GO:0007049"].names == []


@pytest.mark.asyncio
async def test_a_names_cell_that_is_not_json_is_refused(client: AsyncClient, auth_headers: dict):
    response = await _import_csv(
        client, auth_headers, "PROBE_1634_BAD",
        "value,names\nok,\"[{\"\"value\"\": \"\"fine\"\"}]\"\nbroken,mitosis\n",
    )
    assert response.status_code == 400, response.text
    assert "broken" in response.json()["detail"]
    assert await _terms_of("PROBE_1634_BAD") is None


@pytest.mark.asyncio
async def test_column_mapping_reads_names_from_another_header(client: AsyncClient, auth_headers: dict):
    response = await _import_csv(
        client, auth_headers, "PROBE_1634_MAP",
        "Code,Synonyms\nM,\"[{\"\"value\"\": \"\"Male\"\"}]\"\n",
        column_mapping={"Code": "value", "Synonyms": "names"},
    )
    assert response.status_code == 200, response.text
    terms = await _terms_of("PROBE_1634_MAP")
    assert [n.value for n in terms["M"].names] == ["Male"]


@pytest.mark.asyncio
async def test_a_metadata_cell_that_is_not_json_is_refused(client: AsyncClient, auth_headers: dict):
    response = await _import_csv(
        client, auth_headers, "PROBE_1634_META", "value,metadata\nbroken,{not json\n",
    )
    assert response.status_code == 400, response.text
    assert "broken" in response.json()["detail"]
    assert await _terms_of("PROBE_1634_META") is None
