"""Merge-restore planning — what a merge would do, decided before it writes.

A plain restore refuses a non-empty target: every archived row is new, so
"insert everything" is always the right answer. A *merge* restore takes the
archive as a delta source against a namespace that already holds data, which
means every archived entity first has to be classified:

- **insert** — the target has no counterpart, so the row goes in untouched.
- **clash** — the target already holds this entity; what happens next is the
  caller's per-request policy, not the platform's.
- **conflict** — the archive and the target disagree about *identity itself*.
  Never resolved silently (see :class:`MergePlanner` for why).

The classification is this module's whole job. It runs before any write, which
is also what makes a merge dry run meaningful: the plan IS the dry run.

Matching is deliberately two-keyed. Every entity type has a canonical **ID**
(``document_id``, ``template_id``, …) and a **logical key** — the natural key
that says which real-world thing it is (a terminology's ``value``, a document's
``(template_id, identity_hash)``). IDs are preserved end to end, so within one
install the two keys agree. An archive from another install, or a namespace
since deleted here, may carry other ids for the same things: the engine maps
definitions by content first (merge_definitions), and a merge redirected into
another namespace refuses an archived id this Registry already holds
(_check_ids_are_free, which runs on a redirected merge only). A comparison here
is on the row as stored — its references already rewritten through those
mappings — less the bookkeeping: the type's own copy fields, its id and what
derives from it (_COPY_FIELDS); the audit fields (_NON_SCHEMA_FIELDS); and, on
a registry entry, the fields each synonym carries from the write that added it
(_SYNONYM_BOOKKEEPING), which leaves a synonym list compared by content; and, on
a file, the status that follows its reference count (_FILE_STATUS_EQUIVALENCE).
The same content under another id is therefore identical, not a clash. Documents
are read projected and never field-diffed here, so their summary counts the
documents the target already holds as `not_compared`, not as unchanged or
clash: their identical-content check runs where they are written
(backup_engine._same_document_content).

Reads are bulk and indexed: the target is probed by batched key queries derived
from the archive's own keys, so the cost scales with the delta being merged
rather than with the size of the namespace receiving it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from wip_auth.composite_key import compute_composite_key_hash

logger = logging.getLogger("document_store.merge_plan")

# How many keys travel in one target probe. Large enough that a delta of a few
# thousand entities costs single-digit round trips, small enough to stay well
# inside MongoDB's document size limit for the query itself.
KEY_BATCH_SIZE = 500


@dataclass(frozen=True)
class EntitySpec:
    """How one entity type is identified when merging.

    ``id_fields`` is the canonical handle; ``logical_fields`` is the natural
    key. Either may be empty: term relations have no ID of their own (the
    relation *is* its endpoints), and an entity whose logical key is absent
    from the row — a registry entry with an empty composite-key hash, an
    identity-less document — is matched by ID alone. One exception: a
    merged-away entry with an empty hash and a recorded primary key is matched
    on that key's hash (_merged_away_keys).
    """

    id_fields: tuple[str, ...]
    logical_fields: tuple[str, ...]
    # Fields worth reading back from the target when deciding what to do with
    # a clash. Empty means "the whole row" — schema entities need every field
    # to diff against the archive's version.
    projection: tuple[str, ...] = ()


# Templates and documents carry a version dimension; both are keyed here on the
# logical entity, and versions are resolved by the caller applying the plan
# (a template clash compares schemas per version; a document clash resolves
# against the target's head version).
MERGE_ENTITY_SPECS: dict[str, EntitySpec] = {
    "terminologies": EntitySpec(("terminology_id",), ("value",)),
    "terms": EntitySpec(("term_id",), ("terminology_id", "value")),
    "term_relations": EntitySpec(
        (), ("source_term_id", "target_term_id", "relation_type")
    ),
    "templates": EntitySpec(("template_id", "version"), ("value", "version")),
    "documents": EntitySpec(
        ("document_id",),
        ("template_id", "identity_hash"),
        projection=(
            "document_id",
            "version",
            "template_id",
            "template_version",
            "identity_hash",
            "status",
            # The `newer` clash policy compares this against the archive's;
            # projecting it away would silently make every comparison
            # unresolvable and fall back to keeping the target.
            "updated_at",
        ),
    ),
    "files": EntitySpec(("file_id",), ("checksum",)),
    "registry_entries": EntitySpec(
        ("entry_id",), ("entity_type", "primary_composite_key_hash")
    ),
}

# Bookkeeping that legitimately differs between two copies of the same entity
# and must not read as a schema difference. ``_id`` is stripped on read;
# the audit fields move whenever anything touches a row, and actor_note is
# the caller's text on who acted, written with them.
_NON_SCHEMA_FIELDS = frozenset({
    "_id",
    "created_at",
    "created_by",
    "updated_at",
    "updated_by",
    "actor_note",
    "last_synced_at",
})

# A registry entry's synonyms carry their own bookkeeping: the audit fields of
# the write that added each one, and a composite_key_hash derived from its
# key. Two copies of one entry list the same synonyms with other audit values
# and possibly in another order, so synonyms are compared by content (key,
# namespace, type, status, source), as a set.
_SYNONYM_BOOKKEEPING = frozenset({"created_at", "created_by", "composite_key_hash"})

# Per type, the fields in which two copies of the same content legitimately
# differ: the entity's own canonical id (a copy from another install, or a
# redirected merge, matches on its logical key under another id; the plan
# records that as a mapping), and fields derived from it or written as
# bookkeeping. They are not content, so they never make a clash. A file's
# storage_key is its file_id; uploaded_at/uploaded_by are its audit fields;
# reference_count is recounted from the documents after every merge, and its
# status follows that count (_FILE_STATUS_EQUIVALENCE). An
# entry's search_values flatten its keys (namespace and ids included) and
# revision is a write counter.
_COPY_FIELDS: dict[str, frozenset[str]] = {
    "files": frozenset({"file_id", "storage_key", "uploaded_at", "uploaded_by", "reference_count"}),
    "registry_entries": frozenset({"entry_id", "search_values", "revision"}),
}

# A file's status between ``active`` and ``orphan`` is the reference bookkeeping
# itself: FileService.update_reference_count keeps it active above 0 references
# and orphan at 0, and a merge recounts both after it writes
# (backup_engine._recounted_file). Which of the two an archived copy carries says
# only whether documents referenced the file on the exporting install, so the
# pair compares as one value. ``inactive`` is a lifecycle decision a reference
# never undoes and stays as stored, so it still reads as a difference — against
# an orphan copy too, whose side of that diff then reads ``active``.
_FILE_STATUS_EQUIVALENCE = {"orphan": "active"}


@dataclass
class Clash:
    """An archive entity the target already holds."""

    entity: dict[str, Any]
    # Every target row the archived entity matched. More than one only for
    # versioned types, where the caller resolves against the head version.
    targets: list[dict[str, Any]]
    # For a diffable type: empty for an identical pair (the archive adds
    # nothing and every policy agrees to leave the target alone), populated
    # when the two differ, keyed by field name with both sides' values. A
    # clash read through a projection (documents) always has an empty diff:
    # it was not compared, so empty does not mean identical there.
    diff: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def target(self) -> dict[str, Any]:
        return self.targets[0]

    @property
    def identical(self) -> bool:
        """Meaningful only when the owning EntityPlan is diffable; read
        EntityPlan.identical_clashes, which checks that."""
        return not self.diff


@dataclass
class Conflict:
    """The archive and the target disagree about identity.

    ``reason`` is written for an operator reading a failed merge report, not
    for a branch in code — a conflict is always terminal for its item.
    """

    entity: dict[str, Any]
    reason: str


@dataclass
class EntityPlan:
    """What a merge would do to one entity type."""

    entity_type: str
    to_insert: list[dict[str, Any]] = field(default_factory=list)
    clashes: list[Clash] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    # old id -> surviving target id, for entities the target already holds
    # under a different ID. Populated by matching; consumed by the caller to
    # rewrite whatever pointed at the archive's copy.
    mapping: dict[str, str] = field(default_factory=dict)
    # False when the target was read through a projection, so the two sides
    # cannot be compared field by field. Such a clash is never "unchanged" —
    # the archive may well carry different content, and the caller's policy
    # decides without a diff.
    diffable: bool = True

    @property
    def identical_clashes(self) -> list[Clash]:
        if not self.diffable:
            return []
        return [c for c in self.clashes if c.identical]

    @property
    def differing_clashes(self) -> list[Clash]:
        if not self.diffable:
            return list(self.clashes)
        return [c for c in self.clashes if not c.identical]

    def summary(self) -> dict[str, int]:
        """The plan's counts. A type read through a projection (documents)
        cannot be compared here, so its matched entities are counted as
        `not_compared`, never as `unchanged` or `clash`: the plan did not look
        at their content. Where they are written, an identical copy is left
        alone and reported (backup_engine._same_document_content)."""
        counts = {"insert": len(self.to_insert)}
        if self.diffable:
            counts["unchanged"] = len(self.identical_clashes)
            counts["clash"] = len(self.differing_clashes)
        else:
            counts["not_compared"] = len(self.clashes)
        counts["conflict"] = len(self.conflicts)
        if self.mapping:
            counts["remapped"] = len(self.mapping)
        return counts


def _synonym_content(synonyms: Any) -> Any:
    """A synonym list as its content, in a stable order; anything that is not
    a list of synonym dicts is compared as stored."""
    if not isinstance(synonyms, list) or not all(isinstance(s, dict) for s in synonyms):
        return synonyms
    content = [
        {k: v for k, v in s.items() if k not in _SYNONYM_BOOKKEEPING} for s in synonyms
    ]
    return sorted(content, key=lambda s: json.dumps(s, sort_keys=True, default=str))


def comparable(entity_type: str, row: dict[str, Any]) -> dict[str, Any]:
    """The row as two copies of the same entity are compared: a registry
    entry's synonyms by content (_SYNONYM_BOOKKEEPING), a file's
    reference-derived ``orphan`` status as ``active``
    (_FILE_STATUS_EQUIVALENCE), every other field as stored."""
    if entity_type == "registry_entries" and "synonyms" in row:
        return {**row, "synonyms": _synonym_content(row["synonyms"])}
    if entity_type == "files":
        status = row.get("status")
        if status in _FILE_STATUS_EQUIVALENCE:
            return {**row, "status": _FILE_STATUS_EQUIVALENCE[status]}
        return row
    return row


def diff_entities(
    archive_entity: dict[str, Any],
    target_entity: dict[str, Any],
    *,
    ignore: Iterable[str] = (),
) -> dict[str, dict[str, Any]]:
    """Field-level difference between two copies of the same entity.

    Audit and bookkeeping fields are excluded: two faithful copies of one
    terminology differ in ``updated_at`` and that is not a schema difference.
    What is left is compared as stored, except a registry entry's synonyms,
    reduced to their content, and a file's ``orphan`` status, compared as
    ``active`` — which the caller applies first (:func:`comparable`).
    References to other entities need no rewriting here: the merge rewrites the
    archive's rows through its id mappings before they are planned. ``ignore``
    names the type's own id and the fields derived from it (_COPY_FIELDS), so
    two copies with the same content under different ids (a file matched by
    checksum under a re-minted file_id) compare as identical.
    """
    skip = _NON_SCHEMA_FIELDS | set(ignore)
    diff: dict[str, dict[str, Any]] = {}
    for key in sorted(set(archive_entity) | set(target_entity)):
        if key in skip:
            continue
        old = target_entity.get(key)
        new = archive_entity.get(key)
        if old != new:
            diff[key] = {"target": old, "archive": new}
    return diff


def key_of(
    entity: dict[str, Any], fields: Sequence[str]
) -> tuple[Any, ...] | None:
    """Key tuple for ``entity``, or None when the key does not apply.

    A missing or empty component means the entity has no key of this kind —
    an identity-less document, a legacy registry entry registered with an
    empty composite key. Those are matched on their other key rather than
    being force-matched on a partial one, which would collide everything that
    shares the same blank. The caller supplies one exception: a merged-away
    registry entry gets its logical key from the hash of the key it records
    (_merged_away_keys).
    """
    if not fields:
        return None
    values: list[Any] = []
    for name in fields:
        value = entity.get(name)
        if value is None or value == "":
            return None
        values.append(value)
    return tuple(values)


def _merged_away_keys(
    entities: list[dict[str, Any]],
    spec: EntitySpec,
    id_index: dict[tuple[Any, ...], list[dict[str, Any]]],
) -> dict[int, tuple[Any, ...]]:
    """The logical key a merged-away registry entry is matched on, by ``id()``.

    Merging an entry away clears its primary key hash, so it has no logical
    key of its own and would be matched by entry_id alone, which differs
    between installs. Its primary key is still recorded, and hashing it gives
    the key it held before the merge. Only entries the target does not hold
    under the same entry_id need it.
    """
    keys: dict[int, tuple[Any, ...]] = {}
    for entity in entities:
        key = entity.get("primary_composite_key")
        if (
            not entity.get("merged_into")
            or entity.get("primary_composite_key_hash")
            or not isinstance(key, dict) or not key
            or id_index.get(key_of(entity, spec.id_fields) or ())
        ):
            continue
        keys[id(entity)] = (entity.get("entity_type"), compute_composite_key_hash(key))
    return keys


def _batches(values: list[Any]) -> Iterable[list[Any]]:
    for start in range(0, len(values), KEY_BATCH_SIZE):
        yield values[start:start + KEY_BATCH_SIZE]


def _merged_from_names(
    survivor: dict[str, Any], keys: set[tuple[Any, ...]]
) -> dict[str, tuple[Any, ...]]:
    """The entries ``survivor`` absorbed under one of ``keys``, by entry_id:
    a synonym a merge gave it carries ``merged_from`` naming the entry."""
    names: dict[str, tuple[Any, ...]] = {}
    for syn in survivor.get("synonyms") or []:
        key = (syn.get("entity_type"), syn.get("composite_key_hash"))
        if key in keys and syn.get("merged_from"):
            names[syn["merged_from"]] = key
    return names


class MergePlanner:
    """Classifies an archive's entities against a live target namespace.

    One instance plans one namespace. The Mongo client is used for reads only;
    nothing here writes, which is what lets the same code back both the dry run
    and the real merge's first phase.
    """

    def __init__(self, mongo_client: Any, collection_map: dict[str, tuple[str, str]]):
        self._mongo = mongo_client
        self._collection_map = collection_map

    async def plan(
        self,
        entity_type: str,
        entities: list[dict[str, Any]],
        namespace: str,
    ) -> EntityPlan:
        """Classify every archived entity of one type against the target."""
        spec = MERGE_ENTITY_SPECS[entity_type]
        projection = (
            {name: 1 for name in spec.projection} if spec.projection else None
        )
        plan = EntityPlan(entity_type=entity_type, diffable=projection is None)
        if not entities:
            return plan

        db_name, coll_name = self._collection_map[entity_type]
        collection = self._mongo[db_name][coll_name]

        id_index = await self._fetch_by_keys(
            collection, namespace, spec.id_fields,
            self._keys(entities, spec.id_fields), projection,
        )
        logical_index, logical_of = await self._logical_index(
            collection, namespace, entity_type, entities, id_index, projection
        )

        for entity in entities:
            id_key = key_of(entity, spec.id_fields)
            logical_key = logical_of.get(id(entity))
            by_id = id_index.get(id_key) if id_key is not None else None
            by_logical = (
                logical_index.get(logical_key) if logical_key is not None else None
            )

            conflict = self._identity_conflict(
                entity, spec, id_key, logical_key, by_id, by_logical
            )
            if conflict is not None:
                plan.conflicts.append(conflict)
                continue

            # The target holds this entity under a different ID. That is a
            # collision like any other — resolution is the caller's policy —
            # but it also means everything pointing at the archive's copy has
            # to be repointed, so the surviving ID is recorded.
            if by_logical and not by_id and id_key is not None:
                surviving = key_of(by_logical[0], spec.id_fields)
                if surviving is not None and surviving != id_key:
                    plan.mapping[str(id_key[0])] = str(surviving[0])

            targets = by_id or by_logical
            if not targets:
                plan.to_insert.append(entity)
            else:
                plan.clashes.append(
                    Clash(
                        entity=entity,
                        targets=targets,
                        # A projected read cannot support a field-level diff —
                        # the fields it omitted would all read as differences.
                        # Types that need diffing declare no projection.
                        diff={} if projection else diff_entities(
                            comparable(entity_type, entity),
                            comparable(entity_type, targets[0]),
                            ignore=_COPY_FIELDS.get(entity_type, ()),
                        ),
                    )
                )

        return plan

    def _identity_conflict(
        self,
        entity: dict[str, Any],
        spec: EntitySpec,
        id_key: tuple[Any, ...] | None,
        logical_key: tuple[Any, ...] | None,
        by_id: list[dict[str, Any]] | None,
        by_logical: list[dict[str, Any]] | None,
    ) -> Conflict | None:
        """Detect an archive/target disagreement about which thing is which.

        Matching is by content, so the same entity under two different IDs is
        expected and is handled as a match. What is never expected is the
        reverse: one ID naming two different logical entities. Whether the
        archive came from this install or another, that means an ID has been
        reused for something else, and no automatic resolution is defensible —
        picking either side silently destroys one of the two identities.
        """
        if id_key is None or logical_key is None:
            return None  # only one key applies — nothing to disagree about
        if by_id and not by_logical:
            return Conflict(
                entity=entity,
                reason=(
                    f"target already uses {self._describe(spec.id_fields, id_key)} "
                    f"for a different entity — the archive's copy has "
                    f"{self._describe(spec.logical_fields, logical_key)}, the "
                    f"target's has "
                    f"{self._describe(spec.logical_fields, key_of(by_id[0], spec.logical_fields) or ())}"
                ),
            )
        if by_id and by_logical:
            id_of_logical = key_of(by_logical[0], spec.id_fields)
            if id_of_logical != id_key:
                return Conflict(
                    entity=entity,
                    reason=(
                        f"{self._describe(spec.id_fields, id_key)} and "
                        f"{self._describe(spec.logical_fields, logical_key)} "
                        "match two different rows in the target"
                    ),
                )
        return None

    async def _logical_index(
        self,
        collection: Any,
        namespace: str,
        entity_type: str,
        entities: list[dict[str, Any]],
        id_index: dict[tuple[Any, ...], list[dict[str, Any]]],
        projection: dict[str, int] | None,
    ) -> tuple[dict[tuple[Any, ...], list[dict[str, Any]]], dict[int, tuple[Any, ...]]]:
        """The target rows by logical key, and each entity's logical key by
        ``id()``. A merged-away registry entry is keyed on the key it held
        before the merge (see _merged_away_keys)."""
        spec = MERGE_ENTITY_SPECS[entity_type]
        logical_of = {
            id(entity): key
            for entity in entities
            if (key := key_of(entity, spec.logical_fields)) is not None
        }
        retired: dict[int, tuple[Any, ...]] = {}
        if entity_type == "registry_entries":
            retired = _merged_away_keys(entities, spec, id_index)
        retired_keys = set(retired.values())
        index = await self._fetch_by_keys(
            collection, namespace, spec.logical_fields,
            [*self._keys(entities, spec.logical_fields), *retired_keys], projection,
        )
        if retired_keys:
            await self._add_merged_away(collection, namespace, retired_keys, index)
        return index, {**retired, **logical_of}

    @staticmethod
    async def _add_merged_away(
        collection: Any,
        namespace: str,
        keys: set[tuple[Any, ...]],
        index: dict[tuple[Any, ...], list[dict[str, Any]]],
    ) -> None:
        """Add to ``index`` the target entries merged away under ``keys``.

        A merged-away entry's own hash is cleared, so it is found through the
        entry it was merged into: that entry holds the merged-away entry's
        primary key as a synonym whose ``merged_from`` names it. A key the
        target holds as a live primary key is already in ``index``.
        """
        wanted = {key for key in keys if key not in index}
        names: dict[str, tuple[Any, ...]] = {}
        hashes = [key_hash for _type, key_hash in wanted]
        query = {"namespace": namespace, "synonyms.composite_key_hash": {"$in": []}}
        for batch in _batches(hashes):
            query["synonyms.composite_key_hash"] = {"$in": batch}
            async for survivor in collection.find(query, {"synonyms": 1}):
                names.update(_merged_from_names(survivor, wanted))
        query = {"namespace": namespace, "entry_id": {"$in": []}}
        for batch in _batches(list(names)):
            query["entry_id"] = {"$in": batch}
            async for row in collection.find(query):
                row.pop("_id", None)
                index.setdefault(names[row["entry_id"]], []).append(row)

    @staticmethod
    def _describe(fields: Sequence[str], key: Sequence[Any]) -> str:
        return "(" + ", ".join(
            f"{name}={value!r}" for name, value in zip(fields, key, strict=False)
        ) + ")"

    @staticmethod
    def _keys(
        entities: list[dict[str, Any]], fields: Sequence[str]
    ) -> list[tuple[Any, ...]]:
        seen: dict[tuple[Any, ...], None] = {}
        for entity in entities:
            key = key_of(entity, fields)
            if key is not None:
                seen[key] = None
        return list(seen)

    async def _fetch_by_keys(
        self,
        collection: Any,
        namespace: str,
        fields: Sequence[str],
        keys: list[tuple[Any, ...]],
        projection: dict[str, int] | None,
    ) -> dict[tuple[Any, ...], list[dict[str, Any]]]:
        """Read the target rows matching any of ``keys``, batched.

        Returns key → rows: a list because versioned types (documents,
        templates keyed without their version) legitimately have several rows
        per key, and the caller decides which one a clash resolves against.
        """
        index: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        if not fields or not keys:
            return index

        for start in range(0, len(keys), KEY_BATCH_SIZE):
            batch = keys[start:start + KEY_BATCH_SIZE]
            query: dict[str, Any]
            if len(fields) == 1:
                query = {"namespace": namespace, fields[0]: {"$in": [k[0] for k in batch]}}
            else:
                query = {
                    "namespace": namespace,
                    "$or": [
                        dict(zip(fields, key, strict=False)) for key in batch
                    ],
                }
            cursor = (
                collection.find(query, projection)
                if projection
                else collection.find(query)
            )
            async for row in cursor:
                row.pop("_id", None)
                key = key_of(row, fields)
                if key is not None:
                    index.setdefault(key, []).append(row)

        return index
