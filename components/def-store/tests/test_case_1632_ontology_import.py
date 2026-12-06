"""An OBO import without parameters imports the ontology its graph id names.

A full release carries its import closure, which can outnumber its own
classes (pato.json: 3230 GO classes, 2931 PATO). The import took the majority
prefix and filled an existing GO terminology with PATO's GO closure, importing
no PATO term.
"""

import pytest
from httpx import AsyncClient

API = "/api/def-store/import-export/import-ontology"
OBO = "http://purl.obolibrary.org/obo"


def _graph(graph_file: str, title: str, counts: dict[str, int]) -> dict:
    nodes = [
        {"id": f"{OBO}/{prefix}_{i:07d}", "type": "CLASS", "lbl": f"{prefix} term {i}"}
        for prefix, n in counts.items() for i in range(n)
    ]
    meta = {"basicPropertyValues": [{"pred": "http://purl.org/dc/elements/1.1/title", "val": title}]}
    return {"graphs": [{"id": f"{OBO}/{graph_file}", "meta": meta, "nodes": nodes, "edges": []}]}


async def _import(client: AsyncClient, auth_headers: dict, graph: dict) -> dict:
    response = await client.post(API, headers=auth_headers, params={"namespace": "wip"}, json=graph)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_a_release_imports_its_own_terms_not_its_larger_closure(client: AsyncClient, auth_headers: dict):
    answer = await _import(client, auth_headers, _graph("pato.json", "PATO", {"GO": 3, "PATO": 2}))

    assert answer["terminology"]["value"] == "PATO"
    assert answer["terms"]["total"] == 2 and answer["terms"]["created"] == 2

