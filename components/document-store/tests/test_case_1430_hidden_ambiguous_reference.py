"""An ambiguous reference into a namespace the writer may not reference reads
as a reference to nothing (CASE-1430).

A reference that several entities answer was reported as
`ambiguous_reference`, with the candidates, before the inbound gate was
asked. A writer who may not reference a closed namespace was therefore shown
its documents (ids, template values, matched keys), while a value nothing
bears got `reference_not_found`. The gate is now asked of every candidate;
when it refuses all of them the write gets exactly the not-found answer. A
writer who may reference the namespace keeps the ambiguity and its
candidates.

The document path runs for real: 'xns-closed' is closed (the default) and
only the reader key reads it; every MOLECULE document carries the template's
value in its auto-synonym, so two of them make `xns-closed:MOLECULE`
ambiguous. The gate's other side — a writer that cannot read the namespace
while the namespace accepts inbound references — is seeded through the
validator's namespace cache, which the gate reads. The terminology and
target-template paths take the ambiguity from def-store and the Registry,
which hold none here, so it is faked.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from httpx import AsyncClient

from document_store.services import validation_service as vs
from document_store.services.def_store_client import DefStoreClient
from document_store.services.reference_validator import get_reference_validator
from document_store.services.validation_service import ValidationResult, ValidationService
from wip_auth.registry_client import AmbiguousIdentifierError

API = "/api/document-store"
READER = {"X-API-Key": "test_xns_reader_key"}
WRITER = {"X-API-Key": "test_xns_writer_key"}


async def _post(client: AsyncClient, headers: dict, items: list[dict]) -> dict:
    resp = await client.post(f"{API}/documents", headers=headers, json=items)
    assert resp.status_code == 200, resp.text
    return resp.json()["results"][0]


def _edge(source: str, target: str) -> list[dict]:
    return [{
        "namespace": "wip", "template_id": "wip:EXPERIMENT_INPUT",
        "data": {"source_ref": source, "target_ref": target, "role": "input"},
    }]


@pytest.fixture
async def two_molecules(client: AsyncClient, auth_headers: dict) -> tuple[str, list[str]]:
    exp = await _post(client, auth_headers, [{
        "namespace": "wip", "template_id": "wip:EXPERIMENT",
        "data": {"experiment_id": "EXP-1430", "name": "x"},
    }])
    molecules = [
        await _post(client, auth_headers, [{
            "namespace": "xns-closed", "template_id": "wip:MOLECULE",
            "data": {"molecule_id": f"MOL-1430-{n}", "name": "x"},
        }])
        for n in (1, 2)
    ]
    assert exp["status"] == "created" and all(m["status"] == "created" for m in molecules)
    return exp["document_id"], [m["document_id"] for m in molecules]


@pytest.mark.asyncio
async def test_a_hidden_ambiguous_document_reference_reads_as_missing(
    client: AsyncClient, two_molecules,
) -> None:
    exp_id, molecule_ids = two_molecules
    hidden = await _post(client, WRITER, _edge(exp_id, "xns-closed:MOLECULE"))
    unknown = await _post(client, WRITER, _edge(exp_id, "xns-closed:NO_SUCH_VALUE"))
    assert hidden["status"] == "error", hidden
    body = json.dumps(hidden)
    assert not any(m in body for m in molecule_ids), body
    assert body.replace("xns-closed:MOLECULE", "<V>") == json.dumps(unknown).replace(
        "xns-closed:NO_SUCH_VALUE", "<V>",
    )


@pytest.mark.asyncio
async def test_a_writer_who_may_reference_the_namespace_sees_the_ambiguity(
    client: AsyncClient, two_molecules,
) -> None:
    """The control: the same value is ambiguous for a writer who reads the
    namespace, so the hidden case above reached the ambiguity."""
    exp_id, molecule_ids = two_molecules
    item = await _post(client, READER, _edge(exp_id, "xns-closed:MOLECULE"))
    [error] = [e for e in item["details"]["errors"] if e["code"] == "ambiguous_reference"]
    assert {c["document_id"] for c in error["details"]["candidates"]} == set(molecule_ids)


@pytest.fixture
def xns_closed_open_to_inbound():
    """Mark 'xns-closed' open to inbound references for this test only.

    The gate asks the reference validator's singleton, which caches namespace
    settings for a few seconds, so the entry is removed again: the tests above
    need the namespace closed."""
    validator = get_reference_validator()
    validator._namespace_cache["xns-closed"] = (
        time.monotonic(), {"inbound_references": "open"},
    )
    yield
    validator._namespace_cache.pop("xns-closed", None)


@pytest.mark.asyncio
async def test_a_writer_that_may_reference_an_open_namespace_sees_the_ambiguity(
    client: AsyncClient, two_molecules, xns_closed_open_to_inbound,
) -> None:
    """The gate's other side: the control above passes it through
    `caller_can_read`; here the writer still cannot read 'xns-closed' and passes
    because the namespace accepts inbound references. Neither reads as hidden."""
    exp_id, molecule_ids = two_molecules
    item = await _post(client, WRITER, _edge(exp_id, "xns-closed:MOLECULE"))
    [error] = [e for e in item["details"]["errors"] if e["code"] == "ambiguous_reference"]
    assert {c["document_id"] for c in error["details"]["candidates"]} == set(molecule_ids)


# ── terminology references: def-store's 409, asked with the service key ──

CANDIDATES = [
    {"entry_id": "T-HIDDEN-1", "namespace": "hidden"},
    {"entry_id": "T-HIDDEN-2", "namespace": "hidden"},
    {"entry_id": "T-SEEN", "namespace": "seen"},
]


def _def_store(candidates: list[dict], *, structured: bool = True):  # type: ignore[no-untyped-def]
    def answer(request: httpx.Request) -> httpx.Response:
        if "NOPE" in request.url.path:
            return httpx.Response(404, json={"detail": "Terminology not found"})
        message = "terminology identifier is ambiguous: " + ", ".join(c["entry_id"] for c in candidates)
        detail: dict = {"error": "ambiguous", "error_code": "ambiguous_reference", "message": message}
        if structured:
            detail["candidates"] = candidates
        return httpx.Response(409, json={"detail": detail})
    return answer


async def _hidden_refused(namespace: str | None, entity_id: str | None) -> bool:
    return namespace == "hidden"


async def _resolve_terminology(
    value: str, candidates: list[dict], *, structured: bool = True,
) -> ValidationResult:
    client = DefStoreClient(base_url="http://def-store", api_key="k")
    result = ValidationResult()
    with patch("document_store.services.def_store_client.get_def_store_transport",
               return_value=httpx.MockTransport(_def_store(candidates, structured=structured))), \
         patch.object(vs, "get_def_store_client", return_value=client), \
         patch.object(vs, "gate_refuses", side_effect=_hidden_refused):
        await ValidationService()._resolve_terminology_reference(value, result, "vocab", namespace="appns")
    return result


@pytest.mark.asyncio
async def test_a_terminology_ambiguous_only_among_hidden_ones_reads_as_missing() -> None:
    hidden = await _resolve_terminology("hidden:SHADE", CANDIDATES[:2])
    unknown = await _resolve_terminology("hidden:NOPE", CANDIDATES[:2])
    assert [e["code"] for e in hidden.errors] == ["invalid_terminology_reference"]
    assert json.dumps(hidden.errors).replace("SHADE", "<V>") == json.dumps(unknown.errors).replace("NOPE", "<V>")
    assert "T-HIDDEN" not in json.dumps(hidden.errors)


@pytest.mark.asyncio
async def test_a_terminology_ambiguity_names_only_the_candidates_the_writer_may_see() -> None:
    result = await _resolve_terminology("SHADE", CANDIDATES)
    [error] = result.errors
    assert error["code"] == "ambiguous_reference"
    assert "T-SEEN" in error["message"] and "T-HIDDEN" not in error["message"]
    # One visible candidate out of three: the message names what the writer may
    # see and states no count, which would read as the number of bearers.
    assert error["message"] == (
        "Terminology 'SHADE' is ambiguous (T-SEEN); "
        "use a canonical ID or a qualified value"
    )


@pytest.mark.asyncio
async def test_a_terminology_ambiguity_among_visible_ones_keeps_def_stores_answer() -> None:
    result = await _resolve_terminology("SHADE", [*CANDIDATES[2:], {"entry_id": "T-SEEN-2", "namespace": "seen"}])
    [error] = result.errors
    assert error["code"] == "ambiguous_reference"
    assert "T-SEEN" in error["message"] and "T-SEEN-2" in error["message"]


# ── target templates: the Registry's ambiguity ──


async def _allowed(candidates: list[dict]) -> set[str]:
    registry = AsyncMock()
    registry.resolve_identifier = AsyncMock(
        side_effect=AmbiguousIdentifierError("hidden:TWIN", candidates, len(candidates)),
    )
    with patch("document_store.services.registry_client.get_registry_client", return_value=registry), \
         patch.object(vs, "gate_refuses", side_effect=_hidden_refused):
        return await ValidationService()._allowed_template_ids(["hidden:TWIN"], "appns")


@pytest.mark.asyncio
async def test_a_target_template_ambiguous_only_among_hidden_ones_does_not_resolve() -> None:
    assert await _allowed(CANDIDATES[:2]) == set()


@pytest.mark.asyncio
async def test_a_target_template_ambiguity_names_only_visible_candidates() -> None:
    with pytest.raises(AmbiguousIdentifierError) as raised:
        await _allowed(CANDIDATES)
    assert [c["entry_id"] for c in raised.value.candidates] == ["T-SEEN"]


async def _endpoint_verdict(entry: str, candidates: list[dict] | None):
    """Does a reference field accepting `entry` as its declared target template
    take a document of another template, and what does it answer when not?

    One level above `_allowed_template_ids`: the empty family it hands back for
    an ambiguity the gate refuses is read there as a disallowed endpoint, and
    an ambiguity some candidates survive is reported with those only.
    `candidates=None` stands for an entry that resolves to nothing."""
    registry = AsyncMock()
    registry.resolve_identifier = (
        AsyncMock(return_value=None) if candidates is None else AsyncMock(
            side_effect=AmbiguousIdentifierError(entry, candidates, len(candidates)),
        )
    )
    result = ValidationResult()
    with patch("document_store.services.registry_client.get_registry_client", return_value=registry), \
         patch.object(vs, "gate_refuses", side_effect=_hidden_refused):
        allowed = await ValidationService()._endpoint_allows(
            SimpleNamespace(template_id="T-DOC"), None, [entry], result,
            "target_ref", "latest", "appns",
        )
    return allowed, result


@pytest.mark.asyncio
async def test_a_target_template_hidden_from_the_writer_refuses_as_an_unresolvable_endpoint() -> None:
    hidden, hidden_result = await _endpoint_verdict("hidden:TWIN", CANDIDATES[:2])
    unknown, unknown_result = await _endpoint_verdict("hidden:TWIN", None)
    assert hidden is False and unknown is False
    assert json.dumps(hidden_result.errors) == json.dumps(unknown_result.errors)
    assert "T-HIDDEN" not in json.dumps(hidden_result.errors)


@pytest.mark.asyncio
async def test_the_target_template_ambiguity_a_writer_may_reference_lists_its_visible_candidates() -> None:
    allowed, result = await _endpoint_verdict("hidden:TWIN", CANDIDATES)
    assert allowed is False
    [error] = result.errors
    assert error["code"] == "ambiguous_reference"
    assert [c["entry_id"] for c in error["details"]["candidates"]] == ["T-SEEN"]

# A 409 that lists no candidates cannot be narrowed: every count check passes
# trivially on two empty lists, and what is left is def-store's own message,
# written for the service key that sees every namespace. It reads as a miss.


@pytest.mark.asyncio
async def test_an_ambiguity_that_lists_no_candidates_reads_as_missing() -> None:
    hidden = await _resolve_terminology("hidden:SHADE", CANDIDATES[:2], structured=False)
    unknown = await _resolve_terminology("hidden:NOPE", CANDIDATES[:2], structured=False)
    assert [e["code"] for e in hidden.errors] == ["invalid_terminology_reference"], hidden.errors
    assert json.dumps(hidden.errors).replace("SHADE", "<V>") == json.dumps(unknown.errors).replace("NOPE", "<V>")
    assert "T-HIDDEN" not in json.dumps(hidden.errors)


# ── business keys: the matches are the candidates, gated like any other ──

MATCHES = [("DOC-HIDDEN", "MOLECULE"), ("DOC-SEEN", "EXPERIMENT")]
IDENTITIES = {"MOLECULE": ["molecule_id"], "EXPERIMENT": ["experiment_id"]}


def _gate_dropping(*dropped: str):  # type: ignore[no-untyped-def]
    async def gate(candidates: list[dict], id_key: str, namespace: str | None = None) -> list[dict]:
        return [c for c in candidates if c.get(id_key) not in dropped]
    return gate


async def _business_key(dropped: tuple[str, ...]) -> tuple:  # type: ignore[no-untyped-def]
    with patch.object(ValidationService, "_match_business_key",
                     AsyncMock(return_value=(IDENTITIES, MATCHES, None))), \
         patch.object(vs, "_gate_candidates", _gate_dropping(*dropped)):
        return await ValidationService()._resolve_business_key_reference(
            {"molecule_id": "MOL-1"}, ["wip:MOLECULE", "wip:EXPERIMENT"], "appns", None,
        )


@pytest.mark.asyncio
async def test_a_business_key_names_only_the_matches_the_writer_may_reference() -> None:
    doc, error = await _business_key(("DOC-HIDDEN",))
    assert doc is None, "a lone survivor is never picked for the writer"
    assert error["code"] == "ambiguous_reference"
    assert [c["document_id"] for c in error["details"]["candidates"]] == ["DOC-SEEN"]
    assert "DOC-HIDDEN" not in json.dumps(error)
    assert "several" not in error["message"], "the answer counts nothing it will not show"


@pytest.mark.asyncio
async def test_a_business_key_whose_matches_are_all_refused_reads_as_matching_nothing() -> None:
    assert await _business_key(("DOC-HIDDEN", "DOC-SEEN")) == (None, None)


def test_an_ambiguity_narrowed_to_one_candidate_claims_no_more_than_it_lists() -> None:
    result = ValidationResult()
    vs._report_ambiguous_document(
        result, "wip:MOLECULE", "ref", ["wip:MOLECULE"],
        [{"document_id": "DOC-SEEN", "template_value": "MOLECULE"}],
    )
    [error] = result.errors
    assert error["code"] == "ambiguous_reference"
    assert "several" not in error["message"], error["message"]
