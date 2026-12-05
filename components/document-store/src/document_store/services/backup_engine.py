"""Direct MongoDB backup/restore engine (CASE-23 redesign).

Replaces the toolkit-based HTTP-fan-out engine with direct motor cursor
reads for backup and bulk inserts for restore. Runs inside document-store,
which shares the MongoDB instance with all other services.

The engine emits :class:`~wip_archive.models.ProgressEvent` via a callback,
making it compatible with the existing ``start_async_job`` / SSE machinery
in :mod:`backup_service`.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import hashlib
import logging
import os
import socket
from collections.abc import Callable, Iterable, Iterator
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, NoReturn, TypeVar, cast

from motor.motor_asyncio import AsyncIOMotorClient
from wip_archive.archive import ArchiveReader, ArchiveWriter
from wip_archive.exceptions import UnsafePathError
from wip_archive.models import (
    EntityCounts,
    Manifest,
    NamespaceConfig,
    NamespaceEntry,
    ProgressEvent,
)
from wip_archive.paths import is_safe_segment
from wip_archive.referents import ReferentCollector
from wip_archive.remap import IDRemapper

from wip_auth import REGISTRY_KEY, service_api_key
from wip_auth.build_info import build_metadata
from wip_auth.composite_key import (
    claims_primary_key,
    compute_composite_key_hash,
    entry_key_hash,
)
from wip_auth.template_identity import TemplateIdentityRow, effective_identity_fields

from .archived_status import retire_archived_row
from .document_chains import (
    UnsortedArchive,
    compact_heads,
    head_of,
    iter_chains,
    transformed_chains,
)
from .file_storage_client import (
    FileStorageClient,
    FileStorageError,
    FileStorageNotFoundError,
    FileStorageUnavailableError,
)
from .merge_definitions import (
    DEFINITION_TYPES,
    DefinitionsPlan,
    DefinitionsPlanner,
    TemplateAlignment,
)
from .merge_plan import MERGE_ENTITY_SPECS, Clash, EntityPlan, MergePlanner
from .namespace_map import (
    NamespaceMapError,
    merge_map_targets,
    validated_namespace_map,
)
from .referent_resolution import resolve_referents
from .remap_restore import (
    REMAP_ENTITY_ORDER,
    RemapPlan,
    RemapSource,
    TemplateDefinitions,
    check_collisions_before_writing,
    plan_multi,
    rehash_document_row,
    remap_file,
    template_definition,
)
from .reporting_client import ReportingSyncClient, is_refused
from .template_store_client import get_template_store_client

logger = logging.getLogger("document_store.backup_engine")

_T = TypeVar("_T")

# ---------------------------------------------------------------------------
# Collection map: (archive entity type) → (database env var, database default, collection name)
#
# Archive entity type and MongoDB collection name match: "term_relations".
# ---------------------------------------------------------------------------

_DB_REGISTRY = os.getenv("REGISTRY_DATABASE_NAME", "wip_registry")
_DB_DEF_STORE = os.getenv("DEF_STORE_DATABASE_NAME", "wip_def_store")
_DB_TEMPLATE_STORE = os.getenv("TEMPLATE_STORE_DATABASE_NAME", "wip_template_store")
_DB_DOCUMENT_STORE = os.getenv("DOCUMENT_STORE_DATABASE_NAME", "wip_document_store")

# Composite-key claims are the Registry's uniqueness gate: one row per
# (namespace, entity_type, composite_key_hash) naming the entry that owns it.
# They are NOT backed up — every claim is derivable from the registry entries
# themselves — but they MUST be recreated after a restore. Without them a
# restored namespace has entries whose keys nothing claims, so the next write
# reusing one of those keys passes the gate and mints a duplicate identity.
CLAIMS_COLLECTION: tuple[str, str] = (_DB_REGISTRY, "composite_key_claims")

# One row per restore into a namespace (models/restore_provenance.py). Not an
# archive entity type: the rows travel inside the manifest's namespace entry,
# because they describe the namespace's history, not its content.
PROVENANCE_COLLECTION: tuple[str, str] = (_DB_DOCUMENT_STORE, "restore_provenance")


def _derived_chain(raw: Any) -> list[dict[str, Any]]:
    """The manifest's ``derived_from`` as a list of hops, oldest first.

    Producers write a list; a single object is accepted as a one-hop chain.
    Anything else — absent, or a shape no producer writes — is no chain.
    """
    if isinstance(raw, list):
        return [hop for hop in raw if isinstance(hop, dict)]
    if isinstance(raw, dict):
        return [raw]
    return []


def _file_sha256(path: Any) -> str | None:
    """SHA-256 of the whole archive file, or None when there is no file."""
    if not isinstance(path, (str, Path)):
        return None
    file = Path(path)
    if not file.is_file():
        return None
    digest = hashlib.sha256()
    with file.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()

# (archive_entity_type) → (database_name, collection_name)
COLLECTION_MAP: dict[str, tuple[str, str]] = {
    "terminologies": (_DB_DEF_STORE, "terminologies"),
    "terms": (_DB_DEF_STORE, "terms"),
    "term_relations": (_DB_DEF_STORE, "term_relations"),
    "templates": (_DB_TEMPLATE_STORE, "templates"),
    "documents": (_DB_DOCUMENT_STORE, "documents"),
    "files": (_DB_DOCUMENT_STORE, "files"),
    "registry_entries": (_DB_REGISTRY, "registry_entries"),
}

# Backup reads these entity types in this order.
BACKUP_ENTITY_ORDER = [
    "terminologies",
    "terms",
    "term_relations",
    "templates",
    "documents",
    "files",
    "registry_entries",
]

# Every entity stream is exported in natural-key order, so an archive
# member's bytes are a pure function of corpus content — not of whichever
# index the query planner happened to walk. Unordered exports produced row
# permutations across otherwise-identical backups, which broke byte-level
# parity checks and cost up to ~32% archive size: near-identical versions of
# the same document only deflate well when they sit inside the same 32 KB
# compression window. allow_disk_use on the cursor covers namespaces where
# the sort cannot ride an index.
EXPORT_SORT_ORDER: dict[str, list[tuple[str, int]]] = {
    "terminologies": [("terminology_id", 1)],
    "terms": [("terminology_id", 1), ("value", 1)],
    "term_relations": [("source_term_id", 1), ("relation_type", 1), ("target_term_id", 1)],
    "templates": [("template_id", 1), ("version", 1)],
    "documents": [("document_id", 1), ("version", 1)],
    "files": [("file_id", 1)],
    "registry_entries": [("entry_id", 1)],
}

# What a fresh restore's Registry key for a document needs
# (`composite_key_for("documents", ...)`): the planner keeps one such row per
# document and streams the rest (CASE-959).
_DOCUMENT_KEY_FIELDS = ("document_id", "template_id", "identity_hash", "version")

# Ids per $in when reading the out-of-archive referents' Registry entries.
_REFERENT_LOOKUP_BATCH = 1000
# Ids per $in in the merge's file reference recount.
_RECOUNT_BATCH = 500
# How many object-store HEADs a restore runs at once when it checks, for the
# files an archive carries no bytes for, whether the store still holds them;
# and how many it checks between progress lines.
_BLOB_CHECK_CONCURRENCY = 16
_BLOB_CHECK_BATCH = 500

# Unresolved referents named individually on a restore job; the rest are
# counted in one more warning.
_REFERENT_WARNING_CAP = 20
# Referencing (document, field) pairs kept per unresolved referent.
_REFERENCE_SAMPLE_CAP = 20
# Files named in one job warning about files without their bytes; the rest
# are counted. A namespace-wide problem is one warning, not one per file.
_FILE_WARNING_SAMPLE = 20
_EDGE_ENDPOINT_FIELDS = ("source_ref", "target_ref")


class _UnresolvedReferent(NamedTuple):
    """A referent the target install could not identify."""

    entity_type: str
    description: str


def _unresolved_hits(
    row: dict[str, Any], unresolved: dict[str, _UnresolvedReferent]
) -> Iterator[tuple[str, str]]:
    """(field_path, referent id) for every reference of one archived document
    row that points at an unresolved referent."""
    for ref in row.get("references") or []:
        resolved = ref.get("resolved") or {}
        for key in ("document_id", "term_id", "template_id", "terminology_id"):
            target = resolved.get(key)
            if target and target in unresolved:
                yield str(ref.get("field_path") or ""), str(target)
    for kind, key in (("term_references", "term_id"), ("file_references", "file_id")):
        for ref in row.get(kind) or []:
            target = ref.get(key)
            if target and target in unresolved:
                yield str(ref.get("field_path") or ""), str(target)


def _drop_merge_rows(
    archive_entities: dict[str, list[dict[str, Any]]],
    doc_groups: dict[str, list[dict[str, Any]]] | None,
    ids: set[str],
) -> dict[str, list[dict[str, Any]]] | None:
    """Leave the given documents out of a merge: their rows and registry
    entries are removed from ``archive_entities`` in place, and the held
    document groups returned without them."""
    for entity_type in ("documents", "registry_entries"):
        if entity_type in archive_entities:
            archive_entities[entity_type] = [
                row for row in archive_entities[entity_type]
                if not _dropped_row(entity_type, row, ids)
            ]
    if doc_groups is not None:
        doc_groups = {
            doc_id: rows for doc_id, rows in doc_groups.items()
            if doc_id not in ids
        }
    return doc_groups


# The entity kinds a merge's documents can point at, with each kind's id field.
_MERGE_REFERENCE_ID_FIELD = {
    "templates": "template_id", "terms": "term_id", "terminologies": "terminology_id",
    "documents": "document_id", "files": "file_id",
}
_MERGE_REFERENCE_NOUN = {
    "templates": "template", "terms": "term", "terminologies": "terminology",
    "documents": "document", "files": "file",
}
# The kinds a reference field's resolved half names (a file field is in
# file_references; a term field also writes term_references, both count once).
_RESOLVED_KINDS = (
    ("document_id", "documents"), ("template_id", "templates"),
    ("term_id", "terms"), ("terminology_id", "terminologies"),
)


def _collect_resolved_ids(resolved: dict[str, Any], wanted: dict[str, set[str]]) -> None:
    """Add every id a reference's resolved half names to `wanted`, by kind."""
    for field_name, kind in _RESOLVED_KINDS:
        if resolved.get(field_name):
            wanted[kind].add(resolved[field_name])


def _merge_arriving(definitions: Any, built: dict[str, Any]) -> dict[str, set[str]]:
    """What a merge is about to bring with it — a reference is satisfied by
    the target OR by something arriving alongside."""
    empty_documents = EntityPlan(entity_type="documents")
    empty_files = EntityPlan(entity_type="files")
    arriving = {
        kind: {r[_MERGE_REFERENCE_ID_FIELD[kind]] for r in definitions.to_add[kind]
               if r.get(_MERGE_REFERENCE_ID_FIELD[kind])}
        for kind in ("templates", "terms", "terminologies")
    }
    arriving["documents"] = {
        d["document_id"] for d in built.get("documents", empty_documents).to_insert
        if d.get("document_id")
    }
    arriving["files"] = {
        f["file_id"] for f in built.get("files", empty_files).to_insert if f.get("file_id")
    }
    return arriving


def _dropped_in(dropped: Any, src: str) -> set[str]:
    """The document ids of the edges dropped from archived namespace ``src``
    (``dropped`` holds (namespace, document_id) pairs)."""
    return {doc_id for ns, doc_id in dropped or () if ns == src}


def _dropped_row(entity_type: str, row: dict[str, Any], dropped: set[str]) -> bool:
    """Whether this archived row belongs to a dropped edge: one of its
    document versions, or its registry entry."""
    if entity_type == "documents":
        return row.get("document_id") in dropped
    if entity_type == "registry_entries":
        return row.get("entry_id") in dropped
    return False


def _drop_from_remap_source(source: RemapSource, dropped: set[str]) -> None:
    """Take dropped edges out of a fresh restore's plan inputs: their key
    rows (or rows), and the chains streamed when documents are written."""
    rows = source.entities_by_type.get("documents")
    if rows is not None:
        source.entities_by_type["documents"] = [
            row for row in rows if row.get("document_id") not in dropped
        ]
    chains = source.document_chains
    if chains is not None:
        def kept() -> Iterator[list[dict[str, Any]]]:
            for chain in chains():
                if chain[0].get("document_id") not in dropped:
                    yield chain
        source.document_chains = kept


def _referents_for(referents: dict[str, Any], source: str) -> dict[str, Any]:
    """The referent outcome a restore records for one archived namespace:
    the run's counts, and the references and dropped edges of that
    namespace's documents."""
    out = {k: v for k, v in referents.items()
           if k not in ("unresolved_references", "dropped_edges")}
    if "unresolved_references" in referents:
        out["unresolved_references"] = [
            r for r in referents["unresolved_references"] if r["namespace"] == source
        ]
    if "dropped_edges" in referents:
        out["dropped_edges"] = [
            e for e in referents["dropped_edges"] if e["namespace"] == source
        ]
    return out


def _scan_unresolved_references(
    reader: ArchiveReader,
    sources: list[str],
    unresolved: dict[str, _UnresolvedReferent],
    edge_templates: set[str],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """One pass over the archived documents of ``sources``: who references
    each unresolved referent, and which edges to drop.

    An edge is dropped as a whole document, every version: its versions
    share the identity its endpoints form, and half an edge history would be
    a fork nobody asked for. ``edge_templates`` is empty when edges are kept.
    References from a dropped edge are reported as the drop, not again as
    unresolved references. A dropped edge is keyed by (namespace,
    document_id): ids are unique install-wide, but an archive's records
    are read as they came, and the pair is what each record carries.
    """
    # (namespace, referent) -> {document_id: field paths}
    referrers: dict[tuple[str, str], dict[str, set[str]]] = {}
    dropped: dict[tuple[str, str], dict[str, Any]] = {}
    # (namespace, edge document_id) -> (version, its endpoints), earliest seen
    earliest: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
    for src in sources:
        for row in reader.read_entities("documents", namespace=src):
            doc_id = str(row.get("document_id") or "")
            if row.get("template_id") in edge_templates:
                _note_earliest_endpoints(earliest, (src, doc_id), row)
            hits = list(_unresolved_hits(row, unresolved))
            if not hits:
                continue
            endpoints = _unresolved_document_endpoints(hits, unresolved)
            if endpoints and row.get("template_id") in edge_templates:
                _record_dropped_edge(dropped, src, doc_id, row, endpoints)
                continue
            for field_path, target in hits:
                referrers.setdefault((src, target), {}).setdefault(doc_id, set()).add(field_path)
    for key, entry in dropped.items():
        entry.update(earliest[key][1])
    return _unresolved_reference_report(referrers, dropped, unresolved), dropped


def _note_earliest_endpoints(
    earliest: dict[tuple[str, str], tuple[int, dict[str, Any]]],
    key: tuple[str, str],
    row: dict[str, Any],
) -> None:
    """Keep the endpoints of an edge document's earliest archived version
    (the lowest version; the first row read when versions are not
    recorded), which a dropped edge's record names."""
    version = int(row.get("version") or 0)
    if key in earliest and earliest[key][0] <= version:
        return
    endpoints: dict[str, Any] = {field: None for field in _EDGE_ENDPOINT_FIELDS}
    for ref in row.get("references") or []:
        field_path = ref.get("field_path")
        if field_path in _EDGE_ENDPOINT_FIELDS and endpoints[field_path] is None:
            endpoints[field_path] = (ref.get("resolved") or {}).get("document_id")
    earliest[key] = (version, endpoints)


def _unresolved_document_endpoints(
    hits: list[tuple[str, str]], unresolved: dict[str, _UnresolvedReferent],
) -> list[str]:
    """The unresolved referents among a row's hits that are edge endpoints
    pointing at a document — the only kind of hit that drops an edge."""
    return [
        target for field_path, target in hits
        if field_path in _EDGE_ENDPOINT_FIELDS
        and unresolved[target].entity_type == "documents"
    ]


def _record_dropped_edge(
    dropped: dict[tuple[str, str], dict[str, Any]],
    src: str,
    doc_id: str,
    row: dict[str, Any],
    endpoints: list[str],
) -> None:
    """Record one version of an edge to drop: the edge entry gathers every
    unresolved endpoint any version has. Its source_ref and target_ref are
    the edge's earliest version's, filled in once the scan has read every
    version (_note_earliest_endpoints)."""
    entry = dropped.setdefault((src, doc_id), {
        "namespace": src,
        "document_id": doc_id,
        "template_id": row.get("template_id"),
        "source_ref": None,
        "target_ref": None,
        "unresolved_endpoints": [],
    })
    entry["unresolved_endpoints"] = sorted(set(entry["unresolved_endpoints"]) | set(endpoints))


def _unresolved_reference_report(
    referrers: dict[tuple[str, str], dict[str, set[str]]],
    dropped: dict[tuple[str, str], dict[str, Any]],
    unresolved: dict[str, _UnresolvedReferent],
) -> list[dict[str, Any]]:
    """One entry per (namespace, referent) still referenced once the dropped
    edges are left out: how many documents, and sorted, capped samples."""
    references: list[dict[str, Any]] = []
    for (src, target), by_document in sorted(referrers.items()):
        by_document = {d: f for d, f in by_document.items() if (src, d) not in dropped}
        if not by_document:
            continue
        samples = [
            {"document_id": doc_id, "field_path": field_path}
            for doc_id in sorted(by_document)
            for field_path in sorted(by_document[doc_id])
        ][:_REFERENCE_SAMPLE_CAP]
        references.append({
            "referent": target,
            "entity_type": unresolved[target].entity_type,
            "description": unresolved[target].description,
            "namespace": src,
            "documents": len(by_document),
            "samples": samples,
        })
    return references


@dataclass
class _OverwriteTally:
    """What a merge's clash overwrite did, for its summary."""

    appended: int = 0
    replaced: int = 0
    kept: int = 0  # the target's copy is newer
    ties: int = 0  # both copies updated at the same time
    identical: int = 0
    undecidable: int = 0
    retired: int = 0
    # A versioned:false row written on the target between the merge's read
    # and its replace: the target's copy is kept.
    changed_meanwhile: int = 0


def _clash_heads(
    clashes: list[Clash], doc_groups: dict[str, list[dict[str, Any]]],
) -> Iterator[tuple[Clash, dict[str, Any]]]:
    """Each clash with the archive's head of its document, from the
    in-memory version chains (the clash's own entity when it has none)."""
    for clash in clashes:
        yield clash, head_of(doc_groups.get(clash.entity.get("document_id", ""), [clash.entity]))


def _is_unversioned(versioned: dict[str, bool], clash: Clash) -> bool:
    """Whether the clash's template is versioned:false (unknown counts as
    versioned)."""
    return versioned.get(clash.entity.get("template_id") or "", True) is False


async def _retire_superseded(
    collection: Any, namespace: str, rows: list[dict[str, Any]], older_versions: str,
) -> int:
    """Under ``older_versions='retire'``, soft-delete each row's document's
    active versions below the row's own; returns how many were retired."""
    if older_versions != "retire":
        return 0
    now = datetime.now(UTC)
    count = 0
    for row in rows:
        result = await collection.update_many(
            {
                "namespace": namespace,
                "document_id": row["document_id"],
                "version": {"$lt": row["version"]},
                "status": "active",
            },
            {"$set": {
                "status": "inactive",
                "updated_at": now,
                "updated_by": "restore-merge",
            }},
        )
        count += result.modified_count
    return count


class _StreamedDocuments:
    """A merge's documents, read from the archive chain by chain.

    Planning ran on compact heads; this carries the plan's per-document
    decisions (insert the chain, or take the archive's head over a clash) and
    streams the chains again for each step that needs their content — the
    reference check and the writes — so no step holds more than one chain.
    Every chain passes through ``transform`` (the namespace and reference
    rewrite) exactly as the in-memory path's chains do.
    """

    def __init__(
        self,
        reader: ArchiveReader,
        source: str,
        transform: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
        plan: EntityPlan,
        *,
        overwrite: bool,
    ) -> None:
        self._reader = reader
        self._source = source
        self._transform = transform
        self._insert_ids = {str(h.get("document_id", "")) for h in plan.to_insert}
        # Keyed by the ARCHIVE's document_id (the clash entity is the archive
        # head); the write adopts the target's id from clash.targets.
        self._clashes: dict[str, Clash] = (
            {str(c.entity.get("document_id", "")): c for c in plan.differing_clashes}
            if overwrite else {}
        )

    def _chains(self) -> Iterator[list[dict[str, Any]]]:
        if not self._insert_ids and not self._clashes:
            return
        yield from transformed_chains(self._reader, self._source, self._transform)

    def referenced_ids(
        self, collect: Callable[[list[dict[str, Any]]], dict[str, set[str]]]
    ) -> dict[str, set[str]]:
        """What the rows this merge writes point at: every row of an inserted
        chain, the head of an overwritten clash."""
        wanted: dict[str, set[str]] = {}
        for chain in self._chains():
            doc_id = str(chain[0].get("document_id", ""))
            if doc_id in self._insert_ids:
                rows = chain
            elif doc_id in self._clashes:
                rows = [head_of(chain)]
            else:
                continue
            for kind, ids in collect(rows).items():
                wanted.setdefault(kind, set()).update(ids)
        return wanted

    def inserted_chains(self) -> Iterator[list[dict[str, Any]]]:
        for chain in self._chains():
            if str(chain[0].get("document_id", "")) in self._insert_ids:
                yield chain

    def clash_sources(self) -> Iterator[tuple[Clash, dict[str, Any]]]:
        """(clash, the archive's latest row) for every overwritten clash."""
        if not self._clashes:
            return
        for chain in self._chains():
            clash = self._clashes.get(str(chain[0].get("document_id", "")))
            if clash is not None:
                yield clash, head_of(chain)


# Merge writes in the same order for the same reason a restore does: it is
# dependency order. Terms need their terminology, documents need their
# template, and registry entries come last so nothing claims an identity
# before the entity holding it exists.
MERGE_ENTITY_ORDER = list(BACKUP_ENTITY_ORDER)

# The order a merge PLANS its data in, which is not the order it writes.
# Files come before documents: a file's natural key (its checksum) needs no
# rewritten reference, and a document referencing a file the target holds under
# another id must be rewritten with that mapping before it is planned.
_MERGE_PLAN_ORDER = [
    "terminologies", "terms", "term_relations", "templates",
    "files", "documents", "registry_entries",
]
assert sorted(_MERGE_PLAN_ORDER) == sorted(MERGE_ENTITY_ORDER)

# The Registry's provision endpoint caps `count` per call (ProvisionRequest
# bounds it at 1000), so a remap of a namespace-sized entity type asks in
# chunks. Found live: 1099 terms in one request came back 422.
PROVISION_BATCH = 1000


class BackupEngineError(Exception):
    """Raised when the backup engine encounters a fatal error."""


def _named_files(file_ids: list[str]) -> str:
    """The first _FILE_WARNING_SAMPLE file ids, and how many more there are."""
    shown = ", ".join(file_ids[:_FILE_WARNING_SAMPLE])
    more = len(file_ids) - _FILE_WARNING_SAMPLE
    return shown + (f" and {more} more" if more > 0 else "")


def _file_shortfall_warnings(prefix: str, by_reason: dict[str, list[str]]) -> list[str]:
    """One warning per reason files are without their bytes, naming a
    sample of them: ``by_reason`` maps the reason's wording to the file ids."""
    return [
        f"{prefix}{len(ids)} file(s) {reason}: {_named_files(sorted(ids))}"
        for reason, ids in by_reason.items() if ids
    ]


def _names_foreign_namespace(key: Any, namespace: str) -> bool:
    """Whether a composite key names a namespace other than `namespace` — the
    Registry's key-scope rule: a key carrying `ns` must carry its entry's,
    unless a member starting with "@" makes it system-qualified."""
    if not isinstance(key, dict) or any(isinstance(k, str) and k.startswith("@") for k in key):
        return False
    return "ns" in key and key["ns"] != namespace


class RestoreEngineError(Exception):
    """Raised when the restore engine encounters a fatal error.

    ``details`` is a structured account of the failure for the job record
    (``result`` on a failed job), when the message alone cannot carry it —
    a merge refused for 62 definitions names only a few of them in its
    message, and the operator needs all of them to act.
    """

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.details = details


# The incompatibilities a refused merge records on its job, at most. A
# namespace's definitions are vocabularies and schemas, so a refusal is
# normally a few dozen; the cap only keeps a pathological archive from
# writing an unbounded record.
MERGE_REFUSAL_INCOMPATIBILITY_CAP = 1000


class RestoreRequester(NamedTuple):
    """Who started a restore, as the namespace upsert presents them to the
    Registry.

    The Registry decides who may create a namespace and with which settings:
    a platform admin freely, a reservation's holder only as reserved, nobody
    else. It can decide that only when it sees the requester, so every
    namespace create or configure a restore makes goes out with the
    requester's own credential — never the service's key.

    - ``credential``: the headers that authenticated the requester, passed
      on as they arrived (an API key, or an OIDC login's bearer token, which
      the Registry validates itself); ``{}`` when auth is off. Held in
      memory for the run, never written to the job record. None when the
      requester's credential cannot be passed on (a login a gateway
      forwarded: the gateway hands on identity headers and no key, and the
      request arrived under the app's own key, which is not the requester's
      to lend): such a restore cannot create or configure a namespace.
    - ``platform_admin``: whether the requester is in the platform admin
      groups — the restore then applies the archive's namespace settings.
    - ``actor``: who the requester is, sent with the upsert as a note. The
      Registry keeps it as the namespace's ``actor_note``; its
      ``created_by`` / ``updated_by`` name the identity the credential
      authenticates.
    - ``service``: the engine acting as the service itself (tests, tooling
      inside the service); the only requester presented by the service's
      key. The API never builds one.
    """

    credential: dict[str, str] | None
    platform_admin: bool
    actor: str | None = None
    service: bool = False


# An engine run with no requester (tests, tooling inside the service) acts as
# the service itself. The API's restore runner always passes the requester.
SERVICE_REQUESTER = RestoreRequester(credential=None, platform_admin=True, service=True)

# Namespace settings a restore carries in its manifest. Only a platform admin
# changes them; for anyone else a differing value is reported, not applied.
_NAMESPACE_SETTINGS = (
    "isolation_mode", "allowed_external_refs", "inbound_references",
    "deletion_mode", "id_config",
)


# ---------------------------------------------------------------------------
# DirectBackupEngine
# ---------------------------------------------------------------------------


def _engine_tool_version() -> str:
    """What the manifest records as having written an engine archive: this
    service's version plus the image and build it runs, which are what an
    operator can match to a release ("dev" on an unstamped local build)."""
    from .. import __version__

    build = build_metadata(__version__)
    return f"document-store {build['version']} (image {build['image_tag']}, build {build['sha']})"


# A template version's coordinates, and a requirement on another template:
# a specific version, or (None) every version of it.
_TemplateKey = tuple[str, int]
_TemplateLink = tuple[str, int | None]

# The field slots that pin a nested template version.
_NESTED_PIN_SLOTS = (
    ("template_ref", "template_ref_version"),
    ("array_template_ref", "array_template_ref_version"),
)


def _template_index(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, list[int]], dict[tuple[str, str], str]]:
    """Each template's versions, and its template_id by (namespace, value)."""
    versions: dict[str, list[int]] = {}
    by_value: dict[tuple[str, str], str] = {}
    for r in rows:
        versions.setdefault(r["template_id"], []).append(r["version"])
        if r.get("value"):
            by_value[(r["namespace"], r["value"])] = r["template_id"]
    return versions, by_value


def _resolve_template_ref(
    ref: object, namespace: str,
    versions: dict[str, list[int]], by_value: dict[tuple[str, str], str],
) -> str | None:
    """The template_id a ref (``extends`` or a nested slot) names among the
    archive's templates. An active template stores the template_id; a row
    stored before refs were resolved at write may still hold the submitted
    value or NS:VALUE. None for a template outside the archive, and for a
    slot holding anything but a string."""
    if not isinstance(ref, str) or not ref:
        return None
    if ref in versions:
        return ref
    ns, sep, value = ref.partition(":")
    if sep and (ns, value) in by_value:
        return by_value[(ns, value)]
    return by_value.get((namespace, ref))


def _version_requirements(
    row: dict[str, Any],
    versions: dict[str, list[int]], by_value: dict[tuple[str, str], str],
) -> list[_TemplateLink]:
    """What one template version needs of others: the version it extends,
    and each nested template version a field pins (version None: every
    version of it — a legacy stored row may lack the pin). Every ref is
    resolved the same way (_resolve_template_ref), ``extends`` included. A
    ref outside the archive is skipped: it cannot be carried."""
    links: list[_TemplateLink] = []
    parent = _resolve_template_ref(row.get("extends"), row["namespace"], versions, by_value)
    if parent is not None and row.get("extends_version") is not None:
        links.append((parent, row["extends_version"]))
    fields = row.get("fields")
    for field in fields if isinstance(fields, list) else []:
        if not isinstance(field, dict):
            continue  # a malformed legacy row: nothing it pins can be read
        for ref_key, version_key in _NESTED_PIN_SLOTS:
            tid = _resolve_template_ref(field.get(ref_key), row["namespace"], versions, by_value)
            if tid is not None:
                links.append((tid, field.get(version_key)))
    return links


def _is_unset_or(value: Any, kind: type) -> bool:
    """Whether a stored slot is absent (None) or of the type it is read as;
    a bool is not an int here."""
    return value is None or (isinstance(value, kind) and not isinstance(value, bool))


def _has_unreadable_slots(row: dict[str, Any]) -> bool:
    """Whether a template row holds a ref or version slot the requirement
    scan cannot read: ``fields`` not a list, a field that is not an object,
    or a ref that is not a string, or a version that is not an integer.
    _version_requirements skips such a slot, so whatever it pins is not
    kept for it."""
    fields = row.get("fields")
    if not (_is_unset_or(row.get("extends"), str) and _is_unset_or(row.get("extends_version"), int)
            and _is_unset_or(fields, list)):
        return True
    return any(
        not isinstance(field, dict)
        or not all(
            _is_unset_or(field.get(ref_key), str) and _is_unset_or(field.get(version_key), int)
            for ref_key, version_key in _NESTED_PIN_SLOTS
        )
        for field in fields or []
    )


def _left_out_and_unreadable(
    rows: list[dict[str, Any]], needed: set[_TemplateKey],
) -> tuple[dict[str, list[tuple[str, int]]], dict[str, list[tuple[str, int]]]]:
    """Per namespace, the template versions not ``needed``, and the needed
    ones with a slot the requirement scan cannot read. Those are kept whenever
    the backup leaves anything out, here or in another namespace: a row's
    ``extends`` and nested pins are followed across namespaces, so a row in a
    namespace that carries everything can still depend on a version left out
    somewhere else."""
    left_out: dict[str, list[tuple[str, int]]] = {}
    for r in rows:
        if (r["template_id"], r["version"]) not in needed:
            left_out.setdefault(r["namespace"], []).append((r["template_id"], r["version"]))
    unreadable: dict[str, list[tuple[str, int]]] = {}
    for r in rows:
        key = (r["template_id"], r["version"])
        if key in needed and left_out and _has_unreadable_slots(r):
            unreadable.setdefault(r["namespace"], []).append(key)
    return left_out, unreadable


def _close_over_requirements(
    needed: set[_TemplateKey],
    requires: dict[_TemplateKey, list[_TemplateLink]],
    versions: dict[str, list[int]],
) -> None:
    """Add to ``needed`` every existing version a needed version requires,
    transitively."""
    frontier = list(needed)
    while frontier:
        for tid, version in requires.get(frontier.pop(), []):
            for v in versions.get(tid, []) if version is None else [version]:
                target = (tid, v)
                if target not in needed and v in versions.get(tid, []):
                    needed.add(target)
                    frontier.append(target)


class DirectBackupEngine:
    """Backup a namespace via direct MongoDB cursor reads.

    Reads from all service databases (registry, def-store, template-store,
    document-store) using the shared motor client. Writes to a ZIP archive
    via :class:`~wip_archive.archive.ArchiveWriter`.
    """

    def __init__(
        self,
        mongo_client: AsyncIOMotorClient,
        storage_client: FileStorageClient | None,
        progress: Callable[[ProgressEvent], None],
    ) -> None:
        self._mongo = mongo_client
        self._storage = storage_client
        self._progress = progress

    async def run_backup(
        self,
        namespaces: str | list[str],
        archive_path: Path,
        *,
        include_files: bool = False,
        skip_documents: bool = False,
        include_inactive_templates: bool = False,
        tmp_dir: Path | None = None,
    ) -> None:
        """Run the full backup pipeline over one or more namespaces (CASE-542).

        Inactive template versions nothing in the archive needs are left out
        unless ``include_inactive_templates`` (see
        ``_template_versions_to_leave_out``), and ``skip_documents`` leaves out
        the documents and their Registry entries; every other entity is
        carried in every status.

        Each namespace is read independently and written to its own
        ``namespaces/<prefix>/`` subtree of the v3 archive; the manifest carries
        a per-namespace entry plus the aggregate counts. A single-element list
        (or a bare string, accepted for ergonomics) produces a 1-namespace v3
        archive.
        """
        if isinstance(namespaces, str):
            namespaces = [namespaces]
        if not namespaces:
            raise BackupEngineError("run_backup requires at least one namespace")

        self._emit(
            "start",
            f"Starting backup of {len(namespaces)} namespace(s): {', '.join(namespaces)}",
            percent=0,
        )

        self._warn_if_files_unavailable(include_files)

        left_out: dict[str, list[tuple[str, int]]] = {}
        if not include_inactive_templates:
            left_out = await self._announce_left_out_templates(namespaces, skip_documents)

        # Pre-count entities across all namespaces for percent calculation
        per_ns_counts: dict[str, dict[str, int]] = {}
        for ns in namespaces:
            per_ns_counts[ns] = await self._pre_count(ns, skip_documents, left_out.get(ns, []))
        total_entities = sum(sum(c.values()) for c in per_ns_counts.values())

        writer = ArchiveWriter(archive_path, tmp_dir=tmp_dir)
        referents = ReferentCollector()
        processed = 0
        without_bytes: dict[str, list[str]] = {}

        try:
            for ns in namespaces:
                processed = await self._backup_namespace(
                    writer, referents, ns, archive_path, left_out.get(ns, []),
                    per_ns_counts[ns], processed, total_entities,
                    include_files=include_files, skip_documents=skip_documents,
                    without_bytes=without_bytes,
                )

            self._emit(
                "phase_referents",
                "Recording referenced entities the archive does not carry",
                percent=90,
            )
            referent_rows = await self._read_referents(referents.external_ids())
            writer.write_referents_file(referent_rows)

            # The manifest's reads (each namespace's config and provenance)
            # are part of the archive: if they fail, there is no archive to
            # keep, and the job fails.
            manifest = await self._backup_manifest(
                writer, namespaces,
                include_files=bool(include_files and self._storage),
                referent_count=len(referent_rows),
                without_bytes=without_bytes,
                include_documents=not skip_documents,
                left_out=left_out,
            )

            # After the last read of MongoDB, so the recount covers every
            # read; it only warns, and a recount that fails keeps the archive.
            await self._warn_if_changed_while_read(
                namespaces, per_ns_counts, writer, skip_documents, left_out,
            )

            self._emit("phase_finalize", "Writing archive", percent=95)
            # Offloaded to a thread: this one call closes every staged temp
            # file and DEFLATE-compresses the whole archive — entity JSONL and
            # blobs alike — with no await point inside it, so its duration
            # scales with total archive bytes. Left on the event loop it
            # starves everything else in the process, including /health: an
            # instance-wide backup produced an 853 MB archive (~1.5 GB of
            # input) and the service failed its readiness probes for ~2.5
            # minutes, dropping out of the ingress while every caller got 503.
            # Safe to offload wholesale — writer.write touches no async state,
            # only temp files the engine has already finished writing. Same
            # reasoning as the executor-wrapped read in archive_store's
            # download path.
            await asyncio.to_thread(writer.write, manifest)

            # The omissions ride on the terminal event so they land on the job
            # record: a progress line is gone once the job is, and the archive's
            # manifest — which holds the same in full — has to be downloaded to
            # be read.
            self._emit(
                "complete", "Backup complete", percent=100,
                details=_backup_job_result(namespaces, left_out),
            )

        except Exception:
            # ArchiveWriter cleans up temp files in __del__, but let's be explicit
            with contextlib.suppress(Exception):
                writer._cleanup()
            raise

    async def _warn_if_changed_while_read(
        self,
        namespaces: list[str],
        before: dict[str, dict[str, int]],
        writer: ArchiveWriter,
        skip_documents: bool,
        left_out: dict[str, list[tuple[str, int]]],
    ) -> None:
        """Warn when a namespace was written to while the backup read it.

        A backup is not a point-in-time copy: each entity type is read by its
        own cursor, one after another, and MongoDB without a replica set has
        no snapshot read to make them one. A write in between can leave the
        archive with a document whose term or template it does not carry, or
        a Registry entry whose entity it does not. Creating or hard-deleting
        an entity, the writes that do that, change a count, so the counts
        taken before reading, the rows read, and the counts taken after are
        compared. Matching counts do not prove the archive consistent (an
        update, or a create and a delete of the same type, leaves them
        equal); a mismatch proves something changed.

        The check only adds a warning, so a failure to recount does not fail
        the backup, whose archive is complete by then: it is a warning that
        the check did not run.
        """
        after: dict[str, dict[str, int]] = {}
        try:
            for ns in namespaces:
                after[ns] = await self._pre_count(ns, skip_documents, left_out.get(ns, []))
        except Exception as exc:
            logger.warning("Backup write-detection recount failed: %s", exc)
            self._emit(
                "warning",
                "Could not count the namespace(s) again after reading them "
                f"({exc}), so the backup cannot tell whether anything wrote to "
                "them while it read.",
            )
            return
        changed: list[str] = []
        for ns in namespaces:
            for entity_type in BACKUP_ENTITY_ORDER:
                if skip_documents and entity_type == "documents":
                    continue
                pre, post = before[ns].get(entity_type, 0), after[ns].get(entity_type, 0)
                read = writer.entity_count(entity_type, namespace=ns)
                if not pre == read == post:
                    changed.append(
                        f"{ns} {entity_type}: {pre} before, {read} read, {post} after"
                    )
        if changed:
            self._emit(
                "warning",
                "Entities were created or deleted while the backup read them ("
                + "; ".join(changed)
                + "), so the archive may hold references to entities it does "
                "not carry. Back up again while nothing writes to the "
                "namespace(s).",
            )

    def _warn_if_files_unavailable(self, include_files: bool) -> None:
        """Files asked for with no storage to read them from: the archive
        carries file records only, and its manifest says so."""
        if include_files and not self._storage:
            self._emit(
                "warning",
                "File storage is not enabled, so the archive carries no file "
                "contents: file records only, and its manifest says so.",
            )

    async def _announce_left_out_templates(
        self, namespaces: list[str], skip_documents: bool,
    ) -> dict[str, list[tuple[str, int]]]:
        """The inactive template versions this backup leaves out, per
        namespace (see ``_template_versions_to_leave_out``), announced in a
        progress event when there are any and recorded on the job result by
        ``run_backup``. A carried version whose ref slots cannot be read is a
        warning whenever the backup leaves versions out, in this namespace or
        another: what it pins may be among what is left out."""
        left_out, unreadable = await self._template_versions_to_leave_out(
            namespaces, skip_documents,
        )
        for ns, keys in sorted(unreadable.items()):
            named = ", ".join(f"{tid} v{v}" for tid, v in sorted(keys))
            self._emit(
                "warning",
                f"[{ns}] {len(keys)} carried template version(s) hold a template "
                f"reference the backup cannot read ({named}); a version they "
                "depend on may be among the inactive versions left out. Back up "
                "with include_inactive_templates to keep every version.",
            )
        dropped = sum(len(v) for v in left_out.values())
        if dropped:
            self._emit(
                "phase_templates",
                f"Leaving out {dropped} inactive template version(s) that no "
                "document or template in the archive needs "
                "(include_inactive_templates keeps them)",
                percent=0,
            )
        return left_out

    async def _backup_namespace(
        self,
        writer: ArchiveWriter,
        referents: ReferentCollector,
        ns: str,
        archive_path: Path,
        left_out: list[tuple[str, int]],
        counts: dict[str, int],
        processed: int,
        total_entities: int,
        *,
        include_files: bool,
        skip_documents: bool,
        without_bytes: dict[str, list[str]] | None = None,
    ) -> int:
        """Write one namespace's entities, in BACKUP_ENTITY_ORDER, and its file
        blobs when asked. Returns the running count of entities processed;
        the files the archive carries without their bytes go into
        ``without_bytes`` under the namespace."""
        for entity_type in BACKUP_ENTITY_ORDER:
            if skip_documents and entity_type == "documents":
                continue
            processed = await self._backup_entity_type(
                writer, referents, ns, entity_type, left_out,
                counts.get(entity_type, 0), processed, total_entities,
                skip_documents=skip_documents,
            )

        # Blobs (per namespace; file_ids are globally unique so the
        # archive's flat blobs/ dir never collides across namespaces)
        if include_files and self._storage:
            dropped = await self._backup_blobs(writer, ns, archive_path, processed, total_entities)
            if dropped and without_bytes is not None:
                without_bytes[ns] = dropped
        return processed

    async def _backup_entity_type(
        self,
        writer: ArchiveWriter,
        referents: ReferentCollector,
        ns: str,
        entity_type: str,
        left_out: list[tuple[str, int]],
        expected: int,
        processed: int,
        total_entities: int,
        *,
        skip_documents: bool = False,
    ) -> int:
        """Stream one entity type of one namespace into the archive, in its
        export sort order, reporting progress every 5000 rows. Returns the
        running count of entities processed."""
        db_name, coll_name = COLLECTION_MAP[entity_type]
        collection = self._mongo[db_name][coll_name]
        query = self._entity_query(ns, entity_type, left_out, skip_documents)

        phase_name = f"phase_{entity_type}"
        self._emit(
            phase_name,
            f"[{ns}] Reading {entity_type} ({expected} expected)",
            percent=self._pct(processed, total_entities),
        )

        count = 0
        cursor = collection.find(query, allow_disk_use=True).sort(EXPORT_SORT_ORDER[entity_type])
        async for doc in cursor:
            doc.pop("_id", None)
            writer.add_entity(entity_type, doc, namespace=ns)
            referents.add(entity_type, doc)
            count += 1
            processed += 1
            if count % 5000 == 0:
                self._emit(
                    phase_name,
                    f"[{ns}] {entity_type}: {count}/{expected}",
                    percent=self._pct(processed, total_entities),
                    current=count,
                    total=expected,
                )

        logger.info("Backed up %d %s for namespace %s", count, entity_type, ns)
        return processed

    async def _backup_manifest(
        self,
        writer: ArchiveWriter,
        namespaces: list[str],
        *,
        include_files: bool,
        referent_count: int,
        without_bytes: dict[str, list[str]] | None = None,
        include_documents: bool = True,
        left_out: dict[str, list[tuple[str, int]]] | None = None,
    ) -> Manifest:
        """The archive's manifest: one entry per namespace (its config,
        counts, provenance and the files it carries without their bytes)
        plus the aggregate counts. ``include_documents`` False (a
        ``skip_documents`` backup) records that the archive carries no
        document versions at all."""
        ns_entries: list[NamespaceEntry] = []
        agg: dict[str, int] = {et: 0 for et in BACKUP_ENTITY_ORDER}
        for ns in namespaces:
            counts = EntityCounts(
                **{et: writer.entity_count(et, namespace=ns) for et in BACKUP_ENTITY_ORDER}
            )
            ns_entries.append(
                NamespaceEntry(
                    prefix=ns,
                    namespace_config=await self._read_namespace_config(ns),
                    counts=counts,
                    provenance=await self._read_provenance(ns),
                    files_without_bytes=sorted((without_bytes or {}).get(ns, [])) or None,
                    template_versions_left_out=_left_out_record((left_out or {}).get(ns, [])),
                )
            )
            for et in BACKUP_ENTITY_ORDER:
                agg[et] += writer.entity_count(et, namespace=ns)

        single = len(namespaces) == 1
        return Manifest(
            format_version="3.1",
            exported_at=datetime.now(UTC),
            source_host=socket.gethostname(),
            tool_version=_engine_tool_version(),
            namespaces=ns_entries,
            namespace=namespaces[0] if single else "",
            namespace_config=ns_entries[0].namespace_config if single else None,
            source_install={
                "schema_version": "1.4",
                "hash_version": 1,
            },
            include_files=include_files,
            include_all_versions=_archive_holds_every_version(ns_entries, include_documents),
            counts=EntityCounts(**agg),
            referents=referent_count,
        )

    async def _pre_count(
        self, namespace: str, skip_documents: bool,
        left_out: list[tuple[str, int]] | None = None,
    ) -> dict[str, int]:
        """Count documents per entity type for progress reporting."""
        counts: dict[str, int] = {}
        for entity_type in BACKUP_ENTITY_ORDER:
            if skip_documents and entity_type == "documents":
                counts[entity_type] = 0
                continue
            db_name, coll_name = COLLECTION_MAP[entity_type]
            counts[entity_type] = await self._mongo[db_name][coll_name].count_documents(
                self._entity_query(namespace, entity_type, left_out or [], skip_documents)
            )
        return counts

    def _entity_query(
        self, namespace: str, entity_type: str, left_out: list[tuple[str, int]],
        skip_documents: bool = False,
    ) -> dict[str, Any]:
        """The namespace's query for one entity type: every entity, minus the
        template versions this backup leaves out, and minus the Registry
        entries of documents a ``skip_documents`` backup leaves out — restored
        without their documents, they would claim the documents' identity keys
        for entries with nothing behind them."""
        query = self._build_query(namespace)
        if entity_type == "templates" and left_out:
            # One clause per template, its left-out versions in one $in: a
            # namespace with thousands of superseded versions stays a query
            # of as many clauses as it has templates.
            versions: dict[str, list[int]] = {}
            for tid, v in left_out:
                versions.setdefault(tid, []).append(v)
            query["$nor"] = [
                {"template_id": tid, "version": {"$in": sorted(vs)}}
                for tid, vs in sorted(versions.items())
            ]
        if entity_type == "registry_entries" and skip_documents:
            query["entity_type"] = {"$ne": "documents"}
        return query

    async def _template_versions_to_leave_out(
        self, namespaces: list[str], skip_documents: bool,
    ) -> tuple[dict[str, list[tuple[str, int]]], dict[str, list[tuple[str, int]]]]:
        """Per namespace, the inactive template versions nothing in the
        archive needs, and the carried versions whose ref slots cannot be
        read (see ``_has_unreadable_slots``) when the backup leaves any out.

        A version is carried when it is not inactive (drafts are carried), when
        an exported document row is pinned to it (any status — an inactive
        document, or a superseded version row of an active one, restores with
        its schema too), or when a carried version needs it: extends it, or
        pins it as a nested template (a field's template_ref /
        template_ref_version, or array_template_ref /
        array_template_ref_version). Nested validation reads that exact
        version, so with a parent carried without it every later write to
        that parent's documents is refused (template_not_found) and the
        integrity scan reports orphaned_template_ref. A nested pin with no
        version (only a row stored before nested pins were required has one)
        keeps every version of its template. A template whose versions would all be left out
        keeps its highest one: other definitions name templates by id and the
        template's Registry entry travels, so the template itself never
        vanishes from the archive. A document whose pin has no version keeps
        every version of its template. Pins and parents are read across every
        namespace of the archive, since a document in one may pin a template
        in another.
        """
        t_db, t_coll = COLLECTION_MAP["templates"]
        rows = [
            r async for r in self._mongo[t_db][t_coll].find(
                {"namespace": {"$in": namespaces}},
                {"_id": 0, "namespace": 1, "template_id": 1, "version": 1, "value": 1,
                 "status": 1, "extends": 1, "extends_version": 1,
                 "fields.template_ref": 1, "fields.template_ref_version": 1,
                 "fields.array_template_ref": 1, "fields.array_template_ref_version": 1},
            )
        ]
        versions, by_value = _template_index(rows)
        requires = {
            (r["template_id"], r["version"]): links
            for r in rows
            if (links := _version_requirements(r, versions, by_value))
        }
        needed = {(r["template_id"], r["version"]) for r in rows if r.get("status") != "inactive"}
        if not skip_documents:
            needed |= await self._document_template_pins(namespaces, versions)

        _close_over_requirements(needed, requires, versions)
        for tid, vs in versions.items():
            if not any((tid, v) in needed for v in vs):
                needed.add((tid, max(vs)))
        _close_over_requirements(needed, requires, versions)

        return _left_out_and_unreadable(rows, needed)

    async def _document_template_pins(
        self, namespaces: list[str], versions: dict[str, list[int]],
    ) -> set[tuple[str, int]]:
        """The template versions the archive's document rows (any status) pin.
        A pin with no version stands for every version of its template."""
        d_db, d_coll = COLLECTION_MAP["documents"]
        pinned: set[tuple[str, int]] = set()
        async for pin in self._mongo[d_db][d_coll].aggregate([
            {"$match": {"namespace": {"$in": namespaces}}},
            {"$group": {"_id": {"t": "$template_id", "v": "$template_version"}}},
        ]):
            tid, version = pin["_id"].get("t"), pin["_id"].get("v")
            if version is None:
                pinned.update((tid, v) for v in versions.get(tid, []))
            else:
                pinned.add((tid, version))
        return pinned

    def _build_query(self, namespace: str) -> dict[str, Any]:
        # Every entity, every status: live data references retired entities
        # (documents pin superseded template versions, edges point at
        # soft-deleted documents, entries outlive the terms they name), so an
        # archive missing them would be a restore trap. The one exception —
        # inactive template versions nothing in the archive needs — is applied
        # per entity type by _entity_query.
        # The retired include_inactive flag's status filter matched a status
        # no persisted entity ever carried.
        return {"namespace": namespace}

    async def _backup_blobs(
        self,
        writer: ArchiveWriter,
        namespace: str,
        archive_path: Path,
        processed: int,
        total_entities: int,
    ) -> list[str]:
        """Stream file blobs from the object store into the archive.

        The bytes are hashed as they stream and checked against the file's
        record. A blob the store could not serve, or whose bytes are not the
        file's, is dropped from the archive: an archive without the bytes
        says so, one with partial bytes would restore them as the file. The
        backup still completes with every other file in it, and the dropped
        files are named on the job (one warning per reason) and returned,
        for the manifest. An object store that cannot be reached at all, or
        a scratch disk the archive cannot be written to, fails the backup
        instead: completed, it would be an archive of file records without
        their files.
        """
        assert self._storage is not None
        self._emit(
            "phase_blobs",
            "Downloading file blobs",
            percent=self._pct(processed, total_entities),
        )
        # Read file entries from what was already written
        files_db = self._mongo[_DB_DOCUMENT_STORE]["files"]
        query = {"namespace": namespace, "status": {"$ne": "deleted"}}
        count = refused = 0  # refused: store errors other than "no such object"
        dropped: dict[str, list[str]] = {"unreadable": [], "mismatched": [], "unnameable": []}
        projection = {"file_id": 1, "storage_key": 1, "checksum": 1}
        async for file_doc in files_db.find(query, projection):
            file_id = file_doc.get("file_id") or str(file_doc.get("_id"))
            shortfall = await self._blob_shortfall(writer, namespace, file_id, file_doc)
            if shortfall is None:
                count += 1
                continue
            refused += shortfall == "refused"
            dropped["unreadable" if shortfall == "refused" else shortfall].append(file_id)
        unreadable, mismatched, unnameable = (
            dropped["unreadable"], dropped["mismatched"], dropped["unnameable"]
        )

        for warning in _file_shortfall_warnings(f"[{namespace}] ", {
            "could not be read from the object store; the backup carries no bytes "
            "for them": unreadable,
            "have bytes in the object store that do not match their checksum; the "
            "backup carries no bytes for them": mismatched,
            "have an id that cannot name an archive member (not one path segment); "
            "the backup carries no bytes for them": unnameable,
        }):
            self._emit("warning", warning)
        if refused and count == 0:
            # Not one file read, and the store answered errors rather than
            # "not there": a store that refuses everything, which an archive
            # with files would hide as files without bytes.
            raise BackupEngineError(
                f"[{namespace}] the object store refused every file it was asked for "
                f"({refused} error(s), no file read); the backup would carry none of "
                "the namespace's file bytes. Check the object store and retry, or back "
                "up without files."
            )
        logger.info("Backed up %d blobs for namespace %s", count, namespace)
        return unreadable + mismatched + unnameable

    async def _blob_shortfall(
        self, writer: ArchiveWriter, namespace: str, file_id: str, file_doc: dict[str, Any],
    ) -> str | None:
        """Stage one file's blob; None when the archive carries its bytes, else
        why it does not: "unreadable" (the store has no such object),
        "refused" (the store answered an error), "mismatched" (bytes that do
        not match the checksum) or "unnameable" (an id that is not one path
        segment cannot name its member). A dropped blob leaves no bytes."""
        try:
            digest = await self._stage_blob(
                writer, namespace, file_id, file_doc.get("storage_key", file_id),
            )
        except FileStorageError as exc:
            logger.warning("Failed to download blob for file %s", file_id, exc_info=True)
            writer.discard_blob(file_id)
            return "unreadable" if isinstance(exc, FileStorageNotFoundError) else "refused"
        except UnsafePathError:
            logger.warning("File id %r cannot name an archive member", file_id)
            return "unnameable"
        expected = file_doc.get("checksum")
        if expected and digest != expected:
            writer.discard_blob(file_id)
            return "mismatched"
        return None

    async def _stage_blob(
        self, writer: ArchiveWriter, namespace: str, file_id: str, storage_key: str,
    ) -> str:
        """Stream one file's bytes into the archive; their SHA-256, hex.

        A FileStorageError (the object is missing, or the store refused it)
        is the caller's to record. An unreachable store and a failed write to
        the archive's scratch space stop the backup, each named as what it is.
        """
        assert self._storage is not None
        digest = hashlib.sha256()
        try:
            with writer.open_blob(file_id) as fh:
                async for chunk in self._storage.download_stream(storage_key):
                    fh.write(chunk)
                    digest.update(chunk)
        except FileStorageUnavailableError as exc:
            writer.discard_blob(file_id)
            raise BackupEngineError(
                f"[{namespace}] the object store could not be reached while reading "
                f"file {file_id} ({exc}); the backup stops rather than complete "
                "without its files. Retry once the store is back."
            ) from exc
        except OSError as exc:
            writer.discard_blob(file_id)
            raise BackupEngineError(
                f"[{namespace}] file {file_id}'s bytes could not be written to the "
                f"archive's scratch space ({exc}); the backup is stopped"
            ) from exc
        return digest.hexdigest()

    async def _read_referents(self, entry_ids: list[str]) -> list[dict[str, Any]]:
        """The Registry entries of referenced entities the archive does not
        carry, in entry_id order (see wip_archive.referents).

        A candidate with no entry is dropped: either it was a value rather
        than an id, or its target is already gone on this install, and in
        neither case is there an identity to record.
        """
        db_name, coll_name = COLLECTION_MAP["registry_entries"]
        collection = self._mongo[db_name][coll_name]
        rows: list[dict[str, Any]] = []
        for start in range(0, len(entry_ids), _REFERENT_LOOKUP_BATCH):
            chunk = entry_ids[start : start + _REFERENT_LOOKUP_BATCH]
            cursor = collection.find(
                {"entry_id": {"$in": chunk}}, {"_id": 0}
            ).sort(EXPORT_SORT_ORDER["registry_entries"])
            rows.extend([row async for row in cursor])
        return rows

    async def _read_provenance(self, namespace: str) -> list[dict[str, Any]] | None:
        """The namespace's restore history, oldest first, for the manifest.

        None when there is none, so a namespace that was never restored into
        archives exactly as before.
        """
        db_name, coll_name = PROVENANCE_COLLECTION
        cursor = self._mongo[db_name][coll_name].find(
            {"namespace": namespace}, {"_id": 0}
        ).sort([("at", 1), ("_id", 1)])
        rows = [row async for row in cursor]
        return rows or None

    async def _read_namespace_config(self, namespace: str) -> NamespaceConfig | None:
        """Read namespace config from the Registry database."""
        ns_doc = await self._mongo[_DB_REGISTRY]["namespaces"].find_one(
            {"prefix": namespace}
        )
        if ns_doc is None:
            return None
        if not ns_doc.get("namespace_id"):
            # The Registry's startup gives every namespace its id; one without
            # cannot be archived, since its restore could not be told apart
            # from another namespace of the same name.
            raise RuntimeError(
                f"Namespace '{namespace}' has no namespace_id: restart the Registry "
                "(its startup gives every namespace one) and back up again"
            )
        return NamespaceConfig(
            prefix=ns_doc.get("prefix", namespace),
            namespace_id=ns_doc["namespace_id"],
            description=ns_doc.get("description", ""),
            isolation_mode=ns_doc.get("isolation_mode", "open"),
            id_config=ns_doc.get("id_config"),
            allowed_external_refs=ns_doc.get("allowed_external_refs"),
            deletion_mode=ns_doc.get("deletion_mode"),
            # Stored before the setting existed means closed, the default.
            inbound_references=ns_doc.get("inbound_references", "closed"),
        )

    def _emit(
        self,
        phase: str,
        message: str,
        *,
        percent: float | None = None,
        current: int | None = None,
        total: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self._progress(
            ProgressEvent(
                phase=phase,
                message=message,
                percent=percent,
                current=current,
                total=total,
                details=details or {},
            )
        )

    @staticmethod
    def _pct(done: int, total: int) -> float:
        if total == 0:
            return 0.0
        # Entity reads map onto 0-90%. Blob uploads report the same figure
        # (they have no band of their own); recording referents emits 90,
        # finalize 95 and completion 100.
        return min(round(done / total * 90, 1), 90.0)


# ---------------------------------------------------------------------------
# DirectRestoreEngine
# ---------------------------------------------------------------------------


_CONTENT_FIELDS = ("data", "term_references", "references", "file_references")


def _same_document_content(archive_row: dict[str, Any], target_row: dict[str, Any]) -> bool:
    """The parts of a document that version, compared as document writes
    compare them (document_service._document_has_changed): data, the three
    resolved-reference lists and metadata.custom — and its status, since a
    copy that is deleted on one side and not on the other is a deletion (or
    a revival) for the merge's policy to carry, not an identical copy.
    Equal means a write would add a version that changes nothing."""
    import json

    def norm(value: Any) -> str:
        return json.dumps(value, sort_keys=True, default=str)

    if (archive_row.get("status") or "active") != (target_row.get("status") or "active"):
        return False

    for name in _CONTENT_FIELDS:
        if norm(archive_row.get(name) or ([] if name != "data" else {})) != norm(
            target_row.get(name) or ([] if name != "data" else {})
        ):
            return False
    custom_a = (archive_row.get("metadata") or {}).get("custom") or {}
    custom_t = (target_row.get("metadata") or {}).get("custom") or {}
    return norm(custom_a) == norm(custom_t)


def _recounted_file(row: dict[str, Any], want: int) -> dict[str, Any]:
    """The fields to set on a file row whose recounted reference count is
    ``want``: the count, and the status that follows it as
    update_reference_count keeps it (an inactive file stays inactive)."""
    update: dict[str, Any] = {}
    if row.get("reference_count") != want:
        update["reference_count"] = want
    if row.get("status") != "inactive":
        status = "active" if want > 0 else "orphan"
        if row.get("status") != status:
            update["status"] = status
    return update


def _activation_failure_cause(failed: list[dict[str, Any]]) -> str:
    """What stopped an activation batch, by the Registry's error codes.

    Only a key collision (``already_exists``) is a duplicate identity; any
    other code is the Registry failing to activate or to confirm, which a
    retry may get past.
    """
    codes: dict[str, int] = {}
    for r in failed:
        code = r.get("error_code") or r.get("status") or "unknown"
        codes[code] = codes.get(code, 0) + 1
    by_code = ", ".join(f"{n} {code}" for code, n in sorted(codes.items()))
    duplicate = codes.get("already_exists", 0)
    note = (
        f"; {duplicate} could not claim their composite key (a genuine duplicate)"
        if duplicate else ""
    )
    return (
        f"{len(failed)} identit(ies) were not activated ({by_code}){note}; "
        f"first: {failed[:5]}"
    )


def _rehydrate_timestamps(row: dict[str, Any]) -> None:
    """Convert platform ``*_at`` ISO strings back to datetime, in place.

    Archive rows are JSON, so timestamp fields that were BSON dates when
    exported come back as ISO strings. Platform timestamp fields follow the
    ``*_at`` naming convention: at the row's top level, and on each of a
    registry entry's ``synonyms`` (their ``created_at``). Other nested
    payloads (``data``, ``metadata``) are caller content stored as
    submitted, and are deliberately left untouched. A string that does not
    parse is left as-is — a restore must not fail over one odd value that
    was already a string in the archive.
    """
    _rehydrate_top_level(row)
    synonyms = row.get("synonyms")
    if isinstance(synonyms, list):
        for synonym in synonyms:
            if isinstance(synonym, dict):
                _rehydrate_top_level(synonym)


def _release_outcome(results: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
    """From /entries/deactivate's per-item results: how many were released,
    and the items that were neither released nor already released."""
    released = sum(1 for r in results if r.get("status") == "deactivated")
    failed = [r for r in results if r.get("status") not in ("deactivated", "unchanged")]
    return released, failed


def _sample_ids(results: list[dict[str, Any]]) -> str:
    """The first five of /entries/deactivate's per-item results, for a message."""
    return ", ".join(
        f"{r.get('registry_id')} ({r.get('status')}: {r.get('error') or ''})"
        for r in results[:5]
    )


def _left_as_is(present: set[str]) -> str:
    """The clause a blob phase's message adds for keys it does not write
    because they already hold the same bytes."""
    if not present:
        return ""
    return f"; {len(present)} key(s) already holding the same bytes are left as they are"


def _skipped_types(skip_documents: bool, skip_files: bool) -> set[str]:
    """The entity types a restore's skip flags leave out."""
    skipped = {"documents"} if skip_documents else set()
    if skip_files:
        skipped.add("files")
    return skipped


def _entry_of_skipped(entity_type: str, row: dict[str, Any], skipped: set[str]) -> bool:
    """Whether the row is the Registry entry of a skipped entity type. It is
    left out with its entities: restored, it would claim their keys with no
    entity behind them."""
    return entity_type == "registry_entries" and row.get("entity_type") in skipped


def _rows_left_out(entity_type: str, skipped: set[str], dropped: Any) -> bool:
    """Whether a plain restore leaves some rows of this type out: the
    Registry entries of skipped types, or the rows of dropped edges."""
    if dropped and entity_type in ("documents", "registry_entries"):
        return True
    return entity_type == "registry_entries" and bool(skipped)


def _left_out(entity_type: str, row: dict[str, Any], skipped: set[str], dropped: Any) -> bool:
    """Whether a plain restore leaves this row out (see _rows_to_restore)."""
    return bool(dropped and _dropped_row(entity_type, row, dropped)) or _entry_of_skipped(
        entity_type, row, skipped,
    )


def _entry_template_id(entry: dict[str, Any]) -> str | None:
    """The template a document's Registry entry names in its primary key."""
    template_id = (entry.get("primary_composite_key") or {}).get("template_id")
    return template_id if isinstance(template_id, str) else None


def _archived_template_rows(reader: Any, sources: list[str]) -> dict[str, TemplateIdentityRow]:
    """(identity_fields, extends) of every template the archive carries."""
    rows: dict[str, TemplateIdentityRow] = {}
    for src in sources:
        for template in reader.read_entities("templates", namespace=src):
            if template.get("template_id"):
                rows.setdefault(
                    template["template_id"],
                    (template.get("identity_fields") or [], template.get("extends")),
                )
    return rows


def _left_out_record(left_out: list[tuple[str, int]]) -> list[dict[str, Any]] | None:
    """The manifest's record of the template versions a backup left out."""
    return [{"template_id": tid, "version": v} for tid, v in sorted(left_out)] or None


def _staged_entry_ids(staged: list[_StagedMerge]) -> list[str]:
    """Every Registry entry id a merge's staged namespaces insert."""
    return [
        str(e["entry_id"])
        for stage in staged
        for e in stage.built.get("registry_entries", EntityPlan("registry_entries")).to_insert
        if e.get("entry_id")
    ]


def _documents_said(documents: int, versions: int) -> str:
    """How a progress line counts inserted documents: each document brings
    its whole version chain, so the rows written are versions."""
    noun = "document" if documents == 1 else "documents"
    return f"{documents} {noun} ({versions} version{'' if versions == 1 else 's'})"


def _archive_holds_every_version(
    ns_entries: list[NamespaceEntry], include_documents: bool,
) -> bool:
    """Whether the manifest may claim full fidelity: every version of every
    entity is in the archive.

    Not when documents were skipped (it then carries no document versions at
    all), and not when template versions were left out because nothing in the
    archive needs them — each namespace records its own omissions in
    ``template_versions_left_out``."""
    return include_documents and not any(e.template_versions_left_out for e in ns_entries)


def _backup_job_result(
    namespaces: list[str], left_out: dict[str, list[tuple[str, int]]],
) -> dict[str, Any]:
    """A backup's structured outcome, recorded on its job: how many inactive
    template versions it left out, in total and per namespace.

    The manifest inside the archive names the versions themselves
    (``NamespaceEntry.template_versions_left_out``); this is the same fact at
    counting size, so "what did this backup skip" is answered by the job
    record alone, without downloading the archive. Only namespaces that left
    something out appear under ``namespaces``; ``template_versions_left_out``
    is always there, 0 when the archive holds every version."""
    per_namespace = {ns: len(left_out.get(ns, [])) for ns in namespaces}
    return {
        "mode": "backup",
        "template_versions_left_out": sum(per_namespace.values()),
        "namespaces": {
            ns: {"template_versions_left_out": count}
            for ns, count in per_namespace.items() if count
        },
    }


def _dry_run_blob_scope(
    rows: set[str], blobs: set[str], *, only: set[str] | None, new_ids: bool,
) -> tuple[set[str], set[str]]:
    """The file rows and blobs a dry run reports, as each real run reads
    them: a plain restore uploads every blob, a merge those of the files it
    inserts (``only``), a fresh restore those of the files it writes."""
    if only is not None:
        rows, blobs = rows & only, blobs & only
    if new_ids:
        blobs &= rows
    return rows, blobs


def _sha256_digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _archived_blob_digest(reader: Any, file_id: str) -> bytes | None:
    """The SHA-256 of an archived blob's bytes, or None when the archive
    carries none for it."""
    data = reader.read_blob(file_id)
    return None if data is None else _sha256_digest(data)


def _left_out_types(*, skip_documents: bool, skip_files: bool) -> set[str]:
    """The entity types a restore with these flags does not write."""
    return {t for t, skip in (("documents", skip_documents), ("files", skip_files)) if skip}


def _foreign_keys(entry: dict[str, Any], src: str) -> list[Any]:
    """An archived entry's live synonym keys that name a namespace other
    than its own (``src``)."""
    return [
        syn.get("composite_key") for syn in _live_synonyms(entry)
        if _names_foreign_namespace(syn.get("composite_key"), src)
    ]


def _live_synonyms(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """An archived entry's synonyms that are still keys: not inactive."""
    return [
        syn for syn in entry.get("synonyms") or []
        if isinstance(syn, dict) and syn.get("status") != "inactive"
    ]


def _bare_identity_synonyms(
    entries: list[tuple[str, dict[str, Any]]], identity: dict[str, set[str]],
) -> tuple[dict[str, int], list[str]]:
    """Per namespace, how many document entries carry a synonym whose keys
    are exactly their template's identity; and examples ("<entry> <key>").
    An inactive synonym (released when its entity retired) is not restored
    as a key, so it does not count, as in _refuse_foreign_scoped_keys."""
    counts: dict[str, int] = {}
    examples: list[str] = []
    for src, entry in entries:
        keys = identity.get(_entry_template_id(entry) or "")
        bare = [
            syn["composite_key"] for syn in _live_synonyms(entry)
            if keys and set(syn.get("composite_key") or {}) == keys
        ]
        if bare:
            counts[src] = counts.get(src, 0) + 1
            examples.append(f"{entry.get('entry_id')} {bare[0]}")
    return counts, examples


def _would_restore(
    reader: Any, entry: Any, src: str, entity_type: str, skipped: set[str],
    dropped: Any = None,
) -> int:
    """How many rows of one entity type a plain restore writes for ``src``:
    none of a skipped type, none of a dropped edge (its document rows and
    Registry entry), and only the Registry entries of the entities it does
    write. Counts come from the manifest entry when nothing is left out."""
    dropped = _dropped_in(dropped, src)
    if entity_type in skipped:
        return 0
    if _rows_left_out(entity_type, skipped, dropped):
        return sum(
            1 for row in reader.read_entities(entity_type, namespace=src)
            if not _left_out(entity_type, row, skipped, dropped)
        )
    if entry is not None:
        return int(getattr(entry.counts, entity_type, 0))
    return int(reader.entity_count(entity_type, namespace=src))


def _recorded_export_time(manifest: Any) -> datetime | None:
    """When the archive was exported, as its manifest recorded it, or None
    when the archive does not say."""
    exported = getattr(manifest, "exported_at", None)
    return exported if isinstance(exported, datetime) else None


def _rehydrate_top_level(row: dict[str, Any]) -> None:
    for key, value in row.items():
        if not key.endswith("_at") or not isinstance(value, str):
            continue
        try:
            row[key] = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue


def _convert_legacy_term_names(row: dict[str, Any]) -> None:
    """Convert a legacy term row's aliases/translations to names, in place.

    Mirrors def-store's startup migration (its term_names module): plain
    aliases become untyped names, translations become language-bearing
    names; exact duplicates and names exactly equal to the term's own
    value are dropped (first occurrence wins). Case variants are kept —
    in a case-sensitive terminology they are genuine resolution.
    """
    seen: set[tuple[str, str | None]] = {(row.get("value", ""), None)}
    names: list[dict[str, Any]] = []
    for alias in row.pop("aliases", None) or []:
        key = (alias, None)
        if not alias or key in seen:
            continue
        seen.add(key)
        names.append({
            "value": alias, "type": None, "language": None,
            "description": None, "source": None, "preferred": False,
        })
    for tr in row.pop("translations", None) or []:
        label = tr.get("label")
        language = tr.get("language")
        key = (label or "", language)
        if not label or key in seen:
            continue
        seen.add(key)
        names.append({
            "value": label, "type": None, "language": language,
            "description": tr.get("description"), "source": None,
            "preferred": False,
        })
    row["names"] = names


# Reporting verdicts, best first — the same three reporting-sync puts on its
# parity answer. A run's overall verdict is its worst namespace's, so a script
# can tell "the tables match" from "reporting needs a look" without reading
# warnings. `failed` outranks `unverified`: a proven gap is the actionable one.
_VERIFIED = "verified"
_UNVERIFIED = "unverified"
_FAILED = "failed"
_VERDICT_RANK = {_VERIFIED: 0, _UNVERIFIED: 1, _FAILED: 2}


def _parity_reasons(parity: dict[str, Any]) -> list[dict[str, Any]]:
    """The findings reporting-sync computed for this answer."""
    return [r for r in (parity.get("reasons") or []) if isinstance(r, dict)]


def _sync_still_running(parity: dict[str, Any]) -> bool:
    """Whether reporting-sync says it still has this namespace's sync in
    flight — read from its answer, not from a job count of our own."""
    return any(r.get("issue") == "sync_running" for r in _parity_reasons(parity))


def _reason_line(reasons: list[dict[str, Any]], limit: int = 3) -> str:
    """The findings on one line, for a warning or a job record. The full list
    travels with the verdict as ``reasons``."""
    details = [d for d in (
        str(r.get("detail") or r.get("issue") or "") for r in reasons
    ) if d]
    if not details:
        return "no detail from reporting-sync"
    if len(details) > limit:
        return f"{'; '.join(details[:limit])} (and {len(details) - limit} more)"
    return "; ".join(details)


def _resync_command(namespace: str, verdict: str) -> str:
    """The batch sync to run for this verdict.

    ``failed`` proved tables or rows missing, and one cause of that is a table
    already in the way — so it names the rebuild from source. ``unverified``
    proved nothing: its gap is that no one could look (a store did not answer,
    the sync is still running), which the plain namespace re-trigger closes.
    ``force=true`` drops every in-scope template's tables before rebuilding
    them, and SQL readers see relation-does-not-exist while that runs, so it is
    never the advice for a verdict that found no gap."""
    force = "&force=true" if verdict == _FAILED else ""
    return f"POST /api/reporting-sync/sync/batch?namespace={namespace}{force}"


def _parity_surface_rows(parity: dict[str, Any], surface: str) -> int:
    """The rows this answer counted on one surface: ``templates`` (document
    tables) or ``derived_tables`` (the term tables)."""
    return sum(
        int(t.get("actual_rows") or 0)
        for t in parity.get(surface) or []
        if isinstance(t, dict)
    )


def _parity_rows(parity: dict[str, Any]) -> int:
    """The rows the namespace's reporting tables hold, document tables and
    the term tables alike: the signal that a sync landing its pages is making
    progress. The definitions sweep writes only term tables, so counting the
    document tables alone read it as stalled.

    Only the document tables have an expectation here (``_parity_expected``),
    and it is in documents, so this sum is for stall detection and never for a
    progress line of its own against that expectation."""
    return _parity_surface_rows(parity, "templates") + _parity_surface_rows(
        parity, "derived_tables"
    )


def _parity_expected(parity: dict[str, Any]) -> int:
    """The document rows reporting expects for the namespace. The term tables
    are not in it: their counts are not in documents — rows for terminologies,
    terms, relations and the reflexive closure, terms that have name rows for
    ``term_names`` — and an all_versions template contributes nothing (both of
    its counts are null)."""
    return sum(
        int(t.get("expected_documents") or 0) for t in parity.get("templates") or []
    )


def _waited_out(parity: dict[str, Any], why: str) -> dict[str, Any]:
    """An answer stamped with the fact that the wait gave out rather than the
    sync settling. The verdict itself is untouched: this engine records
    reporting-sync's verdict and never substitutes one."""
    return {**parity, "_waited_out": why}


def _drop_unchanged_mappings(remapper: IDRemapper) -> None:
    """Forget referents that resolved to the id they already carry.

    On the install an archive came from, every referent outside it resolves
    to itself. Such a mapping changes nothing; dropping it lets a plain
    restore see that nothing needs rewriting and write the rows as archived.
    """
    for id_map in (
        remapper.terminology_map, remapper.term_map, remapper.template_map,
        remapper.document_map, remapper.file_map,
    ):
        for old_id in [k for k, v in id_map.items() if k == v]:
            del id_map[old_id]
            remapper.external_documents.pop(old_id, None)


@dataclass
class _StagedMerge:
    """One namespace of a merge, planned and waiting to be checked and written.

    A merge plans every namespace before it checks any, and checks every one
    before it writes any, so this holds what the write phase needs.
    """

    src: str
    tgt: str
    definitions: DefinitionsPlan
    remapper: IDRemapper
    built: dict[str, EntityPlan]
    doc_groups: dict[str, list[dict[str, Any]]] | None
    streamed: _StreamedDocuments | None
    arriving: dict[str, set[str]]
    wanted: dict[str, set[str]]
    # Documents align_templates left out as unplaceable: a reference to one
    # is refused for that reason, not as one the archive does not carry.
    left_out: set[str] = dataclass_field(default_factory=set)
    # Edge documents drop_unresolved_edges left out because an endpoint is
    # not on this install. Carried so the reference refusal adds its
    # dropped-edge advice only when edges were in fact dropped: the advice
    # names the job's warnings, which exist only then.
    dropped: set[str] = dataclass_field(default_factory=set)


class _AligningRemapper(IDRemapper):
    """The merge's remapper, which also re-pins a document under
    ``align_templates``.

    Each archived row pins a version in the source install's numbering; the
    alignment says which target version takes it. The re-pin keys on the
    ARCHIVED row's (template_id, template_version), so it rides every rewrite
    of a document — heads, in-memory chains, streamed chains — while the
    archived row itself, which the identity rehash reads, is left alone.

    ``namespace_map`` is the merge's redirect ({source: target}, empty for a
    merge into itself): reference snapshots and qualified reference strings
    naming a namespace this merge moves follow it to its target, exactly as
    they do for a fresh restore.
    """

    def __init__(self, namespace_map: dict[str, str] | None = None) -> None:
        super().__init__(namespace_map=namespace_map)
        self.version_map: dict[tuple[str, int], int] = {}

    def remap_document(self, document: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = super().remap_document(document)
        if self.version_map:
            key = (str(document.get("template_id")), int(document.get("template_version") or 1))
            target_version = self.version_map.get(key)
            if target_version is not None:
                result["template_version"] = target_version
        return result


# Unplaceable documents an align_templates merge lists on the job, at most;
# the count is always complete.
ALIGNMENT_UNPLACEABLE_SAMPLE = 200


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def registry_search_values(entry: dict[str, Any]) -> list[str]:
    """A Registry entry row's search_values, derived as the Registry does
    (RegistryEntry.rebuild_search_values): the string values of the primary
    key and of every active synonym's key, sorted. A synonym without a status
    is active; an inactive one's values must not resolve."""
    values: set[str] = set()
    keys = [entry.get("primary_composite_key")]
    keys += [
        synonym.get("composite_key")
        for synonym in entry.get("synonyms") or []
        if isinstance(synonym, dict) and synonym.get("status") != "inactive"
    ]
    for key in keys:
        if isinstance(key, dict):
            values.update(v for v in key.values() if isinstance(v, str))
    return sorted(values)


def _rehashed(entry: dict[str, Any], new_key: dict[str, Any]) -> str:
    """The primary key hash a registry entry carries once its key is rewritten:
    the platform's one rule (wip_auth.composite_key.entry_key_hash). An entry
    merged into another, or one with no hash, gets none: its key belongs to
    the entry it was merged into, and rehashing it would let the dead entry
    claim that key again."""
    return entry_key_hash(
        entry.get("merged_into"), entry.get("primary_composite_key_hash"), new_key,
    )


def _resolved_in(ref: Any, redirects: dict[str, str]) -> Any:
    """A document reference whose snapshot names a namespace this merge
    moves, naming that namespace's target instead."""
    if not isinstance(ref, dict):
        return ref
    resolved = ref.get("resolved")
    if isinstance(resolved, dict) and resolved.get("namespace") in redirects:
        return {
            **ref,
            "resolved": {**resolved, "namespace": redirects[resolved["namespace"]]},
        }
    return ref


def _archived_template_ids(reader: Any, sources: list[str]) -> set[str]:
    """The template ids the archive carries in ``sources``."""
    return {
        str(template_id)
        for src in sources
        for template in reader.read_entities("templates", namespace=src)
        if (template_id := template.get("template_id"))
    }


def _document_map_state(remapper: IDRemapper) -> str:
    """A digest of the remapper's document mappings, to tell whether merge
    planning rounds have come back to mappings they already started from."""
    digest = hashlib.sha256()
    for old_id, new_id in sorted(remapper.document_map.items()):
        digest.update(f"{old_id}\0{new_id}\n".encode())
    return digest.hexdigest()


class _IdentityRehash:
    """Recompute the identity hash of document rows whose references a
    restore rewrote, and re-key their Registry rows to the new hash.

    A term- or reference-typed identity field hashes the canonical id its
    stored resolution names, so repointing a resolution changes the
    document's identity. Left as archived, the row and its Registry key would
    describe an identity no write computes: the next write of the same
    identity would create a second document, and a merge would not match the
    target's copy of it.

    The identity definition comes from the archived template the row was
    written against, keyed by its archived (template_id, template_version),
    referent_identity_paths included (a dotted identity path into a nested
    template cannot be classified without them). A template the archive
    references but does not carry is read from this install
    (``external``); a row on a template known nowhere keeps its hash.
    """

    def __init__(
        self,
        reader: Any,
        sources: list[str],
        external: dict[tuple[str, int], dict[str, Any]] | None = None,
    ):
        # Every archived namespace's templates: a document may use a template
        # of another namespace in the same archive.
        self._templates = TemplateDefinitions.of_templates(
            template
            for src in sources
            for template in reader.read_entities("templates", namespace=src)
        )
        self._templates.set_external(external or {})
        self.new_hash: dict[str, str] = {}
        # Keyed rows whose rewrite fed the hash but could not be rehashed:
        # no definition, or identity values or resolutions unreadable.
        self.unrehashable = 0

    def rehash(self, archived: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        """``row`` is ``archived`` after the reference rewrite; recompute its
        hash in place when the rewrite changed anything the hash is fed from:
        a resolution, or an id in the data itself (a file field's file_id,
        say, which no resolution list records)."""
        if all(
            row.get(k) == archived.get(k)
            for k in ("data", "references", "term_references")
        ):
            return row
        template = self._templates.lookup(archived)
        changed = rehash_document_row(
            row, template["identity_fields"], template["fields"], template["referent_paths"]
        ) if template else None
        if changed:
            self.new_hash[str(row.get("document_id"))] = row["identity_hash"]
        elif changed is None and row.get("identity_hash"):
            self.unrehashable += 1
        return row

    def rekey(self, entry: dict[str, Any]) -> dict[str, Any]:
        """A rehashed document's Registry row, keyed on its new hash.

        The recorded key always follows the rehash (a merge plan matches a
        merged-away entry on it); the stored hash goes through _rehashed, so
        an entry the Registry merged away keeps its cleared hash and claims
        no key. A survivor's copy of a merged-away document's key (a synonym
        with merged_from naming it) follows that document's rehash too, so
        the identity it absorbed stays claimed by it under the new key."""
        new_hash = (
            self.new_hash.get(str(entry.get("entry_id")))
            if entry.get("entity_type") == "documents" else None
        )
        key = entry.get("primary_composite_key")
        if new_hash and isinstance(key, dict) and key.get("identity_hash") != new_hash:
            key = {**key, "identity_hash": new_hash}
            entry = {
                **entry,
                "primary_composite_key": key,
                "primary_composite_key_hash": _rehashed(entry, key),
            }
        synonyms = entry.get("synonyms")
        if isinstance(synonyms, list) and any(self._absorbed_hash(s) for s in synonyms):
            entry = {**entry, "synonyms": [self._moved_copy(s) for s in synonyms]}
        return entry

    def _absorbed_hash(self, synonym: Any) -> str | None:
        """The new identity hash of the merged-away document whose identity
        key ``synonym`` holds, when that document was rehashed and the copy
        still carries its old hash; else None."""
        if not isinstance(synonym, dict) or not synonym.get("merged_from"):
            return None
        key = synonym.get("composite_key")
        new_hash = self.new_hash.get(str(synonym["merged_from"]))
        if not new_hash or not isinstance(key, dict) or "identity_hash" not in key:
            return None
        return new_hash if key["identity_hash"] != new_hash else None

    def _moved_copy(self, synonym: Any) -> Any:
        new_hash = self._absorbed_hash(synonym)
        if new_hash is None:
            return synonym
        key = {**synonym["composite_key"], "identity_hash": new_hash}
        return {**synonym, "composite_key": key, "composite_key_hash": compute_composite_key_hash(key)}


class _PlainRestoreRewrite:
    """Repoint a plain restore's references to entities outside the archive.

    Only ids in the remapper's maps change, and those are all referents the
    archive does not carry; the archive's own ids pass through every rewrite.

    A rewritten reference can change a document's identity: a term- or
    reference-typed identity field hashes the canonical id it resolves to.
    Such a document is rehashed, and its Registry row (restored after the
    documents) is re-keyed to the new hash, so the key it claims is the one
    the next write of that identity computes.
    """

    def __init__(
        self,
        remapper: IDRemapper,
        reader: Any,
        sources: list[str],
        external: dict[tuple[str, int], dict[str, Any]] | None = None,
    ):
        self.remapper = remapper
        self._rehash = _IdentityRehash(reader, sources, external)

    @property
    def rehashed_documents(self) -> int:
        return len(self._rehash.new_hash)

    @property
    def unrehashable_documents(self) -> int:
        return self._rehash.unrehashable

    def rewrite(
        self, entity_type: str, entity: dict[str, Any], engine: DirectRestoreEngine
    ) -> dict[str, Any]:
        remap = {
            "terms": self.remapper.remap_term,
            "term_relations": self.remapper.remap_term_relation,
            "templates": self.remapper.remap_template,
        }.get(entity_type)
        if remap is not None:
            return cast(dict[str, Any], remap(entity))
        if entity_type == "documents":
            return self._rewrite_document(entity)
        if entity_type == "registry_entries":
            return self._rewrite_entry(entity, engine)
        return entity

    def _rewrite_document(self, entity: dict[str, Any]) -> dict[str, Any]:
        row = cast(dict[str, Any], self.remapper.remap_document(entity))
        return self._rehash.rehash(entity, row)

    def _rewrite_entry(
        self, entry: dict[str, Any], engine: DirectRestoreEngine
    ) -> dict[str, Any]:
        return self._rehash.rekey(engine._rewrite_registry_entry(entry, self.remapper))


def _drain(chains: Iterator[Any]) -> None:
    """Run a lazy pass for its side effects."""
    for _ in chains:
        pass


def _declares_only_empty(manifest: Any) -> bool:
    """Whether a manifest declares an archive of empty namespaces: it lists
    them, and states zero counts for the archive and for each. Counts it
    leaves out declare nothing (the model reads them as zero)."""
    return (
        bool(manifest.namespaces)
        and "counts" in manifest.model_fields_set
        and manifest.counts.total == 0
        and all("counts" in entry.model_fields_set and entry.counts.total == 0
                for entry in manifest.namespaces)
    )


# The order a plain restore writes a namespace's entities in: definitions
# before what references them, registry entries last.
_PLAIN_RESTORE_ORDER = (
    "terminologies",
    "terms",
    "term_relations",
    "templates",
    "documents",
    "files",
    "registry_entries",
)
# The same types as a backup reads: a type added to one must be added to both.
assert sorted(_PLAIN_RESTORE_ORDER) == sorted(BACKUP_ENTITY_ORDER)

# The Registry entries of definitions. They are written with the definitions,
# ahead of any document, not with the rest of the entries at the end: every
# service resolves a template or terminology id through the Registry, so until
# its entry exists the definition is unknown to every read. Reporting-sync's
# batch sync lists a template's documents by its id, and document-store answers
# 404 for an id the Registry does not know; reporting-sync rightly reads that
# as "source did not answer" and creates no table.
_DEFINITION_ENTRY_TYPES = frozenset({"terminologies", "terms", "templates"})


def _is_definition_entry(row: dict[str, Any]) -> bool:
    return row.get("entity_type") in _DEFINITION_ENTRY_TYPES


def _served_on_archived_keys(
    archived: dict[str, Any], served: dict[str, Any],
) -> dict[str, Any]:
    """A served id_config (every entity type, every field, defaults merged
    in) cut to the entity types and fields an archived, as-stored id_config
    names, so the two compare like with like. An entity type the archive
    does not name is left out, so a reservation's setting for one is not
    compared in a dry run."""
    return {
        entity_type: {k: (served.get(entity_type) or {}).get(k) for k in config}
        for entity_type, config in archived.items()
        if isinstance(config, dict)
    }


# The types a merge writes ahead of its documents (and their verification).
_MERGE_DEFINITION_TYPES = frozenset({"terminologies", "terms", "term_relations", "templates"})


_MERGE_WRITTEN_NOUN = {
    "definitions": "definitions (with their Registry entries if that step finished)",
    "documents": "documents, files and the remaining entries",
}


def _partial_merge_error(exc: Exception, written: dict[str, list[str]]) -> RestoreEngineError:
    """A merge failure in its write phase: the merge did not complete, and
    the state of the namespace being written is undefined — some or all of
    its writes may have landed. What is known to have landed rides the
    error, per target: it is information, not the whole picture."""
    known = "; ".join(
        f"'{target}': " + " and ".join(_MERGE_WRITTEN_NOUN[s] for s in steps)
        for target, steps in written.items() if steps
    )
    details = dict(getattr(exc, "details", None) or {})
    details.update({"result_kind": "merge_partial", "written": {
        target: list(steps) for target, steps in written.items()
    }})
    message = (
        f"{exc} — This merge did not complete: some or all of its writes "
        "may have landed, so the state of the namespace being written is "
        "undefined. A failed merge is not undone."
    )
    if known:
        message += f" What is known to have landed: {known}."
    message += " Run the merge again."
    return RestoreEngineError(message, details=details)


def _refuse_left_out_references(namespace: str, left_out: list[str]) -> NoReturn:
    """Refuse a merge whose documents reference documents align_templates
    left out as unplaceable."""
    more = f" and {len(left_out) - 5} more" if len(left_out) > 5 else ""
    raise RestoreEngineError(
        f"Merge into '{namespace}' refused — documents it would merge reference "
        f"{len(left_out)} document(s) that align_templates left out as "
        f"unplaceable: {', '.join(repr(d) for d in left_out[:5])}{more}. They are "
        "in the archive, but no version of the target's template can take them "
        "(template_alignment.unplaceable_documents on the job says why). Merging "
        "the documents that reference them would import references that resolve "
        "to nothing. Reshape the target template so it can take them, or merge "
        "without the documents that reference them.",
        details={"result_kind": "unplaceable_referenced", "documents": left_out[:50]},
    )


def _refuse_unresolved_references(
    namespace: str, total: int, problems: list[str], *, dropped_edges: bool
) -> NoReturn:
    """Refuse a merge over the references neither side holds.

    ``dropped_edges`` adds the one kind of missing entity the merge itself can
    be answerable for: an edge document ``drop_unresolved_edges`` left out
    because its endpoint is not on this install. Such an edge is a document, so
    this rides a refusal only when a document is missing and edges were in fact
    dropped. It sends the operator to the job's warnings, which say how many
    edges were left out that way and are emitted only when some were: this
    refusal carries no structured account, so that count is all the record holds
    of them.
    """
    more = f" and {total - 5} more" if total > 5 else ""
    message = (
        f"Merge into '{namespace}' refused — incoming documents "
        f"reference {total} entit(ies) that neither the target "
        f"holds nor this merge supplies: {', '.join(problems[:5])}{more}. "
        "Merging them would import references that resolve to nothing. "
        "Include the missing entities in the archive, or merge the "
        "namespace that holds them first."
    )
    if dropped_edges:
        message += (
            " One of them may be an edge document that drop_unresolved_edges "
            "left out because its endpoint is not on this install, though it is "
            "in the archive (the job's warnings say how many edges it left out "
            "for that reason): merge without the documents that reference it, "
            "or bring its endpoint onto this install first."
        )
    raise RestoreEngineError(message)


def _archive_entry_ids(reader: ArchiveReader, targets: list[tuple[str, str]]) -> Iterator[str]:
    """The entry id of every Registry entry the archive carries for these
    targets' source namespaces."""
    for src, _tgt in targets:
        for row in reader.read_entities("registry_entries", namespace=src) or []:
            if row.get("entry_id"):
                yield str(row["entry_id"])


def _check_advance_answer(resp: Any, batch: list[str]) -> None:
    """Refuse an answer from /entries/advance-counters that does not account
    for every id sent: a refused call, or one that answered for fewer."""
    if resp.status_code != 200:
        raise RestoreEngineError(
            f"The Registry answered {resp.status_code} when asked to account for "
            f"{len(batch)} entry ID(s) this run writes — {resp.text[:300]}; "
            "nothing was written."
        )
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("total") != len(batch):
        raise RestoreEngineError(
            f"The Registry's answer for {len(batch)} entry ID(s) this run writes "
            f"did not account for them — {resp.text[:300]}; nothing was written."
        )


def _shared_document_id_error(mode: str, src: str, tgt: str, detail: str) -> str:
    """The refusal of a run that would leave one document_id in two namespaces."""
    into = "" if src == tgt else f" into '{tgt}'"
    return (
        f"{mode} of '{src}'{into} refused — {detail}. A document_id is unique "
        "install-wide, and reads and deletes resolve a document by its id alone, "
        "so one id cannot live in two namespaces. Run it as mode='fresh' to "
        "re-mint the ids, or take the namespace that holds them out first."
    )


def _written_rows(
    chain: list[dict[str, Any]], held: set[str], head_only: set[str],
    held_rows: dict[tuple[str, int], int] | None, dropped: AbstractSet[str] = frozenset(),
) -> list[dict[str, Any]]:
    """The rows of one archived chain the merge writes, counting the ones the
    target holds back into ``held_rows``. A dropped chain writes nothing and
    is not counted: the target does not hold it."""
    doc_id = str(chain[0].get("document_id")) if chain else ""
    if doc_id in dropped:
        return []
    if doc_id in held:
        _count_rows(chain, held_rows)
        return []
    if doc_id in head_only:
        head = head_of(chain)
        _count_rows([row for row in chain if row is not head], held_rows)
        return [head]
    return chain


def _count_rows(chain: list[dict[str, Any]], counts: dict[tuple[str, int], int] | None) -> None:
    """Add a chain's rows to ``counts`` per (template_id, template_version)."""
    if counts is None:
        return
    for row in chain:
        key = (str(row.get("template_id")), int(row.get("template_version") or 1))
        counts[key] = counts.get(key, 0) + 1


def _alignment_rows(
    alignment: dict[str, Any], chains: Any, held: set[str],
    held_rows: dict[tuple[str, int], int] | None = None,
    *,
    head_only: set[str] | None = None,
    dropped: set[str] | None = None,
) -> tuple[dict[tuple[str, int], list[str]], dict[tuple[str, int], dict[str, int]]]:
    """Per (template, version) of the alignment: the documents with a row
    the merge writes pinned to it, and how many of those rows fill each
    field the target version lacks. A held document writes no row, and a
    head-only one only its head row — appended on top of the target's head on
    a ``versioned: true`` template, replacing its single row on a
    ``versioned: false`` one. The rows not written are counted per version
    into ``held_rows`` when given. A dropped document (left out of the merge)
    is not counted at all."""
    rows_per_version: dict[tuple[str, int], list[str]] = {}
    carrying: dict[tuple[str, int], dict[str, int]] = {}
    for chain in chains:
        chain = _written_rows(chain, held, head_only or set(), held_rows, dropped or set())
        for row in chain:
            template_id = str(row.get("template_id"))
            if template_id not in alignment:
                continue
            key = (template_id, int(row.get("template_version") or 1))
            rows_per_version.setdefault(key, []).append(str(row.get("document_id")))
            version = alignment[template_id].versions.get(key[1])
            if version is None or not version.removed_fields:
                continue
            data = row.get("data") or {}
            for name in version.removed_fields:
                if not _is_empty(data.get(name)):
                    counts = carrying.setdefault(key, {})
                    counts[name] = counts.get(name, 0) + 1
    return rows_per_version, carrying


def _alignment_outcome(version: Any, held_rows: int) -> str:
    """What alignment did with one archive version: ``mapped`` onto a target
    version; ``refused`` (a version in scope — pinned by arriving rows, or by a
    version those rows name, following version references transitively — that
    cannot be merged at all, which refuses the merge); ``unplaced`` (used, but
    no target version takes it: its
    documents are left out); ``held`` (used only by documents the target
    already holds, so not decided); ``history`` (used by nothing that arrives,
    so not decided)."""
    if version.refused:
        return "refused"
    if version.target_version is not None:
        return "mapped"
    if version.history:
        return "held" if held_rows else "history"
    return "unplaced"


def _rewind_alignment(plan: DefinitionsPlan, tallied: tuple[int, int, int]) -> None:
    """Undo one settling pass's tallies, so a pass that repeats leaves the
    plan as the last pass found it.

    ``settle_alignment`` counts every version it maps and reports each field
    the target kept, and a repeated pass produces the whole set again:
    without rewinding, the second pass would double the count of aligned
    versions and list the same refusals and kept fields twice."""
    aligned, wins, refusals = tallied
    plan.aligned = aligned
    del plan.target_wins[wins:]
    del plan.incompatibilities[refusals:]


def _report_left_out(
    report: dict[str, Any], left_out: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Put every document the alignment left out on the report, across all the
    rounds it took: a document an earlier round removed is no longer among the
    rows the last round counted, but it is still the one that stayed out. The
    union is not checked against the last round, whose report can show the
    version that left a document out as mapped (_leave_out_unplaceable)."""
    report["unplaceable_documents"] = list(left_out.values())[:ALIGNMENT_UNPLACEABLE_SAMPLE]
    report["unplaceable_count"] = len(left_out)
    report["unplaceable_truncated"] = max(
        0, len(left_out) - ALIGNMENT_UNPLACEABLE_SAMPLE
    )
    return report


def _alignment_report(
    alignment: dict[str, Any],
    rows_per_version: dict[tuple[str, int], list[str]],
    unplaceable: dict[str, dict[str, Any]],
    held: set[str],
    held_rows: dict[tuple[str, int], int] | None = None,
) -> dict[str, Any]:
    """The job's account of a template alignment: per archive version, what
    alignment did with it and why, and which documents stay out."""
    held_rows = held_rows or {}
    return {
        "templates": [
            {
                "value": template.value,
                "target_template_id": template.target_template_id,
                "versions": [
                    {
                        "archive_version": number,
                        "target_version": version.target_version,
                        "outcome": _alignment_outcome(
                            version, held_rows.get((archive_id, number), 0),
                        ),
                        "rows": len(rows_per_version.get((archive_id, number), [])),
                        "held_rows": held_rows.get((archive_id, number), 0),
                        # The planner's scope flag, the one ``outcome`` reads:
                        # a version in scope only because another references it
                        # has no rows of its own and is still not history.
                        "history": version.history,
                        "reason": version.reason,
                    }
                    for number, version in sorted(template.versions.items())
                ],
            }
            for archive_id, template in sorted(
                alignment.items(), key=lambda item: item[1].value
            )
        ],
        "held_by_target_count": len(held),
        "unplaceable_count": len(unplaceable),
        "unplaceable_documents": list(unplaceable.values())[:ALIGNMENT_UNPLACEABLE_SAMPLE],
        "unplaceable_truncated": max(0, len(unplaceable) - ALIGNMENT_UNPLACEABLE_SAMPLE),
    }


def _pinned_versions(
    alignment: dict[str, Any], reader: ArchiveReader, src: str,
    doc_groups: dict[str, list[dict[str, Any]]] | None, held: set[str],
    head_only: set[str] | None = None, dropped: set[str] | None = None,
) -> set[tuple[str, int]]:
    """The (archive template_id, version) pairs of aligned templates that the
    rows the merge writes pin. A held or dropped document writes nothing and
    pins nothing; a head-only one pins its head row. The rows of a document a
    settling pass left out are the exception: they keep counting as they did in
    the pass that left the document out, which is what reports the version that
    left it out as ``unplaced`` instead of history (_leave_out_unplaceable)."""
    chains: Any = (
        doc_groups.values() if doc_groups is not None else iter_chains(reader, src)
    )
    rows_per_version, _carrying = _alignment_rows(
        alignment, chains, held, head_only=head_only, dropped=dropped,
    )
    return set(rows_per_version)


def _clash_identity_map(plan: Any, archived_ids: set[str]) -> dict[str, str]:
    """Archived document id -> the target's id it clashes with, for every
    clash the target holds under another id. The target keeping that copy is
    true whatever the merge writes for the archived one."""
    return {
        old_id: new_id for old_id, new_id in plan.mapping.items()
        if old_id in archived_ids
    }


def _archived_clash_ids(plan: Any, archived_ids: set[str]) -> dict[int, str]:
    """Each clash's ARCHIVED document_id, by its index in the plan. A clash
    entity carries the archive's id, or, once the planner mapped it onto the
    target's copy, the target's, which the plan's mapping leads back from."""
    back = {new_id: old_id for old_id, new_id in plan.mapping.items()}
    found: dict[int, str] = {}
    for index, clash in enumerate(plan.clashes):
        entity_id = str(clash.entity.get("document_id"))
        archive_id = entity_id if entity_id in archived_ids else back.get(entity_id)
        if archive_id in archived_ids:
            found[index] = archive_id
    return found


def _archived_heads(
    reader: ArchiveReader, src: str,
    doc_groups: dict[str, list[dict[str, Any]]] | None,
    remapper: IDRemapper, wanted: set[str],
) -> dict[str, dict[str, Any]]:
    """The head row of each wanted archived document, as the merge would
    write it (references pointed at the target's ids), so a clash compares
    with the target's copy the way the overwrite does."""
    if doc_groups is not None:
        return {
            doc_id: head_of(chain) for doc_id, chain in doc_groups.items()
            if doc_id in wanted and chain
        }
    heads: dict[str, dict[str, Any]] = {}
    for chain in iter_chains(reader, src):
        doc_id = str(chain[0].get("document_id")) if chain else ""
        if doc_id in wanted:
            heads[doc_id] = remapper.remap_document(head_of(chain))
    return heads


class DirectRestoreEngine:
    """Restore an archive's namespaces via direct MongoDB bulk writes.

    Three modes, one entry point each: ``run_restore`` (ID-preserving, into
    empty namespaces), ``run_remap`` (``fresh``: every entity re-minted, so a
    copy can live beside its source) and ``run_merge`` (into a namespace that
    already holds data, with clash policies). Reads the archive with
    :class:`~wip_archive.archive.ArchiveReader` and writes every service's
    database directly.
    """

    def __init__(
        self,
        mongo_client: AsyncIOMotorClient,
        storage_client: FileStorageClient | None,
        progress: Callable[[ProgressEvent], None],
        *,
        registry_base_url: str | None = None,
        registry_api_key: str | None = None,
        reporting_client: ReportingSyncClient | None = None,
        job_id: str | None = None,
        actor: str | None = None,
        requester: RestoreRequester = SERVICE_REQUESTER,
    ) -> None:
        self._mongo = mongo_client
        self._storage = storage_client
        self._progress = progress
        self._requester = requester
        # The event loop the run is on, set by `_off_loop` before work leaves it.
        self._loop: asyncio.AbstractEventLoop | None = None
        # Who and which job, for the provenance record each restore writes.
        self._job_id = job_id
        self._actor = actor
        # The archive file's digest, computed once per run on first use.
        self._archive_sha256: str | None = None
        # Templates the archive references but does not carry, read from
        # this install for the rehash: every version, by the id they map to
        # here. Kept for the run, so a merge into several targets asks once.
        self._external_template_cache: dict[str, dict[int, dict[str, Any]]] = {}
        # Set when this run restores an archive whose own verify failed
        # because the request accepted it; recorded on the provenance rows.
        self._accepted_failed_verify = False
        self._unresolved_referents: dict[str, _UnresolvedReferent] = {}
        # Structured outcome for a caller that was not watching the event
        # stream. Progress events overwrite each other on the job record, so a
        # dry run's per-type counts — the whole reason to ask — are gone by the
        # time it completes unless they are collected here.
        self.result: dict[str, Any] = {}
        # Per target of a fresh restore, how many restored identities are
        # active so far: what a failed activation reports as live.
        self._activation: dict[str, dict[str, int]] = {}
        # Namespaces whose reporting batch sync this run has already
        # triggered (the verification phase after the documents). Reported on
        # the complete event so the job's completion does not trigger a
        # second, full re-sync of them.
        self._reporting_synced: list[str] = []
        # Per namespace, the key claims of the definitions' registry entries
        # (claimed, owned by another), written in a pass ahead of the rest and
        # reported together with them (_restore_entity_type).
        self._held_claims: dict[str, tuple[int, int]] = {}
        # The written-steps list of the namespace whose merge step is writing
        # now, and that step's name ("definitions" or "documents"), installed
        # by _write_staged_merges and _apply_staged_merge and cleared when the
        # step ends; None outside a step (_record_rows_landed).
        self._landed_step: tuple[list[str], str] | None = None
        # Per-namespace reporting verdicts (verified / failed / unverified,
        # as reporting-sync computed them), put on the result at completion.
        self._reporting_verdicts: dict[str, dict[str, Any]] = {}
        # Namespaces whose stale-reporting-schema gate did not run — the parity
        # question went unanswered or was refused — by the reason why. Named in
        # one warning at the end of the validation phase, so a run that checked
        # some targets' shadows is never read as one that checked all of them.
        # Entries come only from a run that had a client to ask with and lost
        # the answer. Production always injects a client, so an install without
        # reporting-sync warns as unreachable rather than staying silent; an
        # engine built without one (only tests do that) has no gate to lose and
        # records nothing.
        self._precondition_unchecked: dict[str, str] = {}
        self._reporting_off = False
        self._registry_url = registry_base_url or os.getenv(
            "REGISTRY_URL", "http://localhost:8001"
        )
        self._registry_api_key = registry_api_key or service_api_key(*REGISTRY_KEY)
        # Reporting verification (restore-verification design): when a client
        # is injected AND reporting-sync answers, the restore verifies the
        # reporting layer once, after the documents. When reporting-sync is
        # unreachable (core preset deploys without it), that degrades to a
        # logged warning and an unverified verdict — a restore never fails
        # because the convenience layer is absent, nor on what it says about
        # the tables.
        self._reporting = reporting_client

    async def run_restore(
        self,
        archive_path: Path,
        target_namespace: str,
        *,
        skip_documents: bool = False,
        skip_files: bool = False,
        batch_size: int = 500,
        drop_stale_reporting: bool = False,
        dry_run: bool = False,
        allow_missing_identity: bool = False,
        drop_unresolved_edges: bool = False,
        allow_failed_verify: bool = False,
    ) -> None:
        """Run the full restore pipeline over every namespace in the archive.

        Identity-only restore (CASE-542): each namespace restores to itself and
        its target must be empty. A ``target_namespace`` that differs from the
        archive's own namespace is rejected — ID-preserving restore cannot
        re-namespace data (entities, registry entries, and composite keys all
        embed the source namespace); re-namespacing is ``run_remap`` (mode
        ``fresh``), and writing into a live namespace is ``run_merge``.

        With ``dry_run`` the engine runs every precondition (archive format,
        empty targets, reporting schema) and reports what it *would* restore
        from the manifest, then completes without writing anything. It asks
        the Registry the namespace upsert with the Registry's own dry_run (so
        it meets every refusal the real upsert would) and writes no namespace,
        no inserts, no blobs and no reporting sync.
        """
        with ArchiveReader(archive_path) as reader:
            manifest = reader.read_manifest()
            # Before anything else: a derived archive whose own verify failed
            # is refused here, dry runs included.
            raw_manifest = reader.read_manifest_raw()
            self._check_derived_archive(
                raw_manifest, allow_failed_verify=allow_failed_verify
            )
            await self._refuse_bare_identity_synonyms(reader, manifest)
            targets = self._resolve_targets(reader, manifest, target_namespace)

            self._emit(
                "start",
                f"Starting restore of {len(targets)} namespace(s)",
                percent=0,
            )

            # The file keys are checked before anything is written or dropped
            # (the check only reads), so a key held by another file, or a
            # store that cannot say, refuses the restore with nothing written
            # and no stale reporting schema dropped. A dry run checks them in
            # _restore_dry_run.
            present = (
                None if dry_run
                else await self._plain_restore_blob_keys(reader, skip_files=skip_files)
            )

            # Phase 1: validate ALL targets empty before writing anything.
            # An id another namespace already holds is refused in the same
            # phase, ahead of the reporting precondition as well: a refusal
            # should leave nothing behind but what it read.
            await self._refuse_document_ids_held_elsewhere(
                reader, targets, skip_documents=skip_documents, mode="Restore",
            )
            # The reporting precondition runs alongside: the namespace's
            # reporting schema must be absent/empty too, or stale tables
            # would shadow the restored data (fossil-schema incident class).
            self._emit("phase_validate", "Checking target namespaces are empty", percent=2)
            for _src, tgt in targets:
                await self._check_namespace_empty(tgt)
                await self._check_reporting_precondition(
                    tgt, drop_stale_reporting, dry_run=dry_run
                )
            self._name_unchecked_preconditions()

            self._check_identity_rows(reader, targets, allow_missing_identity)

            remapper, referents, dropped, repoint = await self._plain_restore_repoint(
                reader, manifest, targets, drop_unresolved_edges=drop_unresolved_edges,
            )

            entry_by_prefix = {e.prefix: e for e in manifest.namespaces}
            restore_order = _PLAIN_RESTORE_ORDER

            if dry_run:
                await self._restore_dry_run(
                    reader, manifest, targets, entry_by_prefix, referents, remapper,
                    skip_documents=skip_documents, skip_files=skip_files, dropped=dropped,
                )
                return

            total = sum(getattr(manifest.counts, et, 0) for et in restore_order)
            processed = 0
            skipped = _skipped_types(skip_documents, skip_files)

            # The Registry accounts for every entry id the restore will write
            # before anything is: the entries go straight to the database, so
            # it would otherwise mint them again (_advance_registry_counters).
            await self._advance_registry_counters(_archive_entry_ids(reader, targets))

            # Then every target namespace is created: the Registry's
            # refusal of a namespace is the last one a restore can meet
            # before it writes, so a refused restore has written no bytes.
            for src, tgt in targets:
                entry = entry_by_prefix.get(src)
                self._emit(
                    "phase_namespace",
                    f"Creating/updating namespace '{tgt}'",
                    percent=self._pct(processed, total),
                )
                await self._upsert_namespace(
                    tgt, entry.namespace_config if entry else manifest.namespace_config,
                )

            # Bytes before the records that need them. Blobs are flat
            # (namespace-agnostic, globally unique file_ids), so the archive's
            # whole set goes up once, first: a restore that fails later leaves
            # at most bytes no record points at yet (left as they are by a
            # retry that brings the same bytes), never a file record whose
            # bytes are missing. No key that holds other bytes is written.
            if present is not None:
                await self._restore_blobs(reader, targets[0][1], present=present)

            for src, tgt in targets:
                processed = await self._restore_one_namespace(
                    reader, manifest, raw_manifest, archive_path, src, tgt,
                    entry_by_prefix.get(src),
                    referents=referents, dropped=dropped, repoint=repoint,
                    skipped=skipped, skip_documents=skip_documents,
                    batch_size=batch_size, processed=processed, total=total,
                )

        self._finish_plain_restore(targets, referents, remapper, repoint)

    def _report_unrehashable(self, where: str, count: int, result: dict[str, Any]) -> None:
        """Record and warn about rows a merge or plain restore rewrote but
        could not rehash, as a fresh restore does."""
        if not count:
            return
        result["unrehashable_documents"] = count
        self._emit(
            "warning",
            f"[{where}] {count} document(s) keep their archived identity hash: "
            "their template (or a parent it extends) is in neither the archive nor "
            "this install, or their identity values or resolutions cannot be read. "
            "If an identity field names a term or document this restore repointed, "
            "rehash the namespace (POST /api/document-store/maintenance/"
            "rehash-identities) once their template exists.",
        )

    def _finish_plain_restore(
        self, targets: list[tuple[str, str]], referents: Any, remapper: IDRemapper, repoint: Any,
    ) -> None:
        """Record what a plain restore repointed and synced, and report done."""
        self.result["referents"] = referents
        self.result["repointed_referents"] = remapper.total_mappings
        self.result["rehashed_documents"] = repoint.rehashed_documents if repoint else 0
        self._report_unrehashable(
            ", ".join(tgt for _, tgt in targets),
            repoint.unrehashable_documents if repoint else 0, self.result,
        )
        self.result["reporting_synced"] = list(self._reporting_synced)
        self._finish_reporting_verification(
            [tgt for _, tgt in targets], "reporting was not verified for this namespace"
        )
        self._emit("complete", "Restore complete", percent=100, details=self.result)

    async def _plain_restore_repoint(
        self,
        reader: ArchiveReader,
        manifest: Any,
        targets: list[tuple[str, str]],
        *,
        drop_unresolved_edges: bool,
    ) -> tuple[IDRemapper, Any, Any, Any]:
        """The referents a plain restore points at this install's entities.

        The archive's own ids are preserved — that is this mode's contract.
        References to entities it does NOT carry (the wip namespace's
        vocabularies, sibling namespaces) name the source install's ids,
        which on another install differ or do not exist; they are pointed at
        this install's entities. On the install the archive came from every
        referent resolves to itself, nothing is mapped, and rows are written
        as archived. Returns (remapper, referents, the document ids of the
        dropped edge documents, the row rewrite or None when nothing is
        mapped).
        """
        remapper = IDRemapper()
        label = ", ".join(tgt for _src, tgt in targets)
        referents = await self._map_external_referents(
            reader, manifest, remapper, label,
        )
        dropped = await self._report_unresolved_references(
            reader, [src for src, _tgt in targets], remapper, referents, label,
            drop_edges=drop_unresolved_edges,
            unresolved_hint=(
                " — if it lives in a namespace restored separately, restore "
                "that namespace first, then this one"
            ),
        )
        _drop_unchanged_mappings(remapper)
        repoint = (
            _PlainRestoreRewrite(
                remapper, reader, [src for src, _tgt in targets],
                await self._external_template_definitions(
                    reader, manifest, remapper,
                    _archived_template_ids(reader, [src for src, _tgt in targets]),
                ),
            )
            if remapper.total_mappings else None
        )
        return remapper, referents, dropped, repoint

    async def _restore_one_namespace(
        self,
        reader: ArchiveReader,
        manifest: Any,
        raw_manifest: Any,
        archive_path: Path,
        src: str,
        tgt: str,
        entry: Any,
        *,
        referents: Any,
        dropped: Any,
        repoint: Any,
        skipped: set[str],
        skip_documents: bool,
        batch_size: int,
        processed: int,
        total: int,
    ) -> int:
        """Write one archived namespace into its target, which the run
        created before any write; returns the run's processed count after it."""
        for entity_type in _PLAIN_RESTORE_ORDER:
            if entity_type in skipped:
                continue
            processed += await self._restore_entity_type(
                reader, entity_type, src, tgt, entry,
                dropped=dropped, repoint=repoint, batch_size=batch_size,
                processed=processed, total=total, skipped=skipped,
                definition_entries=False if entity_type == "registry_entries" else None,
            )
            if entity_type == "templates":
                # The definitions' Registry entries first: until they
                # exist no service can resolve a restored template or
                # terminology (_DEFINITION_ENTRY_TYPES).
                processed += await self._restore_entity_type(
                    reader, "registry_entries", src, tgt, entry,
                    dropped=dropped, repoint=repoint, batch_size=batch_size,
                    processed=processed, total=total, skipped=skipped,
                    definition_entries=True,
                )

        await self._release_retired_synonyms(tgt)

        # Reporting is verified after the data is in, and never halts it: a
        # verdict reporting-sync answers with is recorded on the job with a
        # warning naming the re-sync to run, while a verdict recorded with
        # nothing to record carries none — documents skipped, no
        # reporting-sync to ask, an answer carrying no verdict (operator
        # ruling: a restore protects the documents; the tables are derived
        # from them).
        await self._reporting_phase_verify(tgt, skip_documents=skip_documents)
        await self._write_restore_provenance(
            archive_path, manifest, raw_manifest,
            source=src, target=tgt, mode="restore",
            referents=_referents_for(referents, src),
        )
        return processed

    def _check_identity_rows(
        self, reader: ArchiveReader, targets: list[tuple[str, str]], allow_missing_identity: bool,
    ) -> None:
        # Identity precondition: an archive that carries entities but no
        # registry rows restores into a namespace where nothing resolves
        # by id — every list/query surface looks healthy while point
        # reads fail, and post-restore integrity validation cannot see it
        # (it checks MongoDB against itself; identity lives in the
        # Registry). Refuse up front instead of minting that namespace.
        entity_types_with_identity = (
            "terminologies", "terms", "term_relations",
            "templates", "documents", "files",
        )
        for src, _tgt in targets:
            entity_rows = sum(
                reader.entity_count(et, namespace=src)
                for et in entity_types_with_identity
            )
            registry_rows = reader.entity_count(
                "registry_entries", namespace=src
            )
            if entity_rows > 0 and registry_rows == 0:
                if allow_missing_identity:
                    self._emit(
                        "warning",
                        f"[{src}] archive carries {entity_rows} entity "
                        "row(s) but NO registry identity rows "
                        "(allow_missing_identity=true) — id-based reads "
                        "in the restored namespace will fail to resolve.",
                    )
                else:
                    raise RestoreEngineError(
                        f"Archive namespace '{src}' carries "
                        f"{entity_rows} entity row(s) but no registry "
                        "identity rows — was it exported with "
                        "--skip-synonyms? Restoring it would produce a "
                        "namespace where nothing resolves by id. Pass "
                        "allow_missing_identity=true to restore anyway."
                    )

    async def _restore_dry_run(
        self,
        reader: ArchiveReader,
        manifest: Any,
        targets: list[tuple[str, str]],
        entry_by_prefix: dict[str, Any],
        referents: Any,
        remapper: IDRemapper,
        *,
        skip_documents: bool,
        skip_files: bool,
        dropped: Any = None,
    ) -> None:
        """What a plain restore would write, without writing it: the same rows
        the real run writes, so without skipped types and dropped edges."""
        restore_order = list(_PLAIN_RESTORE_ORDER)
        skipped = _skipped_types(skip_documents, skip_files)

        self.result = {
            "mode": "restore",
            "dry_run": True,
            "referents": referents,
            "repointed_referents": remapper.total_mappings,
            "namespaces": {
                tgt: {
                    entity_type: _would_restore(
                        reader, entry_by_prefix.get(src), src, entity_type, skipped, dropped,
                    )
                    for entity_type in restore_order
                }
                for src, tgt in targets
            },
        }
        # The one step a restore takes as its requester: asked with
        # the Registry's dry_run, so its refusals are the real ones.
        for src, tgt in targets:
            entry = entry_by_prefix.get(src)
            await self._upsert_namespace(
                tgt, entry.namespace_config if entry else manifest.namespace_config,
                dry_run=True,
            )
        if not skip_files and self._storage:
            await self._dry_run_blob_report(reader)
        self._dry_run_report(
            reader, targets, entry_by_prefix, restore_order,
            skip_documents=skip_documents, skip_files=skip_files, dropped=dropped,
        )

    def _rows_to_restore(
        self, reader: ArchiveReader, entity_type: str, src: str,
        dropped: Any, repoint: Any, skipped: set[str],
        definition_entries: bool | None = None,
    ) -> Iterator[dict[str, Any]]:
        """The archive's rows of one type and namespace as a plain restore
        writes them: without MongoDB's _id, without dropped rows and the
        Registry entries of skipped types, and repointed. For registry
        entries, ``definition_entries`` True keeps only the definitions'
        entries, False only the others, None all of them."""
        dropped = _dropped_in(dropped, src)
        for entity in reader.read_entities(entity_type, namespace=src):
            entity.pop("_id", None)  # Strip MongoDB internal ID
            if (dropped and _dropped_row(entity_type, entity, dropped)) or _entry_of_skipped(
                entity_type, entity, skipped,
            ):
                continue
            if (
                definition_entries is not None and entity_type == "registry_entries"
                and _is_definition_entry(entity) != definition_entries
            ):
                continue
            yield repoint.rewrite(entity_type, entity, self) if repoint is not None else entity

    async def _restore_entity_type(
        self,
        reader: ArchiveReader,
        entity_type: str,
        src: str,
        tgt: str,
        entry: Any,
        *,
        dropped: Any,
        repoint: Any,
        batch_size: int,
        processed: int,
        total: int,
        skipped: set[str] | None = None,
        definition_entries: bool | None = None,
    ) -> int:
        """Write one entity type of one namespace in batches of batch_size;
        returns the rows written. ``processed`` is the run's count before this
        type, for the progress percentage. Registry entries of a skipped
        entity type (``skipped``) are left out with their entities: an entry
        claims its keys, and one without its entity would hold them for
        nothing. ``definition_entries`` splits the registry entries into the
        definitions' (True) and the rest (False); see _rows_to_restore."""
        db_name, coll_name = COLLECTION_MAP[entity_type]
        collection = self._mongo[db_name][coll_name]
        expected = getattr(entry.counts, entity_type, 0) if entry else 0
        phase_name = f"phase_{entity_type}"
        if definition_entries is None or entity_type != "registry_entries":
            what = f"{entity_type} ({expected} expected)"
        else:
            what = f"registry_entries of {'definitions' if definition_entries else 'documents and files'}"
        self._emit(
            phase_name,
            f"[{tgt}] Restoring {what}",
            percent=self._pct(processed, total),
        )

        batch: list[dict[str, Any]] = []
        count = claimed = taken_by_other = 0
        rows = self._rows_to_restore(
            reader, entity_type, src, dropped, repoint, skipped or set(), definition_entries,
        )
        for entity in rows:
            batch.append(entity)
            if len(batch) < batch_size:
                continue
            ok, theirs = await self._write_restore_batch(collection, batch, entity_type, tgt)
            claimed, taken_by_other = claimed + ok, taken_by_other + theirs
            count += len(batch)
            batch = []
            if count % 5000 == 0:
                self._emit(
                    phase_name,
                    f"[{tgt}] {entity_type}: {count}/{expected}",
                    percent=self._pct(processed + count, total),
                    current=count,
                    total=expected,
                )
        if batch:
            ok, theirs = await self._write_restore_batch(collection, batch, entity_type, tgt)
            claimed, taken_by_other = claimed + ok, taken_by_other + theirs
            count += len(batch)

        logger.info("Restored %d %s into namespace %s", count, entity_type, tgt)
        if entity_type == "registry_entries":
            # The definitions' entries are written in a pass of their own;
            # their claims are reported with the rest's, once per namespace.
            held = self._held_claims.pop(tgt, (0, 0))
            claimed, taken_by_other = claimed + held[0], taken_by_other + held[1]
            if definition_entries:
                self._held_claims[tgt] = (claimed, taken_by_other)
            else:
                self._report_claims(tgt, claimed, taken_by_other)
        return count

    async def _write_restore_batch(
        self, collection: Any, batch: list[dict[str, Any]], entity_type: str, namespace: str,
    ) -> tuple[int, int]:
        """Insert one batch; for registry entries, claim their keys as well.
        Returns (keys claimed, keys another entry already owns)."""
        await self._insert_batch(collection, batch, entity_type)
        if entity_type != "registry_entries":
            return 0, 0
        return await self._claim_inserted_entries(namespace, batch)

    # Documents are the only thing a merge resolves by policy. Definitions
    # (terminologies, terms, templates) are a precondition instead: a merge
    # that had to reconcile schemas while writing data would be validating one
    # side's documents against the other's contract.
    MERGE_CLASH_POLICIES = ("skip", "overwrite", "newer")
    # What happens to the target's older versions when a clash appends the
    # archive's version on top. 'retire' soft-deletes them, exactly as a normal
    # write retires the version it supersedes; 'keep' leaves them active, so
    # the document has several active versions (legal, like several active
    # template versions, but it is a choice the caller makes, never a default).
    MERGE_OLDER_VERSIONS = ("retire", "keep")

    async def run_remap(
        self,
        archive_path: Path,
        target_namespace: str = "",
        *,
        namespace_map: dict[str, str] | None = None,
        skip_documents: bool = False,
        skip_files: bool = False,
        batch_size: int = 500,
        dry_run: bool = False,
        drop_unresolved_edges: bool = False,
        allow_failed_verify: bool = False,
        drop_stale_reporting: bool = False,
    ) -> None:
        """Restore an archive's content as brand-new entities.

        Nothing is kept: every entity is registered afresh with a
        Registry-minted id, and every reference between them is rewritten. It
        is what lets a namespace be restored beside the one it came from —
        two live copies cannot share a canonical id.

        A single-namespace archive takes ``target_namespace``. A
        multi-namespace archive takes ``namespace_map`` — an explicit
        ``{source: target}`` for EVERY namespace it carries; several sources
        may share one target (Registry-key collisions between them refuse at
        plan time), and cross-namespace references between archived
        namespaces follow their entities to the new names.

        The targets must be empty, as for a plain restore. What differs is
        that the archive's own registry entries are NOT written: provisioning
        creates the entries, so importing the archived ones would duplicate
        every identity under its old id.

        Ordering is deliberate. Entries are provisioned as *reserved*, which
        does not resolve, so a job that dies before activation leaves an
        invisible and reconcilable namespace. Activation at the end makes the
        set visible; it runs in batches, target by target, so a failure during
        it leaves the earlier batches live, and the error and the job record
        say exactly how many per target.

        No reporting sync runs here. A restore's job is to get the data in;
        PostgreSQL is a derived layer that can be rebuilt at any time, and
        syncing mid-restore only couples the write to a service that has
        nothing to say yet. Verify afterwards — `check_reporting_parity` and
        the namespace validation job both exist for that. The stale-schema
        precondition does apply: a target that already has a reporting schema
        is refused, unless ``drop_stale_reporting`` is set, which drops that
        schema before anything is written.
        """
        if not target_namespace and not namespace_map:
            raise RestoreEngineError(
                "A remap restore needs a target namespace — it mints new "
                "identities, so it must be told where to put them."
            )

        with ArchiveReader(archive_path) as reader:
            manifest = reader.read_manifest()
            # Before anything else: a derived archive whose own verify failed
            # is refused here, dry runs included.
            raw_manifest = reader.read_manifest_raw()
            self._check_derived_archive(
                raw_manifest, allow_failed_verify=allow_failed_verify
            )
            await self._refuse_bare_identity_synonyms(reader, manifest)
            sources = self._archive_namespaces(reader, manifest)
            mapping = self._resolve_remap_mapping(
                sources, target_namespace, namespace_map
            )
            targets = list(dict.fromkeys(mapping.values()))

            self._emit(
                "start",
                "Starting remap restore: "
                + ", ".join(f"'{s}' → '{t}'" for s, t in mapping.items()),
                percent=0,
            )
            self._emit("phase_validate", "Checking the targets are empty", percent=2)
            for target in targets:
                await self._check_namespace_empty(target)
                await self._check_reporting_precondition(
                    target, drop_stale_reporting, dry_run=dry_run
                )
            self._name_unchecked_preconditions()

            entries = {e.prefix: e for e in manifest.namespaces}
            remap_sources = self._collect_remap_sources(
                reader, mapping, skip_documents=skip_documents, skip_files=skip_files,
            )

            definitions = self._share_template_definitions(remap_sources)

            # Several sources folding into one target may collide on a Registry
            # key. That is refused here, for every type at once, before any
            # target is created or anything reserved: found later, it left a
            # half-provisioned target that a retry refused as not empty.
            await self._off_loop(check_collisions_before_writing, remap_sources)
            # Off the event loop, as the collision pass above: it reads every
            # source's registry entries.
            await self._off_loop(
                self._refuse_foreign_scoped_keys, reader, mapping,
                _left_out_types(skip_documents=skip_documents, skip_files=skip_files),
            )

            # The namespaces have to exist before anything is provisioned: the
            # Registry mints ids per the TARGET namespace's id_config, and
            # refuses outright for a namespace it does not know. A dry run asks
            # the Registry the same question with its dry_run flag, so it meets
            # the same refusals and creates nothing. For several sources
            # collapsing into one target, the FIRST source's config wins
            # (archive order); allowed_external_refs naming other archive
            # sources are rewritten through the mapping, names outside the
            # archive are kept.
            await self._create_remap_targets(targets, mapping, entries, manifest, dry_run=dry_run)

            remapper, referents, plans = await self._plan_remap(
                reader, manifest, mapping, remap_sources, definitions,
                dry_run=dry_run, drop_unresolved_edges=drop_unresolved_edges,
            )

            self._report_remap_plans(mapping, plans, dry_run=dry_run)
            self.result = {
                "mode": "fresh",
                "dry_run": dry_run,
                "namespace_map": dict(mapping),
                # Kept for single-namespace callers; absent shape-change risk.
                "source_namespace": next(iter(mapping)),
                "target_namespace": mapping[next(iter(mapping))],
                "planned": {src: plans[src].summary() for src in mapping},
                "referents": referents,
            }

            if dry_run:
                await self._dry_run_remap_blobs(reader, plans, skip_files=skip_files)
                self._emit(
                    "complete",
                    "Remap dry run complete — nothing provisioned, nothing "
                    "written",
                    percent=100,
                    details=self.result,
                )
                return

            # Door repair for edge-type endpoint declarations. The remapper
            # rewrote every resolved half the id map covers (in-archive
            # targets — every archived template was provisioned into the
            # map). What is left uncovered is out-of-archive by construction,
            # and for those the lookup half is the only mechanism: re-resolve
            # it here on the target, or clear the resolved half with a
            # warning. A stale source-install id must never persist into a
            # fresh namespace (the leak-sweep contract).
            await self._repair_endpoint_declarations(mapping, plans, remapper)

            if not skip_files:
                await self._upload_remapped_blobs(reader, plans)
            rewritten = await self._write_and_activate_remapped(
                reader, mapping, targets, plans, batch_size,
            )
            # CASE-792: provision/activate set only the primary composite key
            # for everything but documents. The value-form lookup synonyms the
            # create services auto-register (and any custom synonyms) live in
            # the archive's registry_entries; carry the remaining ones over now
            # that every entity is active.
            await self._restore_synonyms(mapping, rewritten)
            # A fresh restore registers synonyms as active; release the ones a
            # retired document must not keep.
            await self._record_remap_provenance(
                archive_path, manifest, raw_manifest, mapping, referents,
            )

        # A fresh restore does not wait on the reporting layer: its sync is
        # triggered when the job completes. Say so rather than imply a check.
        self._finish_reporting_verification(
            list(mapping.values()),
            "a fresh restore does not wait for reporting; its sync starts when "
            "the job completes — check GET /api/reporting-sync/parity",
        )
        self._emit("complete", "Remap restore complete", percent=100,
                   details=self.result)

    @staticmethod
    def _share_template_definitions(remap_sources: list[RemapSource]) -> TemplateDefinitions:
        """The rehash reads the template each document is pinned to, from
        EVERY archived namespace: a document may sit on another namespace's
        template. These are the definitions the documents were written
        against (the target has none yet); every source gets the same set."""
        definitions = TemplateDefinitions.of_templates(
            template
            for rs in remap_sources
            for template in rs.entities_by_type.get("templates") or []
        )
        for rs in remap_sources:
            rs.template_definitions = definitions
        return definitions

    async def _plan_remap(
        self,
        reader: ArchiveReader,
        manifest: Any,
        mapping: dict[str, str],
        remap_sources: list[RemapSource],
        definitions: TemplateDefinitions,
        *,
        dry_run: bool,
        drop_unresolved_edges: bool,
    ) -> tuple[IDRemapper, Any, dict[str, Any]]:
        """Map the external referents, drop what cannot resolve, and plan
        every source (provisioning reserved ids, or a dry run's stand-ins).

        The remapper gets the namespace mapping so reference snapshots
        (resolved.namespace) follow their entities — after a fresh restore
        no data may point at the original namespaces.
        """
        targets = ", ".join(dict.fromkeys(mapping.values()))
        remapper = IDRemapper(namespace_map=dict(mapping))
        referents = await self._map_external_referents(reader, manifest, remapper, targets)
        definitions.set_external(await self._external_template_definitions(
            reader, manifest, remapper, definitions.template_ids(),
        ))
        dropped = await self._report_unresolved_references(
            reader, list(mapping), remapper, referents, targets,
            drop_edges=drop_unresolved_edges,
        )
        if dropped:
            for rs in remap_sources:
                _drop_from_remap_source(rs, _dropped_in(dropped, rs.source))
        provision_for = (
            self._dry_run_provisioner() if dry_run
            else self._registry_provisioner
        )
        plans = await plan_multi(remap_sources, remapper, provision_for)
        return remapper, referents, plans

    async def _upload_remapped_blobs(self, reader: ArchiveReader, plans: dict[str, Any]) -> None:
        """Bytes before the records that need them, under their new ids: a
        write that fails afterwards leaves at most unreferenced bytes, never
        a file record whose bytes are missing."""
        if not self._storage:
            return
        merged_file_map: dict[str, str] = {}
        for plan in plans.values():
            merged_file_map.update(plan.id_map["files"])
        await self._remap_blobs(reader, merged_file_map)

    async def _write_and_activate_remapped(
        self,
        reader: ArchiveReader,
        mapping: dict[str, str],
        targets: list[str],
        plans: dict[str, Any],
        batch_size: int,
    ) -> dict[str, Any]:
        """Write every source's rows, then activate each target's entries.
        Returns the archived synonyms rewritten for their re-minted owners,
        less those that travelled with a document's activation item."""
        for src, target in mapping.items():
            await self._write_remapped(target, plans[src], batch_size)

        # The archived synonyms, rewritten for their re-minted owners. A
        # document's travel with its activation item, so its entry is
        # written once with its key and its synonyms; the rest are added
        # once every entity is active.
        rewritten = {
            src: self._rewritten_synonyms(reader, src, target, plans[src])
            for src, target in mapping.items()
        }
        # Documents were reserved with a deferred claim; their FINAL
        # composite key (built from the rewritten + rehashed row) is claimed
        # now, at activation, together with their synonyms. An identity-less
        # doc has an empty key — it stays keyless (opts out of dedup). Other
        # entity types were already claimed at provision, so they activate
        # keyless (a bare status flip) and get their synonyms afterwards.
        items_by_target = {
            target: self._remap_activation_items(target, mapping, plans, rewritten)
            for target in targets
        }
        # Every target is written by now: an activation that fails in one
        # reports each, the ones it has not reached included.
        for target, items in items_by_target.items():
            self._activation.setdefault(
                target, {"total": len(items), "active": 0, "failed": 0}
            )
        for target, items in items_by_target.items():
            await self._activate_entries(target, items)
        return rewritten

    def _collect_remap_sources(
        self,
        reader: ArchiveReader,
        mapping: dict[str, str],
        *,
        skip_documents: bool,
        skip_files: bool,
    ) -> list[RemapSource]:
        """Each archived namespace's rows, by type, for the remap plan."""
        skipped = _skipped_types(skip_documents, skip_files)
        remap_sources: list[RemapSource] = []
        for src, target in mapping.items():
            entities_by_type: dict[str, list[dict[str, Any]]] = {}
            document_chains = None
            for entity_type in (*REMAP_ENTITY_ORDER, "term_relations"):
                if entity_type in skipped:
                    continue
                rows, chains = self._remap_type_rows(reader, src, entity_type)
                entities_by_type[entity_type] = rows
                document_chains = chains or document_chains
            remap_sources.append(RemapSource(
                source=src, target=target,
                entities_by_type=entities_by_type,
                document_chains=document_chains,
            ))
        return remap_sources

    def _remap_type_rows(
        self, reader: ArchiveReader, src: str, entity_type: str,
    ) -> tuple[list[dict[str, Any]], Any]:
        """One type's rows of one archived namespace, and for documents the
        stream of their version chains (None when the rows are held whole)."""
        if entity_type == "documents":
            # Documents dominate the archive: plan from one key row
            # per document and stream the chains where they are
            # rewritten and written (CASE-959). An unsorted
            # (pre-sort) archive falls back to holding them.
            try:
                keys = [
                    {k: chain[0][k] for k in _DOCUMENT_KEY_FIELDS if k in chain[0]}
                    for chain in iter_chains(reader, src)
                ]
                return keys, functools.partial(iter_chains, reader, src)
            except UnsortedArchive as e:
                self._emit(
                    "warning",
                    f"[{src}] {e} — the restore holds every document "
                    "in memory; a backup taken with this release streams.",
                )
        rows = []
        for row in reader.read_entities(entity_type, namespace=src):
            row.pop("_id", None)
            rows.append(row)
        return rows, None

    async def _create_remap_targets(
        self,
        targets: list[str],
        mapping: dict[str, str],
        entries: dict[str, Any],
        manifest: Any,
        *,
        dry_run: bool,
    ) -> None:
        """Create (or, in a dry run, ask the Registry about) each target."""
        for target in targets:
            first_src = next(s for s, t in mapping.items() if t == target)
            entry = entries.get(first_src)
            ns_config = (
                entry.namespace_config if entry
                else manifest.namespace_config
            )
            ns_config = self._rewrite_ns_config_refs(ns_config, mapping)
            # Fresh means fresh: a remap re-mints every id, so the target
            # must not inherit the source's id_config. A prefixed source
            # scheme would otherwise re-mint the source's exact ids and
            # collide with the live original on the global entry_id index
            # (CASE-784). preserve_id_config=False defaults the target to
            # UUID7 (or keeps a pre-created target's own config).
            await self._upsert_namespace(
                target, ns_config, preserve_id_config=False, dry_run=dry_run,
            )

    def _report_remap_plans(
        self, mapping: dict[str, str], plans: dict[str, Any], *, dry_run: bool,
    ) -> None:
        """What each source's plan will write, and the documents whose
        identity hash it cannot recompute."""
        phase = "phase_dry_run" if dry_run else "phase_remap"
        for src, target in mapping.items():
            for entity_type, count in plans[src].summary().items():
                if count:
                    self._emit(phase, f"[{src} → {target}] {entity_type}: {count}")
            if unrehashable := plans[src].unrehashable_documents:
                self._emit(
                    "warning",
                    f"[{src} → {target}] {unrehashable} document(s) keep their "
                    "archived identity hash: their template (or a parent it "
                    "extends) is in neither the archive nor this install, or "
                    "their identity values or resolutions cannot be read from "
                    "the archived row. If an identity field names a "
                    "term or document this restore re-minted, the next write of "
                    "that identity creates a second document — rehash the "
                    "namespace (POST /api/document-store/maintenance/"
                    "rehash-identities) once their template exists.",
                )

    @staticmethod
    def _remap_activation_items(
        target: str,
        mapping: dict[str, str],
        plans: dict[str, Any],
        rewritten: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """The activation items of one target: every entry its sources'
        plans minted, a document's with its final key and carried synonyms
        (taken out of ``rewritten``)."""
        items: list[dict[str, Any]] = []
        for src, t in mapping.items():
            if t != target:
                continue
            plan = plans[src]
            doc_keys = plan.final_document_keys(target)
            for m in plan.id_map.values():
                for new_id in m.values():
                    item: dict[str, Any] = {"entry_id": new_id}
                    if new_id in doc_keys:
                        item["composite_key"] = doc_keys[new_id]
                        carried = rewritten[src].pop(new_id, None)
                        if carried:
                            item["synonyms"] = carried
                    items.append(item)
        return items

    async def _record_remap_provenance(
        self,
        archive_path: Path,
        manifest: Any,
        raw_manifest: Any,
        mapping: dict[str, str],
        referents: Any,
    ) -> None:
        """Release what retired documents must not keep, and record where
        each target came from."""
        for target in mapping.values():
            await self._release_retired_synonyms(target)
        for src, target in mapping.items():
            await self._record_provenance(target, src, manifest)
            await self._write_restore_provenance(
                archive_path, manifest, raw_manifest,
                source=src, target=target, mode="remap",
                referents=_referents_for(referents, src),
            )

    def _resolve_remap_mapping(
        self,
        sources: list[str],
        target_namespace: str,
        namespace_map: dict[str, str] | None,
    ) -> dict[str, str]:
        """Settle where every archived namespace goes.

        With a map, its coverage rules are :func:`validated_namespace_map`'s;
        a target equal to the source name is legal precisely when that
        namespace is absent (the per-target emptiness check enforces it).
        Without a map, only a single-namespace archive is unambiguous and
        ``target_namespace`` names its destination — a multi-namespace archive
        must be mapped explicitly, since an unmapped namespace restored to its
        old name would collide with the live original. Several sources may
        share one target here; key collisions refuse at plan time.
        """
        if namespace_map:
            # Preserve archive order, not caller order — provisioning order
            # and the N:1 first-source-config rule both key off it.
            try:
                return validated_namespace_map(sources, namespace_map)
            except NamespaceMapError as exc:
                raise RestoreEngineError(str(exc)) from exc

        if not target_namespace:
            raise RestoreEngineError(
                "A remap restore needs a target namespace — it mints new "
                "identities, so it must be told where to put them."
            )
        if len(sources) > 1:
            raise RestoreEngineError(
                f"This archive carries {len(sources)} namespaces {sources}. "
                "A remap restore needs an explicit source-to-target mapping "
                "for each one: pass namespace_map."
            )
        return {sources[0]: target_namespace}

    @staticmethod
    def _rewrite_ns_config_refs(
        ns_config: Any, mapping: dict[str, str]
    ) -> Any:
        """allowed_external_refs that name other ARCHIVE namespaces must
        follow them to their new names; names outside the archive (e.g.
        'wip') are kept as-is."""
        if not ns_config:
            return ns_config
        config = dict(ns_config) if isinstance(ns_config, dict) else ns_config
        refs = (
            config.get("allowed_external_refs")
            if isinstance(config, dict)
            else getattr(config, "allowed_external_refs", None)
        )
        if not refs:
            return ns_config
        rewritten = [mapping.get(r, r) for r in refs]
        if isinstance(config, dict):
            config["allowed_external_refs"] = rewritten
            return config
        config.allowed_external_refs = rewritten
        return config

    def _registry_provisioner(self, namespace: str) -> Any:
        """Ask the Registry for ids. It is the identity authority; a service
        minting its own UUIDs would be inventing identity for itself."""
        async def provision(
            entity_type: str, keys: list[dict[str, Any]]
        ) -> list[str]:
            import httpx

            if not keys:
                return []
            url = f"{self._registry_url}/api/registry/entries/provision"
            headers = {
                "X-API-Key": self._registry_api_key,
                "Content-Type": "application/json",
            }
            minted: list[str] = []
            async with httpx.AsyncClient(timeout=120.0) as client:
                # The endpoint caps `count` at PROVISION_BATCH per call, so a
                # namespace-sized type has to be asked for in chunks. Ids come
                # back in request order and are appended in that order, which
                # is what lets the caller zip them against its entities.
                for start in range(0, len(keys), PROVISION_BATCH):
                    chunk = keys[start:start + PROVISION_BATCH]
                    resp = await client.post(
                        url,
                        json={
                            "namespace": namespace,
                            "entity_type": entity_type,
                            "count": len(chunk),
                            "composite_keys": chunk,
                            # Documents defer their claim to activation: an
                            # id-valued-identity document's final hash isn't
                            # known until every referenced id is minted, so the
                            # correct key is claimed at activation instead of
                            # here (CASE-787). Definitions/terms/templates/files
                            # have value-based identities that survive re-minting
                            # unchanged, so they claim at provision as before.
                            "defer_claim": entity_type == "documents",
                        },
                        headers=headers,
                    )
                    if resp.status_code != 200:
                        raise RestoreEngineError(
                            f"Could not provision {len(chunk)} {entity_type} "
                            f"id(s) in '{namespace}' (chunk at offset {start} "
                            f"of {len(keys)}): {resp.status_code} — {resp.text}"
                        )
                    minted.extend(item["entry_id"] for item in resp.json()["ids"])
            return minted

        return provision

    @staticmethod
    def _dry_run_provisioner() -> Any:
        """Factory for stand-in ids, ONE counter per dry run.

        Provisioning writes reserved entries, so a dry run must not call the
        Registry — a preview that leaves rows behind is not a preview.

        Returns a per-target factory (the shape plan_multi expects) whose
        provisioners all share one counter: placeholder ids must be unique
        across every source and entity type in the run, exactly as
        Registry-minted ids are. A counter per source hands two sources'
        terminologies the same placeholder, their terms' Registry keys then
        embed identical parent ids, and an N:1 dry run reports a collision
        the real run would never hit — a preview that refuses what apply
        allows.
        """
        counter = {"n": 0}

        async def provision(
            entity_type: str, keys: list[dict[str, Any]]
        ) -> list[str]:
            ids = []
            for _ in keys:
                counter["n"] += 1
                ids.append(f"would-mint-{counter['n']}")
            return ids

        return lambda _target: provision

    async def _external_template_definitions(
        self,
        reader: ArchiveReader,
        manifest: Manifest,
        remapper: IDRemapper,
        carried: set[str],
    ) -> dict[tuple[str, int], dict[str, Any]]:
        """The identity definitions of templates the archive's documents are
        pinned to but the archive does not carry, read from this install at
        every version it holds (keyed by archived id and version), so each
        document is rehashed against the version it is pinned to.

        Run after ``_map_external_referents``: each such template is read
        under the id it maps to here (its own id when nothing maps it). One
        this install does not hold, or a template store that does not answer,
        leaves the template out — its documents keep their hashes, and the
        plan counts them. Reads are kept for the engine's run, so a merge
        into several targets asks once per template version.
        """
        if manifest.referents is None:
            return {}
        out: dict[tuple[str, int], dict[str, Any]] = {}
        for row in reader.read_referents():
            archived_id = row.get("entry_id")
            if row.get("entity_type") != "templates" or not archived_id or archived_id in carried:
                continue
            here = remapper.template_map.get(archived_id, archived_id)
            for version, template in (await self._external_template_versions(here)).items():
                out[(str(archived_id), version)] = template_definition(template)
        return out

    async def _external_template_versions(self, here: str) -> dict[int, dict[str, Any]]:
        """Every version of a template this install holds, composed; the
        latest alone when the versions cannot be listed. Kept per run."""
        cache = self._external_template_cache
        if here in cache:
            return cache[here]
        client = get_template_store_client()
        try:
            versions: list[int | None] = list(await client.get_template_version_numbers(here))
        except Exception as exc:  # fall back to the latest version below
            logger.warning("Versions of template %s not listable for the rehash: %s", here, exc)
            versions = []
        # Nothing listed (an error, or a template store without the versions
        # route answering 404): the latest version is read once before the
        # template is taken as unknown.
        versions = versions or [None]
        found: dict[int, dict[str, Any]] = {}
        for version in versions:
            try:
                template = await client.get_template_resolved(here, version=version)
            except Exception as exc:  # the documents keep their hashes; counted
                logger.warning("Template %s v%s not readable for the rehash: %s", here, version, exc)
                continue
            if template:
                found[int(template.get("version") or version or 1)] = template
        cache[here] = found
        return found

    async def _map_external_referents(
        self,
        reader: ArchiveReader,
        manifest: Manifest,
        remapper: IDRemapper,
        label: str,
        unresolved_hint: str = "",
    ) -> dict[str, Any]:
        """Point references to entities outside the archive at this install's
        entities (see referent_resolution).

        Feeds the remapper before any row is rewritten, so these references
        are rewritten by the same passes as references to archived entities.
        Every caller runs it first, on a remapper that maps nothing yet; the
        referents are the entities the archive does not carry, so no later
        mapping (an archived entity, a merge definition matched by content)
        names one of them. Returns the summary for the job result. The referents it could not identify are
        left in ``self._unresolved_referents`` for
        ``_report_unresolved_references``, which warns about them.
        """
        self._unresolved_referents = {}
        if manifest.referents is None:
            # A progress message, not a job warning: most restores of an
            # older archive need no repair (a same-install merge, a namespace
            # with no outside references), and a warning on every one of them
            # would teach operators to ignore restore warnings. The result
            # records it, and validation reports any reference that fails.
            self._emit(
                "phase_referents",
                f"[{label}] this archive predates the referent table: references "
                "to entities it does not carry keep their source ids. The "
                "namespace validation job reports any that do not hold here.",
            )
            return {"recorded": False}
        rows = list(reader.read_referents())
        if not rows:
            return {"recorded": True, "total": 0, "resolved": 0, "unresolved": 0}

        resolution = await resolve_referents(rows, self._resolve_on_registry)
        maps = {
            "terminologies": remapper.terminology_map,
            "terms": remapper.term_map,
            "templates": remapper.template_map,
            "documents": remapper.document_map,
            "files": remapper.file_map,
        }
        # A reference to a document snapshots that document's namespace,
        # template and identity hash, so the target document's own values are
        # read here. One the Registry knows but the store does not hold is
        # not a document this restore can point at.
        snapshots = await self._document_snapshots(
            list(resolution.mapping.get("documents", {}).values())
        )
        unresolved: dict[str, _UnresolvedReferent] = {
            u.entry_id: _UnresolvedReferent(u.entity_type, u.describe())
            for u in resolution.unresolved
        }
        mapped = 0
        for entity_type, mapping in resolution.mapping.items():
            existing = maps.get(entity_type)
            if existing is None:
                continue
            for old_id, new_id in mapping.items():
                if entity_type == "documents":
                    snapshot = snapshots.get(new_id)
                    if snapshot is None:
                        unresolved[old_id] = _UnresolvedReferent(
                            "documents",
                            f"documents {old_id} resolves to {new_id}, which "
                            "this install's document store does not hold",
                        )
                        continue
                    remapper.add_external_document_mapping(old_id, new_id, snapshot)
                else:
                    existing[old_id] = new_id
                mapped += 1

        self._emit(
            "phase_referents",
            f"[{label}] {mapped} of {len(rows)} referenced entit(ies) outside "
            "the archive identified on this install",
        )
        self._unresolved_referents = unresolved
        return {
            "recorded": True,
            "total": len(rows),
            "resolved": mapped,
            "unresolved": len(unresolved),
        }

    async def _report_unresolved_references(
        self,
        reader: ArchiveReader,
        sources: list[str],
        remapper: IDRemapper,
        referents: dict[str, Any],
        label: str,
        *,
        drop_edges: bool,
        unresolved_hint: str = "",
    ) -> set[tuple[str, str]]:
        """Say which archived documents point at the referents
        ``_map_external_referents`` could not identify, and drop the edges
        among them when asked.

        Each unresolved referent gets one warning naming how many documents
        reference it, and ``referents`` gains ``unresolved_references``: per
        referent and referencing namespace, the count of documents and up to
        _REFERENCE_SAMPLE_CAP (document_id, field_path) samples. A plain
        reference keeps its archived value, so the document is restored as
        archived.

        With ``drop_edges``, an edge document (its template's usage is
        relationship) whose source_ref or target_ref points at an unresolved
        document is not restored, with all its versions and its registry
        entry. Every dropped edge is listed in ``referents['dropped_edges']``,
        in full: a drop removes archived data, so it is recorded, not sampled.
        Returns the dropped edges as (archived namespace, document_id) pairs.
        """
        unresolved = self._unresolved_referents
        if not unresolved:
            return set()
        edge_templates = (
            await self._edge_template_ids(reader, sources, remapper)
            if drop_edges else set()
        )
        references, dropped = await self._off_loop(
            _scan_unresolved_references, reader, sources, unresolved, edge_templates,
        )
        documents_by_referent: dict[str, int] = {}
        for entry in references:
            documents_by_referent[entry["referent"]] = (
                documents_by_referent.get(entry["referent"], 0) + entry["documents"]
            )
        problems = list(unresolved.items())
        for entry_id, referent in problems[:_REFERENT_WARNING_CAP]:
            count = documents_by_referent.get(entry_id, 0)
            self._emit(
                "warning",
                f"[{label}] referenced {referent.description}; "
                f"{count} archived document(s) reference it and keep the "
                f"archived id{unresolved_hint}",
            )
        hidden = len(problems) - _REFERENT_WARNING_CAP
        if hidden > 0:
            self._emit(
                "warning",
                f"[{label}] … and {hidden} more referenced entit(ies) not "
                "identified on this install",
            )
        if dropped:
            self._emit(
                "warning",
                f"[{label}] {len(dropped)} edge document(s) not restored: an "
                "endpoint is not on this install (drop_unresolved_edges). "
                "The job result and the restore provenance list each one.",
            )
        referents["unresolved_references"] = references
        if drop_edges:
            referents["dropped_edges"] = list(dropped.values())
        return set(dropped)

    async def _edge_template_ids(
        self, reader: ArchiveReader, sources: list[str], remapper: IDRemapper
    ) -> set[str]:
        """Template ids, as archived rows name them, of edge types: the
        archive's own relationship templates, and this install's, under the
        archived id a referent mapping gives them."""
        ids = {
            str(row["template_id"])
            for src in sources
            for row in reader.read_entities("templates", namespace=src)
            if row.get("usage") == "relationship" and row.get("template_id")
        }
        db_name, coll_name = COLLECTION_MAP["templates"]
        here = {
            str(tid)
            for tid in await self._mongo[db_name][coll_name].distinct(
                "template_id", {"usage": "relationship"}
            )
            if tid
        }
        ids |= here
        ids |= {old for old, new in remapper.template_map.items() if new in here}
        return ids

    async def _document_snapshots(
        self, document_ids: list[str]
    ) -> dict[str, dict[str, str]]:
        """{document_id: {namespace, template_id, identity_hash}} of the
        target's documents, from each one's latest version."""
        if not document_ids:
            return {}
        db_name, coll_name = COLLECTION_MAP["documents"]
        cursor = self._mongo[db_name][coll_name].find(
            {"document_id": {"$in": document_ids}},
            {"_id": 0, "document_id": 1, "namespace": 1, "template_id": 1,
             "identity_hash": 1, "version": 1},
        ).sort([("document_id", 1), ("version", -1)])
        snapshots: dict[str, dict[str, str]] = {}
        async for row in cursor:
            snapshots.setdefault(row["document_id"], {
                key: row[key]
                for key in ("namespace", "template_id", "identity_hash")
                if row.get(key) is not None
            })
        return snapshots

    async def _resolve_on_registry(
        self, items: list[dict[str, Any]]
    ) -> list[str | None]:
        """POST resolve items to the Registry; per item, the entry_id found.

        A read, so a dry run may call it: the preview then shows exactly
        which referents the apply would map.
        """
        import httpx

        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                f"{self._registry_url}/api/registry/entries/resolve",
                json=items,
                headers={
                    "X-API-Key": self._registry_api_key,
                    "Content-Type": "application/json",
                },
            )
        if resp.status_code != 200:
            raise RestoreEngineError(
                f"Could not resolve {len(items)} referent key(s) on the "
                f"Registry: {resp.status_code} — {resp.text}"
            )
        return [
            r.get("entry_id") if r.get("status") == "found" else None
            for r in resp.json()["results"]
        ]

    async def _repair_endpoint_declarations(
        self,
        mapping: dict[str, str],
        plans: dict[str, RemapPlan],
        remapper: IDRemapper,
    ) -> None:
        """Make every edge type's declared endpoints honest on the target.

        Runs after the remap pass, before rows are written. Three cases per
        entry of a relationship template's ``source_templates`` /
        ``target_templates``:

        - **Covered by the id map** — the endpoint is in the archive; its
          resolved half already names the target's re-minted id. Untouched.
        - **In the archive by value** — a legacy bare-string entry (pre-3.1
          archive) naming an archived template by value. The Registry cannot
          answer for these yet (provisioned identities are *reserved*, and
          reserved does not resolve), so they resolve against the archive's
          own value index and are upgraded to two-half entries.
        - **Out of archive** — no map entry can exist (the entity was never
          re-registered), so the lookup half is the only mechanism: check it
          resolves on the target install, and repair the resolved half to the
          target's canonical id. If the Registry answers that it does not
          resolve, or that it names several templates, the resolved half is
          cleared and a warning lands on the job (naming which) — a stale
          source-install id kept in a fresh namespace is a leak, and
          enforcement still runs from the lookup half (the `latest` strategy
          resolves it per write). If the Registry does not answer, nothing
          is cleared and the restore fails ("did not answer"); the target
          must be deleted before a retry.
        """
        new_ids = set(remapper.template_map.values())
        # The "resolved half cleared" warnings are said only once the whole
        # pass has run: a pass the Registry stops part-way writes nothing,
        # and its error says so, which a warning about an in-memory clear
        # emitted before it would contradict.
        cleared: list[str] = []

        # Per-target value index over the archive's own (post-remap) template
        # rows: value → new template_id, plus each row's new id keyed to
        # itself for id-form legacy strings the map already rewrote.
        value_index: dict[str, dict[str, str]] = {}
        for src, target in mapping.items():
            idx = value_index.setdefault(target, {})
            for row in plans[src].rows.get("templates") or []:
                if row.get("value") and row.get("template_id"):
                    idx.setdefault(row["value"], row["template_id"])
                    # An id-form legacy string was already rewritten to the
                    # new id by the reference-string pass — key it to itself
                    # so it recognizes as in-archive here.
                    idx.setdefault(row["template_id"], row["template_id"])

        for src, target in mapping.items():
            for row in plans[src].rows.get("templates") or []:
                if row.get("usage") != "relationship":
                    continue
                for prop in ("source_templates", "target_templates"):
                    entries = row.get(prop) or []
                    repaired: list[dict[str, Any]] = []
                    for item in entries:
                        # A legacy bare string is upgraded to a two-half
                        # entry on the way through the door.
                        entry = (
                            {"lookup_value": item, "resolved": None}
                            if isinstance(item, str) else dict(item)
                        )
                        resolved = entry.get("resolved")
                        if resolved and resolved in new_ids:
                            repaired.append(entry)
                            continue
                        lookup = entry.get("lookup_value")
                        if not isinstance(lookup, str) or not lookup:
                            # Malformed entry — nothing to resolve from;
                            # clear the resolved half rather than leak.
                            entry["resolved"] = None
                            repaired.append(entry)
                            continue
                        entry["lookup_value"] = lookup
                        hit, why = await self._resolve_endpoint_on_target(value_index, target, lookup)
                        entry["resolved"] = hit
                        if hit is None:
                            cleared.append(
                                f"[{target}] edge type '{row.get('value')}' "
                                f"endpoint '{entry['lookup_value']}' {why} — "
                                "resolved half cleared; the lookup anchor is "
                                "kept and enforcement falls back to resolving "
                                "it per write.",
                            )
                        repaired.append(entry)
                    if entries:
                        row[prop] = repaired
        for warning in cleared:
            self._emit("warning", warning)

    @staticmethod
    async def _resolve_endpoint_on_target(
        value_index: dict[str, dict[str, str]], target: str, lookup: str,
    ) -> tuple[str | None, str | None]:
        """An edge endpoint's id on the target, or None with why it has none.

        In-archive first (reserved identities are invisible to the Registry
        until activation): a bare value → this target's index; qualified →
        the named (already-remapped) namespace's index. Out of archive it is
        resolved on the target the way every write does, through the shared
        resolver — a qualified 'ns:VALUE' names its own namespace, a value
        or id is read in the target's — bypassing the cache, since the
        result is persisted.

        Only an answer from the Registry clears an endpoint: "not found", or
        "several templates carry it" (ambiguous). A Registry that does not
        answer is no answer — the restore fails rather than persist an
        outage as a cleared endpoint and blame the endpoint for it.
        """
        hit = value_index.get(target, {}).get(lookup)
        if hit:
            return hit, None
        if ":" in lookup:
            ns_half, rest = lookup.split(":", 1)
            hit = value_index.get(ns_half, {}).get(rest)
            if hit:
                return hit, None
        from wip_auth.registry_client import RegistryUnavailableError
        from wip_auth.resolve import AmbiguousEntityError, EntityNotFoundError, resolve_entity_id

        try:
            return await resolve_entity_id(lookup, "template", target, bypass_cache=True), None
        except AmbiguousEntityError as exc:
            return None, f"is ambiguous on this install ({exc.total} templates carry it)"
        except EntityNotFoundError:
            return None, "does not resolve on this install"
        except RegistryUnavailableError as exc:
            raise RestoreEngineError(
                f"[{target}] edge-type endpoint '{lookup}' could not be checked: the "
                f"Registry did not answer ({exc}). Nothing was cleared; the target "
                "namespace was already provisioned, so a fresh restore needs it "
                "deleted before a retry."
            ) from exc

    async def _write_remapped(
        self, namespace: str, plan: RemapPlan, batch_size: int
    ) -> None:
        """Insert the rewritten rows, in dependency order.

        Registry entries are absent on purpose: provisioning created them, so
        writing the archive's would duplicate every identity under its old id.
        """
        for entity_type in (*REMAP_ENTITY_ORDER, "term_relations"):
            db_name, coll_name = COLLECTION_MAP[entity_type]
            collection = self._mongo[db_name][coll_name]
            if entity_type == "documents" and plan.document_stream is not None:
                written = 0
                batch: list[dict[str, Any]] = []
                for row in plan.iter_documents():
                    batch.append(row)
                    if len(batch) >= batch_size:
                        await self._insert_batch(collection, batch, entity_type)
                        written += len(batch)
                        batch = []
                if batch:
                    await self._insert_batch(collection, batch, entity_type)
                    written += len(batch)
                if written:
                    self._emit(
                        f"phase_{entity_type}",
                        f"[{namespace}] wrote {written} {entity_type} under new ids",
                    )
                continue
            rows = plan.rows.get(entity_type) or []
            if not rows:
                continue
            for start in range(0, len(rows), batch_size):
                await self._insert_batch(
                    collection, rows[start:start + batch_size], entity_type
                )
            self._emit(
                f"phase_{entity_type}",
                f"[{namespace}] wrote {len(rows)} {entity_type} under new ids",
            )

    async def _remap_blobs(
        self, reader: ArchiveReader, file_id_map: dict[str, str]
    ) -> None:
        """Copy each blob under its file's new id.

        The storage key follows the file id, so re-minting the id means the
        bytes need a new home rather than a second reference to the old one —
        which would leave two files sharing one object and either one able to
        delete it. A file the archive carries no bytes for has none under its
        new id either, and is named on the job with the ones whose bytes do
        not match their checksum.
        """
        assert self._storage is not None
        if not file_id_map:
            return
        checksums = await self._off_loop(self._archive_file_checksums, reader)
        blobs = set(reader.list_blobs())
        without: dict[str, list[str]] = {
            "missing": [new for old, new in file_id_map.items() if old not in blobs],
            "mismatched": [],
        }
        carried = {old: new for old, new in file_id_map.items() if old in blobs}
        copied = await self._copy_blobs_under_new_ids(reader, carried, checksums, without)
        self._emit_restored_without_bytes(reader, without)
        logger.info("Copied %d blob(s) under new ids", copied)

    async def _copy_blobs_under_new_ids(
        self,
        reader: ArchiveReader,
        carried: dict[str, str],
        checksums: dict[str, str | None],
        without: dict[str, list[str]],
    ) -> int:
        """Upload each carried blob (old id → new id) under its new id; the
        ones not uploaded for a reason go into ``without`` by their new id.
        Returns how many were uploaded."""
        assert self._storage is not None
        present = await self._blob_keys_holding_archive_bytes(
            reader, {new_id: old_id for old_id, new_id in carried.items()},
        )
        self._emit(
            "phase_blobs", f"Copying {len(carried) - len(present)} blob(s){_left_as_is(present)}",
        )
        copied = 0
        for old_id, new_id in carried.items():
            if new_id in present:
                continue
            data, reason = await self._off_loop(
                self._checked_blob, reader, old_id, checksums.get(old_id),
            )
            if data is None:
                without[reason or "missing"].append(new_id)
                continue
            await self._storage.upload(
                storage_key=new_id,
                content=data,
                content_type="application/octet-stream",
            )
            copied += 1
        return copied

    async def _activate_entries(
        self, namespace: str, items: list[dict[str, Any]]
    ) -> None:
        """Make the provisioned entries resolvable, in batches of 500.

        Until this runs the namespace is invisible: reserved entries do not
        resolve. It is not atomic: batches already activated stay active when
        a later one fails, so a failure here leaves the namespace partly
        live, and the error says how much (_raise_activation_failure).

        Each item is ``{entry_id, composite_key?}``. A document carries its
        FINAL composite key here — its claim was deferred at provision and is
        committed now, when the rehashed key is known (CASE-787). A collision
        at this point is a genuine duplicate identity: it fails loud rather than
        leaving a written-but-unresolvable document behind.
        """
        import httpx

        if not items:
            return
        self._emit(
            "phase_activate",
            f"[{namespace}] activating {len(items)} identit(ies)",
        )
        url = f"{self._registry_url}/api/registry/entries/activate"
        headers = {
            "X-API-Key": self._registry_api_key,
            "Content-Type": "application/json",
        }
        # Activation goes out in batches, and an earlier batch stays active when
        # a later one fails: the job must say exactly what is live, never that
        # the namespace is still invisible.
        progress = self._activation.setdefault(
            namespace, {"total": len(items), "active": 0, "failed": 0}
        )
        progress["total"] = len(items)
        async with httpx.AsyncClient(timeout=120.0) as client:
            for start in range(0, len(items), 500):
                batch = items[start:start + 500]
                body = await self._activation_answer(client, url, headers, namespace, batch)
                results = body.get("results", [])
                live = sum(
                    1 for r in results if r.get("status") in ("activated", "already_active")
                )
                progress["active"] += live
                if body.get("errors", 0):
                    failed = [
                        r for r in results
                        if r.get("status") not in ("activated", "already_active")
                    ]
                    progress["failed"] += len(failed)
                    self._raise_activation_failure(namespace, _activation_failure_cause(failed))

    async def _activation_answer(
        self, client: Any, url: str, headers: dict[str, str],
        namespace: str, batch: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """The Registry's answer to one activation batch; any failure to get
        one is reported like a refused batch, with what is live."""
        import httpx

        try:
            resp = await client.post(url, json=batch, headers=headers)
        except httpx.HTTPError as exc:
            self._raise_activation_failure(
                namespace, f"the Registry could not be reached for a batch of "
                f"{len(batch)} ({type(exc).__name__}: {exc})",
            )
        if resp.status_code != 200:
            self._raise_activation_failure(
                namespace,
                f"the Registry answered {resp.status_code} for a batch of "
                f"{len(batch)} — {resp.text[:300]}",
            )
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self._raise_activation_failure(
                namespace, f"the Registry's answer for a batch of {len(batch)} "
                f"was not a result object — {resp.text[:300]}",
            )
        return cast(dict[str, Any], body)

    def _raise_activation_failure(self, namespace: str, cause: str) -> NoReturn:
        """Stop a fresh restore whose activation failed, saying what is live.

        Activation is the step that makes restored identities resolvable, and
        it runs in batches, target by target: by the time one fails, earlier
        batches (and earlier targets) are already live. The error says so per
        target, and the job record carries the counts.
        """
        lines = []
        for target, counts in self._activation.items():
            pending = counts["total"] - counts["active"] - counts["failed"]
            lines.append(
                f"'{target}': {counts['active']} of {counts['total']} active"
                + (f", {counts['failed']} failed" if counts["failed"] else "")
                + (f", {pending} not activated" if pending else "")
            )
        targets = ", ".join(f"'{t}'" for t in self._activation)
        raise RestoreEngineError(
            f"Activation failed in '{namespace}': {cause}. What is live now — "
            f"{'; '.join(lines)}. Restored identities that are active resolve; "
            "the rest do not. In every target, active or not, the steps after "
            "activation did not run: the archive's other synonyms were not "
            "carried over and no restore provenance was recorded. Delete the "
            f"target namespace(s) ({targets}) and retry the restore.",
            details={
                "result_kind": "activation_failed",
                "namespace": namespace,
                "activation": {t: dict(c) for t, c in self._activation.items()},
            },
        )

    def _rewritten_synonyms(
        self, reader: Any, src: str, target: str, plan: Any,
    ) -> dict[str, list[dict[str, Any]]]:
        """The archived synonyms of ``src``, rewritten for their re-minted
        owners in ``target``: ``{new_id: [synonym item, …]}`` (CASE-792).

        The fresh path re-mints every entity, and the value-form lookup
        synonyms the create services auto-register ({ns, type, value} for a
        terminology, the template-qualified identity values for a document, …)
        plus any custom synonyms live only in the archive's registry_entries.
        Without them a fresh-restored entity would resolve only by canonical
        id, never by value (Vision: every synonym must resolve identically to
        the canonical id).

        Each synonym is rewritten for the target — namespace, any id-valued key
        part via the id_map, and (for a document whose identity hash was
        recomputed during remap) the identity_hash. A synonym the archive holds
        inactive was released when its entity was retired; claiming it again
        could fail the restore if another archived entity took the key since,
        so it is not carried over.
        """
        flat_id_map: dict[str, str] = {}
        for m in plan.id_map.values():
            flat_id_map.update(m)
        # A document claims its (possibly recomputed) identity hash at
        # activation; its synonym must carry the SAME new hash, not the
        # archived pre-remap one (id-valued identity fields — edges — rehash).
        new_doc_hash: dict[str, str] = {
            doc_id: key["identity_hash"]
            for doc_id, key in plan.final_document_keys(target).items()
            if key.get("identity_hash")
        }

        syn_by_old: dict[str, list[dict[str, Any]]] = {}
        for entry in reader.read_entities("registry_entries", namespace=src):
            syns = entry.get("synonyms")
            if isinstance(syns, list) and syns:
                syn_by_old[entry.get("entry_id")] = [
                    s for s in syns
                    if not (isinstance(s, dict) and s.get("status") == "inactive")
                ]

        by_new: dict[str, list[dict[str, Any]]] = {}
        for id_map in plan.id_map.values():
            for old_id, new_id in id_map.items():
                for syn in syn_by_old.get(old_id, []):
                    item = self._rewrite_synonym_for_restore(
                        syn, src, target, flat_id_map, new_doc_hash.get(new_id)
                    )
                    if item is not None:
                        by_new.setdefault(new_id, []).append(
                            {"created_by": "restore-remap", **item}
                        )
        return by_new

    def _refuse_foreign_scoped_keys(
        self, reader: Any, mapping: dict[str, str], skipped_types: set[str] | None = None,
    ) -> None:
        """Refuse, before anything is provisioned, an archive carrying a
        synonym key that names a namespace other than its entry's. The
        entries of a type the restore leaves out (``skipped_types``:
        documents or files) are not restored, so their keys do not count.

        The Registry refuses such a key (a key's `ns` must be its entry's
        namespace, unless the key is system-qualified with an `@` member).
        Archives taken before that was enforced can carry one; found at the
        synonym step, it failed the restore after the target was written and
        activated. A dry run reports it too.
        """
        foreign = [
            f"{entry.get('entry_id')}: {key}"
            for src in mapping
            for entry in reader.read_entities("registry_entries", namespace=src)
            if entry.get("entity_type") not in (skipped_types or ())
            for key in _foreign_keys(entry, src)
        ]
        if foreign:
            raise RestoreEngineError(
                f"{len(foreign)} archived synonym key(s) name a namespace other than "
                f"their entry's, which the Registry refuses: {'; '.join(foreign[:5])}"
                f"{' …' if len(foreign) > 5 else ''}. Nothing was written. Remove or "
                "re-key these synonyms on the source install and take a new backup.",
                details={"rule": "foreign_scoped_synonym", "keys": foreign[:50]},
            )

    async def _restore_synonyms(
        self,
        mapping: dict[str, str],
        rewritten: dict[str, dict[str, list[dict[str, Any]]]],
    ) -> None:
        """Register the rewritten synonyms activation did not carry, through
        /synonyms/add, which claims each key exactly as original creation did.
        """
        for src, target in mapping.items():
            items = [
                {"target_id": new_id, **syn}
                for new_id, syns in rewritten.get(src, {}).items()
                for syn in syns
            ]
            if items:
                await self._add_synonyms(target, items)

    @staticmethod
    def _rewrite_synonym_for_restore(
        syn: dict[str, Any],
        source: str,
        target: str,
        flat_id_map: dict[str, str],
        new_identity_hash: str | None,
    ) -> dict[str, Any] | None:
        """Rewrite one archived synonym for its re-minted owner in the target."""
        if not isinstance(syn, dict):
            return None
        key = syn.get("composite_key")
        entity_type = syn.get("entity_type")
        if not isinstance(key, dict) or not entity_type:
            return None
        new_key: dict[str, Any] = {}
        for k, v in key.items():
            if k == "ns" and v == source:
                new_key[k] = target
            elif k == "identity_hash" and new_identity_hash is not None:
                new_key[k] = new_identity_hash
            elif isinstance(v, str) and v in flat_id_map:
                new_key[k] = flat_id_map[v]
            else:
                new_key[k] = v
        # The scope fields are left out: a carried-over synonym belongs to
        # its own entry, and the Registry gives an omitted scope the entry's.
        # An archive from before scope was enforced can carry a foreign
        # scope; sending it through made the Registry refuse the synonym
        # after the target was already written and activated.
        return {"synonym_composite_key": new_key}

    async def _retired_entry_ids(self, namespace: str) -> list[str]:
        """The Registry entry IDs of the namespace's retired entities: documents
        and templates with no active version, inactive terminologies, inactive
        or deprecated terms."""
        ids: list[str] = []
        for entity_type, id_field in (("documents", "document_id"), ("templates", "template_id")):
            db_name, coll_name = COLLECTION_MAP[entity_type]
            async for row in self._mongo[db_name][coll_name].aggregate([
                {"$match": {"namespace": namespace}},
                {"$group": {
                    "_id": f"${id_field}",
                    "active": {"$max": {"$cond": [{"$eq": ["$status", "active"]}, 1, 0]}},
                }},
                {"$match": {"active": 0}},
            ], allowDiskUse=True):
                ids.append(row["_id"])
        for entity_type, id_field, statuses in (
            ("terminologies", "terminology_id", ["inactive"]),
            ("terms", "term_id", ["inactive", "deprecated"]),
        ):
            db_name, coll_name = COLLECTION_MAP[entity_type]
            async for row in self._mongo[db_name][coll_name].find(
                {"namespace": namespace, "status": {"$in": statuses}}, {id_field: 1},
            ):
                ids.append(row[id_field])
        return ids

    async def _release_retired_synonyms(self, namespace: str) -> None:
        """Release the synonyms of the entities the restored namespace holds
        retired, as their stores would have when retiring them.

        Rows arrive by direct writes, so no store saw a retirement. Archives
        taken before retirement released synonyms carry every synonym active,
        and the claim rebuild / synonym re-add claimed them: a retired entity
        would again block another identity with the same spellings. Idempotent
        — an entry with nothing left to release is unchanged. A failure is a
        warning: the data is committed, and each store's
        /maintenance/reconcile-synonym-lifecycle pass repairs it.
        """
        import httpx

        url = f"{self._registry_url}/api/registry/entries/deactivate"
        headers = {"X-API-Key": self._registry_api_key, "Content-Type": "application/json"}
        ids: list[str] = []
        released = 0
        failed: list[dict[str, Any]] = []
        try:
            ids = await self._retired_entry_ids(namespace)
            if not ids:
                return
            async with httpx.AsyncClient(timeout=120.0) as client:
                for start in range(0, len(ids), 500):
                    batch = ids[start:start + 500]
                    resp = await client.post(
                        url, json=[{"entry_id": i, "updated_by": "restore"} for i in batch],
                        headers=headers,
                    )
                    if resp.status_code != 200:
                        raise RestoreEngineError(f"{resp.status_code} — {resp.text}")
                    done, not_done = _release_outcome(resp.json().get("results", []))
                    released += done
                    failed += not_done
        except Exception as e:
            self._emit(
                "warning",
                f"[{namespace}] the synonyms of {len(ids) or 'the'} retired entities could "
                f"not be released ({e}); they still block other identities with the same "
                "keys until each store's /maintenance/reconcile-synonym-lifecycle runs",
            )
            return
        self._warn_unreleased(namespace, failed)
        if released:
            self._emit(
                "phase_synonyms",
                f"[{namespace}] released the synonyms of {released} retired entities",
            )

    def _warn_unreleased(self, namespace: str, failed: list[dict[str, Any]]) -> None:
        """Name the retired entities whose synonyms the Registry could not
        release (its per-item answers inside a 200). An entity with no
        Registry entry (not_found) has no synonyms to release and blocks
        nothing, so it is named apart, without the repair advice."""
        absent = [r for r in failed if r.get("status") == "not_found"]
        blocked = [r for r in failed if r.get("status") != "not_found"]
        if absent:
            self._emit(
                "warning",
                f"[{namespace}] {len(absent)} retired entities have no Registry entry "
                f"({_sample_ids(absent)}); there was nothing of theirs to release",
            )
        if blocked:
            self._emit(
                "warning",
                f"[{namespace}] the synonyms of {len(blocked)} retired entities could not be "
                f"released ({_sample_ids(blocked)}); they still block other identities with "
                "the same keys until each store's /maintenance/reconcile-synonym-lifecycle runs",
            )

    async def _add_synonyms(
        self, namespace: str, items: list[dict[str, Any]]
    ) -> None:
        """Register carried-over synonyms; /synonyms/add claims each key (CASE-792).

        The entries are already active (activation ran first), which /synonyms/add
        requires. Idempotent (already_exists) so a re-run converges; a genuine
        key collision fails loud rather than leaving an unresolvable synonym.
        """
        import httpx

        if not items:
            return
        self._emit(
            "phase_synonyms",
            f"[{namespace}] restoring {len(items)} synonym(s)",
        )
        url = f"{self._registry_url}/api/registry/synonyms/add"
        headers = {
            "X-API-Key": self._registry_api_key,
            "Content-Type": "application/json",
        }
        ok_statuses = {"added", "already_exists"}
        async with httpx.AsyncClient(timeout=120.0) as client:
            for start in range(0, len(items), 500):
                batch = items[start:start + 500]
                resp = await client.post(url, json=batch, headers=headers)
                if resp.status_code != 200:
                    raise RestoreEngineError(
                        f"Could not restore {len(batch)} synonym(s) in "
                        f"'{namespace}': {resp.status_code} — {resp.text}"
                    )
                failed = [
                    r for r in resp.json().get("results", [])
                    if r.get("status") not in ok_statuses
                ]
                if failed:
                    raise RestoreEngineError(
                        f"[{namespace}] {len(failed)} synonym(s) failed to "
                        f"restore (a carried synonym could not claim its key). "
                        f"First failures: {failed[:5]}"
                    )

    async def _refuse_bare_identity_synonyms(self, reader: Any, manifest: Any) -> None:
        """Refuse an archive that carries document identity synonyms in the
        old, bare form, before anything is written. Every restore mode.

        A document's identity values are registered as a synonym qualified
        by its template ({"@template": <template value>, <field>: <value>,
        …}). Archives taken before that carry them bare ({<field>: <value>,
        …}), which claims the spelling for every template in the namespace.
        The bare form has no use any more and is not brought forward: a
        restore that wrote it would put it back into an install. A synonym is
        bare when its key set is exactly its template's effective identity:
        its own identity_fields, else the nearest ancestor's along
        ``extends`` (wip_auth.template_identity.effective_identity_fields).
        Templates are read from the archive, and one it does not carry from
        this install's template-store, as the Registry's synonym doors read
        it: the restore must refuse up front whatever the Registry would
        refuse halfway through. A document whose template is found nowhere
        cannot be judged and is not counted.

        The Registry refuses such a synonym at every door that writes one
        (add, register, activate, merge); an archive can still carry one
        from before that, or from a source install whose template-store
        could not be read when it was written.
        """
        sources = self._archive_namespaces(reader, manifest)
        entries = [
            (src, entry) for src in sources
            for entry in reader.read_entities("registry_entries", namespace=src)
            if entry.get("entity_type") == "documents"
        ]
        rows = _archived_template_rows(reader, sources)
        await self._add_live_template_rows(rows, {
            tid for _src, entry in entries if (tid := _entry_template_id(entry))
        })
        identity = {tid: set(f) for tid in rows if (f := effective_identity_fields(tid, rows))}
        counts, examples = _bare_identity_synonyms(entries, identity)
        if counts:
            listed = ", ".join(f"{ns}: {n}" for ns, n in sorted(counts.items()))
            raise RestoreEngineError(
                "This archive carries document synonyms whose keys are exactly their "
                f"template's identity fields, without '@template' ({listed} document(s); "
                f"e.g. {'; '.join(examples[:3])}). That is the old bare form of identity "
                "synonyms, which is not restored: it claims the spelling for every "
                "template in the namespace. If the archive was taken before identity "
                "synonyms were qualified, restore it with an earlier WIP release, which "
                "re-qualifies them, then take a new backup there. If it was taken by "
                "this release, a caller added these synonyms: remove them, or give them "
                "a key that is not exactly the identity fields, on the source install, "
                "then take a new backup."
            )

    async def _add_live_template_rows(
        self, rows: dict[str, TemplateIdentityRow], template_ids: set[str],
    ) -> None:
        """Add to ``rows`` the templates, and the ancestors their identity
        walk needs, that the archive does not carry, read from this install's
        template-store level by level (the Registry's doors read the same).
        A template the read does not find is asked for once, not again on
        every level."""
        if self._mongo is None:
            return
        db_name, coll_name = COLLECTION_MAP["templates"]
        templates = self._mongo[db_name][coll_name]
        asked: set[str] = set()
        wanted = template_ids
        for _ in range(10):  # inheritance chains are shallow; a cycle stops here
            missing = sorted(wanted - rows.keys() - asked)
            if not missing:
                return
            asked.update(missing)
            async for row in templates.find(
                {"template_id": {"$in": missing}},
                {"template_id": 1, "identity_fields": 1, "extends": 1},
            ):
                rows.setdefault(row["template_id"], (row.get("identity_fields") or [], row.get("extends")))
            wanted = {parent for fields, parent in rows.values() if not fields and parent}

    def _check_derived_archive(
        self, raw_manifest: Any, *, allow_failed_verify: bool
    ) -> None:
        """Gate an archive that declares itself derived (``derived_from``).

        An archive transform verifies its own output and records the verdict
        in the newest hop of the chain. A ``fail`` verdict means the archive
        is known to be broken, so it is refused unless the request accepts it
        with ``allow_failed_verify``. Every other derived archive — ``pass``,
        ``warn``, an unknown verdict, a hop without one — is deliberately
        incomplete and gets a warning. Only the newest hop counts: it
        verified the bytes being restored. Runs before anything is written,
        dry runs included, in every restore mode.
        """
        raw = raw_manifest.get("derived_from") if isinstance(raw_manifest, dict) else None
        chain = _derived_chain(raw)
        if not chain:
            return
        newest = chain[-1]
        verify = newest.get("verify")
        verdict = verify.get("verdict") if isinstance(verify, dict) else None
        transform = newest.get("transform") or "an unnamed transform"
        if verdict == "fail":
            findings = verify.get("findings") if isinstance(verify, dict) else None
            counts = (
                ", ".join(f"{k}={v}" for k, v in findings.items())
                if isinstance(findings, dict) and findings
                else "no counts recorded"
            )
            produced_by = (
                f"'{transform}' (toolkit {newest['toolkit_version']})"
                if newest.get("toolkit_version")
                else f"'{transform}'"
            )
            if not allow_failed_verify:
                raise RestoreEngineError(
                    f"Archive failed its own verification: the {produced_by} "
                    f"transform that wrote it recorded verdict 'fail' "
                    f"({counts}). It is known to be broken and is not restored. "
                    "Inspect it with `wip-toolkit inspect`, or set "
                    "allow_failed_verify=true to restore it anyway."
                )
            self._accepted_failed_verify = True
            self._emit(
                "warning",
                f"Archive failed its own verification ({produced_by}, "
                f"verdict 'fail', {counts}) — restoring it anyway because "
                "allow_failed_verify=true.",
            )
            return
        self._emit(
            "warning",
            f"Archive declares itself DERIVED from a full backup (newest step: "
            f"'{transform}', verify verdict {verdict!r}) — its contents are "
            "deliberately incomplete; verify the restored namespace covers "
            "what you expect.",
        )

    async def _write_restore_provenance(
        self,
        archive_path: Any,
        manifest: Any,
        raw_manifest: Any,
        *,
        source: str,
        target: str,
        mode: str,
        merge: dict[str, Any] | None = None,
        referents: dict[str, Any] | None = None,
    ) -> None:
        """Record that this run restored ``source`` into ``target``.

        Every restore mode writes one, the id-preserving one included: the
        record is a row about the restore, not a change to any restored
        entity, so the exact-copy contract holds. The archive's own records
        for ``source`` are copied in first, marked inherited, so the target
        carries the whole history. A record the target already holds (a
        merge of a backup of itself) is not copied twice.

        A restore that wrote its data must not fail over its provenance: a
        failed write is a loud warning, not an error.
        """
        if self._archive_sha256 is None:
            self._archive_sha256 = await asyncio.to_thread(_file_sha256, archive_path)

        entry = next(
            (e for e in getattr(manifest, "namespaces", []) if e.prefix == source),
            None,
        )
        inherited = list(getattr(entry, "provenance", None) or [])
        exported = _recorded_export_time(manifest)
        record: dict[str, Any] = {
            "namespace": target,
            "restored_into": target,
            "restore_job_id": self._job_id,
            "mode": mode,
            "at": datetime.now(UTC),
            "actor": self._actor,
            "archive": {
                "sha256": self._archive_sha256,
                "format_version": getattr(manifest, "format_version", None),
                "tool_version": getattr(manifest, "tool_version", None),
            },
            "source": {
                "namespace": source,
                "host": getattr(manifest, "source_host", None) or None,
                "exported_at": exported.isoformat() if exported else None,
                "install": getattr(manifest, "source_install", None),
            },
            "derived_from": _derived_chain(
                raw_manifest.get("derived_from") if isinstance(raw_manifest, dict) else None
            ),
            "merge": merge,
            "referents": referents,
            "validation_job_id": None,
            "inherited": False,
        }
        # Present only when the restore overrode a failed verify verdict;
        # absent means it did not (the chain above carries the verdict).
        if self._accepted_failed_verify:
            record["accepted_failed_verify"] = True

        db_name, coll_name = PROVENANCE_COLLECTION
        collection = self._mongo[db_name][coll_name]
        try:
            held = {
                (row.get("restore_job_id"), row.get("restored_into"))
                async for row in collection.find(
                    {"namespace": target},
                    {"_id": 0, "restore_job_id": 1, "restored_into": 1},
                )
            }
            rows: list[dict[str, Any]] = []
            for old in inherited:
                row = {k: v for k, v in old.items() if k != "_id"}
                key = (row.get("restore_job_id"), row.get("restored_into"))
                if key in held:
                    continue
                held.add(key)
                row["namespace"] = target
                row.setdefault("restored_into", source)
                row["inherited"] = True
                # Archived as JSON, so the timestamp is an ISO string; store
                # it as a date like every live record, or ordering by `at`
                # would split the two types.
                if isinstance(row.get("at"), str):
                    with contextlib.suppress(ValueError):
                        row["at"] = datetime.fromisoformat(row["at"])
                rows.append(row)
            rows.append(record)
            await collection.insert_many(rows, ordered=True)
        except Exception as exc:
            logger.warning(
                "Restore provenance for %s not recorded", target, exc_info=True,
            )
            self._emit(
                "warning",
                f"[{target}] restore provenance could not be recorded ({exc}) — "
                "the data is restored, but this restore leaves no record",
            )
            return
        self._emit(
            "phase_namespace",
            f"[{target}] recorded restore provenance ({mode} from '{source}'"
            + (f", {len(rows) - 1} inherited record(s)" if len(rows) > 1 else "")
            + ")",
        )

    async def _record_provenance(
        self, namespace: str, source: str, manifest: Any
    ) -> None:
        """Note where a remapped namespace came from, on the namespace itself.

        Per-entity lineage was rejected: a synonym asserts that two ids denote
        the same entity, and a re-minted copy is a fork that diverges on the
        first write. Provenance belongs to the namespace, which is one line
        that cannot drift — and it travels forward, since a later backup
        captures the description into its own manifest.

        Written after the namespace upsert, which sets the description from
        the manifest and would otherwise overwrite it.
        """
        exported = _recorded_export_time(manifest)
        host = getattr(manifest, "source_host", None) or "unknown host"
        note = (
            f"Restored {datetime.now(UTC).date().isoformat()} from an archive "
            f"of '{source}' taken {exported or 'at an unrecorded time'} on {host}."
        )
        collection = self._mongo[_DB_REGISTRY]["namespaces"]
        live = await collection.find_one({"prefix": namespace})
        existing = (live or {}).get("description") or ""
        result = await collection.update_one(
            {"prefix": namespace},
            {"$set": {"description": f"{existing} {note}".strip()}},
        )
        if not getattr(result, "matched_count", 1):
            # The namespace upsert should have created this row. Losing the
            # provenance line is not worth failing a completed restore over,
            # but it should not vanish quietly either.
            self._emit(
                "warning",
                f"[{namespace}] could not record restore provenance — no "
                "namespace record to write it to",
            )
            return
        self._emit("phase_namespace", f"[{namespace}] {note}")

    async def run_merge(
        self,
        archive_path: Path,
        target_namespace: str,
        *,
        on_clash: str = "skip",
        older_versions: str = "retire",
        add_missing: bool = False,
        extend_terminologies: bool = False,
        skip_documents: bool = False,
        skip_files: bool = False,
        batch_size: int = 500,
        dry_run: bool = False,
        drop_unresolved_edges: bool = False,
        allow_failed_verify: bool = False,
        align_templates: bool = False,
        carry_retirements: bool = False,
        namespace_map: dict[str, str] | None = None,
    ) -> None:
        """Merge an archive into an existing, possibly non-empty namespace.

        Two passes. The first checks that the two sides' definitions —
        terminologies, terms and templates — are compatible by content, and
        produces the ID mapping that says which of them are the same thing
        under different IDs. Only then do documents move, against a schema both
        sides are known to agree on.

        Definitions are a precondition, not a policy: a mismatch refuses.
        ``add_missing`` and ``extend_terminologies`` are the two opt-ins that
        let the merge extend the target's definitions instead of refusing,
        and ``carry_retirements`` the one that lets it retire the target's
        active terms the archive retired. With all three off, a merge never
        changes the target's definitions — neither its schema nor a term's
        lifecycle: a term the archive retired stays active and is reported
        as kept.

        Documents get the policy: ``on_clash`` decides what happens where the
        target already holds an identity, and ``older_versions`` whether the
        target's versions under an appended one are retired (the default) or
        stay active.

        ``align_templates`` matches templates by value instead of by
        ``(value, version)``. Only the versions the arriving documents use are
        decided (with the versions those name); the rest are history, never
        judged. Each decided version maps onto the target version whose schema
        can take its documents, documents are re-pinned accordingly, and a
        document whose versions map nowhere is listed and left out
        (docs/design/merge-template-version-alignment.md).

        The merge writes each archived namespace back to itself, except where
        it is redirected: ``target_namespace`` sends a single-namespace
        archive's one namespace elsewhere, ``namespace_map`` gives every
        namespace of a multi-namespace archive its own target, so ``kb`` +
        ``library`` merge into ``kb2`` + ``library2`` in one job. A redirect
        rewrites the namespace on every arriving row, its composite keys, and
        every reference into a namespace this merge moves — a reference left
        naming ``library`` would point at a namespace this install does not
        have. The redirected namespaces' IDs must be free here, per pair
        (:meth:`_check_ids_are_free`).

        Both passes, and the reference check, run for every namespace in the
        archive before anything is written to any of them, so ``dry_run`` is
        exact rather than indicative: it fails on everything those checks
        would refuse in a real run. Reporting is not one of those checks: its
        tables are derived from the documents, so nothing about them stands
        between the definitions and the documents — they are verified after the
        documents instead. So the write runs in two steps across all
        namespaces: every namespace's definitions, then every namespace's
        documents, files and remaining entries. The refusals that remain are
        the preconditions, which run before anything is written. Any failure
        after the first write names what each target received
        (``details.written``), since nothing written is undone.
        """
        self._check_merge_policies(on_clash, older_versions)
        policy = {
            "on_clash": on_clash,
            "older_versions": older_versions,
            "add_missing": add_missing,
            "extend_terminologies": extend_terminologies,
            "align_templates": align_templates,
            "carry_retirements": carry_retirements,
        }

        with ArchiveReader(archive_path) as reader:
            manifest = reader.read_manifest()
            # Before anything else: a derived archive whose own verify failed
            # is refused here, dry runs included.
            raw_manifest = reader.read_manifest_raw()
            self._check_derived_archive(
                raw_manifest, allow_failed_verify=allow_failed_verify
            )
            await self._refuse_bare_identity_synonyms(reader, manifest)
            targets = self._resolve_targets(
                reader, manifest, target_namespace, allow_redirect=True,
                namespace_map=namespace_map,
            )
            # The namespaces this merge actually moves. Every arriving row is
            # rewritten through the whole mapping, not just its own pair's
            # half: a document in 'kb' referencing 'library' has to follow
            # 'library' to 'library2', or the merge lands a reference to a
            # namespace this install does not have.
            redirects = {src: tgt for src, tgt in targets if src != tgt}

            self._emit(
                "start",
                "Starting merge into "
                + ", ".join(
                    f"'{src}' → '{tgt}'" if src != tgt else f"'{src}'"
                    for src, tgt in targets
                ),
                percent=0,
            )

            # The empty-target precondition inverts: merge REQUIRES the
            # namespace to exist (creating it would be a plain restore), and
            # its reporting schema is expected to be there already.
            self._emit("phase_validate", "Checking target namespaces", percent=2)
            await self._refuse_document_ids_held_elsewhere(
                reader, targets, skip_documents=skip_documents, mode="Merge",
            )
            for _src, tgt in targets:
                await self._check_namespace_exists(tgt)
                await self._check_merge_reporting_precondition(tgt)
            self._name_unchecked_preconditions()

            entry_by_prefix = {e.prefix: e for e in manifest.namespaces}
            # Nothing is written yet: every namespace is planned and checked
            # first, so a refusal in a later namespace never follows a write
            # into an earlier one, and a dry run refuses exactly what the
            # real run refuses.
            staged = [
                await self._stage_merge(
                    reader, manifest, targets, src, tgt, entry_by_prefix.get(src),
                    policy=policy, skip_documents=skip_documents, skip_files=skip_files,
                    drop_unresolved_edges=drop_unresolved_edges, dry_run=dry_run,
                    redirects=redirects,
                )
                for src, tgt in targets
            ]
            await self._check_staged_references(staged)
            if not await self._commit_staged_merges(
                reader, staged, targets[0][1], archive_path, manifest, raw_manifest,
                policy=policy, batch_size=batch_size, skip_documents=skip_documents,
                skip_files=skip_files, dry_run=dry_run,
            ):
                return

        self.result["reporting_synced"] = list(self._reporting_synced)
        self._finish_reporting_verification(
            [tgt for _, tgt in targets], "reporting was not verified for this namespace"
        )
        self._emit("complete", "Merge complete", percent=100, details=self.result)

    def _check_merge_policies(self, on_clash: str, older_versions: str) -> None:
        if on_clash not in self.MERGE_CLASH_POLICIES:
            raise RestoreEngineError(
                f"Invalid on_clash '{on_clash}' — must be one of "
                f"{', '.join(self.MERGE_CLASH_POLICIES)}"
            )
        if older_versions not in self.MERGE_OLDER_VERSIONS:
            raise RestoreEngineError(
                f"Invalid older_versions '{older_versions}' — must be one of "
                f"{', '.join(self.MERGE_OLDER_VERSIONS)}"
            )

    async def _stage_merge(
        self,
        reader: ArchiveReader,
        manifest: Any,
        targets: list[tuple[str, str]],
        src: str,
        tgt: str,
        entry: Any,
        *,
        policy: dict[str, Any],
        skip_documents: bool,
        skip_files: bool,
        drop_unresolved_edges: bool,
        dry_run: bool,
        redirects: dict[str, str],
    ) -> _StagedMerge:
        """Plan the merge of one archived namespace into its target, writing
        nothing: both passes, the gates, and what its writes will need.

        ``redirects`` is every namespace this merge moves ({source: target},
        empty for a merge into itself); it is applied whole, so a reference
        into any moved namespace follows it to its target.
        """
        ns_config = entry.namespace_config if entry else manifest.namespace_config
        await self._report_namespace_config_drift(tgt, ns_config)

        archive_entities, doc_groups = await self._off_loop(
            self._build_merge_plan_inputs,
            reader, src, skip_documents=skip_documents,
            skip_files=skip_files,
        )
        doc_groups = await self._rescope_merge_inputs(
            archive_entities, doc_groups, src, tgt, redirects
        )

        # References to entities the archive does not carry (another
        # namespace's terminology, say) are mapped first: the
        # definitions pass compares a template's references by what
        # they name here, and these are some of them. They never
        # overlap with pass 1's mappings, which are archived entities.
        remapper = _AligningRemapper(namespace_map=dict(redirects))
        referents = await self._map_external_referents(
            reader, manifest, remapper, tgt
        )

        # ---- Pass 1: definitions -------------------------------
        definitions, planner = await self._plan_merge_definitions(
            archive_entities, tgt, remapper, policy=policy, dry_run=dry_run,
        )
        # Rows left out before the alignment are decided there: an edge
        # dropped for an endpoint this install lacks pins no version. Rows a
        # settling pass leaves out afterwards keep counting, which is what
        # reports the version that left them out as unplaced rather than
        # history — see _leave_out_unplaceable.
        dropped = _dropped_in(await self._report_unresolved_references(
            reader, [src], remapper, referents, tgt,
            drop_edges=drop_unresolved_edges,
        ), src)
        if dropped:
            doc_groups = _drop_merge_rows(archive_entities, doc_groups, dropped)
        alignment_report: dict[str, Any] | None = None
        left_out: set[str] = set()
        if definitions.alignment:
            doc_groups, alignment_report, left_out = await self._align_merge(
                definitions, planner, reader, manifest, targets, src, tgt,
                archive_entities, doc_groups, remapper,
                dry_run=dry_run, on_clash=policy["on_clash"],
                skip_documents=skip_documents, redirects=redirects, dropped=dropped,
            )

        # ---- Pass 2: everything else ---------------------------
        built, rewritten, chain_transform, doc_groups, rehash = await self._plan_merge_entities(
            reader, manifest, targets, src, tgt, archive_entities, doc_groups, remapper,
            redirects=redirects,
        )
        self._record_merge_plan(
            src, tgt, built, rewritten, definitions, referents, rehash, alignment_report,
            on_clash=policy["on_clash"], dry_run=dry_run,
        )
        self._enforce_merge_gates(tgt, built)

        streamed, wanted = await self._merge_wanted_ids(
            reader, src, built, doc_groups, chain_transform, on_clash=policy["on_clash"],
        )
        return _StagedMerge(
            src=src, tgt=tgt, definitions=definitions, remapper=remapper,
            built=built, doc_groups=doc_groups, streamed=streamed,
            arriving=_merge_arriving(definitions, built), wanted=wanted,
            left_out=left_out, dropped=dropped,
        )

    async def _rescope_merge_inputs(
        self,
        archive_entities: dict[str, list[dict[str, Any]]],
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        src: str,
        tgt: str,
        redirects: dict[str, str],
    ) -> dict[str, list[dict[str, Any]]] | None:
        """Redirected merge: the IDs must be free here, and every entity has
        to be moved to the target namespace before it is matched — the keys
        it matches on embed the namespace. Rewrites ``archive_entities`` in
        place and returns the re-scoped held document groups.

        The rewrite takes the WHOLE mapping, not this pair's half: rows
        arriving from a namespace this merge leaves alone still reference the
        ones that move, and a reference naming a namespace this merge retires
        would land dangling. Nothing moves when ``redirects`` is empty, which
        is an ordinary merge into itself.
        """
        if not redirects:
            return doc_groups
        if src != tgt:
            await self._check_ids_are_free(
                archive_entities.get("registry_entries") or [], src, tgt
            )
        for entity_type, entities in archive_entities.items():
            archive_entities[entity_type] = [
                self._rewrite_namespace(entity_type, entity, redirects)
                for entity in entities
            ]
        if doc_groups is not None:
            doc_groups = {
                doc_id: [
                    self._rewrite_namespace("documents", row, redirects)
                    for row in rows
                ]
                for doc_id, rows in doc_groups.items()
            }
        self._emit(
            "phase_merge_plan",
            f"[{tgt}] merging from namespace '{src}' — entities "
            "and composite keys re-scoped to the target, references into "
            + ", ".join(f"'{s}'" for s in sorted(redirects))
            + " following their namespaces",
        )
        return doc_groups

    async def _plan_merge_definitions(
        self,
        archive_entities: dict[str, list[dict[str, Any]]],
        tgt: str,
        remapper: _AligningRemapper,
        *,
        policy: dict[str, Any],
        dry_run: bool,
    ) -> tuple[DefinitionsPlan, DefinitionsPlanner]:
        """Pass 1: compare the definitions, refuse a mismatch, and give the
        remapper the mapping that lets pass 2 point the incoming data at the
        definitions that survived.

        Aligned templates are matched by value only: their versions are
        settled by the returned planner once the documents that arrive are
        known (_align_merge)."""
        planner = DefinitionsPlanner(
            self._mongo, COLLECTION_MAP,
            add_missing=policy["add_missing"],
            extend_terminologies=policy["extend_terminologies"],
            align_templates=policy["align_templates"],
            defer_alignment=True,
            carry_retirements=policy["carry_retirements"],
        )
        definitions = await planner.plan(archive_entities, tgt, external=remapper)
        self._emit_definitions_plan(tgt, definitions, dry_run=dry_run)
        self._enforce_definitions_gate(tgt, definitions)

        # The mapping pass 1 produced is what lets pass 2 point the
        # incoming data at the definitions that survived.
        for old_id, new_id in definitions.mapping["terminologies"].items():
            remapper.add_terminology_mapping(old_id, new_id)
        for old_id, new_id in definitions.mapping["terms"].items():
            remapper.add_term_mapping(old_id, new_id)
        for old_id, new_id in definitions.mapping["templates"].items():
            remapper.add_template_mapping(old_id, new_id)
        return definitions, planner

    async def _align_merge(
        self,
        definitions: DefinitionsPlan,
        planner: DefinitionsPlanner,
        reader: ArchiveReader,
        manifest: Any,
        targets: list[tuple[str, str]],
        src: str,
        tgt: str,
        archive_entities: dict[str, list[dict[str, Any]]],
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        remapper: _AligningRemapper,
        *,
        dry_run: bool,
        on_clash: str = "overwrite",
        skip_documents: bool = False,
        redirects: dict[str, str],
        dropped: set[str] | None = None,
    ) -> tuple[dict[str, list[dict[str, Any]]] | None, dict[str, Any], set[str]]:
        """Settle the template alignment: decide the versions the arriving
        documents use, re-pin the documents onto the target versions, and
        leave out the documents whose versions map nowhere. Returns the held
        document groups, the alignment report and the ids of the documents
        left out.

        The versions decided are the ones arriving documents pin, and the
        versions those name; every other archived version is history, never
        judged. Only rows the merge will write count — except the rows of a
        document a settling pass leaves out, which keep counting as they did in
        the pass that left the document out: that is what reports the version
        which left it out as ``unplaced`` instead of ``history``. A document
        the target already holds writes nothing under ``on_clash=skip``, nor
        when its copy is identical, nor under ``newer`` when the archive's copy
        is not the newer one: its rows pin nothing and it is never left out,
        the target keeps its own copy. Under ``overwrite`` or ``newer`` a clash
        the
        archive wins writes only its head row — appended on top of the
        target's head on a ``versioned: true`` template, replacing its single
        row in place on a ``versioned: false`` one — so only that row pins a
        version. Which documents the target holds is what pass 2 finds, files
        and documents matched to a fixed point (_held_documents), so an
        identity fed by another archived document or a file is compared by the
        id it has on the target. ``dropped`` are documents the merge leaves
        out before this (edges to an endpoint this install lacks): they write
        nothing and count nowhere. With ``skip_documents`` no document arrives:
        every version is history.

        Leaving a document out moves it out of the target's held set as well,
        so the settling runs to a fixed point (_leave_out_unplaceable)."""
        dropped = dropped or set()
        if skip_documents:
            doc_groups = {}
        tallied = (
            definitions.aligned, len(definitions.target_wins), len(definitions.incompatibilities),
        )
        doc_groups, left_out, report = await self._leave_out_unplaceable(
            definitions, planner, reader, manifest, targets, src, tgt,
            archive_entities, doc_groups, remapper, redirects,
            on_clash=on_clash, dropped=dropped, tallied=tallied,
        )
        phase = "phase_dry_run" if dry_run else "phase_definitions"
        if definitions.aligned:
            self._emit(
                phase,
                f"[{tgt}] templates: {definitions.aligned} version(s) aligned onto "
                "a target version",
            )
        self._emit_kept(tgt, definitions.target_wins[tallied[1]:], phase)
        report = _report_left_out(report, left_out)
        self._emit_alignment(tgt, report, dry_run=dry_run)
        self._enforce_definitions_gate(tgt, definitions, alignment_report=report)
        remapper.version_map = {
            (archive_id, version): target_version
            for archive_id, alignment in definitions.alignment.items()
            for version, target_version in alignment.version_map().items()
        }
        return doc_groups, report, set(left_out)

    async def _leave_out_unplaceable(
        self,
        definitions: DefinitionsPlan,
        planner: DefinitionsPlanner,
        reader: ArchiveReader,
        manifest: Any,
        targets: list[tuple[str, str]],
        src: str,
        tgt: str,
        archive_entities: dict[str, list[dict[str, Any]]],
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        remapper: _AligningRemapper,
        redirects: dict[str, str],
        *,
        on_clash: str,
        dropped: set[str],
        tallied: tuple[int, int, int],
    ) -> tuple[dict[str, list[dict[str, Any]]] | None, dict[str, dict[str, Any]], dict[str, Any]]:
        """Settle the versions, and take back the rows that no target version
        can take, until a settling pass leaves nothing new out.

        A document identified through another archived document is matched only
        while that other document arrives. So a pass that leaves a document out
        unholds the document identified through it, which then pins a version
        the first pass never counted. Each pass hands the held probe the rows
        still arriving — a pass takes the rows it left out of the next probe's
        input — so the probe never re-plans a document already left out, and
        the last pass sees exactly the rows pass 2 gets. Only rows leave, none
        return, so the passes end.

        Nothing carries over from one pass to the next but the rows: each
        pass's identity map is its own, and a document left out stays out.
        A later pass can map the version that left it out (a version's check
        loosens once a version it references comes into scope); the document
        still stays out, and the left-out list, the union of every pass, is
        not checked again against the last pass's report.

        A document the target holds keeps the identity it holds it under even
        when its own row stays out: the target still has that copy, and a
        reference naming the archived document resolves to it rather than
        making the referencing document a second copy.

        Returns the rows pass 2 gets, and every document left out with the
        version it named and why that version has no place, and the report of
        the last pass, with its search_truncated set when any pass's search
        stopped early."""
        # The rows the versions are judged on: what arrives, less what a clash
        # policy holds back. A document a pass leaves out keeps counting here —
        # some row of it is the row no target version would take, which is why
        # it stayed out — while pass 2 receives the rows without it.
        arriving = doc_groups
        judged_head_only: set[str] = set()
        left_out: dict[str, dict[str, Any]] = {}
        truncated = False
        while True:
            held, head_only, mapped = await self._held_documents(
                reader, manifest, targets, src, tgt, archive_entities, doc_groups,
                remapper, redirects, on_clash=on_clash,
            )
            judged_head_only |= head_only
            unplaced, report = await self._settle_versions(
                definitions, planner, reader, src, arriving, held,
                head_only | (judged_head_only & left_out.keys()), dropped,
                rewound=bool(left_out), tallied=tallied,
            )
            truncated = truncated or report["search_truncated"]
            new = set(unplaced) - left_out.keys()
            if not new:
                break
            for doc_id in new:
                target_id = mapped.get(doc_id)
                if target_id is not None:
                    remapper.add_document_mapping(doc_id, target_id)
            left_out.update({doc_id: unplaced[doc_id] for doc_id in new})
            doc_groups = _drop_merge_rows(archive_entities, doc_groups, new)
        report["search_truncated"] = truncated
        return doc_groups, left_out, report

    async def _settle_versions(
        self,
        definitions: DefinitionsPlan,
        planner: DefinitionsPlanner,
        reader: ArchiveReader,
        src: str,
        arriving: dict[str, list[dict[str, Any]]] | None,
        held: set[str],
        head_only: set[str],
        dropped: set[str],
        *,
        rewound: bool,
        tallied: tuple[int, int, int],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        """One settling pass: the versions the arriving rows pin, decided
        against the target, and the documents among those rows whose pin has
        no place.

        ``rewound`` is a repeat pass: it re-decides every version the first
        pass decided along with the new ones, so it starts from the tallies
        this plan had before any settling, and the plan ends holding exactly
        what this pass found."""
        pinned = await self._off_loop(
            _pinned_versions, definitions.alignment, reader, src, arriving, held,
            head_only, dropped,
        )
        if rewound:
            _rewind_alignment(definitions, tallied)
        planner.settle_alignment(definitions, pinned)
        unplaced, report = await self._off_loop(
            self._settle_alignment,
            definitions.alignment, reader, src, arriving, held, head_only, dropped,
        )
        # A search that stopped early placed what it had found by then: a
        # version it left unplaced may have had a place it did not reach.
        report["search_truncated"] = definitions.alignment_search_truncated
        return unplaced, report

    async def _held_documents(
        self,
        reader: ArchiveReader,
        manifest: Any,
        targets: list[tuple[str, str]],
        src: str,
        tgt: str,
        archive_entities: dict[str, list[dict[str, Any]]],
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        remapper: _AligningRemapper,
        redirects: dict[str, str],
        *,
        on_clash: str,
    ) -> tuple[set[str], set[str], dict[str, str]]:
        """The archived documents the target already holds, as pass 2 finds
        them, split by what the merge writes for each: (held, head_only), with
        the id each archived document the target holds it under.

        Files, then documents, are planned against the target until no new
        mapping appears, on copies, so nothing here reaches the real pass 2.
        A document identity can hash another archived document's id or a
        file's, which only pass 2's matching turns into the id the target
        holds; matched before that, such a document is missed. The target
        holds a document the planner finds as a clash: the same document_id,
        or the same identity on the aligned target template.

        ``held`` write nothing: every clash under ``skip``, and under
        ``overwrite`` / ``newer`` the ones the archive does not win
        (_archive_wins: an identical copy, or under ``newer`` a copy that is
        not strictly newer). ``head_only`` are the clashes the archive wins:
        only their head row is written, appended as a new version on a
        ``versioned: true`` template and replaced in place on a
        ``versioned: false`` one. The mapping covers every clash under
        another id — the id the target's copy survives under, which is what a
        reference to the archived document has to name."""
        probe_entities = {
            entity_type: archive_entities[entity_type]
            for entity_type in ("files", "documents")
            if archive_entities.get(entity_type) is not None
        }
        if not probe_entities.get("documents"):
            return set(), set(), {}
        archived_ids = {
            str(row.get("document_id")) for row in probe_entities["documents"]
        }
        probe_remapper = copy.deepcopy(remapper)
        built, _rewritten, _transform, probe_groups, _rehash = await self._plan_merge_entities(
            reader, manifest, targets, src, tgt, probe_entities, doc_groups,
            probe_remapper, redirects=redirects,
        )
        plan = built.get("documents")
        if plan is None or not plan.clashes:
            return set(), set(), {}
        archive_id_of = _archived_clash_ids(plan, archived_ids)
        held_map = _clash_identity_map(plan, archived_ids)
        if on_clash == "skip":
            return set(archive_id_of.values()), set(), held_map
        heads = await self._off_loop(
            _archived_heads, reader, src, probe_groups, probe_remapper,
            set(archive_id_of.values()),
        )
        db_name, coll_name = COLLECTION_MAP["documents"]
        full_heads = await self._full_target_heads(
            self._mongo[db_name][coll_name], tgt, plan.clashes,
        )
        held, head_only = self._split_by_policy(
            plan.clashes, archive_id_of, heads, full_heads, on_clash,
        )
        return held, head_only, held_map

    def _split_by_policy(
        self,
        clashes: list[Any],
        archive_id_of: dict[int, str],
        heads: dict[str, dict[str, Any]],
        full_heads: dict[tuple[Any, int], dict[str, Any]],
        on_clash: str,
    ) -> tuple[set[str], set[str]]:
        """(held, head_only) by the rule the overwrite itself applies
        (_archive_wins), so the alignment counts the rows that pass writes."""
        held: set[str] = set()
        head_only: set[str] = set()
        for index, clash in enumerate(clashes):
            archive_id = archive_id_of.get(index)
            if archive_id is None:
                continue
            target_head = max(clash.targets, key=lambda r: r.get("version", 1))
            full_head = full_heads.get(
                (target_head.get("document_id"), target_head.get("version", 1))
            )
            latest = heads.get(archive_id, clash.entity)
            wins = self._archive_wins(latest, target_head, full_head, on_clash, _OverwriteTally())
            (head_only if wins else held).add(archive_id)
        return held, head_only

    async def _plan_merge_entities(
        self,
        reader: ArchiveReader,
        manifest: Any,
        targets: list[tuple[str, str]],
        src: str,
        tgt: str,
        archive_entities: dict[str, list[dict[str, Any]]],
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        remapper: _AligningRemapper,
        *,
        redirects: dict[str, str],
    ) -> tuple[dict[str, EntityPlan], int, Any, Any, _IdentityRehash]:
        """Pass 2: plan every non-definition type against the target.

        Returns the plans by type, how many entities had references
        rewritten, the chain transform streamed documents are written
        through (None when they are held), the held document groups, and the
        identity rehash.
        """
        planner = MergePlanner(self._mongo, COLLECTION_MAP)
        built: dict[str, EntityPlan] = {}
        rewritten = 0
        # Streamed documents are rewritten as they are read again,
        # with the remapper as it stands once documents are planned —
        # by then it holds every file and document mapping, because
        # files are planned first and documents until no new mapping
        # appears (see _MERGE_PLAN_ORDER).
        chain_transform: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None
        # Documents whose rewritten references change their identity
        # are rehashed before they are planned: the planner matches on
        # (template_id, identity_hash), and a stale hash would miss
        # the target's copy of the same document.
        rehash = _IdentityRehash(
            reader, [s for s, _t in targets],
            await self._external_template_definitions(
                reader, manifest, remapper,
                _archived_template_ids(reader, [s for s, _t in targets]),
            ),
        )
        archived_doc_groups = doc_groups
        for entity_type in _MERGE_PLAN_ORDER:
            raw_entities = archive_entities.get(entity_type)
            if entity_type in DEFINITION_TYPES or raw_entities is None:
                continue
            rounds = 0
            seen = {_document_map_state(remapper)}
            while True:
                entities, changed = self._rewrite_entities(
                    entity_type, raw_entities, remapper
                )
                entities, doc_groups, chain_transform = await self._rehash_merge_round(
                    entity_type, reader, src, redirects, raw_entities, entities,
                    archived_doc_groups, remapper, rehash, doc_groups, chain_transform,
                )
                plan = await planner.plan(entity_type, entities, tgt)
                # A document the target holds under another ID is
                # still a collision for policy, but the ID it survives
                # under has to reach everything referencing it — other
                # documents included, whose identity may hash that very
                # reference. So documents are planned again, from the
                # archived rows, until a round learns no mapping. A round
                # follows one step of a chain of documents identified
                # through one another, so a chain of n documents settles in
                # n rounds. A round is decided by the mappings it starts
                # from, so mappings that return to a state an earlier round
                # started from would repeat forever: that is refused at
                # once, after as many rounds as the cycle is long, rather
                # than run on. The rounds also stop at one more than the
                # archived documents, which no chain needs. Each round
                # re-reads the streamed documents once.
                if not self._learn_document_mappings(entity_type, plan, remapper):
                    break
                rounds += 1
                state = _document_map_state(remapper)
                cycled = state in seen
                seen.add(state)
                if cycled or rounds > len(raw_entities):
                    raise RestoreEngineError(
                        f"Merge into '{tgt}' refused — identifying the "
                        "archived documents on the target did not settle: "
                        f"after {rounds} rounds, documents still map to "
                        "different target documents from one round to the "
                        "next. Nothing was written."
                    )
            rewritten += changed
            archive_entities[entity_type] = entities
            built[entity_type] = plan
            self._record_plan_mappings(entity_type, plan, remapper)
        return built, rewritten, chain_transform, doc_groups, rehash

    async def _rehash_merge_round(
        self,
        entity_type: str,
        reader: ArchiveReader,
        src: str,
        redirects: dict[str, str],
        raw_entities: list[dict[str, Any]],
        entities: list[dict[str, Any]],
        archived_doc_groups: dict[str, list[dict[str, Any]]] | None,
        remapper: _AligningRemapper,
        rehash: _IdentityRehash,
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        chain_transform: Any,
    ) -> tuple[list[dict[str, Any]], Any, Any]:
        """The identity rehash of one planning round: documents get their
        new hashes, registry entries the keys that follow them, other types
        pass through. Returns (entities, doc_groups, chain_transform)."""
        if entity_type == "documents":
            return await self._rewrite_merge_documents(
                reader, src, redirects, raw_entities, entities, archived_doc_groups,
                remapper, rehash, doc_groups, chain_transform,
            )
        if entity_type == "registry_entries":
            entities = [rehash.rekey(entry) for entry in entities]
        return entities, doc_groups, chain_transform

    async def _rewrite_merge_documents(
        self,
        reader: ArchiveReader,
        src: str,
        redirects: dict[str, str],
        raw_entities: list[dict[str, Any]],
        entities: list[dict[str, Any]],
        archived_doc_groups: dict[str, list[dict[str, Any]]] | None,
        remapper: _AligningRemapper,
        rehash: _IdentityRehash,
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        chain_transform: Any,
    ) -> tuple[list[dict[str, Any]], Any, Any]:
        """One planning round's documents: held ones are rehashed and
        regrouped; streamed ones get the chain transform their writes go
        through, and their compact heads take the hashes the rewritten
        chains produce. Returns (entities, doc_groups, chain_transform)."""
        if archived_doc_groups is not None:
            entities = [
                rehash.rehash(archived, row)
                for archived, row in zip(raw_entities, entities, strict=True)
            ]
            doc_groups = self._regroup_documents(
                archived_doc_groups, remapper, rehash
            )
            return entities, doc_groups, chain_transform
        chain_transform = self._chain_transform(
            copy.deepcopy(remapper), redirects, rehash
        )
        if remapper.total_mappings:
            # Compact heads carry no references: one
            # pass over the rewritten chains finds the
            # new hashes, which the heads then take.
            await self._off_loop(
                _drain, transformed_chains(reader, src, chain_transform)
            )
            # The drain read every archived chain, the ones this merge drops
            # included: only the documents it keeps count as rehashed.
            kept = {str(head.get("document_id")) for head in entities}
            for document_id in set(rehash.new_hash) - kept:
                del rehash.new_hash[document_id]
            entities = [
                {**head, "identity_hash": rehash.new_hash[str(head.get("document_id"))]}
                if str(head.get("document_id")) in rehash.new_hash else head
                for head in entities
            ]
        return entities, doc_groups, chain_transform

    @staticmethod
    def _learn_document_mappings(
        entity_type: str, plan: EntityPlan, remapper: _AligningRemapper,
    ) -> bool:
        """Whether a documents round found mappings the remapper did not
        hold yet (and so must be planned again); it learns them. False for
        every other type."""
        if entity_type != "documents":
            return False
        new = {
            old_id: new_id for old_id, new_id in plan.mapping.items()
            if remapper.document_map.get(old_id) != new_id
        }
        for old_id, new_id in new.items():
            remapper.add_document_mapping(old_id, new_id)
        return bool(new)

    @staticmethod
    def _record_plan_mappings(
        entity_type: str, plan: EntityPlan, remapper: _AligningRemapper,
    ) -> None:
        """The ids a planned document or file survives under, for what
        references it."""
        for old_id, new_id in plan.mapping.items():
            if entity_type == "documents":
                remapper.add_document_mapping(old_id, new_id)
            elif entity_type == "files":
                remapper.add_file_mapping(old_id, new_id)

    def _record_merge_plan(
        self,
        src: str,
        tgt: str,
        built: dict[str, EntityPlan],
        rewritten: int,
        definitions: Any,
        referents: Any,
        rehash: _IdentityRehash,
        alignment_report: dict[str, Any] | None,
        *,
        on_clash: str,
        dry_run: bool,
    ) -> None:
        """Report one namespace's plan, and record it on the job result."""
        if rewritten:
            self._emit(
                "phase_merge_plan",
                f"[{tgt}] {rewritten} incoming entit(ies) had references "
                f"rewritten onto the target's definitions",
            )
        self._emit_merge_plan(tgt, built, on_clash=on_clash, dry_run=dry_run)
        self.result.setdefault("mode", "merge")
        self.result["dry_run"] = dry_run
        # The count is in this namespace's report below; the warning is the job's.
        self._report_unrehashable(f"{src} → {tgt}", rehash.unrehashable, {})
        self.result.setdefault("namespaces", {})[tgt] = {
            # Record where this data came from, so a redirected merge
            # (src != tgt) is legible on the job record — parity with the
            # remap result, which already carries source/target. For a
            # same-namespace merge source_namespace == tgt.
            "source_namespace": src,
            "referents": referents,
            "rehashed_documents": len(rehash.new_hash),
            **({"unrehashable_documents": rehash.unrehashable} if rehash.unrehashable else {}),
            "definitions": definitions.summary(),
            "incompatibilities": len(definitions.incompatibilities),
            "target_wins": len(definitions.target_wins),
            "retirements_not_carried": len(definitions.retirements_not_carried),
            **({"template_alignment": alignment_report} if alignment_report else {}),
            "entities": {
                entity_type: plan.summary()
                for entity_type, plan in built.items()
                if any(plan.summary().values())
            },
        }

    async def _merge_wanted_ids(
        self,
        reader: ArchiveReader,
        src: str,
        built: dict[str, EntityPlan],
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        chain_transform: Any,
        *,
        on_clash: str,
    ) -> tuple[_StreamedDocuments | None, dict[str, Any]]:
        """The ids the documents this merge writes reference, and for
        streamed documents the stream they are written from."""
        documents_plan = built.get("documents")
        if documents_plan is not None and doc_groups is None:
            assert chain_transform is not None
            streamed = _StreamedDocuments(
                reader, src, chain_transform, documents_plan,
                overwrite=on_clash != "skip",
            )
            return streamed, await self._off_loop(streamed.referenced_ids, self._referenced_ids)
        rows_to_write: list[dict[str, Any]] = []
        if documents_plan is not None and doc_groups is not None:
            for head in documents_plan.to_insert:
                rows_to_write.extend(
                    doc_groups.get(head.get("document_id", ""), [head])
                )
            if on_clash != "skip":
                rows_to_write.extend(
                    clash.entity for clash in documents_plan.differing_clashes
                )
        return None, (self._referenced_ids(rows_to_write) if rows_to_write else {})

    async def _check_staged_references(self, staged: list[_StagedMerge]) -> None:
        """References between the archive's namespaces resolve against what
        the whole merge supplies, not only what its own namespace does: a
        document in one namespace may point at one arriving in another."""
        arriving_anywhere: dict[str, set[str]] = {}
        for stage in staged:
            for entity_type, ids in stage.arriving.items():
                arriving_anywhere.setdefault(entity_type, set()).update(ids)
        left_out = {doc_id for stage in staged for doc_id in stage.left_out}
        dropped = {doc_id for stage in staged for doc_id in stage.dropped}
        for stage in staged:
            if stage.wanted:
                await self._check_merge_wanted(
                    stage.tgt, stage.wanted, arriving_anywhere,
                    left_out=left_out, dropped=dropped,
                )

    async def _upload_merge_blobs(
        self, reader: ArchiveReader, staged: list[_StagedMerge], namespace: str,
        *, dry_run: bool = False,
    ) -> None:
        """Bytes before the records that need them: only for files the merge
        inserts (a file the target already has keeps its bytes), and all of
        them before any namespace is written, so a write that fails never
        leaves a file record without its bytes. A dry run only checks the
        keys they would go under, refusing what the real run refuses."""
        if not self._storage:
            return
        inserting = {
            f["file_id"]
            for stage in staged
            for f in stage.built.get("files", EntityPlan(entity_type="files")).to_insert
            if f.get("file_id")
        }
        if not inserting:
            return
        if dry_run:
            carried = sorted(inserting & set(reader.list_blobs()))
            present = await self._blob_keys_holding_archive_bytes(reader, {f: f for f in carried})
            await self._dry_run_blob_report(reader, only=inserting, present=present)
            return
        await self._restore_blobs(reader, namespace, only=inserting)

    async def _commit_staged_merges(
        self,
        reader: Any,
        staged: list[_StagedMerge],
        first_target: str,
        archive_path: Path,
        manifest: Any,
        raw_manifest: Any,
        *,
        policy: dict[str, Any],
        batch_size: int,
        skip_documents: bool,
        skip_files: bool,
        dry_run: bool,
    ) -> bool:
        """What a merge does once every namespace is staged and checked, in
        the restore's order: the Registry accounts for every entry id the
        merge inserts, then the file bytes go up, then the records are
        written. A Registry that cannot answer therefore stops the merge
        with nothing written, bytes included (_advance_registry_counters). A
        dry run asks the Registry nothing, checks the file keys as the real
        run does, uploads nothing and reports its plan. Returns False for a
        dry run (complete already emitted), True once the merge is written."""
        if not dry_run:
            await self._advance_registry_counters(_staged_entry_ids(staged))
        if not skip_files:
            await self._upload_merge_blobs(reader, staged, first_target, dry_run=dry_run)
        if dry_run:
            self._emit(
                "complete",
                "Merge dry run complete — plan computed, no changes made",
                percent=100,
                details=self.result,
            )
            return False
        await self._write_staged_merges(
            staged, archive_path, manifest, raw_manifest,
            policy=policy, batch_size=batch_size, skip_documents=skip_documents,
        )
        return True

    async def _write_staged_merges(
        self,
        staged: list[_StagedMerge],
        archive_path: Path,
        manifest: Any,
        raw_manifest: Any,
        *,
        policy: dict[str, Any],
        batch_size: int,
        skip_documents: bool,
    ) -> None:
        """Write every planned namespace in two steps across all of them:
        definitions first, then the documents and what is left. A failure
        anywhere in these writes is answered by ``_partial_merge_error``:
        the merge did not complete, and the namespace being written holds an
        undefined state, because whether rows landed is unknown. What each
        target is known to have received is kept in ``self.result["written"]``
        and rides that failure: each step is recorded by the rows that land
        in it (_record_rows_landed), so a later batch or update of the step
        failing still reports it, and a step that changed no row is not
        recorded. The Registry has accounted for the entry ids already
        (_commit_staged_merges)."""
        written: dict[str, list[str]] = {stage.tgt: [] for stage in staged}
        self.result["written"] = written
        try:
            for stage in staged:
                self._landed_step = (written[stage.tgt], "definitions")
                try:
                    await self._apply_definitions(
                        stage.tgt, stage.definitions, stage.remapper, batch_size,
                    )
                    await self._apply_merge_definitions(stage.tgt, stage.built, batch_size)
                finally:
                    self._landed_step = None
            for stage in staged:
                await self._apply_staged_merge(
                    stage, archive_path, manifest, raw_manifest, written[stage.tgt],
                    policy=policy, batch_size=batch_size, skip_documents=skip_documents,
                )
        except Exception as exc:
            raise _partial_merge_error(exc, written) from exc

    async def _apply_staged_merge(
        self,
        stage: _StagedMerge,
        archive_path: Path,
        manifest: Any,
        raw_manifest: Any,
        written: list[str],
        *,
        policy: dict[str, Any],
        batch_size: int,
        skip_documents: bool,
    ) -> None:
        """Write one planned namespace's documents, files and remaining
        entries (its definitions are written already), then the steps that
        follow them. ``written`` is the target's list in the result, installed
        for the duration of the write: the rows that land in ``_apply_merge``
        record "documents" there (_record_rows_landed), so a later batch of
        the step failing, like a failure in the steps below, still reports them
        as written — and a step that lands no row records nothing."""
        src, tgt, built = stage.src, stage.tgt, stage.built
        self._landed_step = (written, "documents")
        try:
            await self._apply_merge(
                tgt, built, stage.doc_groups or {},
                on_clash=policy["on_clash"], older_versions=policy["older_versions"],
                batch_size=batch_size, streamed=stage.streamed,
            )
        finally:
            self._landed_step = None
        await self._release_retired_synonyms(tgt)
        await self._reporting_phase_verify(tgt, skip_documents=skip_documents)
        # A merge adds to a namespace that already holds data, so its
        # record says what arrived and under which policy, not that
        # the namespace came from the archive. The plan summary is
        # what was planned per entity type. Documents the target already
        # holds are counted as `not_compared` (the plan does not read their
        # content), and under on_clash the documents actually written are
        # a subset of that count.
        planned = self.result["namespaces"][tgt]
        await self._write_restore_provenance(
            archive_path, manifest, raw_manifest,
            source=src, target=tgt, mode="merge",
            referents=planned.get("referents"),
            merge={
                **policy,
                "definitions": planned.get("definitions"),
                **({"template_alignment": planned["template_alignment"]}
                   if planned.get("template_alignment") else {}),
                "entities": planned.get("entities"),
            },
        )

    def _record_rows_landed(self, rows: int) -> None:
        """Record the merge step that is writing on the target's written list,
        once ``rows`` of its rows have landed. ``_write_staged_merges`` installs
        that list with "definitions" around the two definition calls, and
        ``_apply_staged_merge`` with "documents" around ``_apply_merge``. The
        writes in them call this with what they got in: ``_insert_batch`` for a
        batch it inserted (all of it, or the rows of one that failed partway),
        the term-name, retirement and term-count updates for a row they
        changed, ``_overwrite_documents`` for a row it replaced, and
        ``_partial_overwrite_error`` for the rows a failed batch did write.
        Outside a step there is no target to record, and a step that changed
        no row is not recorded at all."""
        if not rows or self._landed_step is None:
            return
        written, step = self._landed_step
        if step not in written:
            written.append(step)

    def _build_merge_plan_inputs(
        self,
        reader: ArchiveReader,
        src: str,
        *,
        skip_documents: bool,
        skip_files: bool,
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]] | None]:
        """Read the archive's entities for one namespace, ready for planning.

        Documents are planned at the *logical* level: an archived document is
        a chain of version rows, and it is the chain that clashes with the
        target's chain, not each row separately. The head row represents the
        group during planning.

        Documents dominate an archive's size, so they are not held: planning
        gets a compact head per document (`document_chains.compact_heads`),
        and the chains are streamed again where they are checked and written.
        The returned ``doc_groups`` is then None. An archive whose documents
        are not sorted by document_id (exported before the backup sorted
        them) cannot be streamed that way; for it the full chains are read
        into ``doc_groups`` as before, with a warning.
        """
        entities_by_type: dict[str, list[dict[str, Any]]] = {}
        doc_groups: dict[str, list[dict[str, Any]]] | None = None
        skipped = _skipped_types(skip_documents, skip_files)

        for entity_type in MERGE_ENTITY_ORDER:
            if entity_type in skipped:
                continue

            if entity_type == "documents":
                try:
                    entities_by_type[entity_type] = compact_heads(reader, src)
                    continue
                except UnsortedArchive as e:
                    self._emit(
                        "warning",
                        f"[{src}] {e} — the merge holds every document in "
                        "memory; a backup taken with this release streams.",
                    )
                    doc_groups = {}

            entities: list[dict[str, Any]] = []
            for entity in reader.read_entities(entity_type, namespace=src):
                entity.pop("_id", None)
                if not _entry_of_skipped(entity_type, entity, skipped):
                    entities.append(entity)

            if entity_type == "documents":
                assert doc_groups is not None
                for row in entities:
                    doc_groups.setdefault(row.get("document_id", ""), []).append(row)
                entities = [
                    max(rows, key=lambda r: r.get("version", 1))
                    for rows in doc_groups.values()
                ]

            entities_by_type[entity_type] = entities

        return entities_by_type, doc_groups

    async def _check_ids_are_free(
        self, entries: list[dict[str, Any]], source: str, target: str
    ) -> None:
        """A redirected merge may only carry IDs this Registry does not know.

        Canonical IDs are preserved by a merge, and a Registry entry belongs to
        exactly one namespace — so an entity that still exists here cannot also
        be placed in another namespace under the same ID. That is not a policy
        question with a sensible default; it is a request the identity model
        cannot represent, and the only honest answer is to refuse.

        In practice this holds whenever the archive comes from somewhere else:
        another instance, or a namespace since deleted here. When it does not
        hold, the caller wants a copy, and a copy needs re-minted IDs.

        Checked before anything is written. Left to the database, the same
        collision surfaces as a duplicate-key error partway through, with some
        of the merge already applied.
        """
        entry_ids = [e["entry_id"] for e in entries if e.get("entry_id")]
        if not entry_ids:
            return

        db_name, coll_name = COLLECTION_MAP["registry_entries"]
        collection = self._mongo[db_name][coll_name]
        taken: list[dict[str, Any]] = []
        for start in range(0, len(entry_ids), 500):
            batch = entry_ids[start:start + 500]
            cursor = collection.find(
                {"entry_id": {"$in": batch}},
                {"entry_id": 1, "namespace": 1, "entity_type": 1},
            )
            async for row in cursor:
                taken.append(row)
                if len(taken) >= 5:
                    break
            if len(taken) >= 5:
                break

        if not taken:
            return

        detail = "; ".join(
            f"{row.get('entry_id')} (already in '{row.get('namespace')}' "
            f"as {row.get('entity_type')})"
            for row in taken[:5]
        )
        raise RestoreEngineError(
            f"Merge of '{source}' into '{target}' refused — the archive's "
            f"entities are still registered on this instance: {detail}. A "
            "merge preserves canonical IDs, and one ID cannot name an entity "
            "in two namespaces. Merge an archive whose namespace no longer "
            "exists here, or from another instance."
        )

    def _chain_transform(
        self, remapper: IDRemapper, redirects: dict[str, str], rehash: _IdentityRehash
    ) -> Callable[[list[dict[str, Any]]], list[dict[str, Any]]]:
        """What the in-memory path does to a document chain, as a function:
        the namespace rewrite of a redirected merge, then the reference
        rewrite onto the target's definitions and the rehash it implies."""
        def transform(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if redirects:
                rows = [self._rewrite_namespace("documents", r, redirects) for r in rows]
            return [rehash.rehash(r, remapper.remap_document(r)) for r in rows]
        return transform

    def _rewrite_namespace(
        self,
        entity_type: str,
        entity: dict[str, Any],
        redirects: dict[str, str],
    ) -> dict[str, Any]:
        """Move one entity out of every namespace this merge retires.

        The ``namespace`` field is the easy half. The load-bearing half is the
        Registry composite key, which embeds the namespace as ``ns`` and is
        hashed into the value the uniqueness gate and every claim are built
        on: left alone, the imported entry would claim a key naming the old
        namespace and collide with nothing, silently opting out of the gate.

        Only a namespace this merge actually moves is rewritten, and a
        synonym legitimately scoped to some namespace that stays is left on
        its own.
        """
        result = dict(entity)
        if result.get("namespace") in redirects:
            result["namespace"] = redirects[result["namespace"]]
        if entity_type == "documents":
            # A document reference snapshots its referent's namespace. The
            # referents that moved with this one name the target now; left on
            # the source, the post-merge validation reads every in-archive
            # reference as pointing at the wrong namespace.
            references = result.get("references")
            if isinstance(references, list):
                result["references"] = [
                    _resolved_in(ref, redirects) for ref in references
                ]
            return result
        if entity_type != "registry_entries":
            return result

        key = result.get("primary_composite_key")
        if isinstance(key, dict) and key.get("ns") in redirects:
            new_key = {**key, "ns": redirects[key["ns"]]}
            result["primary_composite_key"] = new_key
            result["primary_composite_key_hash"] = _rehashed(result, new_key)

        synonyms = result.get("synonyms")
        if isinstance(synonyms, list):
            rewritten = []
            for synonym in synonyms:
                if not isinstance(synonym, dict):
                    rewritten.append(synonym)
                    continue
                syn = dict(synonym)
                if syn.get("namespace") in redirects:
                    syn["namespace"] = redirects[syn["namespace"]]
                syn_key = syn.get("composite_key")
                if isinstance(syn_key, dict) and syn_key.get("ns") in redirects:
                    new_syn_key = {**syn_key, "ns": redirects[syn_key["ns"]]}
                    syn["composite_key"] = new_syn_key
                    syn["composite_key_hash"] = compute_composite_key_hash(new_syn_key)
                rewritten.append(syn)
            result["synonyms"] = rewritten

        return result

    def _rewrite_entities(
        self,
        entity_type: str,
        entities: list[dict[str, Any]],
        remapper: IDRemapper,
    ) -> tuple[list[dict[str, Any]], int]:
        """Point one type's outward references at the surviving IDs.

        Returns the rewritten entities and how many actually changed. Skipping
        an entity because the target already has it is only half the job — the
        rows that referenced it are still carrying the other install's ID, and
        inserting those unrewritten is how a merge imports dangling
        references.
        """
        rewriter = {
            "terms": remapper.remap_term,
            "term_relations": remapper.remap_term_relation,
            "templates": remapper.remap_template,
            "documents": remapper.remap_document,
            "files": lambda e: remap_file(e, remapper),
            "registry_entries": lambda e: self._rewrite_registry_entry(e, remapper),
        }.get(entity_type)
        # Terminologies have no outward references of their own.
        if rewriter is None:
            return entities, 0

        rewritten: list[dict[str, Any]] = []
        changed = 0
        for entity in entities:
            new_entity = rewriter(entity)
            if new_entity != entity:
                changed += 1
            rewritten.append(new_entity)
        return rewritten, changed

    def _rewrite_registry_entry(
        self, entry: dict[str, Any], remapper: IDRemapper
    ) -> dict[str, Any]:
        """Rewrite the IDs embedded in an entry's composite keys, and rehash;
        and the entry ids its merge pointers name (merged_into, a synonym's
        merged_from), through the same maps.

        A registry entry's key is what the uniqueness gate and every claim are
        built on, and for most entity types it embeds a parent's canonical ID
        (a term's key carries ``terminology_id``, a document's carries
        ``template_id``). Left alone, the imported entry would claim a key
        naming an entity that does not exist here — and would fail to match
        the target's equivalent entry, which is keyed on the surviving ID.

        The hash must be recomputed from the rewritten key using the Registry's
        own algorithm, which is why it lives in wip_auth rather than being
        re-derived here.
        """
        result = dict(entry)
        if isinstance(result.get("merged_into"), str):
            result["merged_into"] = self._remap_key_values(
                {"id": result["merged_into"]}, remapper
            )["id"]
        key = result.get("primary_composite_key")
        if isinstance(key, dict):
            new_key = self._remap_key_values(key, remapper)
            if new_key != key:
                result["primary_composite_key"] = new_key
                result["primary_composite_key_hash"] = _rehashed(result, new_key)

        synonyms = result.get("synonyms")
        if isinstance(synonyms, list):
            new_synonyms = []
            for synonym in synonyms:
                if not isinstance(synonym, dict):
                    new_synonyms.append(synonym)
                    continue
                syn = dict(synonym)
                if isinstance(syn.get("merged_from"), str):
                    syn["merged_from"] = self._remap_key_values(
                        {"id": syn["merged_from"]}, remapper
                    )["id"]
                syn_key = syn.get("composite_key")
                if isinstance(syn_key, dict):
                    new_syn_key = self._remap_key_values(syn_key, remapper)
                    if new_syn_key != syn_key:
                        syn["composite_key"] = new_syn_key
                        syn["composite_key_hash"] = compute_composite_key_hash(
                            new_syn_key
                        )
                new_synonyms.append(syn)
            result["synonyms"] = new_synonyms

        return result

    @staticmethod
    def _remap_key_values(
        key: dict[str, Any], remapper: IDRemapper
    ) -> dict[str, Any]:
        """Replace any ID-valued component of a composite key.

        Composite keys are flat maps of scalars, and only the ID-shaped values
        are remappable — ``ns``, ``value`` and ``label`` components pass
        through because no map contains them.
        """
        maps = (
            remapper.terminology_map,
            remapper.term_map,
            remapper.template_map,
            remapper.document_map,
            remapper.file_map,
        )
        result = dict(key)
        for name, value in key.items():
            if not isinstance(value, str):
                continue
            for id_map in maps:
                if value in id_map:
                    result[name] = id_map[value]
                    break
        return result

    def _regroup_documents(
        self,
        doc_groups: dict[str, list[dict[str, Any]]],
        remapper: IDRemapper,
        rehash: _IdentityRehash,
    ) -> dict[str, list[dict[str, Any]]]:
        """Apply the document rewrite, and the rehash it implies, to every
        version row, not just the head.

        Planning sees one head row per document, but an insert carries the
        whole chain — and every row in it references the same rewritten
        template and terms.
        """
        return {
            doc_id: [rehash.rehash(row, remapper.remap_document(row)) for row in rows]
            for doc_id, rows in doc_groups.items()
        }

    def _settle_alignment(
        self,
        alignment: dict[str, TemplateAlignment],
        reader: ArchiveReader,
        src: str,
        doc_groups: dict[str, list[dict[str, Any]]] | None,
        held: set[str] | None = None,
        head_only: set[str] | None = None,
        dropped: set[str] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        """Finish the template alignment against the arriving documents.

        A version mapped onto a target version that lacks some of its fields
        holds only if those fields are empty in every arriving row pinned to
        it. Then every document with a row pinned to a version that maps
        nowhere is unplaceable: a document is placed whole or not at all.
        ``held`` are documents the merge writes nothing for: every clash under
        ``skip``, and under ``overwrite`` / ``newer`` those the archive does
        not win (_archive_wins: an identical copy, or under ``newer`` a copy
        that is not strictly newer). Their rows count as held. ``head_only``
        are the clashes the archive wins: only their head row is written,
        appended as a new version on a ``versioned: true`` template and
        replaced in place on a ``versioned: false`` one, so only that row pins
        a version and the rest of the chain counts as held rows. ``dropped``
        are documents the merge leaves out for another reason (an unresolved
        edge): their rows are not counted at all.
        Returns the documents that pin a version mapping nowhere, by id, each
        with the version it names and why that version has no place, and the
        report for the job.
        """
        chains: Any = (
            doc_groups.values() if doc_groups is not None else iter_chains(reader, src)
        )
        held = held or set()
        held_rows: dict[tuple[str, int], int] = {}
        rows_per_version, carrying = _alignment_rows(
            alignment, chains, held, held_rows, head_only=head_only, dropped=dropped,
        )

        for (template_id, number), counts in carrying.items():
            version = alignment[template_id].versions[number]
            version.reason = (
                f"{version.reason}, but it lacks field(s) the arriving documents "
                f"fill: {', '.join(f'{n} ({c})' for n, c in sorted(counts.items()))}"
            )
            version.target_version = None

        unplaceable: dict[str, dict[str, Any]] = {}
        for (template_id, number), doc_ids in rows_per_version.items():
            template = alignment[template_id]
            settled = template.versions.get(number)
            if settled is not None and settled.target_version is not None:
                continue
            reason = (
                settled.reason if settled is not None
                else "the archive does not carry this template version"
            )
            for doc_id in doc_ids:
                entry = unplaceable.setdefault(doc_id, {
                    "document_id": doc_id, "template": template.value, "versions": {},
                })
                entry["versions"][str(number)] = reason

        report = _alignment_report(alignment, rows_per_version, unplaceable, held, held_rows)
        return unplaceable, report

    def _emit_alignment(
        self, namespace: str, report: dict[str, Any], *, dry_run: bool
    ) -> None:
        """Report the alignment: where each version went, and what stays out."""
        phase = "phase_dry_run" if dry_run else "phase_definitions"
        if report.get("search_truncated"):
            self._emit(
                "warning",
                f"[{namespace}] the search for the template versions' places stopped "
                "before it was done (template_alignment.search_truncated): the "
                "versions it left unplaced may have a place it did not reach.",
            )
        for template in report["templates"]:
            for version in template["versions"]:
                if version["history"]:
                    continue
                where = (
                    f"target v{version['target_version']}"
                    if version["target_version"] is not None else "nowhere"
                )
                self._emit(
                    phase,
                    f"[{namespace}] template {template['value']} v"
                    f"{version['archive_version']} ({version['rows']} document row(s)) → "
                    f"{where}: {version['reason']}",
                )
        if report["unplaceable_count"]:
            self._emit(
                "warning",
                f"[{namespace}] {report['unplaceable_count']} document(s) not merged: "
                "a version they pin maps onto no target version. They are listed "
                "on the job (template_alignment.unplaceable_documents). Migrating "
                "them and exporting again does not help on a versioned:true "
                "template: a migrated document's superseded rows still pin the "
                "old version, which then has to map "
                "too. Give the target a version whose schema can take them, merge "
                "again with align_templates, then retire that version "
                "(docs/design/restore-modes-merge-and-new-namespace.md).",
            )

    def _emit_kept(self, namespace: str, notes: list[Any], phase: str) -> None:
        """Every definition whose target metadata a merge keeps. Never silent:
        an operator who loses a label or an alias list to the target's copy
        finds out later from a UI that changed under them."""
        for note in notes[:20]:
            self._emit(
                phase,
                f"[{namespace}] {note.entity_type} '{note.name}': target's "
                f"{', '.join(note.fields)} kept ({note.detail})",
            )
        if len(notes) > 20:
            self._emit(
                phase,
                f"[{namespace}] …and {len(notes) - 20} more "
                "definition(s) where the target's metadata was kept",
            )

    def _emit_definitions_plan(
        self, namespace: str, definitions: DefinitionsPlan, *, dry_run: bool
    ) -> None:
        """Report pass 1: what matched, what would be added, what the target
        kept."""
        phase = "phase_dry_run" if dry_run else "phase_definitions"
        for entity_type, counts in definitions.summary().items():
            if not any(counts.values()):
                continue
            retire = f", {counts['retire']} to retire" if counts.get("retire") else ""
            names = (
                f", {counts['extend_names']} to gain the archive's names"
                if counts.get("extend_names") else ""
            )
            aligned = (
                f", {counts['aligned']} version(s) aligned onto a target version"
                if counts.get("aligned") else ""
            )
            self._emit(
                phase,
                f"[{namespace}] {entity_type}: {counts['unchanged']} already "
                f"identical, {counts['add']} to add, {counts['mapped']} mapped "
                f"to the target's IDs{aligned}{retire}{names}",
            )
        self._emit_kept(namespace, definitions.target_wins, phase)
        if definitions.retirements_not_carried:
            self._emit(
                phase,
                f"[{namespace}] {len(definitions.retirements_not_carried)} "
                "term(s) the archive retired stay active on the target — "
                "set carry_retirements to retire them",
            )

    def _enforce_definitions_gate(
        self, namespace: str, definitions: DefinitionsPlan,
        *, alignment_report: dict[str, Any] | None = None,
    ) -> None:
        """Definitions are the precondition — an incompatibility stops the
        merge before any document moves. A refusal that comes from settling
        the template alignment carries the alignment's account too
        (``template_alignment``), so what was mapped, used or left out is on
        the refusal as on a merge that proceeds."""
        if definitions.compatible:
            return
        issues = definitions.incompatibilities
        detail = "; ".join(
            f"{issue.entity_type} '{issue.name}' — {issue.reason}"
            for issue in issues[:5]
        )
        cap = MERGE_REFUSAL_INCOMPATIBILITY_CAP
        recorded = (
            f"the first {cap}, with the two sides' values, are on the job "
            "record (result.incompatibilities; result."
            "incompatibilities_truncated counts the rest)"
            if len(issues) > cap
            else "every one, with the two sides' values, is on the job record "
            "(result.incompatibilities)"
        )
        more = (
            f" …and {len(issues) - 5} more; {recorded}."
            if len(issues) > 5
            else " The job record carries each with the two sides' values "
            "(result.incompatibilities)."
        )
        raise RestoreEngineError(
            f"Merge into '{namespace}' refused — "
            f"{len(issues)} definition(s) are not "
            f"compatible with the target. {detail}.{more} Documents cannot be "
            "merged under definitions the two sides disagree on.",
            details={
                "result_kind": "merge_refused",
                "namespace": namespace,
                "incompatibility_count": len(issues),
                "incompatibilities": [
                    {
                        "namespace": namespace,
                        "entity_type": issue.entity_type,
                        "name": issue.name,
                        "reason": issue.reason,
                        "detail": issue.detail,
                    }
                    for issue in issues[:MERGE_REFUSAL_INCOMPATIBILITY_CAP]
                ],
                "incompatibilities_truncated": max(
                    0, len(issues) - MERGE_REFUSAL_INCOMPATIBILITY_CAP
                ),
                **({"template_alignment": alignment_report} if alignment_report else {}),
            },
        )

    async def _apply_definitions(
        self,
        namespace: str,
        definitions: DefinitionsPlan,
        remapper: IDRemapper,
        batch_size: int,
    ) -> None:
        """Insert the definitions the opt-in strategies allowed, then carry
        the archive's term retirements and recount the affected terminologies.

        Dependency order again: a term added to the target must point at the
        terminology that survived, not at the archive's copy of it.
        """
        recount: set[str] = set()
        for entity_type in DEFINITION_TYPES:
            rows = definitions.to_add[entity_type]
            if not rows:
                continue
            if entity_type == "terms":
                rows = [remapper.remap_term(row) for row in rows]
                recount.update(
                    str(r["terminology_id"]) for r in rows if r.get("terminology_id")
                )
            elif entity_type == "templates":
                rows = [remapper.remap_template(row) for row in rows]
                # A template_id is stable across versions, and remap_template
                # rewrites a template's references, not its own id. A version
                # added here whose earlier version matched the target under
                # another id takes that id: otherwise the template has two
                # ids and the merged documents (remapped to the target's id)
                # pin a version that does not exist under it.
                for row in rows:
                    own = row.get("template_id")
                    if own and str(own) in remapper.template_map:
                        row["template_id"] = remapper.template_map[str(own)]

            db_name, coll_name = COLLECTION_MAP[entity_type]
            collection = self._mongo[db_name][coll_name]
            for start in range(0, len(rows), batch_size):
                await self._insert_batch(
                    collection, rows[start:start + batch_size], entity_type
                )
            self._emit(
                "phase_definitions",
                f"[{namespace}] added {len(rows)} {entity_type} the target "
                "did not have",
            )

        await self._extend_term_names(namespace, definitions)
        recount.update(await self._retire_terms(namespace, definitions, remapper))
        await self._recount_terms(recount)

    async def _extend_term_names(
        self, namespace: str, definitions: DefinitionsPlan,
    ) -> None:
        """extend_terminologies: give the target's copy of each active term the
        names only the archive's copy had. The target's own names stay; the
        plan lists no entry for a term that is not active."""
        if not definitions.extend_names:
            return
        db_name, coll_name = COLLECTION_MAP["terms"]
        collection = self._mongo[db_name][coll_name]
        now = datetime.now(UTC)
        for extension in definitions.extend_names:
            result = await collection.update_one(
                {"term_id": extension["term_id"]},
                {
                    "$push": {"names": {"$each": extension["names"]}},
                    "$set": {"updated_at": now, "updated_by": "restore-merge"},
                },
            )
            self._record_rows_landed(result.modified_count)
        self._emit(
            "phase_definitions",
            f"[{namespace}] added the archive's names to "
            f"{len(definitions.extend_names)} term(s) the target held without them",
        )

    async def _retire_terms(
        self,
        namespace: str,
        definitions: DefinitionsPlan,
        remapper: IDRemapper,
    ) -> set[str]:
        """Retire on the target the terms the archive retired. Returns the
        terminologies whose active count changed.

        The replacement term is named by its archive id; it is mapped to the
        target's, which also covers a replacement this merge has just added.
        """
        db_name, coll_name = COLLECTION_MAP["terms"]
        collection = self._mongo[db_name][coll_name]
        now = datetime.now(UTC)
        touched: set[str] = set()
        for retirement in definitions.retire_terms:
            replaced_by = retirement.get("replaced_by_term_id")
            if replaced_by:
                replaced_by = remapper.term_map.get(replaced_by, replaced_by)
            result = await collection.update_one(
                {"term_id": retirement["term_id"]},
                {"$set": {
                    "status": retirement["status"],
                    "deprecated_reason": retirement.get("deprecated_reason"),
                    "replaced_by_term_id": replaced_by,
                    "updated_at": now,
                    "updated_by": "restore-merge",
                }},
            )
            self._record_rows_landed(result.modified_count)
            if retirement.get("terminology_id"):
                touched.add(str(retirement["terminology_id"]))
        if definitions.retire_terms:
            self._emit(
                "phase_definitions",
                f"[{namespace}] retired {len(definitions.retire_terms)} term(s) "
                "the archive had retired",
            )
        return touched

    async def _recount_terms(self, terminology_ids: set[str]) -> None:
        """Recompute term_count with def-store's rule: active terms only.

        The merge writes terms directly, so def-store never sees the change;
        without this the terminology keeps the count it had before the merge.
        """
        if not terminology_ids:
            return
        terms_db, terms_coll = COLLECTION_MAP["terms"]
        tl_db, tl_coll = COLLECTION_MAP["terminologies"]
        for terminology_id in terminology_ids:
            count = await self._mongo[terms_db][terms_coll].count_documents(
                {"terminology_id": terminology_id, "status": "active"}
            )
            result = await self._mongo[tl_db][tl_coll].update_one(
                {"terminology_id": terminology_id}, {"$set": {"term_count": count}}
            )
            self._record_rows_landed(result.modified_count)

    def _merge_policy_for(self, entity_type: str, *, on_clash: str) -> str:
        if entity_type == "documents":
            return on_clash
        # Term relations dedup by their endpoints, files by checksum, registry
        # entries by composite key — for all three the target's copy IS the
        # entity, so there is nothing an archive copy could add.
        return "skip"

    def _emit_merge_plan(
        self,
        namespace: str,
        plans: dict[str, EntityPlan],
        *,
        on_clash: str,
        dry_run: bool,
    ) -> None:
        """Report the classification — the dry run's whole output, and a real
        merge's record of what it is about to do."""
        phase = "phase_dry_run" if dry_run else "phase_merge_plan"
        verb = "would merge" if dry_run else "merging"
        for entity_type, plan in plans.items():
            counts = plan.summary()
            if not any(counts.values()):
                continue
            policy = self._merge_policy_for(entity_type, on_clash=on_clash)
            matched = (
                f"unchanged={counts['unchanged']}, clash={counts['clash']}"
                if plan.diffable
                else f"not_compared={counts['not_compared']} (already here; content is "
                "compared when written)"
            )
            self._emit(
                phase,
                f"[{namespace}] {verb} {entity_type}: "
                f"insert={counts['insert']}, {matched} (on clash: {policy}), "
                f"conflict={counts['conflict']}",
            )
            label = "clash" if plan.diffable else "already here"
            for clash in plan.differing_clashes[:5]:
                self._emit(
                    phase,
                    f"[{namespace}] {entity_type} {label}: "
                    f"{self._describe_entity(entity_type, clash.entity)} — "
                    + (
                        f"differs in {', '.join(sorted(clash.diff))}"
                        if clash.diff
                        else "target holds this identity already"
                    ),
                )

    @staticmethod
    def _describe_entity(entity_type: str, entity: dict[str, Any]) -> str:
        """Name an entity the way an operator reading a merge report would."""
        spec = MERGE_ENTITY_SPECS[entity_type]
        parts = [
            f"{name}={entity.get(name)!r}"
            for name in (spec.logical_fields or spec.id_fields)
        ]
        return " ".join(parts) or "<unidentified>"

    @staticmethod
    def _referenced_ids(rows: list[dict[str, Any]]) -> dict[str, set[str]]:
        """Every entity id the given document rows point at, by kind — every
        kind a reference field resolves to, not only documents."""
        wanted: dict[str, set[str]] = {kind: set() for kind in _MERGE_REFERENCE_ID_FIELD}
        for row in rows:
            if row.get("template_id"):
                wanted["templates"].add(row["template_id"])
            for ref in row.get("term_references") or []:
                if ref.get("term_id"):
                    wanted["terms"].add(ref["term_id"])
            for ref in row.get("references") or []:
                _collect_resolved_ids(ref.get("resolved") or {}, wanted)
            for ref in row.get("file_references") or []:
                if ref.get("file_id"):
                    wanted["files"].add(ref["file_id"])
        return wanted

    async def _resolvable_ids(
        self, entity_type: str, wanted: set[str]
    ) -> set[str]:
        """Which of these ids the target instance already holds.

        Not namespace-scoped: a document referencing one in another namespace
        is legitimate, and shared vocabularies are the normal case.
        """
        if not wanted:
            return set()
        id_field = _MERGE_REFERENCE_ID_FIELD[entity_type]
        db_name, coll_name = COLLECTION_MAP[entity_type]
        collection = self._mongo[db_name][coll_name]
        found: set[str] = set()
        ids = list(wanted)
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            found.update(
                await collection.distinct(id_field, {id_field: {"$in": batch}})
            )
        return found

    async def _check_merge_wanted(
        self,
        namespace: str,
        wanted: dict[str, set[str]],
        arriving: dict[str, set[str]],
        *,
        left_out: set[str] | None = None,
        dropped: set[str] | None = None,
    ) -> None:
        """Refuse a merge whose documents reference entities that neither the
        target holds nor the merge supplies, from the referenced ids by kind
        (a streamed merge gathers them chain by chain).

        Checked before writing, unlike a restore's post-hoc verification: a
        merge lands in a live namespace that cannot be deleted to recover. A
        reference is satisfied if the target already holds its target, or if
        the merge inserts it into any of the archive's namespaces
        (``arriving``). The post-merge validation job remains the
        authoritative check. A reference to a document ``align_templates``
        left out as unplaceable is refused for that reason: the document is in
        the archive, and including it again would not help. ``dropped`` (the
        merge's dropped edges) gates the refusal's dropped-edge advice, so it
        names the job's warnings only when edges were in fact dropped."""
        problems: list[str] = []
        total = 0
        missing_documents = False
        for entity_type, ids in wanted.items():
            unresolved = ids - arriving.get(entity_type, set())
            if not unresolved:
                continue
            unresolved -= await self._resolvable_ids(entity_type, unresolved)
            if entity_type == "documents":
                if left_out and unresolved & left_out:
                    _refuse_left_out_references(namespace, sorted(unresolved & left_out))
                if unresolved:
                    missing_documents = True
            total += len(unresolved)
            for missing in sorted(unresolved)[:5]:
                problems.append(f"{_MERGE_REFERENCE_NOUN[entity_type]} '{missing}'")

        if problems:
            _refuse_unresolved_references(
                namespace, total, problems,
                dropped_edges=missing_documents and bool(dropped),
            )

    def _enforce_merge_gates(
        self, namespace: str, plans: dict[str, EntityPlan]
    ) -> None:
        """Refuse on the one thing no policy covers: an ID naming two things."""
        conflicts = [
            (entity_type, conflict)
            for entity_type, plan in plans.items()
            for conflict in plan.conflicts
        ]
        if not conflicts:
            return
        detail = "; ".join(
            f"{entity_type}: {conflict.reason}"
            for entity_type, conflict in conflicts[:5]
        )
        raise RestoreEngineError(
            f"Merge into '{namespace}' refused — {len(conflicts)} identity "
            f"conflict(s) between archive and target. {detail}. One ID names "
            "two different entities across the two sides; no automatic "
            "resolution is defensible, since picking either would destroy the "
            "other identity."
        )

    async def _apply_merge(
        self,
        namespace: str,
        plans: dict[str, EntityPlan],
        doc_groups: dict[str, list[dict[str, Any]]],
        *,
        on_clash: str,
        older_versions: str = "retire",
        batch_size: int,
        streamed: _StreamedDocuments | None = None,
    ) -> None:
        """Write the plan's documents, files and remaining Registry entries:
        inserts first, then policy-driven clash handling, then the remaining
        entries' key claims. The definitions, their entries and those entries'
        claims are written before, by _apply_merge_definitions.

        With ``streamed``, documents are read from the archive again chain by
        chain and written in batches instead of coming from ``doc_groups``.
        """
        entries_plan = plans.get("registry_entries")
        new_entries = entries_plan.to_insert if entries_plan else []
        other_entries = [e for e in new_entries if not _is_definition_entry(e)]
        recount = plans.get("documents") is not None or plans.get("files") is not None
        try:
            await self._write_merge_types(
                namespace, plans, doc_groups, other_entries,
                on_clash=on_clash, older_versions=older_versions,
                batch_size=batch_size, streamed=streamed,
            )
        except BaseException:
            # Documents land before files, so a merge stopped part-way has
            # written rows whose files are not yet counted: recount them
            # anyway, and let the merge's own failure stand.
            if recount:
                try:
                    await self._recount_file_references(namespace)
                except Exception as exc:  # the merge's error is the one to raise
                    self._emit(
                        "warning",
                        f"[{namespace}] the file reference recount after the failed "
                        f"merge failed too ({exc}); file reference counts may be "
                        "stale. Writing a file's documents does not correct them; "
                        "a later merge of documents or files into this namespace "
                        "recounts them",
                    )
            raise
        if recount:
            # Every write landed. The recount only corrects counts (a file's
            # status follows its count, and nothing removes a file for being
            # orphaned), so its failure is a warning: failing the job would
            # skip the claims, the synonym release and the provenance of a
            # merge that is complete, and send the operator to re-apply it.
            try:
                await self._recount_file_references(namespace)
            except Exception as exc:
                self._emit(
                    "warning",
                    f"[{namespace}] the file reference recount after the merge "
                    f"failed ({exc}); file reference counts may be stale. Writing "
                    "a file's documents does not correct them; a later merge of "
                    "documents or files into this namespace recounts them",
                )

        held = self._held_claims.pop(namespace, (0, 0))
        claimed, taken_by_other = (
            await self._claim_inserted_entries(namespace, other_entries)
            if other_entries else (0, 0)
        )
        if new_entries:
            self._report_claims(namespace, claimed + held[0], taken_by_other + held[1])

    async def _merge_documents(
        self,
        namespace: str,
        collection: Any,
        plan: EntityPlan,
        doc_groups: dict[str, list[dict[str, Any]]],
        *,
        on_clash: str,
        older_versions: str,
        batch_size: int,
        streamed: _StreamedDocuments | None,
    ) -> None:
        """A merge's documents: the inserted chains (streamed from the
        archive, or from ``doc_groups``), then the clashes when the policy
        overwrites them."""
        overwrites = on_clash in ("overwrite", "newer")
        if streamed is not None:
            await self._merge_insert_streamed(namespace, collection, streamed, batch_size)
            if overwrites:
                await self._overwrite_documents(
                    namespace, plan, doc_groups,
                    on_clash=on_clash, older_versions=older_versions,
                    sources=streamed.clash_sources(), batch_size=batch_size,
                )
            return

        # An inserted document brings its whole version chain.
        rows = [
            row
            for head in plan.to_insert
            for row in doc_groups.get(head.get("document_id", ""), [head])
        ]
        await self._merge_insert_rows(
            namespace, collection, "documents", rows, batch_size,
            said=_documents_said(len(plan.to_insert), len(rows)),
        )
        if overwrites:
            await self._overwrite_documents(
                namespace, plan, doc_groups,
                on_clash=on_clash, older_versions=older_versions,
            )

    async def _merge_insert_rows(
        self,
        namespace: str,
        collection: Any,
        entity_type: str,
        rows: list[dict[str, Any]],
        batch_size: int,
        *,
        said: str | None = None,
    ) -> None:
        """Insert rows in batches of ``batch_size``, and say how many: ``said``
        when a row is not one entity (a document's rows are its versions)."""
        for start in range(0, len(rows), batch_size):
            await self._insert_batch(collection, rows[start:start + batch_size], entity_type)
        if rows:
            self._emit(
                f"phase_{entity_type}",
                f"[{namespace}] inserted {said or f'{len(rows)} {entity_type}'}",
            )

    async def _merge_insert_streamed(
        self,
        namespace: str,
        collection: Any,
        streamed: _StreamedDocuments,
        batch_size: int,
    ) -> None:
        """Insert the streamed inserted chains, whole chains at a time, and say
        how many documents and versions. A batch is flushed once it holds
        ``batch_size`` rows, so it can run over by up to one chain, and the
        last batch holds what is left."""
        inserted = 0
        documents = 0
        batch: list[dict[str, Any]] = []
        for chain in streamed.inserted_chains():
            documents += 1
            batch.extend(chain)
            if len(batch) >= batch_size:
                await self._insert_batch(collection, batch, "documents")
                inserted += len(batch)
                batch = []
        if batch:
            await self._insert_batch(collection, batch, "documents")
            inserted += len(batch)
        if inserted:
            self._emit(
                "phase_documents",
                f"[{namespace}] inserted {_documents_said(documents, inserted)}",
            )

    @staticmethod
    def _as_timestamp(value: Any) -> datetime | None:
        """Normalize a stored timestamp for comparison, or None if unusable.

        The two sides arrive in different shapes: the target's rows come from
        MongoDB as naive datetimes that are UTC by convention, the archive's
        come from JSONL as ISO-8601 strings. Comparing them raw raises rather
        than answering, so both are made timezone-aware (a naive value is read
        as UTC; an explicit offset is kept, which compares as the same
        instant) and anything unparseable becomes None — which the caller
        treats as "cannot tell".
        """
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        return None

    def _archive_is_newer(
        self, archive_row: dict[str, Any], target_row: dict[str, Any]
    ) -> bool | None:
        """Is the archive's copy more recently updated? None = cannot tell.

        Compares ``updated_at`` — when the content last changed — rather than
        the document_id's embedded UUID7 time, which records when the document
        was first CREATED. A document created in January and edited yesterday
        would otherwise lose to one created in June and never touched.

        Across two installs this is only as good as the two machines' clock
        discipline: UTC removes timezone error, not skew.
        """
        archive_at = self._as_timestamp(archive_row.get("updated_at"))
        target_at = self._as_timestamp(target_row.get("updated_at"))
        if archive_at is None or target_at is None:
            return None
        return archive_at > target_at

    async def _overwrite_documents(
        self,
        namespace: str,
        plan: EntityPlan,
        doc_groups: dict[str, list[dict[str, Any]]],
        *,
        on_clash: str = "overwrite",
        older_versions: str = "retire",
        sources: Iterator[tuple[Clash, dict[str, Any]]] | None = None,
        batch_size: int = 500,
    ) -> None:
        """Let the archive win, going forward.

        The archive's LATEST version of a clashing identity is appended as one
        new version on top of the target's head, adopting the target's
        document_id. The target's history is preserved and the archive's is not
        spliced in: interleaving two independent version chains has no defined
        order and would corrupt the (document_id, version) contract.

        ``older_versions='retire'`` then soft-deletes the target's active
        versions below the appended one, as a normal write retires the version
        it supersedes. ``'keep'`` leaves them active alongside it.

        A ``versioned: false`` template has no such contract to protect — its
        lifecycle IS overwrite-in-place — so there the single row is replaced.

        Under ``newer`` the same write happens, but only where the archive's
        copy is STRICTLY more recently updated. A tie keeps the target: equal
        timestamps carry no information about which side to prefer, and
        writing on no information is worse than leaving a live namespace
        alone. An unusable timestamp on either side is reported and also keeps
        the target.
        """
        clashes = plan.differing_clashes
        if not clashes:
            return

        db_name, coll_name = COLLECTION_MAP["documents"]
        collection = self._mongo[db_name][coll_name]
        versioned = await self._template_versioned_flags(
            namespace, [c.entity.get("template_id") for c in clashes]
        )

        if sources is None:
            sources = _clash_heads(clashes, doc_groups)

        # The plan read the target through a projection, so it cannot tell an
        # identical clash from a differing one. The full target heads are read
        # here, for the clashes only, so an archive copy equal to the target's
        # adds no version: a new version that changes nothing is noise.
        target_heads = await self._full_target_heads(collection, namespace, clashes)

        tally = _OverwriteTally()
        new_rows: list[dict[str, Any]] = []
        for clash, latest in sources:
            target_head = max(clash.targets, key=lambda r: r.get("version", 1))
            full_head = target_heads.get(
                (target_head.get("document_id"), target_head.get("version", 1))
            )
            if not self._archive_wins(latest, target_head, full_head, on_clash, tally):
                continue

            row = dict(latest)
            row["document_id"] = target_head.get("document_id")
            retire_archived_row(row)

            if _is_unversioned(versioned, clash):
                if await self._replace_unversioned(collection, namespace, row, target_head, full_head):
                    tally.replaced += 1
                    self._record_rows_landed(1)
                else:
                    tally.changed_meanwhile += 1
                continue
            row["version"] = target_head.get("version", 1) + 1
            new_rows.append(row)
            tally.appended += 1
            if len(new_rows) >= batch_size:
                tally.retired += await self._flush_overwrites(
                    collection, namespace, new_rows, older_versions,
                )
                new_rows = []

        if new_rows:
            tally.retired += await self._flush_overwrites(
                collection, namespace, new_rows, older_versions,
            )
        self._report_overwrites(namespace, tally, on_clash=on_clash, older_versions=older_versions)

    def _archive_wins(
        self,
        latest: dict[str, Any],
        target_head: dict[str, Any],
        full_head: dict[str, Any] | None,
        on_clash: str,
        tally: _OverwriteTally,
    ) -> bool:
        """Whether the archive's copy is written over the target's, counting
        the clashes it is not: an identical copy adds nothing, and under
        ``newer`` a copy not strictly newer (or not comparable) keeps the
        target."""
        if full_head is not None and _same_document_content(latest, full_head):
            tally.identical += 1
            return False
        if on_clash != "newer":
            return True
        verdict = self._archive_is_newer(latest, target_head)
        if verdict is None:
            tally.undecidable += 1
            return False
        if verdict:
            return True
        if self._as_timestamp(latest.get("updated_at")) == self._as_timestamp(
            target_head.get("updated_at")
        ):
            tally.ties += 1
        else:
            tally.kept += 1
        return False

    @staticmethod
    async def _replace_unversioned(
        collection: Any,
        namespace: str,
        row: dict[str, Any],
        target_head: dict[str, Any],
        full_head: dict[str, Any] | None,
    ) -> bool:
        """Replace the single row of a versioned:false document in place, only
        if it still holds the revision the merge read. False when another
        write landed on it meanwhile (or it is gone): nothing is replaced and
        the target's row stands. The alignment was settled before this write,
        on the row it counted as written, so the template version that row
        pins can still read ``mapped`` in its report when the replace is
        refused; the refusal is tallied as ``changed_meanwhile`` and warned
        about."""
        row["version"] = target_head.get("version", 1)
        # Replacing the row in place is a write like any other: its
        # if_match token moves on, so a writer still holding the old
        # one cannot overwrite what the merge brought in.
        head_revision = (full_head or target_head).get("revision")
        row["revision"] = (
            head_revision if head_revision is not None else row["version"]
        ) + 1
        # Archive rows carry ISO strings; the services store dates.
        # _insert_batch re-hydrates for every other write path.
        _rehydrate_timestamps(row)
        result = await collection.replace_one(
            {
                "namespace": namespace,
                "document_id": row["document_id"],
                "version": row["version"],
                "revision": head_revision,
                # A soft delete moves no revision: the status the merge read
                # must hold too, or a delete landing meanwhile is undone.
                "status": (full_head or target_head).get("status", "active"),
            },
            row,
        )
        return int(result.matched_count) > 0

    async def _flush_overwrites(
        self,
        collection: Any,
        namespace: str,
        rows: list[dict[str, Any]],
        older_versions: str,
    ) -> int:
        """Insert one batch of appended heads, then retire what they
        supersede — after the insert, so a failed insert never leaves a
        document with no active version. A batch that fails partway still
        retires what the rows that did land supersede, so no document is
        left with two active versions, and the error says how many
        landed. Returns the versions retired."""
        try:
            await self._insert_batch(collection, rows, "documents")
        except Exception as exc:
            # Any failure, the driver's own included (a lost connection, a
            # timeout): some rows may have landed either way.
            raise await self._partial_overwrite_error(
                exc, collection, namespace, rows, older_versions,
            ) from exc
        return await _retire_superseded(collection, namespace, rows, older_versions)

    async def _partial_overwrite_error(
        self, exc: Exception, collection: Any, namespace: str,
        rows: list[dict[str, Any]], older_versions: str,
    ) -> RestoreEngineError:
        """The error for a batch of appended heads that failed partway, after
        retiring what the rows that landed supersede. The recovery reads and
        writes the same collection, so it can fail too (the connection that
        broke the insert may still be down): it is then reported in the
        error, never raised in place of the insert's."""
        try:
            landed = await self._landed_rows(collection, namespace, rows)
        except Exception as check:
            if older_versions == "keep":
                outcome = (
                    "their older versions stay active, as older_versions=keep "
                    "has it"
                )
            else:
                outcome = "a document in it may hold two active versions"
            return RestoreEngineError(
                f"{exc} — in '{namespace}', which of the {len(rows)} overwriting "
                f"version(s) in that batch were written could not be checked "
                f"({check}): {outcome}. The merge stopped there."
            )
        # These rows are in the collection: the documents step wrote them.
        self._record_rows_landed(len(landed))
        try:
            await _retire_superseded(collection, namespace, landed, older_versions)
        except Exception as retire:
            return RestoreEngineError(
                f"{exc} — in '{namespace}', {len(landed)} of {len(rows)} "
                "overwriting version(s) in that batch were written, but their "
                f"older versions could not be retired ({retire}): those "
                "documents may hold two active versions. The merge stopped there."
            )
        return RestoreEngineError(
            f"{exc} — in '{namespace}', {len(landed)} of {len(rows)} "
            "overwriting version(s) in that batch were written (their "
            "older versions retired as the policy says); the merge "
            "stopped there."
        )

    def _report_overwrites(
        self, namespace: str, tally: _OverwriteTally, *, on_clash: str, older_versions: str,
    ) -> None:
        """Say what the overwrite did, and warn about clashes it could not
        compare by update time."""
        summary = (
            f"[{namespace}] {tally.appended + tally.replaced} clashing document(s) taken "
            f"from the archive ({tally.appended} appended as a new version, "
            f"{tally.replaced} replaced in place on versioned:false templates)"
        )
        if older_versions == "retire":
            summary += f", {tally.retired} older version(s) retired"
        else:
            summary += ", older versions kept active"
        if on_clash == "newer":
            summary += f", {tally.kept} kept because the target's copy is newer"
        if tally.identical:
            summary += f", {tally.identical} left alone because the archive's copy is identical"
        self._emit("phase_documents", summary)

        if tally.changed_meanwhile:
            self._emit(
                "warning",
                f"[{namespace}] {tally.changed_meanwhile} versioned:false document(s) "
                "were written, deleted or removed on the target while the merge "
                "ran — the target's state was kept for those.",
            )
        if tally.ties:
            self._emit(
                "warning",
                f"[{namespace}] {tally.ties} document(s) were updated at the same "
                "time on both sides, so neither copy is newer — the target's copy "
                "was kept for those.",
            )
        if tally.undecidable:
            self._emit(
                "warning",
                f"[{namespace}] {tally.undecidable} document(s) could not be compared "
                "by update time (a missing or unparseable updated_at on one "
                "side) — the target's copy was kept for those.",
            )

    async def _full_target_heads(
        self, collection: Any, namespace: str, clashes: list[Any],
    ) -> dict[tuple[Any, int], dict[str, Any]]:
        """The target's current rows for these clashes, unprojected, keyed by
        (document_id, version)."""
        wanted = []
        for clash in clashes:
            head = max(clash.targets, key=lambda r: r.get("version", 1))
            wanted.append({"document_id": head.get("document_id"), "version": head.get("version", 1)})
        found: dict[tuple[Any, int], dict[str, Any]] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start:start + 500]
            async for row in collection.find({"namespace": namespace, "$or": chunk}):
                found[(row.get("document_id"), row.get("version", 1))] = row
        return found

    async def _landed_rows(
        self, collection: Any, namespace: str, rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Which of these rows a failed batch insert did write."""
        keys = [{"document_id": r["document_id"], "version": r["version"]} for r in rows]
        present: set[tuple[Any, Any]] = set()
        for start in range(0, len(keys), 500):
            async for row in collection.find(
                {"namespace": namespace, "$or": keys[start:start + 500]},
                {"document_id": 1, "version": 1},
            ):
                present.add((row.get("document_id"), row.get("version")))
        return [r for r in rows if (r["document_id"], r["version"]) in present]

    async def _apply_merge_definitions(
        self, namespace: str, plans: dict[str, EntityPlan], batch_size: int,
    ) -> None:
        """The plan's definition rows (terminologies, terms, term relations,
        templates) and the definitions' Registry entries, ahead of every
        namespace's documents: every service resolves a template or
        terminology id through the Registry, so the entries go in with the
        definitions."""
        for entity_type in MERGE_ENTITY_ORDER:
            plan = plans.get(entity_type)
            if plan is None or entity_type not in _MERGE_DEFINITION_TYPES:
                continue
            db_name, coll_name = COLLECTION_MAP[entity_type]
            await self._merge_insert_rows(
                namespace, self._mongo[db_name][coll_name], entity_type,
                plan.to_insert, batch_size,
            )
        entries_plan = plans.get("registry_entries")
        definition_entries = [
            e for e in (entries_plan.to_insert if entries_plan else [])
            if _is_definition_entry(e)
        ]
        entries_db, entries_coll = COLLECTION_MAP["registry_entries"]
        await self._merge_insert_rows(
            namespace, self._mongo[entries_db][entries_coll],
            "registry_entries", definition_entries, batch_size,
        )
        # Their keys are claimed as they are written, so a merge stopped at a
        # later gate leaves no entry it wrote unclaimed; the claims are
        # reported with the rest's, once per namespace (_apply_merge).
        if definition_entries:
            self._held_claims[namespace] = await self._claim_inserted_entries(
                namespace, definition_entries
            )

    async def _write_merge_types(
        self,
        namespace: str,
        plans: dict[str, EntityPlan],
        doc_groups: dict[str, list[dict[str, Any]]],
        other_entries: list[dict[str, Any]],
        *,
        on_clash: str,
        older_versions: str,
        batch_size: int,
        streamed: _StreamedDocuments | None,
    ) -> None:
        """Each planned type's rows but the definitions', in
        MERGE_ENTITY_ORDER (the definitions are written already)."""
        for entity_type in MERGE_ENTITY_ORDER:
            plan = plans.get(entity_type)
            if plan is None or entity_type in _MERGE_DEFINITION_TYPES:
                continue
            db_name, coll_name = COLLECTION_MAP[entity_type]
            collection = self._mongo[db_name][coll_name]
            if entity_type == "registry_entries":
                await self._merge_insert_rows(
                    namespace, collection, entity_type, other_entries, batch_size,
                )
                continue
            if entity_type != "documents":
                await self._merge_insert_rows(
                    namespace, collection, entity_type, plan.to_insert, batch_size,
                )
                continue
            await self._merge_documents(
                namespace, collection, plan, doc_groups, on_clash=on_clash,
                older_versions=older_versions, batch_size=batch_size, streamed=streamed,
            )

    async def _recount_file_references(self, namespace: str) -> None:
        """Recount the reference_count (and the status that follows it) of
        every file this merge can have changed: the files of the namespace,
        and every file its documents reference, wherever that file lives.

        A merge writes documents as raw rows, so counts are recomputed
        afterwards rather than adjusted, by the rule document writes keep
        (document_service._update_file_reference_counts): a file's count is
        the number of file_references entries naming it across the head
        version of each document, in any namespace — one per entry, so a
        head that names a file in two fields holds it twice. The head is a
        document's highest active version; an older version that
        older_versions=keep leaves active is not counted, since an edit or a
        delete of the document releases only its head's references. Files no
        document of this namespace references and that live elsewhere are
        never read or written. Every id list is sent in batches."""
        files_db, files_coll = COLLECTION_MAP["files"]
        docs_db, docs_coll = COLLECTION_MAP["documents"]
        files = self._mongo[files_db][files_coll]
        docs = self._mongo[docs_db][docs_coll]

        touched: set[str] = {
            str(f) for f in await files.distinct("file_id", {"namespace": namespace}) if f
        }
        touched |= {
            str(f) for f in await docs.distinct(
                "file_references.file_id", {"namespace": namespace},
            ) if f
        }
        if not touched:
            return
        ids = sorted(touched)
        counts = await self._head_file_reference_counts(docs, ids)

        recounted = status_only = 0
        for start in range(0, len(ids), _RECOUNT_BATCH):
            async for f in files.find(
                {"file_id": {"$in": ids[start:start + _RECOUNT_BATCH]}},
                {"file_id": 1, "reference_count": 1, "status": 1},
            ):
                update = _recounted_file(f, counts.get(str(f.get("file_id")), 0))
                if update:
                    await files.update_one({"_id": f["_id"]}, {"$set": update})
                    if "reference_count" in update:
                        recounted += 1
                    else:
                        status_only += 1
        if recounted or status_only:
            self._emit(
                "phase_files",
                f"[{namespace}] merge: {recounted} file reference count(s) recounted "
                f"and {status_only} file status(es) corrected from the documents "
                "(files in any namespace its documents reference)",
            )

    @staticmethod
    async def _head_file_reference_counts(docs: Any, ids: list[str]) -> dict[str, int]:
        """Per file id, its file_references entries across the head version
        of each document that holds one of ``ids`` in an active version."""
        holders: set[str] = set()
        for start in range(0, len(ids), _RECOUNT_BATCH):
            holders |= {
                str(d) for d in await docs.distinct("document_id", {
                    "status": "active",
                    "file_references.file_id": {"$in": ids[start:start + _RECOUNT_BATCH]},
                }) if d
            }
        wanted = set(ids)
        counts: dict[str, int] = {}
        documents = sorted(holders)
        for start in range(0, len(documents), _RECOUNT_BATCH):
            async for row in docs.aggregate([
                {"$match": {"status": "active",
                            "document_id": {"$in": documents[start:start + _RECOUNT_BATCH]}}},
                {"$sort": {"document_id": 1, "version": -1}},
                {"$group": {"_id": "$document_id",
                            "refs": {"$first": "$file_references.file_id"}}},
            ]):
                for file_id in row.get("refs") or []:
                    if file_id and str(file_id) in wanted:
                        counts[str(file_id)] = counts.get(str(file_id), 0) + 1
        return counts

    async def _template_versioned_flags(
        self, namespace: str, template_ids: list[str | None]
    ) -> dict[str, bool]:
        """``versioned`` per template — immutable after create, so any row of
        a template answers for all its versions. A document may be pinned to a
        template in another namespace (a shared one); a template_id is a
        canonical id, so the ids the target namespace does not hold are looked
        up wherever they live."""
        wanted = [t for t in template_ids if t]
        flags: dict[str, bool] = {}
        if not wanted:
            return flags
        db_name, coll_name = COLLECTION_MAP["templates"]
        templates = self._mongo[db_name][coll_name]
        projection = {"template_id": 1, "versioned": 1}
        async for row in templates.find(
            {"namespace": namespace, "template_id": {"$in": wanted}}, projection,
        ):
            flags[row.get("template_id")] = row.get("versioned", True)
        elsewhere = [t for t in wanted if t not in flags]
        if elsewhere:
            async for row in templates.find({"template_id": {"$in": elsewhere}}, projection):
                flags.setdefault(row.get("template_id"), row.get("versioned", True))
        return flags

    async def _check_namespace_exists(self, namespace: str) -> None:
        """Merge inverts the empty-target precondition: the namespace must be
        there. Creating it would mean there is nothing to merge into, which is
        a plain restore."""
        ns_doc = await self._mongo[_DB_REGISTRY]["namespaces"].find_one(
            {"prefix": namespace}
        )
        if ns_doc is None:
            raise RestoreEngineError(
                f"Namespace '{namespace}' does not exist — merge restores into "
                "an existing namespace. Use a plain restore to create it from "
                "this archive."
            )

    async def _check_merge_reporting_precondition(self, namespace: str) -> None:
        """Reporting must be usable, but a populated schema is expected here.

        The plain restore refuses a non-empty reporting schema because stale
        tables would shadow restored data. A merge is *supposed* to land in a
        live namespace, so the same finding is normal; only unusable
        bookkeeping — which would make the merge complete with a silently
        broken reporting layer — still refuses.
        """
        reporting = self._gate_can_ask(namespace)
        if reporting is None:
            return
        parity = self._gate_parity(
            namespace, await reporting.parity(namespace, include_counts=False),
        )
        if parity is None:
            return
        if not parity.get("bookkeeping_tables_ok", True):
            raise RestoreEngineError(
                f"Reporting bookkeeping tables are unusable: "
                f"{parity.get('bookkeeping_error')} — the merge would complete "
                "with a silently broken reporting layer. Remediate first."
            )
        if not parity.get("schema_present"):
            self._emit(
                "warning",
                f"[{namespace}] has no reporting schema yet — the merge will "
                "create it, but a live namespace without one means reporting "
                "was never synced here. Verify after the merge.",
            )

    async def _report_namespace_config_drift(
        self, namespace: str, ns_config: NamespaceConfig | None
    ) -> None:
        """Compare the archive's namespace config against the live one.

        Merge never applies it: the target namespace is live and its
        configuration belongs to whoever is running it, not to an archive
        taken at some earlier point. Drift is still worth naming — an
        id_config or isolation_mode that has moved changes how the merged
        data will behave.
        """
        if ns_config is None:
            return
        live = await self._mongo[_DB_REGISTRY]["namespaces"].find_one(
            {"prefix": namespace}
        )
        if live is None:
            return

        drift: list[str] = []
        for field_name, archived in (
            ("isolation_mode", ns_config.isolation_mode),
            ("id_config", ns_config.id_config),
            ("allowed_external_refs", ns_config.allowed_external_refs),
            ("deletion_mode", ns_config.deletion_mode),
            ("inbound_references", ns_config.inbound_references),
        ):
            if archived is None:
                continue
            current = live.get(field_name)
            if current != archived:
                drift.append(f"{field_name}: target={current!r} archive={archived!r}")

        if drift:
            self._emit(
                "warning",
                f"[{namespace}] namespace config differs from the archive's "
                f"({'; '.join(drift)}) — the target's config is kept; a merge "
                "never applies the archive's.",
            )

    def _archive_namespaces(
        self, reader: ArchiveReader, manifest: Any
    ) -> list[str]:
        """The namespaces an archive actually carries, or a loud failure.

        Belt behind the endpoint's synchronous 400: a pre-v3 archive is flat,
        so every namespaces/<ns>/<entity>.jsonl read would find nothing and the
        job would complete "successfully" having written zero entities.

        A manifest may also *claim* 3.x yet carry no namespaces/ subtree
        (hand-assembled or truncated zip). ``namespace_prefixes()`` can be
        non-empty from the manifest alone, so the actual layout is checked too
        — otherwise the same silent zero-entity run happens.

        The one archive that legitimately has no subtree is a backup of
        namespaces holding no entities: the writer skips empty entity files,
        so only the manifest remains. It is told apart from a truncated zip by
        the manifest itself listing its namespaces with every count at zero.
        A manifest without that list (a legacy shape, or a derived archive that
        dropped its empty namespaces) proves nothing and is still refused, and
        so does one that leaves out the counts, of the archive or of any
        namespace: the model reads an absent count as zero, and absence
        declares nothing. The format must be stated, as 3 or 3.N
        (Manifest.is_v3).
        """
        if not manifest.is_v3():
            raise RestoreEngineError(
                f"Archive is format {manifest.format_label()} — the restore "
                "engine reads the v3 layout. Convert it first: "
                "python -m wip_toolkit convert-archive <src> <dst>"
            )
        if not reader.list_namespaces() and not _declares_only_empty(manifest):
            raise RestoreEngineError(
                "Archive manifest claims v3 but the zip has no namespaces/ "
                "tree — malformed archive, nothing to restore"
            )
        # The restore route admin-checks namespaces by this same rule
        # (backup_service.read_archive_restore_scope); change both together.
        namespaces: list[str] = manifest.namespace_prefixes() or reader.list_namespaces()
        if not namespaces:
            raise RestoreEngineError("Archive contains no namespaces to restore")
        # A prefix becomes a path segment of the Registry URLs the restore
        # calls: one that is not a single segment ("", "../x") is refused.
        unsafe = [p for p in namespaces if not is_safe_segment(p)]
        if unsafe:
            raise RestoreEngineError(
                f"Archive names namespaces that are not one path segment: {unsafe!r}"
            )
        return namespaces

    def _resolve_targets(
        self,
        reader: ArchiveReader,
        manifest: Any,
        target_namespace: str,
        *,
        allow_redirect: bool = False,
        namespace_map: dict[str, str] | None = None,
    ) -> list[tuple[str, str]]:
        """Validate the archive's shape and pair each source namespace with
        its target. Shared by every mode that reads an archive.

        A plain restore writes each namespace to itself and rejects a
        different target: it preserves everything verbatim, and the archived
        entities and composite keys embed the source namespace, so writing
        them elsewhere would produce records still carrying it.

        A merge may redirect (``allow_redirect``): ``target_namespace`` names
        the one destination of a single-namespace archive, ``namespace_map``
        a destination per namespace of a multi-namespace archive (see
        :meth:`_mapped_targets`). A redirect rewrites the namespace on every
        entity and rehashes the composite keys that embed it, which is what
        makes "fold NS2's archive into NS1" work. The IDs still have to be
        free — see :meth:`_check_ids_are_free`.
        """
        source_namespaces = self._archive_namespaces(reader, manifest)

        if namespace_map:
            return self._mapped_targets(
                source_namespaces, target_namespace, namespace_map, allow_redirect
            )
        if target_namespace:
            if len(source_namespaces) > 1:
                raise RestoreEngineError(
                    "target_namespace override is not supported for a "
                    "multi-namespace archive; each namespace restores "
                    "to itself."
                )
            if target_namespace != source_namespaces[0]:
                if allow_redirect:
                    return [(source_namespaces[0], target_namespace)]
                raise RestoreEngineError(
                    f"target_namespace '{target_namespace}' differs from "
                    f"the archive's namespace '{source_namespaces[0]}' — "
                    "an ID-preserving restore cannot re-namespace data. "
                    "Restore to the archive's own namespace, or merge it into "
                    "the namespace you want it in."
                )
        return [(ns, ns) for ns in source_namespaces]

    def _mapped_targets(
        self,
        sources: list[str],
        target_namespace: str,
        namespace_map: dict[str, str],
        allow_redirect: bool,
    ) -> list[tuple[str, str]]:
        """The (source, target) pairs a namespace_map asks for.

        Only a mode that can re-namespace may use one: an id-preserving
        restore writes the archived rows verbatim, and they carry their
        namespace in their entities and composite keys. What a map then has to
        satisfy — one destination per source, exact coverage — is
        :func:`merge_map_targets`, shared with the HTTP door.
        """
        if not allow_redirect:
            raise RestoreEngineError(
                "namespace_map redirects namespaces, which an id-preserving "
                "restore cannot do — it writes each namespace to itself."
            )
        try:
            return merge_map_targets(sources, target_namespace, namespace_map)
        except NamespaceMapError as exc:
            raise RestoreEngineError(str(exc)) from exc

    @staticmethod
    def _claim_rows_for(
        entries: list[dict[str, Any]], now: datetime
    ) -> list[dict[str, Any]]:
        """Derive the claim rows a batch of registry entries implies.

        One per entry primary key, one per active embedded synonym. Synonyms carry
        their own namespace/entity_type — a synonym may live in a different
        namespace than the entry it points at — so claims are keyed from the
        synonym's fields, not the owner's.

        An empty hash means "this entity opts out of dedup" (legacy template
        entries, identity-less documents). The claims unique index exempts it
        and so does this.
        """
        rows: list[dict[str, Any]] = []
        for entry in entries:
            # An entry merged into another claims no primary key, whatever
            # its hash says (wip_auth.composite_key.claims_primary_key).
            pairs = [(
                entry.get("namespace"),
                entry.get("entity_type"),
                entry.get("primary_composite_key_hash"),
                "primary",
            )] if claims_primary_key(
                entry.get("merged_into"), entry.get("primary_composite_key_hash"),
            ) else []
            pairs += [
                (
                    syn.get("namespace"),
                    syn.get("entity_type"),
                    syn.get("composite_key_hash"),
                    "synonym",
                )
                for syn in entry.get("synonyms", [])
                # An inactive synonym belongs to a retired entity: recorded,
                # but it holds no claim.
                if isinstance(syn, dict) and syn.get("status") != "inactive"
            ]
            for ns, entity_type, key_hash, kind in pairs:
                if not key_hash or not ns or not entity_type:
                    continue
                rows.append({
                    "namespace": ns,
                    "entity_type": entity_type,
                    "composite_key_hash": key_hash,
                    "owner_entry_id": entry.get("entry_id"),
                    "kind": kind,
                    "state": "confirmed",
                    "created_at": now,
                })
        return rows

    async def _insert_claims(
        self, namespace: str, claim_rows: list[dict[str, Any]]
    ) -> tuple[int, int]:
        """Insert derived claims. Returns (claimed, taken_by_other).

        A duplicate is one of two things and they are told apart before
        anything is said: the key is already claimed by *this* entry (the
        rebuild is simply idempotent, and a merge into a namespace that
        already has claims hits this on every row) or by a *different* one,
        which means the incumbent keeps the key and the entry sharing it is
        not gate-protected. Only the second is worth a warning, and neither
        fails a restore whose data is already committed.
        """
        from pymongo.errors import BulkWriteError

        if not claim_rows:
            return (0, 0)

        claims_db, claims_coll_name = CLAIMS_COLLECTION
        claims = self._mongo[claims_db][claims_coll_name]
        try:
            result = await claims.insert_many(claim_rows, ordered=False)
            return (len(result.inserted_ids), 0)
        except BulkWriteError as exc:
            write_errors = exc.details.get("writeErrors", [])
            duplicates = [e for e in write_errors if e.get("code") == 11000]
            if len(duplicates) != len(write_errors):
                raise RestoreEngineError(
                    f"Claim rebuild failed for namespace '{namespace}': "
                    f"{write_errors[0].get('errmsg', 'unknown error')}"
                ) from exc
            mine = 0
            for write_error in duplicates:
                rejected = write_error.get("op") or claim_rows[write_error["index"]]
                incumbent = await claims.find_one({
                    "namespace": rejected["namespace"],
                    "entity_type": rejected["entity_type"],
                    "composite_key_hash": rejected["composite_key_hash"],
                })
                if incumbent and incumbent.get("owner_entry_id") == rejected["owner_entry_id"]:
                    mine += 1
            return (len(claim_rows) - len(duplicates), len(duplicates) - mine)

    async def _claim_inserted_entries(
        self, namespace: str, entries: list[dict[str, Any]]
    ) -> tuple[int, int]:
        """Claim the keys of registry entries as they are written.

        Derived inline rather than by re-reading the collection afterwards:
        each entry is already in hand at this point, and a namespace-wide
        re-scan is pure waste on top of the inserts that are genuinely
        required.
        """
        rows = self._claim_rows_for(entries, datetime.now(UTC))
        return await self._insert_claims(namespace, rows)

    def _report_claims(
        self, namespace: str, claimed: int, taken_by_other: int
    ) -> None:
        logger.info(
            "Claimed %d composite key(s) for namespace %s (%d owned by other "
            "entries)", claimed, namespace, taken_by_other,
        )
        if taken_by_other:
            self._emit(
                "warning",
                f"[{namespace}] {taken_by_other} composite key(s) were already "
                "claimed by other entries and were left with their existing "
                "owner — the entries sharing those keys are not gate-protected. "
                "Review with the Registry's claim reconcile.",
            )
        elif claimed:
            self._emit(
                "phase_claims",
                f"[{namespace}] claimed {claimed} composite key(s)",
            )

    async def _refuse_document_ids_held_elsewhere(
        self,
        reader: ArchiveReader,
        targets: list[tuple[str, str]],
        *,
        skip_documents: bool,
        mode: str,
    ) -> None:
        """Refuse an ID-preserving run that would leave one document_id in two
        namespaces, before anything is written.

        A document_id is unique install-wide (docs/uniqueness-and-identity.md
        Tier 1), and the store indexes it that way — but neither guard stands on
        this path: the run writes the archive's rows straight to MongoDB, and
        documents go BEFORE the Registry entries whose global index does refuse.
        A collision therefore used to land first and fail last, leaving the id in
        two namespaces, after which every resolution by id alone (get, soft
        delete, hard delete) answers from whichever row Mongo returns — and a
        hard delete asks ``deletion_mode`` of that row's namespace, one nobody
        named.

        Two ways the run creates the state itself: an id some other namespace on
        this install already holds, and one the archive carries under two of the
        namespaces the run writes.
        """
        if skip_documents:
            return
        claimed: dict[str, str] = {}
        for src, tgt in targets:
            ids = [
                str(row["document_id"])
                for row in reader.read_entities("documents", namespace=src) or []
                if row.get("document_id")
            ]
            shared = next((doc_id for doc_id in ids if doc_id in claimed), None)
            if shared is not None:
                raise RestoreEngineError(
                    _shared_document_id_error(
                        mode, src, tgt,
                        f"document_id '{shared}' is carried by both "
                        f"'{claimed[shared]}' and '{src}'",
                    )
                )
            await self._refuse_ids_held_on_installation(mode, src, tgt, ids)
            if len(targets) > 1:
                claimed.update(dict.fromkeys(ids, src))

    # The ids of one archived namespace, matched against the store in batches:
    # past a few hundred, a single $in outgrows one BSON document.
    _DOCUMENT_ID_BATCH = 500

    async def _refuse_ids_held_on_installation(
        self, mode: str, src: str, tgt: str, ids: list[str]
    ) -> None:
        """Refuse the archived document ids this install already holds outside
        the namespace this pair writes to."""
        if not ids:
            return
        db_name, coll_name = COLLECTION_MAP["documents"]
        collection = self._mongo[db_name][coll_name]
        taken: list[dict[str, Any]] = []
        for start in range(0, len(ids), self._DOCUMENT_ID_BATCH):
            batch = ids[start:start + self._DOCUMENT_ID_BATCH]
            async for row in collection.find(
                {"document_id": {"$in": batch}, "namespace": {"$ne": tgt}},
                {"document_id": 1, "namespace": 1},
            ):
                taken.append(row)
                if len(taken) >= 5:
                    break
            if len(taken) >= 5:
                break
        if not taken:
            return
        detail = "; ".join(
            f"{row['document_id']} (already in '{row['namespace']}')" for row in taken[:5]
        )
        raise RestoreEngineError(
            _shared_document_id_error(
                mode, src, tgt,
                f"its documents are still held on this instance in another "
                f"namespace: {detail}",
            )
        )

    async def _check_namespace_empty(self, namespace: str) -> None:
        """Verify no data exists for this namespace across all collections."""
        non_empty: list[str] = []
        for _entity_type, (db_name, coll_name) in COLLECTION_MAP.items():
            count = await self._mongo[db_name][coll_name].count_documents(
                {"namespace": namespace}, limit=1
            )
            if count > 0:
                non_empty.append(f"{db_name}.{coll_name}")

        if non_empty:
            raise RestoreEngineError(
                f"Namespace '{namespace}' is not empty. "
                f"Found data in: {', '.join(non_empty)}. "
                "Restore requires an empty namespace."
            )

    def _dry_run_report(
        self,
        reader: ArchiveReader,
        targets: list[tuple[str, str]],
        entry_by_prefix: dict[str, Any],
        restore_order: list[str],
        *,
        skip_documents: bool,
        skip_files: bool,
        dropped: Any = None,
    ) -> None:
        """Emit what a real run would restore, then complete without writing.

        Counts are what the real run writes (_would_restore): the manifest's
        per-namespace entry when nothing is left out, else the archive's rows
        less the skipped types and the dropped edges. All preconditions
        have already run at this point — a dry run that reaches this method
        would have started writing if it were a real run.
        """
        for src, tgt in targets:
            entry = entry_by_prefix.get(src)
            parts: list[str] = []
            for entity_type in restore_order:
                if skip_documents and entity_type == "documents":
                    parts.append("documents=skipped")
                    continue
                if skip_files and entity_type == "files":
                    parts.append("files=skipped")
                    continue
                count = _would_restore(
                    reader, entry, src, entity_type,
                    _skipped_types(skip_documents, skip_files), dropped,
                )
                parts.append(f"{entity_type}={count}")
            self._emit(
                "phase_dry_run",
                f"[{tgt}] dry run — would restore: {', '.join(parts)} "
                "(plus rebuilt composite-key claims)",
            )

        self._emit(
            "complete",
            "Dry run complete — preconditions passed, no changes made",
            percent=100,
            details=self.result,
        )

    # -- Reporting verification (restore-verification design) ---------------
    #
    # A restore never stops on reporting once its documents are written: the
    # documents are what a restore protects, and the reporting tables are
    # derived from them. Of the two reporting checks, only the one before any
    # write can refuse the job — _check_reporting_precondition, over stale or
    # unusable reporting tables. Verification is the one phase after the
    # documents, and it records what reporting-sync says rather than judging
    # the layer here.
    #
    # Poll pacing: the batch sync of a full document set takes minutes for a
    # large namespace, so the wait follows progress — it lasts while reporting
    # rows keep landing and gives up after _REPORTING_SYNC_STALL_S without a
    # change, or at the overall cap. Exceeding either delays only the verdict,
    # never the restore's data.
    _REPORTING_SYNC_STALL_S = 60
    _REPORTING_SYNC_MAX_S = 1800
    _REPORTING_POLL_INTERVAL_S = 3

    def _reporting_unavailable(self, namespace: str, what: str) -> None:
        """Disable further reporting phases and surface why, loudly once. The
        verdict is unverified, not failed: nobody looked."""
        self._emit(
            "warning",
            f"[{namespace}] reporting-sync unreachable during {what} — "
            "reporting verification skipped for this restore. The restore's data "
            "is complete in MongoDB; once reporting-sync is back, re-run the batch "
            f"sync ({_resync_command(namespace, _UNVERIFIED)}) and check "
            f"GET /api/reporting-sync/parity?namespace={namespace}",
        )
        self._set_reporting_verdict(
            namespace, _UNVERIFIED, f"reporting-sync unreachable during {what}"
        )
        self._reporting = None
        self._reporting_off = True

    def _reporting_refused(self, namespace: str, what: str, parity: dict[str, Any]) -> str:
        """reporting-sync answered and would not run this check.

        A refusal is one namespace's news, not the run's: the service is up and
        may answer the next question, so nothing is switched off here. What the
        refusal costs is the check that did not run, and that is named — for
        this namespace in the warning, and for the whole run in the summary the
        validation phase ends with. The verdict itself is left to the phase that
        owns it (the verification after the documents), which asks again.
        Returns the one line saying why.
        """
        reason = _reason_line(_parity_reasons(parity)) or f"HTTP {parity.get('http_status')}"
        self._emit(
            "warning",
            f"[{namespace}] reporting-sync refused the {what}: {reason} — this "
            "namespace's reporting layer was not checked. Reporting stays in "
            "service for the rest of the run.",
        )
        return reason

    def _note_precondition_unchecked(self, namespace: str, why: str) -> None:
        """Remember that this target's stale-reporting-schema gate did not run,
        so the validation phase can say which targets lost it."""
        self._precondition_unchecked.setdefault(namespace, why)

    def _gate_can_ask(self, namespace: str) -> ReportingSyncClient | None:
        """The reporting-sync this gate may ask, or None when it may not.

        None when reporting is off because the service stopped answering
        earlier — a gate this target never got, and it is recorded as one — or
        when the engine was built without a client, which has nothing to ask
        and records nothing. Production always injects a client, so a real
        install without reporting-sync loses the answer and is warned about;
        only tests build the engine without one."""
        if self._reporting is None and self._reporting_off:
            self._note_precondition_unchecked(
                namespace, "reporting-sync stopped answering earlier in this run",
            )
        return self._reporting

    def _gate_parity(
        self, namespace: str, parity: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """The parity answer this gate can act on, or None when it got none.

        A service that gave no answer costs the run its reporting checks; a
        service that answered and refused costs only this namespace, since it
        will hear the next question. Either way the gate did not run here, and
        that is recorded rather than passed over."""
        if parity is None:
            self._reporting_unavailable(namespace, "precondition check")
            self._note_precondition_unchecked(namespace, "reporting-sync did not answer")
            return None
        if is_refused(parity):
            self._note_precondition_unchecked(
                namespace, self._reporting_refused(namespace, "precondition check", parity),
            )
            return None
        return parity

    def _name_unchecked_preconditions(self) -> None:
        """One warning naming every target whose stale-schema gate did not run.

        It is the only gate that refuses a restore over reporting tables left
        behind by an earlier life of the namespace, and those tables shadow the
        restored data while looking complete. A run that lost the gate for some
        targets must not read as a run that held it for all."""
        if not self._precondition_unchecked:
            return
        named = "; ".join(f"{ns}: {why}" for ns, why in self._precondition_unchecked.items())
        self._emit(
            "warning",
            f"the stale-reporting-schema precondition did not run for "
            f"{len(self._precondition_unchecked)} target(s) — {named}. Check "
            "GET /api/reporting-sync/parity?namespace=<ns> for each before "
            "trusting its reporting tables.",
        )

    def _set_reporting_verdict(
        self,
        namespace: str,
        status: str,
        reason: str | None = None,
        reasons: list[dict[str, Any]] | None = None,
    ) -> None:
        """Record one namespace's reporting verdict: the status, one line saying
        why, and reporting-sync's findings behind it. The first verdict stands:
        reporting-sync going away mid-restore must not overwrite a namespace
        that was already verified."""
        self._reporting_verdicts.setdefault(
            namespace, {"status": status, "reason": reason, "reasons": reasons or []}
        )

    def _finish_reporting_verification(
        self, namespaces: list[str], unchecked_reason: str
    ) -> None:
        """Put the reporting verdict on the result: one per namespace the run
        wrote — the run's own phase recorded it, otherwise nothing was
        verified — and the worst of them as the overall status, so a script can
        tell "verified" from "gave up" without reading warnings."""
        for namespace in dict.fromkeys(namespaces):
            self._set_reporting_verdict(namespace, _UNVERIFIED, unchecked_reason)
        verdicts = {
            ns: v for ns, v in self._reporting_verdicts.items() if ns in namespaces
        }
        overall = max(
            (v["status"] for v in verdicts.values()),
            key=_VERDICT_RANK.__getitem__,
            default=_UNVERIFIED,
        )
        self.result["reporting_verification"] = {
            "status": overall, "namespaces": verdicts,
        }

    async def _check_reporting_precondition(
        self, namespace: str, drop_stale: bool, *, dry_run: bool = False
    ) -> None:
        """The namespace's reporting schema must be absent/empty before restore.

        Stale tables would shadow the restored data (a complete-looking but
        dead copy). With ``drop_stale`` the stale schema is dropped after the
        operator's explicit opt-in; without it, the restore refuses and names
        the flag. A bookkeeping-table shape problem also fails here — loudly,
        before anything is written — instead of surfacing as per-type sync
        failures afterwards.

        A dry run still *fails* on the same conditions a real run would refuse
        (that is the information a dry run exists to surface), but never
        mutates: with ``drop_stale`` set it reports the schema that would be
        dropped instead of dropping it.

        A parity question that got no answer, or an answer that refused, leaves
        this gate unmade for this namespace: recorded as such, and named with the
        others at the end of the phase. It does not switch reporting off for the
        run — a service that refused one namespace answers the next.
        """
        reporting = self._gate_can_ask(namespace)
        if reporting is None:
            return
        parity = self._gate_parity(
            namespace, await reporting.parity(namespace, include_counts=False),
        )
        if parity is None:
            return
        if not parity.get("bookkeeping_tables_ok", True):
            raise RestoreEngineError(
                f"Reporting bookkeeping tables are unusable: "
                f"{parity.get('bookkeeping_error')} — restore would complete "
                "with a silently empty reporting layer. Remediate first."
            )
        if parity.get("schema_present") and parity.get("table_count", 0) > 0:
            if not drop_stale:
                raise RestoreEngineError(
                    f"Reporting schema '{parity.get('schema_name')}' already "
                    f"holds {parity.get('table_count')} table(s) for namespace "
                    f"'{namespace}' — stale reporting data would shadow the "
                    "restore. Re-run with drop_stale_reporting=true to drop "
                    "it, or clear it manually."
                )
            if dry_run:
                self._emit(
                    "phase_dry_run",
                    f"[{namespace}] dry run — stale reporting schema "
                    f"({parity.get('table_count')} table(s)) would be dropped "
                    "(drop_stale_reporting is set)",
                )
                return
            if not await reporting.drop_namespace_schema(namespace):
                raise RestoreEngineError(
                    f"Could not drop stale reporting schema for '{namespace}' "
                    "(drop_stale_reporting was set) — refusing to restore "
                    "over shadowed reporting data."
                )
            self._emit(
                "phase_reporting_drop",
                f"[{namespace}] dropped stale reporting schema "
                f"({parity.get('table_count')} table(s))",
            )

    async def _reporting_phase_verify(
        self, namespace: str, *, skip_documents: bool
    ) -> None:
        """The restore's one reporting phase, after the documents: trigger the
        namespace batch sync, and record reporting-sync's verdict on the job.

        Reporting-sync computes the verdict and its per-template reasons — it
        owns the tables and knows its own jobs. This engine records what it is
        told and re-derives no verdict of its own.

        Nothing here halts the restore: the documents are what a restore
        protects, and the tables are derived from them, so a namespace whose
        reporting tables were missing for the whole restore ends up complete
        once the batch sync lands. A ``failed`` or ``unverified`` verdict
        reporting-sync answers with is therefore a warning naming the re-sync
        to run, never a halt that leaves the namespace half-written — and so is
        an outage, which warns once for the run. The verdicts this phase
        records without an answer to record stay silent: documents skipped, no
        reporting-sync to ask, an answer carrying no verdict. The gate that can
        refuse a job is the precondition before any write, not this phase.

        The wait is for the sync to settle, not for a green answer: it lasts
        while reporting-sync says the namespace is still syncing, which it stops
        saying once the tables already match, and then records the verdict as
        it stands.
        """
        if skip_documents:
            self._set_reporting_verdict(namespace, _UNVERIFIED, "documents were skipped")
            return
        if not self._reporting:
            self._set_reporting_verdict(
                namespace, _UNVERIFIED, "reporting-sync not reachable"
            )
            return
        self._emit(
            "phase_reporting_parity",
            f"[{namespace}] verifying the reporting layer",
        )
        if await self._reporting.trigger_batch_sync(namespace):
            self._reporting_synced.append(namespace)
        parity = await self._wait_for_reporting_sync(namespace, self._reporting)
        if parity is not None:
            self._record_reporting_verdict(namespace, parity)

    async def _wait_for_reporting_sync(
        self, namespace: str, reporting: ReportingSyncClient
    ) -> dict[str, Any] | None:
        """Poll parity while reporting-sync still has this namespace's sync in
        flight, and return the last answer (None once reporting-sync goes away,
        which records its own verdict).

        The service's own "still syncing" reason is what keeps the wait open:
        rows land page by page, so anything short of that is an answer this
        engine must not sit on. The stall and overall caps bound the wait for a
        sync that never finishes — progress is the namespace's reporting row
        count, so a sync that lands rows keeps its time and one that writes
        nothing is given up on.
        """
        clock = asyncio.get_event_loop()
        started = last_change = clock.time()
        last_rows: int | None = None
        while True:
            parity = await reporting.parity(namespace, include_counts=True)
            if parity is None:
                self._reporting_unavailable(namespace, "reporting verification")
                return None
            if not _sync_still_running(parity):
                return parity
            now = clock.time()
            rows = _parity_rows(parity)
            if rows != last_rows:
                last_rows, last_change = rows, now
                doc_rows = _parity_surface_rows(parity, "templates")
                term_rows = _parity_surface_rows(parity, "derived_tables")
                self._emit(
                    "phase_reporting_parity",
                    f"[{namespace}] reporting catching up: {doc_rows} of "
                    f"{_parity_expected(parity)} document rows, "
                    f"{term_rows} on the term tables (rows, plus terms with "
                    "name rows)",
                )
            if now - last_change >= self._REPORTING_SYNC_STALL_S:
                return _waited_out(
                    parity, f"no reporting rows written for "
                    f"{self._REPORTING_SYNC_STALL_S}s",
                )
            if now - started >= self._REPORTING_SYNC_MAX_S:
                return _waited_out(parity, f"still syncing after {self._REPORTING_SYNC_MAX_S}s")
            await asyncio.sleep(self._REPORTING_POLL_INTERVAL_S)

    def _record_reporting_verdict(
        self, namespace: str, parity: dict[str, Any]
    ) -> None:
        """Record reporting-sync's answer as this namespace's verdict: its
        status, its reasons, and one line saying why. The only thing added here
        is why the wait ended, when the wait ended on a cap."""
        reasons = _parity_reasons(parity)
        verdict = str(parity.get("verdict") or "")
        if verdict not in _VERDICT_RANK:
            # An answer with no verdict — an older reporting-sync, or one that
            # cannot say. Nothing was verified, and this engine computes no
            # verdict of its own.
            self._set_reporting_verdict(
                namespace, _UNVERIFIED, "reporting-sync gave no verdict", reasons,
            )
            return
        if verdict == _VERIFIED:
            self._set_reporting_verdict(namespace, _VERIFIED, None, [])
            self._emit(
                "phase_reporting_parity",
                f"[{namespace}] reporting verified "
                f"({len(parity.get('templates') or [])} template(s))",
            )
            return
        waited_out = parity.get("_waited_out")
        line = _reason_line(reasons)
        reason = f"{waited_out} ({line})" if waited_out else line
        self._set_reporting_verdict(namespace, verdict, reason, reasons)
        self._emit(
            "warning",
            f"[{namespace}] reporting {verdict}: {reason} — the restore's data is "
            "complete in MongoDB, and the reporting layer is derived from it. "
            f"Re-run the batch sync ({_resync_command(namespace, verdict)}) and check "
            f"GET /api/reporting-sync/parity?namespace={namespace}; the standing "
            "parity check may already be repairing it (GET "
            "/api/reporting-sync/parity/status).",
        )

    async def _upsert_namespace(
        self,
        namespace: str,
        ns_config: NamespaceConfig | None,
        *,
        preserve_id_config: bool = True,
        dry_run: bool = False,
    ) -> None:
        """Create or update the target namespace as the requester.

        A platform admin's restore upserts the archive's settings, as it
        always has. Anyone else never changes a namespace's settings: an
        existing namespace keeps its own, and one that does not exist is
        created with the requester's own credential (an API key or a login's
        bearer token), so the Registry applies its rules (the key that owns
        the prefix's reservation, or a caller holding admin on it, gets the
        reservation's settings; anyone else is refused). Every archive setting that is not applied is a job
        warning.

        ``preserve_id_config`` carries the source's id_config onto the target.
        That is correct for an id-preserving restore (the DR case): the archived
        ids are re-inserted unchanged and the copy should continue the source's
        minting sequence. A FRESH restore passes False, because it re-mints every
        id — inheriting a prefixed source scheme would re-mint the source's exact
        prefixed ids and collide with the live original on the global entry_id
        index, and stamp the copy's ids with the source's prefix. With it False
        the fresh target defaults to UUID7, or keeps its own config if the
        operator pre-created the target namespace.

        ``dry_run`` asks the Registry the same question with its dry_run
        flag: every refusal the real upsert would meet, and nothing written.
        This step is the one a restore takes as its requester, so a dry run
        that skipped it passed requests the real restore refused.
        """
        if preserve_id_config:
            self._warn_without_namespace_config(namespace, ns_config)
        body = self._namespace_body(ns_config, preserve_id_config=preserve_id_config)
        params = {"dry_run": "true"} if dry_run else None
        if self._requester.platform_admin:
            await self._admin_upsert_namespace(
                namespace, {**body, **self._actor_field()},
                self._requester_headers(namespace), dry_run=dry_run,
            )
            return

        import httpx

        url = f"{self._registry_url}/api/registry/namespaces/{namespace}"
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Existence is read with the service's key: the requester may hold
            # admin on a prefix that does not exist yet, and a read as the
            # requester could not tell that from having no access.
            resp = await client.get(url, headers={"X-API-Key": self._registry_api_key})
            if resp.status_code == 200:
                live = resp.json()
            elif resp.status_code == 404:
                create = {"description": body["description"]} if "description" in body else {}
                resp = await client.put(url, json={**create, **self._actor_field()}, params=params,
                                        headers={
                    **self._requester_headers(namespace),
                    "Content-Type": "application/json",
                })
                if resp.status_code not in (200, 201):
                    raise RestoreEngineError(
                        f"Failed to create namespace '{namespace}': "
                        f"{resp.status_code} — {resp.text}"
                    )
                live = resp.json()
                if not dry_run:
                    logger.info("Created namespace %s as the restore's requester", namespace)
            else:
                raise RestoreEngineError(
                    f"Failed to read namespace '{namespace}': {resp.status_code} — {resp.text}"
                )
        if "id_config" in body:
            live = {**live, "id_config": await self._comparable_id_config(
                namespace, body["id_config"], live, dry_run=dry_run,
            )}
        self._check_identity(namespace, body.get("namespace_id"), live)
        for field in _NAMESPACE_SETTINGS:
            if field in body and body[field] != live.get(field):
                self._emit("warning", (
                    f"Namespace '{namespace}': {field} {body[field]!r} from the archive "
                    f"was NOT applied (it is {live.get(field)!r} here); only a platform "
                    "admin changes a namespace's settings"
                ))

    async def _comparable_id_config(
        self, namespace: str, archived: dict[str, Any], live: dict[str, Any], *, dry_run: bool,
    ) -> dict[str, Any]:
        """The namespace's id_config in the form the archive holds it, to
        compare with the archived one.

        The archive holds id_config as stored; the Registry serves it with
        every entity type's default merged in, so the stored form is read
        back. A dry run created nothing to read back: it compares with what
        the Registry said it would create, served form, on the archive's own
        keys."""
        stored = await self._mongo[_DB_REGISTRY]["namespaces"].find_one(
            {"prefix": namespace}, {"id_config": 1}
        )
        if stored is None and dry_run:
            return _served_on_archived_keys(archived, live.get("id_config") or {})
        return cast(dict[str, Any], (stored or {}).get("id_config") or {})

    def _warn_without_namespace_config(self, namespace: str, ns_config: NamespaceConfig | None) -> None:
        """An archive backed up while its namespace had no Registry record
        carries no config, so no id: nothing says which namespace it was, and
        restoring it is not a re-creation."""
        if ns_config is None:
            self._emit("warning", (
                f"Namespace '{namespace}': the archive records no namespace config, "
                "so no namespace id; the namespace is restored under the id and "
                "settings this install gives it, not as the archived namespace"
            ))

    def _requester_headers(self, namespace: str) -> dict[str, str]:
        """The credential a namespace create or configure goes out with: the
        requester's own. Only the service acting as itself uses the
        service's key."""
        if self._requester.service:
            return {"X-API-Key": self._registry_api_key}
        if self._requester.credential is None:
            raise RestoreEngineError(
                f"Namespace '{namespace}': a restore creates and configures "
                "namespaces with its requester's own credential, and this login's "
                "cannot be passed on (it arrived through a gateway). Start the "
                "restore with an API key or a direct login, or have a platform "
                "admin create the namespace first."
            )
        return dict(self._requester.credential)

    def _actor_field(self) -> dict[str, str]:
        """The requester's name, sent as the upsert's ``updated_by``. The
        Registry keeps it as the namespace's ``actor_note``; ``created_by`` /
        ``updated_by`` are the caller the credential authenticates."""
        return {"updated_by": self._requester.actor} if self._requester.actor else {}

    @staticmethod
    def _namespace_body(
        ns_config: NamespaceConfig | None, *, preserve_id_config: bool
    ) -> dict[str, Any]:
        """The namespace settings the archive carries, as an upsert body."""
        body: dict[str, Any] = {}
        if ns_config:
            body["description"] = ns_config.description
            body["isolation_mode"] = ns_config.isolation_mode
            if preserve_id_config and ns_config.id_config:
                body["id_config"] = ns_config.id_config
            # An ID-preserving restore re-creates the archived namespace, so
            # it carries its id (applied only when the call creates it). A
            # fresh restore is a copy: a new namespace, a new id.
            if preserve_id_config:
                body["namespace_id"] = ns_config.namespace_id
            # None means the archive predates these manifest fields — omit
            # them so the PUT leaves an existing namespace's config untouched
            # instead of resetting it to platform defaults. An explicit value
            # (including an empty allowlist) round-trips.
            if ns_config.allowed_external_refs is not None:
                body["allowed_external_refs"] = ns_config.allowed_external_refs
            if ns_config.deletion_mode is not None:
                body["deletion_mode"] = ns_config.deletion_mode
            if ns_config.inbound_references is not None:
                body["inbound_references"] = ns_config.inbound_references
        return body

    async def _admin_upsert_namespace(
        self, namespace: str, body: dict[str, Any], credential: dict[str, str], *,
        dry_run: bool = False,
    ) -> None:
        """A platform admin's upsert: the archive's settings, as sent, with
        the requester's credential."""
        import httpx

        url = f"{self._registry_url}/api/registry/namespaces/{namespace}"
        headers = {**credential, "Content-Type": "application/json"}
        params = {"dry_run": "true"} if dry_run else None
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.put(url, json=body, params=params, headers=headers)
            if (
                resp.status_code == 400
                and "confirm_enable_deletion" in resp.text
                and "deletion_mode" in body
            ):
                # An existing retain-mode namespace cannot be flipped to full
                # without explicit confirmation — that guard is deliberate and
                # a restore must not bypass it silently. Apply the rest of the
                # config and surface the skipped field loudly instead of
                # aborting the data restore over a config nuance.
                skipped = body.pop("deletion_mode")
                warning = (
                    f"deletion_mode '{skipped}' NOT applied to existing "
                    f"namespace '{namespace}' — flipping retain to full "
                    "requires a manual PUT with confirm_enable_deletion=true"
                )
                logger.warning(warning)
                self._emit("warning", warning)
                resp = await client.put(url, json=body, params=params, headers=headers)
            if resp.status_code not in (200, 201):
                raise RestoreEngineError(
                    f"Failed to upsert namespace '{namespace}': "
                    f"{resp.status_code} — {resp.text}"
                )
        self._check_identity(namespace, body.get("namespace_id"), resp.json())
        if not dry_run:
            logger.info("Upserted namespace %s from manifest config", namespace)

    def _check_identity(
        self, namespace: str, archived_id: str | None, live: dict[str, Any],
    ) -> None:
        """Warn when the namespace restored into is not the archived one:
        the grants a system restore wrote for the archived namespace then
        stay orphaned."""
        for warning in live.get("warnings") or []:
            self._emit("warning", f"Namespace '{namespace}': {warning}")
        if archived_id and live.get("namespace_id") != archived_id:
            self._emit("warning", (
                f"Namespace '{namespace}' here is not the archived namespace (id "
                f"{live.get('namespace_id')} here, {archived_id} in the archive): the "
                "archive's data is restored into it, and grants a system restore "
                "wrote for the archived namespace stay orphaned"
            ))

    async def _insert_batch(
        self,
        collection: Any,
        batch: list[dict[str, Any]],
        entity_type: str,
    ) -> None:
        """Bulk insert a batch, handling partial failures.

        Rows arrive as parsed archive JSON, where every timestamp is an ISO
        string; the service models declare these fields as datetime and
        store BSON dates. Inserting the strings raw splits the corpus into
        two BSON types, and Mongo's type-bracketed comparisons then make
        timestamp filters silently skip whichever cohort mismatches the
        filter value's type. Re-hydrate top-level timestamp keys to
        datetime before insert so restored rows carry the same type the
        services write.
        """
        from pymongo.errors import BulkWriteError

        for row in batch:
            _rehydrate_timestamps(row)
            # A pre-names archive carries terms with legacy aliases /
            # translations fields. Def-store converts those only at ITS
            # startup, so restoring into a running def-store would leave
            # the rows unmigrated (names invisible to resolution) until
            # the next restart — convert at restore-write instead, with
            # the same rule def-store's migration applies: exact-match
            # dedupe, first occurrence wins, own-value echoes dropped.
            if entity_type == "terms" and "names" not in row:
                _convert_legacy_term_names(row)
            # An archive taken before the `archived` document status was
            # removed still carries it; it is a soft delete under another name.
            if entity_type == "documents":
                retire_archived_row(row)
            # A file's bytes live under its file id: every upload writes them
            # there, and a restore uploads the archive's blob there when the
            # archive carries one (a fresh restore under the re-minted id; a
            # file it carries none for is named on the job). The row must
            # point at the same key, or it serves another file's bytes (the
            # source's, on the same install), and deleting it deletes the
            # other's.
            if entity_type == "files" and row.get("file_id"):
                row["storage_key"] = row["file_id"]
            # The Registry answers value searches from search_values, which
            # it derives from the keys on every write it makes. A restore
            # that rewrote a key (a rehash, an id or namespace rewrite)
            # writes the row itself, so it derives them here: the archived
            # copy would still match the old values and miss the new ones.
            # An archive always carries the field; a row without it is left
            # as written.
            if entity_type == "registry_entries" and "search_values" in row:
                row["search_values"] = registry_search_values(row)
        try:
            await collection.insert_many(batch, ordered=False)
            self._record_rows_landed(len(batch))
        except BulkWriteError as exc:
            n_errors = len(exc.details.get("writeErrors", []))
            n_ok = len(batch) - n_errors
            logger.error(
                "Bulk insert for %s: %d succeeded, %d failed",
                entity_type, n_ok, n_errors,
            )
            self._record_rows_landed(n_ok)
            # For v1.0 restore into empty namespace, any failure is unexpected
            raise RestoreEngineError(
                f"Bulk insert failed for {entity_type}: "
                f"{n_errors} errors out of {len(batch)} documents. "
                f"First error: {exc.details['writeErrors'][0].get('errmsg', 'unknown')}"
            ) from exc

    # Entry ids sent to the Registry's counter advance per call.
    _ADVANCE_BATCH = 1000

    async def _advance_registry_counters(self, entry_ids: Iterable[str]) -> None:
        """Have the Registry raise its prefix counters past every one of these
        entry ids, before any of them is written.

        A restore or merge writes the entries it carries straight to the
        database, so the Registry never sees their IDs: a prefix it had
        already counted from (it reads a prefix's highest ID once per
        process) would mint them again, and a mint that collides with a
        restored ID fails. Raising a counter too far only skips numbers, so
        this runs before the first write, and a Registry that cannot do it
        stops the restore with nothing written (the Registry is the identity
        authority: an ID it has not accounted for is not written).
        """
        import httpx

        ids = list(dict.fromkeys(entry_ids))
        if not ids:
            return
        url = f"{self._registry_url}/api/registry/entries/advance-counters"
        headers = {"X-API-Key": self._registry_api_key, "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=120.0) as client:
            for start in range(0, len(ids), self._ADVANCE_BATCH):
                batch = ids[start:start + self._ADVANCE_BATCH]
                try:
                    resp = await client.post(
                        url, json=[{"entry_id": i} for i in batch], headers=headers,
                    )
                except httpx.HTTPError as exc:
                    raise RestoreEngineError(
                        f"The Registry could not be reached to account for the "
                        f"{len(ids)} entry ID(s) this run writes ({type(exc).__name__}); "
                        "nothing was written. Run it again once the Registry answers."
                    ) from exc
                _check_advance_answer(resp, batch)

    @staticmethod
    def _archive_file_checksums(reader: ArchiveReader) -> dict[str, str | None]:
        """file_id → checksum of every file row the archive carries."""
        out: dict[str, str | None] = {}
        namespaces: list[str | None] = list(reader.list_namespaces() or []) or [None]
        for ns in namespaces:
            for row in reader.read_entities("files", namespace=ns) or []:
                file_id = row.get("file_id")
                if file_id:
                    out[file_id] = row.get("checksum")
        return out

    @staticmethod
    def _archive_includes_files(reader: ArchiveReader) -> bool:
        """Whether the backup was made with its files: it then carries the
        bytes of every file it could read, and a file row without them is a
        file that lost its bytes, rather than one left out on request."""
        return bool(getattr(reader.read_manifest(), "include_files", False))

    @staticmethod
    def _checked_blob(
        reader: ArchiveReader, file_id: str, expected: str | None,
    ) -> tuple[bytes | None, str | None]:
        """The archive's bytes for a file, or None and why there are none to
        restore: ``missing`` (the archive carries none) or ``mismatched``
        (they do not match the file's recorded checksum: a file without bytes
        is honest, one with wrong bytes is not). It reads and hashes a whole
        blob, so it runs off the event loop, and emits nothing: the caller
        names the files on the job."""
        data: bytes | None = reader.read_blob(file_id)
        if data is None:
            logger.warning("Blob %s missing from archive; skipped", file_id)
            return None, "missing"
        if expected and hashlib.sha256(data).hexdigest() != expected:
            logger.warning("Blob %s does not match its checksum; not uploaded", file_id)
            return None, "mismatched"
        return data, None

    def _emit_restored_without_bytes(
        self, reader: ArchiveReader, without: dict[str, list[str]], *, dry_run: bool = False,
    ) -> None:
        """Name, one warning per reason, the files a restore writes without
        their bytes. Every file row is written whether its bytes come or
        not, so a file without them downloads as nothing until its bytes are
        uploaded again."""
        restored = "would be restored" if dry_run else "are restored"
        missing = (
            "the archive carries no bytes for them"
            if self._archive_includes_files(reader)
            else "the archive was made without files, so it carries no bytes for them"
        )
        for warning in _file_shortfall_warnings("", {
            f"{restored} without content: {missing}": without.get("missing", []),
            f"{restored} without content: the archive's bytes do not match their "
            "checksum": without.get("mismatched", []),
            f"{restored} without content in the archive, and the object store did not "
            "answer whether it still holds their bytes": without.get("unchecked", []),
        }):
            self._emit("warning", warning)

    async def _without_objects(self, file_ids: set[str]) -> tuple[list[str], list[str]]:
        """Of the files an archive carries no bytes for, the ones with no
        object under their id here either, and the ones the store could not
        be asked about. A plain restore or merge keeps a file's id, so an
        object this install still holds under it (one a deletion left in the
        store, say) still serves the file.

        For an archive made without files that is every file row, so the
        objects are asked about _BLOB_CHECK_CONCURRENCY at a time, with a
        progress line per batch. A store error on one object (anything but a
        plain "not there") does not stop the restore or its dry run: the file
        is named as unchecked."""
        assert self._storage is not None
        storage = self._storage
        ids = sorted(file_ids)
        if not ids:
            return [], []
        gate = asyncio.Semaphore(_BLOB_CHECK_CONCURRENCY)

        async def held(file_id: str) -> bool | None:
            async with gate:
                try:
                    return await storage.exists(file_id)
                except FileStorageError:
                    return None

        missing: list[str] = []
        unchecked: list[str] = []
        for start in range(0, len(ids), _BLOB_CHECK_BATCH):
            batch = ids[start:start + _BLOB_CHECK_BATCH]
            for file_id, there in zip(batch, await asyncio.gather(*map(held, batch)), strict=True):
                if there is None:
                    unchecked.append(file_id)
                elif not there:
                    missing.append(file_id)
            if len(ids) > _BLOB_CHECK_BATCH:
                done = min(start + _BLOB_CHECK_BATCH, len(ids))
                self._emit(
                    "phase_blobs", f"Checked {done}/{len(ids)} files the archive has no bytes for",
                    current=done, total=len(ids),
                )
        return missing, unchecked

    async def _blob_keys_holding_archive_bytes(
        self, reader: ArchiveReader, keys: dict[str, str],
    ) -> set[str]:
        """Which storage keys a restore is about to write already hold the
        bytes it would write there; checked before any of them is written.

        ``keys`` maps each storage key to the archived file whose bytes go
        under it, for files the restore is about to insert. A free key is
        written. A key a file record already points at belongs to that file
        (the restore inserts none it already has), and a key holding other
        bytes would have them replaced: either refuses the restore, before
        anything is uploaded. A key no record points at that holds the same
        bytes (left by a failed run of the same restore, say) is left as it
        is — there is nothing to write. Existence is asked with a HEAD rather
        than relied on from a conditional PUT, which a store may ignore.

        A store that cannot answer for a key (unreachable, or refusing the
        HEAD or the read) refuses the restore too, naming the key: whether
        the key is free is then unknown.
        """
        assert self._storage is not None
        present: set[str] = set()
        taken: list[str] = []
        for storage_key, file_id in keys.items():
            holding = await self._key_holding(reader, storage_key, file_id)
            if holding == "same":
                present.add(storage_key)
            elif holding == "taken":
                taken.append(storage_key)
        if taken:
            shown = ", ".join(taken[:10]) + (f" and {len(taken) - 10} more" if len(taken) > 10 else "")
            raise RestoreEngineError(
                f"{len(taken)} file key(s) this archive would write already hold "
                f"another file's bytes on this install: {shown}. A restore never "
                "writes over an existing file's bytes; nothing was uploaded."
            )
        return present

    async def _key_holding(self, reader: ArchiveReader, storage_key: str, file_id: str) -> str:
        """What ``storage_key`` holds against the archived file ``file_id``'s
        bytes: "free" (nothing, or the archive has no bytes to write there),
        "same" (the same bytes, and no file record uses it) or "taken"."""
        assert self._storage is not None
        try:
            if not await self._storage.exists(storage_key):
                return "free"
            # Reading the archive and hashing run on a worker thread, as
            # every other pass over the archive's bytes does.
            archived = await self._off_loop(_archived_blob_digest, reader, file_id)
            if archived is None:
                return "free"  # nothing would be written under this key
            if await self._key_has_file_record(storage_key):
                return "taken"
            stored = await self._storage.download(storage_key)
        except FileStorageNotFoundError:
            return "free"  # gone between the HEAD and the read
        except (FileStorageError, FileStorageUnavailableError) as exc:
            raise RestoreEngineError(
                f"The object store could not say whether file key {storage_key} is "
                f"free ({exc}); a restore never writes a key it has not checked, "
                "so nothing was written. Retry once the store answers."
            ) from exc
        same = await asyncio.to_thread(_sha256_digest, stored) == archived
        return "same" if same else "taken"

    async def _key_has_file_record(self, storage_key: str) -> bool:
        """Whether any file record, in any namespace, uses this storage key."""
        db_name, coll_name = COLLECTION_MAP["files"]
        return bool(await self._mongo[db_name][coll_name].count_documents(
            {"$or": [{"storage_key": storage_key}, {"file_id": storage_key}]}, limit=1,
        ))

    async def _restore_blobs(
        self,
        reader: ArchiveReader,
        namespace: str,
        *,
        only: set[str] | None = None,
        present: set[str] | None = None,
    ) -> None:
        """Upload file blobs from the archive to the object store.

        ``only`` narrows the upload to specific file ids — a merge uploads
        bytes for the files it inserted and leaves the ones the target already
        had alone. ``present`` is the keys already checked to hold the same
        bytes (_blob_keys_holding_archive_bytes), when the caller checked
        them before writing anything; otherwise they are checked here. Every
        file restored without its bytes is named on the job:
        one the archive carries none for (it was made without files, or lost
        them), and one whose bytes do not match its checksum.
        """
        assert self._storage is not None
        checksums = await self._off_loop(self._archive_file_checksums, reader)
        blobs = set(reader.list_blobs())
        rows = set(checksums)
        if only is not None:
            blobs &= only
            rows &= only
        missing, unchecked = await self._without_objects(rows - blobs)
        without: dict[str, list[str]] = {
            "missing": missing, "mismatched": [], "unchecked": unchecked,
        }
        blob_ids = sorted(blobs)
        uploaded = 0
        if blob_ids:
            uploaded = await self._upload_archive_blobs(
                reader, blob_ids, checksums, without, present=present,
            )
        self._emit_restored_without_bytes(reader, without)
        logger.info("Uploaded %d blob(s) for namespace %s", uploaded, namespace)

    async def _upload_archive_blobs(
        self,
        reader: ArchiveReader,
        blob_ids: list[str],
        checksums: dict[str, str | None],
        without: dict[str, list[str]],
        *,
        present: set[str] | None = None,
    ) -> int:
        """Upload the archive's blobs under their own ids; the ones not
        uploaded for a reason go into ``without``. Returns how many were
        uploaded."""
        assert self._storage is not None
        if present is None:
            present = await self._blob_keys_holding_archive_bytes(
                reader, {file_id: file_id for file_id in blob_ids},
            )
        to_write = [file_id for file_id in blob_ids if file_id not in present]

        # No percent: the bytes go up before the records, so the step sits
        # early in the job and a figure here would make the bar jump back.
        self._emit("phase_blobs", f"Uploading {len(to_write)} file blob(s){_left_as_is(present)}")

        uploaded = 0
        for i, file_id in enumerate(to_write):
            data, reason = await self._off_loop(
                self._checked_blob, reader, file_id, checksums.get(file_id),
            )
            if data is None:
                without[reason or "missing"].append(file_id)
                continue
            # Use application/octet-stream as default; the File metadata
            # in MongoDB has the real content_type.
            await self._storage.upload(
                storage_key=file_id,
                content=data,
                content_type="application/octet-stream",
            )
            uploaded += 1
            if (i + 1) % 100 == 0:
                self._emit(
                    "phase_blobs",
                    f"Uploaded {uploaded} of {len(to_write)} blobs",
                    current=i + 1,
                    total=len(to_write),
                )
        return uploaded

    async def _plain_restore_blob_keys(
        self, reader: ArchiveReader, *, skip_files: bool = False,
    ) -> set[str] | None:
        """The keys a plain restore's blob phase would write that already
        hold the same bytes; refuses (RestoreEngineError) on a taken key.
        None when the restore uploads no blobs (files skipped, no store)."""
        if skip_files or self._storage is None:
            return None
        return await self._blob_keys_holding_archive_bytes(
            reader, {file_id: file_id for file_id in sorted(reader.list_blobs())},
        )

    async def _dry_run_remap_blobs(
        self, reader: ArchiveReader, plans: dict[str, Any], *, skip_files: bool,
    ) -> None:
        """A fresh restore's dry run reports its blobs as the real run would
        copy them, when it restores files at all: those of the files its plans
        write (by archive id, as _upload_remapped_blobs maps them), not every
        file the archive's folders hold."""
        if self._storage is not None and not skip_files:
            only = {old for plan in plans.values() for old in plan.id_map["files"]}
            await self._dry_run_blob_report(reader, only=only, new_ids=True)

    async def _dry_run_blob_report(
        self, reader: ArchiveReader, *, only: set[str] | None = None,
        present: set[str] | None = None, new_ids: bool = False,
    ) -> None:
        """What a restore's blob phase would upload: only the bytes that
        match their file's checksum, so they are read and checked as the real
        run checks them, under keys checked free as the real run checks them
        (a taken key refuses the dry run as it refuses the restore). The files
        it would restore without their bytes are named, as the real run names
        them.

        A plain restore checks its own keys here. A merge passes ``only``
        (the files it inserts) and the ``present`` keys it checked already. A
        fresh restore passes ``new_ids``: its files get new ids under which
        nothing is stored, so no object is asked about, and they are named by
        their archive ids (the new ones are not minted in a dry run)."""
        assert self._storage is not None
        if present is None:
            present = set() if new_ids else (await self._plain_restore_blob_keys(reader) or set())
        checksums = await self._off_loop(self._archive_file_checksums, reader)
        rows, blobs = _dry_run_blob_scope(
            set(checksums), set(reader.list_blobs()), only=only, new_ids=new_ids,
        )
        unchecked: list[str]
        if new_ids:
            missing, unchecked = sorted(rows - blobs), []
        else:
            missing, unchecked = await self._without_objects(rows - blobs)
        without: dict[str, list[str]] = {
            "missing": missing, "mismatched": [], "unchecked": unchecked,
        }
        uploadable = 0
        for file_id in sorted(blobs - present):
            data, reason = await self._off_loop(
                self._checked_blob, reader, file_id, checksums.get(file_id),
            )
            if data is None:
                without[reason or "missing"].append(file_id)
            else:
                uploadable += 1
        self._emit(
            "phase_dry_run",
            f"dry run — would upload {uploadable} file blob(s){_left_as_is(present)}",
        )
        self._emit_restored_without_bytes(reader, without, dry_run=True)

    def _emit(
        self,
        phase: str,
        message: str,
        *,
        percent: float | None = None,
        current: int | None = None,
        total: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        event = ProgressEvent(
            phase=phase,
            message=message,
            percent=percent,
            current=current,
            total=total,
            details=details or {},
        )
        # The progress sink is an asyncio.Queue, which is not thread-safe. Work
        # moved off the loop (`_off_loop`) emits from a worker thread; its
        # events are handed to the loop instead of touching the queue there.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._progress, event)
                return
        self._progress(event)

    async def _off_loop(self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
        """Run a synchronous, long pass (reading or planning a whole archive)
        on a worker thread, so the service keeps answering requests and health
        checks while it runs. The archive reader is only ever used by one
        thread at a time: the caller awaits the pass before touching it again."""
        self._loop = asyncio.get_running_loop()
        return await asyncio.to_thread(fn, *args, **kwargs)

    @staticmethod
    def _pct(done: int, total: int) -> float:
        if total == 0:
            return 10.0
        # Entity inserts map onto 10-90%. Blob uploads emit no percent, and
        # completion emits 100.
        return min(round(10 + done / total * 80, 1), 90.0)
