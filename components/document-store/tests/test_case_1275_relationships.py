"""Edges are edge types' documents, and the node cap counts nodes.

Provenance: CASE-1275 (cba0fb34 R1, R2, R3).

- A template-store outage during the edge-type narrowing was an unhandled 500 on
  /relationships and /traverse; it is dependency_unavailable now.
- The node cap was charged against endpoints that were then dropped for being in
  a namespace the caller cannot read, so the walk stopped below max_nodes by
  exactly that many.
- A caller's type filter was used as given, so a template that carries no edges
  could still have its documents returned as relationships; the filter is cut
  against the edge types among the documents the query matches.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio

from document_store.models.document import Document, DocumentMetadata, DocumentStatus
from document_store.services.document_service import DocumentService
from document_store.services.template_store_client import TemplateStoreError

NS, OTHER = "rel1275", "rel1275-other"
EDGE, ENTITY = "EDGE-1275", "ENTITY-1275"


async def _doc(doc_id: str, *, ns: str = NS, template: str = "T-PEER", data=None) -> Document:
    doc = Document(
        namespace=ns, document_id=doc_id, template_id=template, template_version=1,
        identity_hash=f"h-{doc_id}", version=1, data=data or {},
        metadata=DocumentMetadata(custom={}), status=DocumentStatus.ACTIVE,
    )
    await doc.insert()
    return doc


async def _edge(edge_id: str, source: str, target: str, *, ns: str = NS,
                template: str = EDGE) -> Document:
    return await _doc(edge_id, ns=ns, template=template,
                     data={"source_ref": source, "target_ref": target})


@pytest_asyncio.fixture
async def clean(session_mongo_client):
    from tests.conftest import _ensure_beanie

    await _ensure_beanie(session_mongo_client)
    await Document.find({"namespace": {"$in": [NS, OTHER]}}).delete()
    yield
    await Document.find({"namespace": {"$in": [NS, OTHER]}}).delete()


def _store(by_id: dict, *, unavailable: tuple = (), unresolvable: dict | None = None):
    """``unresolvable``: templates whose resolved read the store refuses
    (409 inheritance_unresolved), by id, mapped to their unresolved rows."""
    unresolvable = unresolvable or {}

    async def get_template_resolved(template_id, version=None):
        if template_id in unavailable:
            raise TemplateStoreError("store unreachable", "unavailable", unavailable=True)
        if template_id in unresolvable:
            raise TemplateStoreError("parent deleted", "inheritance_unresolved")
        return by_id.get(template_id)

    async def get_template(template_id=None, template_value=None, resolve_inheritance=True, version=None):
        assert resolve_inheritance is False
        return unresolvable.get(template_id, by_id.get(template_id))

    client = SimpleNamespace(get_template_resolved=get_template_resolved, get_template=get_template)
    return patch(
        "document_store.services.document_service.get_template_store_client",
        return_value=client,
    )


EDGE_TYPES = {EDGE: {"usage": "relationship", "value": "MEMBER_OF"},
              ENTITY: {"usage": "entity", "value": "NOTE"}}


async def _graph_with_hidden_first():
    """Three edges out of A, the first of them leading to a document in a
    namespace the walk may not read: X, then B, then C."""
    for doc_id in ("A", "B", "C"):
        await _doc(doc_id)
    await _doc("X", ns=OTHER)
    await _edge("E-AX", "A", "X")
    await _edge("E-AB", "A", "B")
    await _edge("E-AC", "A", "C")


@pytest.mark.asyncio
async def test_the_node_cap_counts_nodes_not_endpoints_dropped_by_the_filter(clean):
    await _graph_with_hidden_first()

    with _store(EDGE_TYPES):
        resp = await DocumentService().traverse_relationships(
            "A", depth=1, type_ids=[EDGE], max_nodes=2, allowed_namespaces=[NS],
        )

    assert [n.document_id for n in resp.nodes] == ["B", "C"]
    assert resp.total_nodes == 2
    # Nothing reachable at this depth was left out: the endpoint that could not
    # be read no longer spends a slot.
    assert resp.truncated is False

    # With a cap the graph cannot satisfy, the truncation is still reported.
    with _store(EDGE_TYPES):
        tight = await DocumentService().traverse_relationships(
            "A", depth=1, type_ids=[EDGE], max_nodes=1, allowed_namespaces=[NS],
        )
    assert [n.document_id for n in tight.nodes] == ["B"]
    assert tight.truncated is True


@pytest.mark.asyncio
async def test_a_type_filter_naming_an_entity_template_finds_no_edges(clean):
    await _doc("A")
    await _doc("B")
    # A document of an entity template that carries edge-shaped references.
    await _edge("E-NOTE", "A", "B", template=ENTITY)

    with _store(EDGE_TYPES):
        by_entity = await DocumentService().traverse_relationships("A", type_ids=[ENTITY])
        by_edge = await DocumentService().traverse_relationships("A", type_ids=[EDGE])
        unfiltered = await DocumentService().traverse_relationships("A")

    assert by_entity.nodes == []
    assert by_edge.nodes == []
    # The NOTE document is not an edge, so it is not walked even unfiltered.
    assert unfiltered.nodes == []


@pytest.mark.asyncio
async def test_a_template_store_outage_is_an_outage_not_an_empty_answer(clean):
    await _doc("A")
    await _doc("B")
    await _edge("E-AB", "A", "B")

    with _store({}, unavailable=(EDGE,)), pytest.raises(Exception) as raised:
        await DocumentService().traverse_relationships("A")
    assert type(raised.value).__name__ == "DependencyUnavailableError"
    assert "template-store" in str(raised.value)

    with _store({}, unavailable=(EDGE,)), pytest.raises(Exception) as listed:
        await DocumentService().find_relationships("A")
    assert type(listed.value).__name__ == "DependencyUnavailableError"


@pytest.mark.asyncio
async def test_edges_of_a_confirmed_edge_type_are_still_walked(clean):
    await _doc("A")
    await _doc("B")
    await _edge("E-AB", "A", "B")

    with _store(EDGE_TYPES):
        resp = await DocumentService().traverse_relationships("A")

    assert [(n.document_id, n.depth, n.via_relationship) for n in resp.nodes] == [("B", 1, "E-AB")]


@pytest.mark.asyncio
async def test_an_edge_type_whose_inheritance_cannot_be_composed_is_still_an_edge_type(clean):
    """template-store refuses the resolved read of a template whose parent was
    deleted (409 inheritance_unresolved). The edge type dropped out of the edge
    set: a filter naming it answered an empty page and an unfiltered listing
    lost its edges (ca27293e review R3). ``usage`` is on the template's own
    row, which the unresolved read still serves."""
    await _doc("A")
    await _doc("B")
    await _edge("E-AB", "A", "B")
    broken = {EDGE: {"usage": "relationship", "value": "MEMBER_OF", "extends": "GONE"}}

    with _store({}, unresolvable=broken):
        named = await DocumentService().find_relationships("A", template_ids=[EDGE])
        listed = await DocumentService().find_relationships("A")
        walked = await DocumentService().traverse_relationships("A", type_ids=[EDGE])

    assert [i.document_id for i in named.items] == ["E-AB"]
    assert [i.document_id for i in listed.items] == ["E-AB"]
    assert [n.document_id for n in walked.nodes] == ["B"]


@pytest.mark.asyncio
async def test_an_unresolvable_entity_template_is_still_no_edge_type(clean):
    await _doc("A")
    await _doc("B")
    await _edge("E-NOTE", "A", "B", template=ENTITY)
    broken = {ENTITY: {"usage": "entity", "value": "NOTE", "extends": "GONE"}}

    with _store({}, unresolvable=broken):
        listed = await DocumentService().find_relationships("A")

    assert listed.items == []


@pytest.mark.asyncio
async def test_a_named_edge_type_the_store_does_not_hold_is_not_found(clean):
    """Edges of a type are here, but the template store holds no row for it at
    all, not even unresolved. Naming it answered an empty page, as if no edge
    of that type reached here; it is refused as not found instead. Unnamed, it
    is still left out of the edge set."""
    from document_store.services.errors import DocumentStoreError

    await _doc("A")
    await _doc("B")
    await _edge("E-AB", "A", "B")

    with _store({}), pytest.raises(DocumentStoreError) as listed:
        await DocumentService().find_relationships("A", template_ids=[EDGE])
    assert (listed.value.code, listed.value.details) == ("not_found", {"rule": "edge_type_unreadable"})

    with _store({}), pytest.raises(DocumentStoreError) as walked:
        await DocumentService().traverse_relationships("A", type_ids=[EDGE])
    assert walked.value.code == "not_found"

    with _store({}):
        unnamed = await DocumentService().find_relationships("A")
    assert unnamed.items == []


def test_only_a_not_found_refusal_answers_404():
    from document_store.api.documents import _relationship_refusal
    from document_store.services.errors import DocumentStoreError

    assert _relationship_refusal(DocumentStoreError("gone", "not_found")).status_code == 404
    assert _relationship_refusal(DocumentStoreError("bad", "validation_failed")).status_code == 400
    assert _relationship_refusal(ValueError("bad depth")).status_code == 400


@pytest.mark.asyncio
async def test_a_full_cap_reports_truncation_only_when_an_endpoint_is_left(clean):
    """The cap is full when the next hop starts. That hop reported truncated
    without reading anything; it reads up to the first unvisited endpoint."""
    for doc_id in ("A", "B", "C"):
        await _doc(doc_id)
    await _edge("E-AB", "A", "B")

    with _store(EDGE_TYPES):
        nothing_left = await DocumentService().traverse_relationships(
            "A", depth=2, type_ids=[EDGE], max_nodes=1,
        )
    assert [n.document_id for n in nothing_left.nodes] == ["B"]
    assert nothing_left.truncated is False

    await _edge("E-BC", "B", "C")
    with _store(EDGE_TYPES):
        one_left = await DocumentService().traverse_relationships(
            "A", depth=2, type_ids=[EDGE], max_nodes=1,
        )
    assert [n.document_id for n in one_left.nodes] == ["B"]
    assert one_left.truncated is True
