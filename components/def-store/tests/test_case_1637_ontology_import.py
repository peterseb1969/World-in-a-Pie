"""A whole OBO Graph JSON file through /import-ontology: relations and re-import.

- The file's edges become term relations, each predicate mapped to its
  relation type (is_a, BFO_0000050 → part_of); an edge to a node outside
  the file creates nothing.
- Importing the same file again changes nothing: the terminology exists,
  every term and every relation is reported skipped, and no relation is
  added.
"""

import pytest
from httpx import AsyncClient

from def_store.models.term import Term
from def_store.models.term_relation import TermRelation

API = "/api/def-store/import-export/import-ontology"
OBO = "http://purl.obolibrary.org/obo"
PART_OF = f"{OBO}/BFO_0000050"


def _node(n: int) -> dict:
    return {"id": f"{OBO}/ZZT_{n:07d}", "type": "CLASS", "lbl": f"zzt term {n}"}


def _graph() -> dict:
    nodes = [_node(1), _node(2), _node(3)]
    edges = [
        {"sub": f"{OBO}/ZZT_0000002", "pred": "is_a", "obj": f"{OBO}/ZZT_0000001"},
        {"sub": f"{OBO}/ZZT_0000003", "pred": "is_a", "obj": f"{OBO}/ZZT_0000002"},
        {"sub": f"{OBO}/ZZT_0000003", "pred": PART_OF, "obj": f"{OBO}/ZZT_0000001"},
        # Its object is not a node of the file.
        {"sub": f"{OBO}/ZZT_0000003", "pred": "is_a", "obj": f"{OBO}/ZZT_0009999"},
    ]
    return {"graphs": [{"id": f"{OBO}/zzt.json", "nodes": nodes, "edges": edges}]}


async def _import(client: AsyncClient, auth_headers: dict) -> dict:
    response = await client.post(API, headers=auth_headers, params={"namespace": "wip"}, json=_graph())
    assert response.status_code == 200, response.text
    return response.json()


async def _relations(terminology_id: str) -> set[tuple[str, str, str]]:
    values = {t.term_id: t.value for t in await Term.find({"terminology_id": terminology_id}).to_list()}
    relations = await TermRelation.find({"source_terminology_id": terminology_id}).to_list()
    return {(values[r.source_term_id], r.relation_type, values[r.target_term_id]) for r in relations}


@pytest.mark.asyncio
async def test_edges_become_relations_and_a_reimport_changes_nothing(client: AsyncClient, auth_headers: dict):
    first = await _import(client, auth_headers)
    terminology_id = first["terminology"]["terminology_id"]
    assert (first["terminology"]["value"], first["terminology"]["status"]) == ("ZZT", "created")
    assert (first["terms"]["created"], first["relations"]["created"]) == (3, 3), first
    expected = {
        ("ZZT:0000002", "is_a", "ZZT:0000001"),
        ("ZZT:0000003", "is_a", "ZZT:0000002"),
        ("ZZT:0000003", "part_of", "ZZT:0000001"),
    }
    assert await _relations(terminology_id) == expected

    again = await _import(client, auth_headers)
    assert again["terminology"] == {**first["terminology"], "status": "exists"}
    assert (again["terms"]["created"], again["terms"]["skipped"]) == (0, 3), again
    assert (again["relations"]["created"], again["relations"]["skipped"]) == (0, 3), again
    assert await _relations(terminology_id) == expected
