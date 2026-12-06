"""document-store-side Registry client.

Per-domain thin wrapper around the canonical client in
libs/wip-auth/src/wip_auth/registry_client.py. Adds document-specific
ID-generation methods (generate_document_id, generate_document_ids_bulk).
Identifier resolution (resolve_identifier) lives on the base (CASE-433).

CASE-398 consolidated the universal infrastructure into the canonical
base; what's left here is document-store-specific.
"""

import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any, NamedTuple, cast

import httpx

from wip_auth.registry_client import (
    RegistryClientBase,
    RegistryError,
    RegistryUnavailableError,
    clear_registry_transport,
    registry_row_is_outage,
    registry_unavailable_from,
    set_registry_transport,
)

logger = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def _transport_errors(operation: str) -> AsyncIterator[None]:
    """A call the Registry could not be reached for raises
    RegistryUnreachableError, a RegistryError, so every caller reports it per
    item as registry_error with ``details.rule: registry_unavailable``. A
    bare httpx error escaped them as a 500."""
    try:
        yield
    except httpx.HTTPError as e:
        raise RegistryUnreachableError(
            f"Registry unreachable ({operation}): {type(e).__name__}: {e}"
        ) from e


class RegistryUnreachableError(RegistryError):
    """A Registry call the Registry did not answer: unreachable, timed out,
    an error status (5xx: its restart, overload, an unhandled error; 429), or
    a 200 whose body a reader cannot read. A
    RegistryError, so every write path's handler reports it per item; its
    item carries ``details.rule: registry_unavailable``, as wip-auth's
    RegistryUnavailableError does, so a caller (an import that stops on an
    outage) can tell it from a refusal. An outage of def-store, template-store
    or the object store is dependency_unavailable instead."""


class SynonymFailure(NamedTuple):
    """An auto-synonym the Registry did not record: what it said, and whether
    the Registry's own failure caused it (an outage a retry can change) or it
    settled this key (a refusal of the request)."""

    reason: str
    outage: bool


def _row_failure(message: str, row: dict[str, Any]) -> RegistryError:
    """The error for a Registry row that reports a failure. A row coded for
    the Registry's own work failing is the outage class, so the item carries
    ``details.rule: registry_unavailable`` and a caller that stops on an
    outage sees one; a row that settled this item is a refusal."""
    text = f"{message}: {row.get('error') or 'no reason given'}"
    return RegistryUnreachableError(text) if registry_row_is_outage(row) else RegistryError(text)


def _auto_synonym_failures(rows: list[Any], count: int) -> list[SynonymFailure | None]:
    """Per document, None when the Registry added its auto-synonym (or the
    entry already held it), else why it did not. Fewer rows than documents, or
    a row that cannot be read, leaves that document without an answer: the
    outage, not a refusal of what it sent."""
    if len(rows) != count:
        reason = "Failed to register auto-synonym: unreadable Registry response"
        return [SynonymFailure(reason, True)] * count
    out: list[SynonymFailure | None] = [
        SynonymFailure("Failed to register auto-synonym: no result from the Registry", True),
    ] * count
    for pos, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        index = row.get("index", pos)
        if not isinstance(index, int) or not 0 <= index < count:
            continue
        status = row.get("status")
        if status in ("added", "already_exists"):
            out[index] = None
            continue
        error = row.get("error")
        out[index] = SynonymFailure(
            f"Failed to register auto-synonym: status={status}"
            + (f": {error}" if error else ""),
            status == "error" and registry_row_is_outage(row),
        )
    return out


def _status_error(message: str, response: httpx.Response) -> RegistryError:
    """The error for a Registry answer that is not 200: a 5xx or a 429 is the
    Registry not answering now (RegistryUnreachableError), as wip-auth's
    readers count them; any other status is a refusal."""
    text = f"{message}: {response.status_code} - {response.text}"
    if response.status_code >= 500 or response.status_code == 429:
        return RegistryUnreachableError(text)
    return RegistryError(text)


def _answer_object(response: httpx.Response, what: str) -> dict[str, Any]:
    """The JSON object a 200 answered. A body that is not one is no answer:
    RegistryUnreachableError, never a bare parse error."""
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise RegistryUnreachableError(f"{what}: the Registry's 200 answer is not readable")
    return data

__all__ = [
    "SYSTEM_QUALIFIER_KEY",
    "RegistryClient",
    "RegistryError",
    "RegistryUnreachableError",
    "SynonymFailure",
    "clear_registry_transport",
    "configure_registry_client",
    "get_registry_client",
    "qualified_synonym_values",
    "set_registry_transport",
]

