"""Namespace model for user-facing namespace management.

A Namespace (e.g., "wip", "dev", "prod") is a user-facing container for
organizing data. Each namespace has an ID algorithm configuration that
defines how IDs are generated for each entity type.
"""

import logging
import re
from datetime import UTC, datetime
from typing import Any, ClassVar, Literal

from beanie import Document
from pydantic import Field, model_validator
from pymongo import IndexModel

from .id_algorithm import DEFAULT_ID_CONFIG, VALID_ENTITY_TYPES, IdAlgorithmConfig

# The platform namespace holding shared vocabularies; always open inbound.
WIP_NAMESPACE = "wip"

# A namespace prefix is one token wherever it is embedded: in a NATS event
# subject a dot, wildcard or whitespace would shift or widen the token, in a
# PostgreSQL schema name and a URL path it would need quoting. Lowercase
# letters, digits, '-' and '_', starting with a letter or digit. Checked when
# a namespace is created; namespaces created before the rule keep their name.
PREFIX_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]*")

# The prefix is the namespace's PostgreSQL schema name, whole, and PostgreSQL
# identifiers hold at most 63 bytes; reporting refuses a longer one rather than
# truncate it into a collision. The pattern is ASCII, so bytes are characters.
MAX_PREFIX_LENGTH = 63


def prefix_error(prefix: str) -> str | None:
    """Why ``prefix`` cannot name a new namespace, or None when it can."""
    if not PREFIX_PATTERN.fullmatch(prefix):
        return (
            f"Invalid namespace prefix {prefix!r}: use lowercase letters, digits, "
            "'-' and '_', starting with a letter or digit"
        )
    if len(prefix) > MAX_PREFIX_LENGTH:
        return (
            f"Invalid namespace prefix {prefix!r}: at most {MAX_PREFIX_LENGTH} "
            f"characters (it is {len(prefix)}), the longest PostgreSQL schema "
            "name the reporting layer can hold"
        )
    if prefix in ("public", "information_schema") or prefix.startswith("pg_"):
        return (
            f"Invalid namespace prefix {prefix!r}: a namespace's reporting "
            "schema is named after it, and this is a PostgreSQL system schema "
            "(deleting the namespace would drop it)"
        )
    return None


# The unique index that makes a `prefixed` prefix name one ID sequence
# install-wide (see services/id_prefixes.py).
ID_PREFIXES_INDEX = "id_prefixes_unique_idx"