# The key that qualifies a system-generated synonym. Every synonym is a
# qualified key-value pair: a document's identity-values synonym carries its
# template's value under this key, so the same values under two templates
# are two synonyms ("@template": "CHAPTER", "title": "X" vs "@template":
# "SCENE", "title": "X"). Keys starting with "@" are reserved for the
# system: the Registry refuses them in caller-supplied keys and synonyms, and
# template-store refuses a field with this name.
SYSTEM_QUALIFIER_KEY = "@template"


def qualified_synonym_values(
    template_value: str | None, identity_values: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The identity-values synonym for a document: the values that feed its
    identity hash (a term or reference field's resolved canonical id, every
    other field's value), qualified by its template's value. None when there
    is nothing to register, or no template value to qualify it with (an
    unqualified synonym would claim the values for every template)."""
    if not identity_values:
        return None
    if not template_value:
        logger.warning(
            "No template value to qualify the identity-values synonym %r; not registering it",
            identity_values,
        )
        return None
    return {SYSTEM_QUALIFIER_KEY: template_value, **identity_values}


def _result_rows(response: Any) -> list[Any] | None:
    """A bulk answer's result rows, or None when the body is not a readable
    bulk answer (not JSON, or no list of rows)."""
    try:
        data = response.json()
    except ValueError:
        return None
    rows = data.get("results", data) if isinstance(data, dict) else data
    return rows if isinstance(rows, list) else None


class RegistryClient(RegistryClientBase):
    """document-store-facing Registry client.

    Inherits universal infrastructure from RegistryClientBase. Adds
    document-ID-generation wrappers below.
    """

    async def generate_document_id(
        self,
        template_id: str,
        namespace: str,
        identity_values: dict[str, Any] | None = None,
        has_identity_fields: bool = True,
        created_by: str | None = None,
        entry_id: str | None = None,
        skip_identity_value_synonym: bool = False,
        synonym_values: dict[str, Any] | None = None,
    ) -> tuple[str, bool, str | None]:
        """Generate or retrieve a document ID. Returns (id, is_new, identity_hash).

        skip_identity_value_synonym (CASE-430): for relationship/edge types,
        still compute identity_hash for the primary key but suppress the bare
        identity-values synonym ({source_ref, target_ref}) that would collide
        across edge types between the same pair.

        synonym_values: the identity-values synonym, the hash feed qualified
        by the template ({"@template": <template value>, **identity_values}).
        A term or reference identity field holds its resolved canonical ID in
        both, so the document is no bearer of its referent's name.

        An error row is read by what it codes: the Registry's own failure
        raises the outage class, a row that settled this key raises a
        refusal.
        """
        composite_key: dict[str, Any] = (
            {"ns": namespace, "template_id": template_id} if has_identity_fields else {}
        )
        item: dict[str, Any] = {
            "namespace": namespace,
            "entity_type": "documents",
            "composite_key": composite_key,
            "identity_values": identity_values if has_identity_fields else None,
            "synonym_values": synonym_values if has_identity_fields else None,
            "skip_identity_value_synonym": skip_identity_value_synonym,
            "created_by": created_by,
            "source_info": {"system_id": "document-store"},
        }
        if entry_id:
            item["entry_id"] = entry_id

        async with _transport_errors("document ID registration"), self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/entries/register",
                headers=self._get_headers(),
                json=[item],
            )
            if response.status_code != 200:
                raise _status_error("Failed to generate document ID", response)
            data = response.json()
            result = data["results"][0]
            if result["status"] == "error":
                raise _row_failure("Registration error", result)
            is_new = result["status"] == "created"
            identity_hash = result.get("identity_hash")
            return result["registry_id"], is_new, identity_hash

    async def generate_document_ids_bulk(
        self,
        items: list[dict[str, Any]],
        namespace: str,
        created_by: str | None = None,
    ) -> list[dict[str, Any]]:
        """Generate multiple document IDs in one request."""
        registry_items: list[dict[str, Any]] = []
        for item in items:
            has_identity = item.get("has_identity_fields", True)
            if has_identity:
                composite_key: dict[str, Any] = {
                    "ns": namespace,
                    "template_id": item["template_id"],
                }
                identity_values = item.get("identity_values")
                synonym_values = item.get("synonym_values")
            else:
                composite_key = {}
                identity_values = None
                synonym_values = None

            entry: dict[str, Any] = {
                "namespace": namespace,
                "entity_type": "documents",
                "composite_key": composite_key,
                "identity_values": identity_values,
                "synonym_values": synonym_values,
                # CASE-430: relationship/edge types suppress the bare
                # identity-values synonym (set per item by bulk_create).
                "skip_identity_value_synonym": bool(item.get("skip_identity_value_synonym")),
                "created_by": created_by,
                "source_info": {"system_id": "document-store"},
            }
            if item.get("entry_id"):
                entry["entry_id"] = item["entry_id"]
            registry_items.append(entry)

        async with _transport_errors("document ID registration"), self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/entries/register",
                headers=self._get_headers(),
                json=registry_items,
            )
            if response.status_code != 200:
                raise _status_error("Failed to generate document IDs", response)
            data = response.json()
            return cast(list[dict[str, Any]], data["results"])

    async def lookup_document_by_primary_key(
        self, namespace: str, template_id: str, identity_hash: str,
    ) -> str | None:
        """The document_id whose primary key is (namespace, template_id,
        identity_hash), or None.

        The key a document write registers (generate_document_id): synonyms
        are not searched, so only the document whose identity this IS can
        match, never one that merely carries the values as a synonym.

        A Registry that cannot answer (unreachable, timed out, a 5xx or a
        429, or a row coding its own failure) raises RegistryUnavailableError:
        an outage is not "no such document". A 4xx, or a row that refused the
        item, is a refusal and raises RegistryError.
        """
        try:
            async with self._make_client() as client:
                response = await client.post(
                    f"{self.base_url}/api/registry/entries/lookup/by-key",
                    headers=self._get_headers(),
                    json=[{
                        "namespace": namespace,
                        "entity_type": "documents",
                        "composite_key": {
                            "ns": namespace,
                            "template_id": template_id,
                            "identity_hash": identity_hash,
                        },
                        "search_synonyms": False,
                    }],
                )
        except httpx.HTTPError as e:
            raise registry_unavailable_from("document key lookup", error=e) from e
        if response.status_code >= 500 or response.status_code == 429:
            raise registry_unavailable_from("document key lookup", response)
        if response.status_code != 200:
            # A 4xx is the Registry refusing the lookup, not failing to answer.
            raise RegistryError(
                f"Registry refused a document key lookup: {response.status_code} - {response.text}"
            )
        result = response.json()["results"][0]
        if result.get("status") == "error":
            # A row that codes the Registry's own failure is an outage, never
            # "no such document"; one that refused the item is a refusal.
            text = f"Registry could not look up a document key: {result.get('error')}"
            if registry_row_is_outage(result):
                raise RegistryUnavailableError(text, "document key lookup")
            raise RegistryError(text)
        return cast(str, result["entry_id"]) if result.get("status") == "found" else None

    async def rekey_identity(
        self,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Re-key document entries' composite keys to new identity hashes.

        The identity migration's Registry leg: each item is
        ``{entry_id, identity_hash}``, and the Registry rewrites the entry's
        primary composite key (a representation change on the same entity —
        its own sanctioned path, distinct from identity-changing moves).
        Returns the per-item result list.
        """
        async with _transport_errors("identity re-key"), self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/entries/rekey-identity",
                headers=self._get_headers(),
                json=items,
            )
            if response.status_code != 200:
                raise _status_error("Failed to re-key identities", response)
            return cast(list[dict[str, Any]], response.json()["results"])

    async def replace_identity_synonyms(
        self, items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Replace document entries' identity-values synonyms (the migration
        leg of the identity-synonym change). ``items`` are ``{entry_id,
        synonym_values}``; returns the per-item results (status replaced /
        unchanged / skipped / not_found / conflict / error)."""
        async with _transport_errors("identity-synonym replacement"), self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/entries/replace-identity-synonym",
                headers=self._get_headers(),
                json=items,
            )
            if response.status_code != 200:
                raise _status_error("Failed to replace identity synonyms", response)
            return cast(list[dict[str, Any]], response.json()["results"])

    async def add_synonyms(
        self,
        entry_id: str,
        namespace: str,
        entity_type: str,
        synonyms: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Register synonyms for a registry entry.

        Returns the per-item result list (each {index, status,
        registry_id, error}); status is one of added / already_exists /
        target_not_found / error. The bulk envelope is unwrapped here so callers
        can inspect per-synonym outcomes (CASE-434/436) rather than discarding
        them.
        """
        items = [
            {
                "target_id": entry_id,
                "synonym_namespace": namespace,
                "synonym_entity_type": entity_type,
                "synonym_composite_key": syn,
            }
            for syn in synonyms
        ]
        async with _transport_errors("synonym registration"), self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/synonyms/add",
                headers=self._get_headers(),
                json=items,
            )
            if response.status_code != 200:
                raise _status_error("Failed to add synonyms", response)
            data = response.json()
            return cast(list[dict[str, Any]], data.get("results", []))

    async def remove_synonyms(
        self,
        entry_id: str,
        namespace: str,
        entity_type: str,
        synonyms: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Remove synonyms from a registry entry (rollback of a partial
        add). Returns the per-item result list. Not gated by deletion_mode —
        it is a normal synonym edit that also releases the claim."""
        items = [
            {
                "target_id": entry_id,
                "synonym_namespace": namespace,
                "synonym_entity_type": entity_type,
                "synonym_composite_key": syn,
            }
            for syn in synonyms
        ]
        async with _transport_errors("synonym removal"), self._make_client() as client:
            response = await client.post(
                f"{self.base_url}/api/registry/synonyms/remove",
                headers=self._get_headers(),
                json=items,
            )
            if response.status_code != 200:
                raise _status_error("Failed to remove synonyms", response)
            data = response.json()
            return cast(list[dict[str, Any]], data.get("results", []))

    @staticmethod
    def _auto_synonym_key(
        namespace: str,
        template_value: str,
        identity_hash: str | None,
        has_identity_fields: bool,
    ) -> dict[str, Any]:
        """The composite key of a document's auto-synonym.

        With identity fields: the template plus the identity hash. Without:
        a portable UUID4, the document's only address apart from its id.
        """
        if has_identity_fields and identity_hash:
            return {
                "ns": namespace,
                "type": "document",
                "template": template_value,
                "identity_hash": identity_hash,
            }
        return {
            "ns": namespace,
            "type": "document",
            "portable_id": str(uuid.uuid4()),
        }

    async def register_auto_synonym(
        self,
        document_id: str,
        namespace: str,
        template_value: str,
        identity_hash: str | None,
        has_identity_fields: bool,
        created_by: str | None = None,
    ) -> None:
        """Register a document auto-synonym.

        For documents with identity fields: composite key includes template +
        identity_hash. Without: includes a portable UUID4. Failure raises and
        prevents document creation: a refusal as RegistryError, a Registry
        that does not answer (unreachable, a 5xx or a 429, or an answer whose
        row codes the Registry's own failure) as RegistryUnreachableError, so
        the item reads as an outage. The one-item case of
        register_auto_synonyms_per_item, which draws that line.
        """
        [failure] = await self.register_auto_synonyms_per_item(
            [{
                "document_id": document_id,
                "template_value": template_value,
                "identity_hash": identity_hash,
                "has_identity_fields": has_identity_fields,
            }],
            namespace=namespace,
            created_by=created_by,
        )
        if failure is not None:
            message = f"{failure.reason} (document {document_id})"
            if failure.outage:
                raise RegistryUnreachableError(message)
            raise RegistryError(message)

    async def register_auto_synonyms_per_item(
        self,
        documents: list[dict[str, Any]],
        namespace: str,
        created_by: str | None = None,
    ) -> list[SynonymFailure | None]:
        """Register the auto-synonyms of several new documents in one call.

        ``documents`` holds dicts with document_id, template_value,
        identity_hash and has_identity_fields. Returns one entry per
        document, in order: None when its synonym is registered (or already
        was), else a SynonymFailure saying why it was not — so a bulk create
        can fail exactly the documents whose synonym the Registry did not
        record, and label each one the way its row read. A refusing status
        (a 4xx other than 429) fails every document the same way. A Registry
        that does not answer (unreachable, a 5xx or a 429) raises
        RegistryUnreachableError: an outage, which the caller reports on every
        document as one.
        """
        if not documents:
            return []
        payload = [
            {
                "target_id": d["document_id"],
                "synonym_namespace": namespace,
                "synonym_entity_type": "documents",
                "synonym_composite_key": self._auto_synonym_key(
                    namespace, d.get("template_value") or "",
                    d.get("identity_hash"), bool(d.get("has_identity_fields")),
                ),
                "created_by": created_by,
            }
            for d in documents
        ]
        try:
            async with _transport_errors("auto-synonym registration"), self._make_client() as client:
                response = await client.post(
                    f"{self.base_url}/api/registry/synonyms/add",
                    headers=self._get_headers(),
                    json=payload,
                )
        except RegistryUnreachableError:
            raise
        except Exception as e:
            return [SynonymFailure(f"Failed to register auto-synonym: {e}", False)] * len(documents)
        if response.status_code >= 500 or response.status_code == 429:
            raise _status_error("Failed to register auto-synonym", response)
        if response.status_code != 200:
            reason = (
                f"Failed to register auto-synonym: {response.status_code} - {response.text}"
            )
            return [SynonymFailure(reason, False)] * len(documents)
        rows = _result_rows(response)
        if rows is None:
            # A 200 whose body is not a bulk answer recorded nothing and says
            # nothing about any document: the outage, not a refusal.
            raise RegistryUnreachableError(
                "Failed to register auto-synonym: unreadable Registry response"
            )
        return _auto_synonym_failures(rows, len(documents))

    async def get_namespace_status(self, namespace: str) -> str | None:
        """The namespace's lifecycle status as the Registry serves it, or None
        when the Registry does not serve it to this service's key: deleted,
        no grant, or locked for deletion when the key is not a platform admin
        (a platform admin sees "locked"). None never says which.

        Raises RegistryUnreachableError (a RegistryError) when the Registry
        cannot be reached, answers 5xx or 429, or answers 200 with a body that
        is not an object; RegistryError when it refuses (any other non-200 but
        404) — callers gating a destructive action must fail closed.
        """
        async with _transport_errors("namespace status"), self._make_client() as client:
            response = await client.get(
                f"{self.base_url}/api/registry/namespaces/{namespace}",
                headers=self._get_headers(),
            )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise _status_error(f"Failed to fetch namespace {namespace}", response)
        return cast(str, _answer_object(response, f"Namespace {namespace}").get("status"))

    async def get_namespace_deletion_journal(self, namespace: str) -> dict[str, Any] | None:
        """The Registry's most recent deletion journal for the namespace, or
        None when it has none (404 — also what a key that is not a platform
        admin gets). Raises RegistryUnreachableError (a RegistryError) when the
        Registry cannot be reached, answers 5xx or 429, or answers 200 with a
        body that is not an object; RegistryError when it refuses.

        Among the journal's fields is ``journal_id``: the id the Registry names
        on the storage deletes it sends for that deletion.
        """
        async with _transport_errors("deletion journal"), self._make_client() as client:
            response = await client.get(
                f"{self.base_url}/api/registry/namespaces/{namespace}/deletion-status",
                headers=self._get_headers(),
            )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise _status_error(f"Failed to fetch the deletion journal of {namespace}", response)
        return _answer_object(response, f"The deletion journal of {namespace}")

    async def get_namespace_deletion_step_keys(
        self, namespace: str, step_order: int
    ) -> dict[str, Any] | None:
        """The stored-object keys the namespace's most recent deletion journal
        recorded for one file-storage step, or None when it has no such step
        (404). The body carries ``journal_id``, ``step_order``,
        ``keys_available`` and, when available, ``keys``; when the step's key
        batch no longer exists, ``keys_available`` is false with the reason.
        Raises RegistryUnreachableError (a RegistryError) when the Registry
        cannot be reached, answers 5xx or 429, or answers 200 with a body that
        is not an object; RegistryError when it refuses."""
        async with _transport_errors("deletion step keys"), self._make_client() as client:
            response = await client.get(
                f"{self.base_url}/api/registry/namespaces/{namespace}"
                f"/deletion-steps/{step_order}/keys",
                headers=self._get_headers(),
            )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise _status_error(
                f"Failed to fetch step {step_order} of {namespace}'s deletion journal", response,
            )
        return _answer_object(response, f"Step {step_order} of {namespace}'s deletion journal")


# ── Singleton ───────────────────────────────────────────────────────────────


_client: RegistryClient | None = None


def get_registry_client() -> RegistryClient:
    """Get the singleton Registry client instance."""
    global _client
    if _client is None:
        _client = RegistryClient()
    return _client


def configure_registry_client(
    base_url: str | None = None,
    api_key: str | None = None,
) -> RegistryClient:
    """Configure the Registry client singleton.

    Tests inject transport via set_registry_transport(...) at module scope
    rather than per-instance transport= kwarg. CASE-398.
    """
    global _client
    _client = RegistryClient(base_url=base_url, api_key=api_key)
    return _client