class Namespace(Document):
    """
    A user-facing namespace for organizing data.

    Users work with Namespaces (e.g., "wip", "dev", "prod"). Each Namespace
    has configurable ID generation per entity type (terminologies, terms,
    templates, documents, files).
    """

    prefix: str = Field(
        ...,
        description="Unique prefix for this namespace (e.g., 'wip', 'dev', 'customer-abc')"
    )
    namespace_id: str | None = Field(
        default=None,
        description=(
            "The namespace's identity (UUID7, minted by the Registry). The name "
            "says which namespace holds it now; the id says whether two of them "
            "are the same namespace: a reservation and the namespace created "
            "under it share one, an ID-preserving restore re-creates the "
            "archived one, a namespace deleted and created again under its name "
            "gets a new one. Set on every namespace (a startup migration fills "
            "namespaces stored before the field)."
        ),
    )
    description: str = Field(
        default="",
        description="Human-readable description of this namespace"
    )
    isolation_mode: Literal["open", "strict"] = Field(
        default="open",
        description=(
            "Outbound references. 'open' lets this namespace reference any "
            "other namespace; 'strict' limits it to itself and "
            "allowed_external_refs. The target's inbound_references applies "
            "on top of either."
        ),
    )
    allowed_external_refs: list[str] = Field(
        default_factory=list,
        description="For strict mode, the other namespaces this namespace may reference"
    )
    inbound_references: Literal["closed", "open"] = Field(
        default="closed",
        description=(
            "Inbound references. 'closed' accepts a reference from another "
            "namespace only when the writing key can read this namespace; "
            "'open' accepts it from any writer unless this namespace is "
            "locked for deletion. The 'wip' namespace is always open. A "
            "namespace stored before the field existed reads as closed."
        ),
    )
    id_config: dict[str, Any] = Field(
        default_factory=dict,
        description="Per-entity-type ID algorithm config. Keys: terminologies, terms, templates, documents, files"
    )
    id_prefixes: list[str] = Field(
        default_factory=list,
        description=(
            "Derived from id_config: the prefixes this namespace's 'prefixed' "
            "entity types mint with. Unique across namespaces, so two "
            "namespaces cannot mint the same prefixed IDs. Written by the "
            "namespace write paths, never by callers."
        ),
    )
    deletion_mode: Literal["retain", "full"] = Field(
        default="retain",
        description="'retain' = soft-delete only; 'full' = allows hard-delete and namespace deletion"
    )
    # 'deleted' is a legacy soft-delete marker with no remaining write path:
    # journal-based namespace deletion (2026-03-27) physically removes the
    # document instead of setting a status. The value stays in the Literal so
    # documents soft-deleted before that cutover — and backups containing
    # them — still hydrate; narrowing the enum would 500 every read that
    # materializes such a record. Lifecycle today: active <-> archived
    # (archive/restore), -> locked (deletion in progress) -> physical removal.
    status: Literal["active", "archived", "deleted", "locked"] = Field(
        default="active",
        description=(
            "Namespace status. 'locked' means deletion is in progress. "
            "'deleted' is a legacy soft-delete marker — no current write "
            "path sets it; retained so pre-cutover records still load."
        )
    )
    # Which deletion holds this lock: the id of the journal whose run took it,
    # written in the same update that sets status 'locked' and cleared when that
    # run gives the lock back. It makes "this namespace record is the one that
    # deletion locked" a fact read from the record instead of inferred from the
    # namespace id, which an ID-preserving restore reproduces. Records locked
    # before the stamp carried one hold none; the deletion then falls back to
    # comparing namespace ids, the only evidence such a lock offers. Internal to
    # the deletion: not part of the namespace view an app reads.
    deletion_journal_id: str | None = Field(
        default=None,
        description="Id of the deletion journal whose run holds this lock",
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC)
    )
    created_by: str | None = Field(
        default=None,
        description="User who created this namespace"
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC)
    )
    updated_by: str | None = Field(
        default=None,
        description="User who last updated this namespace"
    )
    # created_by / updated_by are the authenticated caller. A caller may send
    # its own words on who acted (created_by, updated_by, archived_by,
    # restored_by); they are kept here, for the write that last set an actor.
    actor_note: str | None = Field(
        default=None,
        description=(
            "Free text the caller sent with the write that last set "
            "created_by or updated_by (which are the authenticated caller)"
        ),
    )

    @model_validator(mode="after")
    def _wip_is_open_inbound(self) -> "Namespace":
        # Shared vocabularies live in 'wip'; every namespace must be able to
        # reference them, whatever was stored or restored.
        if self.prefix == WIP_NAMESPACE:
            self.inbound_references = "open"
        return self

    def get_id_algorithm(self, entity_type: str) -> IdAlgorithmConfig:
        """Get the ID algorithm config for a given entity type."""
        if entity_type in self.id_config:
            cfg = self.id_config[entity_type]
            if isinstance(cfg, dict):
                return IdAlgorithmConfig(**cfg)
            if isinstance(cfg, IdAlgorithmConfig):
                return cfg
            # Stored before writes were validated: name it instead of
            # failing later on an attribute of a str.
            raise ValueError(
                f"namespace '{self.prefix}' id_config['{entity_type}'] is a "
                f"{type(cfg).__name__}, not an object"
            )
        return DEFAULT_ID_CONFIG.get(entity_type, IdAlgorithmConfig(algorithm="uuid7"))

    class Settings:
        name = "namespaces"
        indexes: ClassVar[list[IndexModel]] = [
            IndexModel([("prefix", 1)], unique=True, name="prefix_unique_idx"),
            IndexModel(
                [("namespace_id", 1)],
                unique=True,
                name="namespace_id_unique_idx",
                partialFilterExpression={"namespace_id": {"$type": "string"}},
            ),
            IndexModel([("status", 1)], name="status_idx"),
            # Multikey: unique across namespaces, not within one (a namespace
            # whose entity types share a prefix is refused before the write).
            # Only string elements are indexed, so the empty default and
            # pre-existing documents without the field never conflict.
            IndexModel(
                [("id_prefixes", 1)],
                unique=True,
                name=ID_PREFIXES_INDEX,
                partialFilterExpression={"id_prefixes": {"$type": "string"}},
            ),
        ]


_view_logger = logging.getLogger("registry.namespaces")


def id_config_view(ns: Namespace) -> dict[str, Any]:
    """The namespace's id_config per entity type, defaults merged in.

    A stored entry that cannot be read (written before namespace writes
    were validated) is served as {"invalid": <reason>} rather than raised:
    one bad namespace must not fail every namespace listing on the install.
    Minting for that entity type still fails, with the same reason.
    """
    id_config: dict[str, Any] = {}
    for entity_type in sorted(VALID_ENTITY_TYPES):
        try:
            id_config[entity_type] = ns.get_id_algorithm(entity_type).model_dump()
        except ValueError as e:
            _view_logger.warning("namespace %s: unreadable id_config[%s]: %s", ns.prefix, entity_type, e)
            id_config[entity_type] = {"invalid": str(e)}
    return id_config


LOCKED_DETAIL = "Namespace '{prefix}' is locked: its deletion is in progress"


async def set_unless_locked(ns: Namespace, fields: dict[str, Any]) -> bool:
    """Write ``fields`` to the namespace unless it is locked, in one update.

    A deletion locks the namespace before it removes anything, and its
    recovery and clean-up steps read the lock to tell an unfinished deletion
    from a namespace created again. A read followed by a whole-document save
    could write the status it read back over a lock taken in between; this
    write cannot. Returns False (nothing written) when the namespace is
    locked or gone.
    """
    result = await Namespace.get_motor_collection().update_one(
        {"_id": ns.id, "status": {"$ne": "locked"}}, {"$set": fields},
    )
    if result.matched_count != 1:
        return False
    for key, value in fields.items():
        setattr(ns, key, value)
    return True


async def unwritten_answer(ns: Namespace, prefix: str) -> tuple[int, str]:
    """The HTTP status and detail for a ``set_unless_locked`` that wrote
    nothing: 409 while the namespace is locked, 404 once its deletion has
    removed it (a client must not retry a namespace that no longer exists
    as if it were only locked)."""
    if await Namespace.get_motor_collection().find_one({"_id": ns.id}, {"_id": 1}) is None:
        return 404, f"Namespace not found: {prefix}"
    return 409, LOCKED_DETAIL.format(prefix=prefix)
