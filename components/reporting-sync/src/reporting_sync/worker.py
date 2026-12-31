"""
Sync Worker - Consumes events from NATS and syncs to PostgreSQL.

Responsibilities:
- Subscribe to NATS JetStream for document and template events
- Process events asynchronously
- Handle retries and error logging
- Track sync status
- Record metrics for monitoring
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import asyncpg
import httpx
from nats.aio.client import Client as NATS
from nats.js import JetStreamContext
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy

from .config import settings
from .metrics import metrics
from .models import DroppedEvent, EventType, ReportingConfig, SyncStatus
from .schema_manager import NamespaceDeletedError, SchemaManager
from .term_closure import TermClosureMaintainer
from .transformer import DocumentTransformer, _parse_datetime, term_name_rows, write_counter
from .url_path import seg

if TYPE_CHECKING:
    from .batch_sync import BatchSyncService

logger = logging.getLogger(__name__)

# A write naming a table, column or schema that no longer exists: the
# ensured-table cache is stale for it.
_MISSING_RELATION_ERRORS = (
    asyncpg.exceptions.UndefinedTableError,
    asyncpg.exceptions.UndefinedColumnError,
    asyncpg.exceptions.InvalidSchemaNameError,
)

# Consecutive failed fetches (timeouts excluded) after which the consumer loop
# gives up and lets its supervisor re-subscribe.
MAX_CONSECUTIVE_FETCH_ERRORS = 30


_EVENT_KINDS = ("document", "template", "terminology", "term", "term_relation")


def _error_type(event_data: Any) -> str:
    """The errors_by_type entry of a failed message: its kind of event."""
    event_type = event_data.get("event_type") if isinstance(event_data, dict) else None
    kind = str(event_type).split(".")[0]
    return f"{kind}_error" if kind in _EVENT_KINDS else "message_error"


class SyncWorker:
    """Processes events from NATS and syncs to PostgreSQL."""

    def __init__(
        self,
        nats_client: NATS,
        jetstream: JetStreamContext,
        postgres_pool: asyncpg.Pool,
        status: SyncStatus,
        closure: TermClosureMaintainer | None = None,
        batch_sync: BatchSyncService | None = None,
    ):
        """``closure`` is the process's one closure maintainer, when the caller
        has one. Term and relation events queue a rebuild from here, and the
        batch-sync service answers "is this namespace still syncing" from the
        maintainer it holds: a consumer running its own queues rebuilds nobody
        can see, and ``term_closure`` is then proved stale during the very
        debounce that is closing it.

        ``batch_sync`` is the process's batch-sync service: a template whose
        sync is turned off has its running jobs stopped before its rows are
        deleted (see ``_delete_synced_rows``).
        """
        self.nc = nats_client
        self.js = jetstream
        self.pool = postgres_pool
        self.status = status
        self.schema_manager = SchemaManager(postgres_pool)
        self.closure = closure or TermClosureMaintainer(postgres_pool, self.schema_manager)
        self.batch_sync = batch_sync
        self._running = False
        self._template_cache: dict[str, dict[str, Any]] = {}
        self._managed_tables: set[str] = set()

    async def _fetch_template(
        self, template_id: str, version: int | None = None
    ) -> dict[str, Any] | None:
        """Fetch template definition from Template Store.

        With ``version``, fetches that exact template version — the shape a
        version-pinned document actually validated against. Explicit
        versions are immutable, so the cache never goes stale for them;
        the unversioned ("latest") entry can, and is only used where
        latest is genuinely meant.

        Returns template dict on success, None if template definitively doesn't exist.
        Raises on transient errors (connection, timeout) so the event gets retried.
        """
        cache_key = f"{template_id}@{version}" if version is not None else template_id
        if cache_key in self._template_cache:
            return self._template_cache[cache_key]
        if version is not None:
            # The unversioned (latest) cache entry satisfies a pinned request
            # when it IS that version — the common case while a template has
            # a single live version. Saves the HTTP round-trip.
            latest = self._template_cache.get(template_id)
            if latest is not None and int(latest.get("version", 1)) == int(version):
                self._template_cache[cache_key] = latest
                return latest

        params = {"version": str(version)} if version is not None else {}
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{settings.template_store_url}/api/template-store/templates/{seg(template_id)}",
                    params=params,
                    headers={"X-API-Key": settings.api_key},
                    timeout=30.0,
                )
                if response.status_code == 200:
                    template = response.json()
                    self._template_cache[cache_key] = template
                    return cast(dict[str, Any] | None, template)
                elif response.status_code == 404:
                    logger.warning(f"Template {cache_key} not found (404)")
                    return None
                else:
                    # 5xx, 401, etc. — transient, should retry
                    raise RuntimeError(
                        f"Template Store returned {response.status_code} for {cache_key}"
                    )
        except httpx.ConnectError as e:
            raise RuntimeError(f"Cannot connect to Template Store: {e}") from e
        except httpx.TimeoutException as e:
            raise RuntimeError(f"Template Store timeout for {cache_key}: {e}") from e

    def _get_reporting_config(self, template: dict[str, Any]) -> ReportingConfig:
        """Extract reporting config from template."""
        reporting_data = template.get("reporting", {})
        return ReportingConfig(**reporting_data) if reporting_data else ReportingConfig()

    async def _process_document_event(self, event_data: dict[str, Any]) -> bool:
        """
        Process a document event (created, updated, deleted).

        Returns True if successful, False otherwise.
        """
        start_time = time.perf_counter()
        event_type = event_data.get("event_type")
        document = event_data.get("document", {})
        document_id = document.get("document_id")
        template_id = document.get("template_id")

        if not document_id or not template_id:
            logger.warning("Invalid document event: missing document_id or template_id")
            metrics.record_event_failed(None, None, "invalid_event", "Missing document_id or template_id")
            return False

        # Fetch the template at the DOCUMENT's pinned version — the shape it
        # validated against (pin-to-what-validated). Transforming against a
        # different version is exactly the NULL-conflation the per-version
        # split exists to eliminate. A pinned version may be deactivated;
        # the explicit-version fetch returns it regardless of status.
        doc_template_version = document.get("template_version")
        template = await self._fetch_template(template_id, doc_template_version)
        if not template:
            logger.warning(f"Template {template_id} not found, skipping document {document_id}")
            metrics.record_event_failed(None, None, "template_not_found", f"Template {template_id} not found")
            return True  # ACK — retrying won't help if template doesn't exist

        template_value = template.get("value", "unknown")
        config = self._get_reporting_config(template)

        if not await self._template_syncs(template_id, template):
            logger.debug(f"Sync disabled for template {template_value}, skipping")
            metrics.record_event_skipped(template_value, "sync_disabled")
            return True  # Not an error, just skipped

        # The reporting table lives in the schema of the document's namespace
        # (CASE-628). ensure_table_for_template returns the schema-qualified
        # reference ("<ns>"."<table>") for building SQL directly.
        namespace = document.get("namespace") or "wip"

        # Ensure table exists
        table_name = await self.schema_manager.ensure_table_for_template(namespace, template)
        if not table_name:
            metrics.record_event_skipped(template_value, "table_creation_skipped")
            return True  # Sync disabled

        if table_name not in self._managed_tables:
            self._managed_tables.add(table_name)
            self.status.tables_managed = len(self._managed_tables)

        # Transform document to rows (pass template for semantic type processing)
        transformer = DocumentTransformer(config)
        rows = transformer.transform(document, template)

        # Determine sync strategy
        strategy = config.sync_strategy.value

        # Handle delete events — they mark the document deleted in PG. The
        # document's rows may live in ANY version table (its history
        # can span template versions), so apply across all of them — a
        # document_id absent from a sibling table is a harmless no-op.
        if event_type == EventType.DOCUMENT_DELETED.value:
            version_tables = await self.schema_manager.list_version_tables(
                namespace, template_value, config
            )
            schema = self.schema_manager.schema_for(namespace)
            targets = [f'"{schema}"."{t}"' for t in version_tables.values()] or [table_name]

            if event_type == EventType.DOCUMENT_DELETED.value and document.get("hard_delete"):
                # Hard-delete: remove rows from PostgreSQL
                async with self.pool.acquire() as conn:
                    target_version = document.get("version")
                    for target in targets:
                        if target_version is not None:
                            await conn.execute(
                                f'DELETE FROM {target} WHERE document_id = $1 AND version = $2',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                                document_id, target_version,
                            )
                        else:
                            await conn.execute(
                                f'DELETE FROM {target} WHERE document_id = $1',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                                document_id,
                            )
                latency_ms = (time.perf_counter() - start_time) * 1000
                metrics.record_event_processed(template_value, table_name, latency_ms, namespace)
                logger.info(f"Hard-deleted document {document_id} from {len(targets)} version table(s)")
                return True

            new_status = "deleted"
            async with self.pool.acquire() as conn:
                for target in targets:
                    await conn.execute(
                        f'UPDATE {target} SET status = $1 WHERE document_id = $2',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                        new_status,
                        document_id,
                    )
            latency_ms = (time.perf_counter() - start_time) * 1000
            metrics.record_event_processed(template_value, table_name, latency_ms, namespace)
            logger.info(f"Marked document {document_id} as {new_status} across {len(targets)} version table(s)")
            return True

        # Insert/update rows
        try:
            try:
                await self._write_rows(table_name, rows, strategy, transformer, document_id)
            except _MISSING_RELATION_ERRORS as e:
                # The ensured-table cache said the table was there, but it was
                # changed outside reporting-sync. Ensure it for real (the
                # deleted-namespace guard applies) and retry once; the rows
                # are upserts, so re-writing any that landed is harmless.
                logger.warning(f"{table_name} changed behind the table cache ({e}); re-ensuring")
                self.schema_manager.forget_ensured_table(namespace, template)
                table_name = await self.schema_manager.ensure_table_for_template(namespace, template)
                await self._write_rows(table_name, rows, strategy, transformer, document_id)

            # Pin-to-what-validated means an update can move a document to a
            # newer version's table; under latest_only the sibling tables
            # must lose their now-stale row or the entity views would show
            # the document twice.
            if strategy == "latest_only" and doc_template_version is not None:
                moved = await self.schema_manager.delete_from_sibling_version_tables(
                    namespace, template_value, config,
                    keep_version=int(doc_template_version),
                    document_id=document_id,
                    keep_revision=write_counter(document),
                )
                if moved:
                    logger.info(
                        f"Document {document_id} moved to v{doc_template_version} "
                        f"table ({moved} stale sibling row(s) removed)"
                    )

            latency_ms = (time.perf_counter() - start_time) * 1000
            metrics.record_event_processed(template_value, table_name, latency_ms, namespace)
            logger.info(
                f"Synced document {document_id} to {table_name} ({len(rows)} rows, {latency_ms:.1f}ms)"
            )
            return True

        except NamespaceDeletedError:
            raise  # an expected skip, which _process_message counts as one
        except Exception as e:
            metrics.record_event_failed(template_value, table_name, "insert_error", str(e), namespace)
            raise

    async def _write_rows(
        self,
        table_name: str,
        rows: list[dict[str, Any]],
        strategy: str,
        transformer: DocumentTransformer,
        document_id: str,
    ) -> None:
        async with self.pool.acquire() as conn:
            for row in rows:
                sql, values = transformer.generate_upsert_sql(table_name, row, strategy)
                try:
                    await conn.execute(sql, *values)
                except Exception as e:
                    logger.error(f"Error inserting row for {document_id}: {e}")
                    logger.debug(f"SQL: {sql}")
                    # Truncate values to avoid logging sensitive document content (L4)
                    truncated = [
                        (str(v)[:100] + "..." if len(str(v)) > 100 else v)
                        for v in values
                    ]
                    logger.debug(f"Values (truncated): {truncated}")
                    raise

    async def _template_syncs(self, template_id: str, pinned: dict[str, Any]) -> bool:
        """Whether a document of the template syncs: read from the template's
        latest version, as parity and batch sync read it. Turning sync off
        deletes the template's rows, and a document pinned to a version that
        still said "on" would write them back. The pinned version still shapes
        the row; it answers only when the latest cannot be read."""
        latest = await self._fetch_template(template_id)
        return self._get_reporting_config(latest or pinned).syncs

    async def _delete_synced_rows(
        self, event_type: str | None, template_id: str | None, template_value: str,
        config: ReportingConfig,
    ) -> None:
        """Turning a template's sync off deletes the rows it synced.

        Acts on a template event, other than a deactivation, whose template
        does not sync; any other event returns at once. Template
        Store keeps sync_enabled and sync_strategy one value per template, so
        the event's version speaks for the template. Its running batch-sync
        jobs are stopped first, since a job decides whether to sync only when
        it starts and would write the rows back. Its rows are deleted from
        every namespace schema, by template_id, so a template sharing its
        table keeps its own. Running on every such event makes it idempotent:
        a redelivery or a restore deletes whatever is there. Turning sync on
        again needs nothing here: parity finds the template's documents
        missing and starts the repair.
        """
        if not template_id or event_type == "template.deleted" or config.syncs:
            return
        stopped = await self.batch_sync.stop_template_jobs(template_id) if self.batch_sync else 0
        deleted = await self.schema_manager.delete_template_rows(template_value, config, template_id)
        if stopped or deleted:
            logger.info(
                f"Sync off for template {template_value}: stopped {stopped} batch sync "
                f"job(s), deleted {deleted} synced row(s)"
            )

    async def _process_template_event(self, event_data: dict[str, Any]) -> bool:
        """
        Process a template event (created, updated, activated, deleted/deactivated).

        Creates or updates the PostgreSQL table schema AND syncs template
        metadata to the templates table (status tracking).
        """
        start_time = time.perf_counter()
        event_type = event_data.get("event_type")
        template = event_data.get("template", {})
        template_value = template.get("value")
        template_id = template.get("template_id")

        if not template_value:
            logger.warning("Invalid template event: missing value")
            return False

        # Clear template cache
        for key in list(self._template_cache.keys()):
            if self._template_cache[key].get("value") == template_value:
                del self._template_cache[key]

        config = self._get_reporting_config(template)

        await self._delete_synced_rows(event_type, template_id, template_value, config)

        # A template event ensures the reporting table in the template's own
        # namespace schema (CASE-628); documents from other namespaces
        # materialise their own table lazily on their doc events.
        namespace = template.get("namespace") or "wip"

        if not config.syncs:
            logger.info(f"Sync disabled for template {template_value}, skipping schema update")
            # Still sync template metadata even if doc sync is disabled
        else:
            # The event carries the template as stored. One that extends
            # another lacks its inherited fields there, so its table is built
            # from the template re-read through Template Store's resolving
            # route — the shape its documents are validated and synced against.
            # A non-200 other than 404 (a broken chain answers 409) raises, so
            # the event is retried and, on its last delivery, recorded as a
            # drop rather than a table built from the stored half.
            table_template: dict[str, Any] | None = template
            if template.get("extends") and template_id and event_type != "template.deleted":
                table_template = await self._fetch_template(
                    template_id, int(template.get("version", 1))
                )
                if table_template is None:
                    logger.warning(
                        f"Template {template_value} v{template.get('version')} not found when "
                        "re-read resolved; no reporting table built for it"
                    )
            if table_template is not None:
                # Create or update document table
                # Uncached: a template event is rare, and a natural point to
                # re-check a table that may have been changed outside the service.
                table_name = await self.schema_manager.ensure_table_for_template(
                    namespace, table_template, cached=False
                )
                if table_name and table_name not in self._managed_tables:
                    self._managed_tables.add(table_name)
                    self.status.tables_managed = len(self._managed_tables)
                logger.info(f"Ensured table {table_name} for template {template_value}")

        # Sync template metadata to templates table
        if template_id:
            meta_table = await self.schema_manager.ensure_templates_table(namespace)

            try:
                async with self.pool.acquire() as conn:
                    if event_type == "template.deleted":
                        if template.get("hard_delete"):
                            # Hard-delete: remove from templates table
                            target_version = template.get("version")
                            if target_version is not None:
                                await conn.execute(
                                    f'DELETE FROM {meta_table} WHERE "namespace" = $1 AND "template_id" = $2 AND "version" = $3',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                                    namespace, template_id, target_version,
                                )
                            else:
                                await conn.execute(
                                    f'DELETE FROM {meta_table} WHERE "namespace" = $1 AND "template_id" = $2',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                                    namespace, template_id,
                                )
                        elif not await self._has_active_version(template, namespace):
                            # One row per template: it goes inactive only when
                            # the deactivated version was the last active one
                            # (other versions stay usable, PoNIF #2).
                            await conn.execute(
                                f"""
                                UPDATE {meta_table}
                                SET "status" = 'inactive',
                                    "updated_at" = NOW(),
                                    "updated_by" = $3
                                WHERE "namespace" = $1
                                  AND "template_id" = $2
                                """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                                namespace, template_id, event_data.get("changed_by"),
                            )
                    else:
                        await conn.execute(
                            f"""
                            INSERT INTO {meta_table} (
                                "template_id", "namespace", "value", "label",
                                "description", "version", "status", "extends",
                                "extends_version", "created_at", "created_by",
                                "updated_at", "updated_by"
                            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                            ON CONFLICT ("namespace", "template_id")
                            DO UPDATE SET
                                "value" = EXCLUDED."value",
                                "label" = EXCLUDED."label",
                                "description" = EXCLUDED."description",
                                "version" = EXCLUDED."version",
                                "status" = EXCLUDED."status",
                                "extends" = EXCLUDED."extends",
                                "extends_version" = EXCLUDED."extends_version",
                                "updated_at" = EXCLUDED."updated_at",
                                "updated_by" = EXCLUDED."updated_by"
                            """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            template_id,
                            namespace,
                            template_value,
                            template.get("label"),
                            template.get("description"),
                            template.get("version", 1),
                            template.get("status", "active"),
                            template.get("extends"),
                            template.get("extends_version"),
                            _parse_datetime(template.get("created_at")),
                            template.get("created_by"),
                            _parse_datetime(template.get("updated_at")),
                            template.get("updated_by"),
                        )

                latency_ms = (time.perf_counter() - start_time) * 1000
                logger.info(
                    f"Synced template {template_value} ({template_id}) "
                    f"to {meta_table} ({latency_ms:.1f}ms)"
                )
            except Exception as e:
                logger.error(f"Error syncing template metadata: {e}")
                raise

        return True

    async def _process_terminology_event(self, event_data: dict[str, Any]) -> bool:
        """
        Process a terminology event (created, updated, deleted, restored).

        Syncs the terminology to the terminologies table in PostgreSQL.
        """
        start_time = time.perf_counter()
        event_type = event_data.get("event_type")
        term_data = event_data.get("terminology", {})

        namespace = term_data["namespace"]
        terminology_id = term_data.get("terminology_id")

        if not terminology_id:
            logger.warning("Invalid terminology event: missing terminology_id")
            return False

        table_name = await self.schema_manager.ensure_terminologies_table(namespace)

        try:
            async with self.pool.acquire() as conn:
                if event_type == "terminology.deleted":
                    if term_data.get("hard_delete"):
                        # Hard delete: remove from terminologies table
                        await conn.execute(
                            f'DELETE FROM {table_name} WHERE "namespace" = $1 AND "terminology_id" = $2',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            namespace, terminology_id,
                        )
                    else:
                        # Soft delete (existing behavior)
                        await conn.execute(
                            f"""
                            UPDATE {table_name}
                            SET "status" = 'inactive',
                                "updated_at" = NOW(),
                                "updated_by" = $3
                            WHERE "namespace" = $1
                              AND "terminology_id" = $2
                            """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            namespace, terminology_id, event_data.get("changed_by"),
                        )
                else:
                    await conn.execute(
                        f"""
                        INSERT INTO {table_name} (
                            "terminology_id", "namespace", "value", "label",
                            "description", "case_sensitive", "allow_multiple",
                            "mutable", "status", "term_count",
                            "created_at", "created_by", "updated_at", "updated_by"
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
                        ON CONFLICT ("namespace", "terminology_id")
                        DO UPDATE SET
                            "value" = EXCLUDED."value",
                            "label" = EXCLUDED."label",
                            "description" = EXCLUDED."description",
                            "case_sensitive" = EXCLUDED."case_sensitive",
                            "allow_multiple" = EXCLUDED."allow_multiple",
                            "mutable" = EXCLUDED."mutable",
                            "status" = EXCLUDED."status",
                            "term_count" = EXCLUDED."term_count",
                            "updated_at" = EXCLUDED."updated_at",
                            "updated_by" = EXCLUDED."updated_by"
                        """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                        terminology_id,
                        namespace,
                        term_data.get("value"),
                        term_data.get("label"),
                        term_data.get("description"),
                        term_data.get("case_sensitive", False),
                        term_data.get("allow_multiple", False),
                        term_data.get("mutable", False),
                        term_data.get("status", "active"),
                        term_data.get("term_count", 0),
                        _parse_datetime(term_data.get("created_at")),
                        term_data.get("created_by"),
                        _parse_datetime(term_data.get("updated_at")),
                        term_data.get("updated_by"),
                    )

            await self._cascade_terminology_to_terms(event_data, namespace, terminology_id)

            latency_ms = (time.perf_counter() - start_time) * 1000
            logger.info(
                f"Synced terminology {term_data.get('value')} ({terminology_id}) "
                f"to {table_name} ({latency_ms:.1f}ms)"
            )
            return True

        except Exception as e:
            logger.error(f"Error syncing terminology: {e}")
            raise

    async def _cascade_terminology_to_terms(
        self, event_data: dict[str, Any], namespace: str, terminology_id: str,
    ) -> None:
        """Carry a terminology's delete or restore to its terms' rows.

        def-store changes the terms with the terminology and announces only
        the terminology, so the terms, term_names and term_relations rows
        follow here, mirroring what def-store did: a soft delete deactivates
        the ACTIVE terms (a deprecated term stays deprecated); a restore
        reactivates the inactive ones unless it was made with
        restore_terms=false (an event without the flag is a default
        restore, which revives them); a hard delete removes the terms, their
        names and every relation touching one of them.
        """
        event_type = event_data.get("event_type")
        term_data = event_data.get("terminology", {})
        if event_type == "terminology.deleted":
            action = "remove" if term_data.get("hard_delete") else "deactivate"
        elif event_type == "terminology.restored" and term_data.get("restore_terms", True):
            action = "reactivate"
        else:
            return

        terms = await self.schema_manager.ensure_terms_table(namespace)
        async with self.pool.acquire() as conn:
            if action == "remove":
                relations = await self.schema_manager.ensure_term_relations_table(namespace)
                names = await self.schema_manager.ensure_term_names_table(namespace)
                ids = f'SELECT "term_id" FROM {terms} WHERE "namespace" = $1 AND "terminology_id" = $2'  # nosec B608  # identifiers validated by ensure_*, values bound
                await conn.execute(
                    f'DELETE FROM {relations} WHERE "namespace" = $1 AND ("source_term_id" IN ({ids}) OR "target_term_id" IN ({ids}))',  # nosec B608  # identifiers validated by ensure_*, values bound
                    namespace, terminology_id,
                )
                await conn.execute(
                    f'DELETE FROM {names} WHERE "namespace" = $1 AND "terminology_id" = $2',  # nosec B608  # identifiers validated by ensure_*, values bound
                    namespace, terminology_id,
                )
                await conn.execute(
                    f'DELETE FROM {terms} WHERE "namespace" = $1 AND "terminology_id" = $2',  # nosec B608  # identifiers validated by ensure_*, values bound
                    namespace, terminology_id,
                )
            else:
                old, new = ("active", "inactive") if action == "deactivate" else ("inactive", "active")
                await conn.execute(
                    f"""
                    UPDATE {terms}
                    SET "status" = $3, "updated_at" = NOW(), "updated_by" = $4
                    WHERE "namespace" = $1 AND "terminology_id" = $2 AND "status" = $5
                    """,  # nosec B608  # identifiers validated by ensure_*, values bound
                    namespace, terminology_id, new, event_data.get("changed_by"), old,
                )
        self.closure.mark_dirty(namespace)

    async def _process_term_event(self, event_data: dict[str, Any]) -> bool:
        """
        Process a term event (created, updated, deprecated, deleted).

        Syncs the term to the terms table in PostgreSQL.
        """
        start_time = time.perf_counter()
        event_type = event_data.get("event_type")
        term_data = event_data.get("term", {})

        namespace = term_data["namespace"]
        term_id = term_data.get("term_id")

        if not term_id:
            logger.warning("Invalid term event: missing term_id")
            return False

        table_name = await self.schema_manager.ensure_terms_table(namespace)

        try:
            async with self.pool.acquire() as conn:
                if event_type == "term.deleted":
                    if term_data.get("hard_delete"):
                        # Hard delete: remove from terms and cascade
                        # term_relations and term_names
                        rel_table = await self.schema_manager.ensure_term_relations_table(namespace)
                        names_table = await self.schema_manager.ensure_term_names_table(namespace)
                        await conn.execute(
                            f'DELETE FROM {rel_table} WHERE "namespace" = $1 AND ("source_term_id" = $2 OR "target_term_id" = $2)',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            namespace, term_id,
                        )
                        await conn.execute(
                            f'DELETE FROM {names_table} WHERE "namespace" = $1 AND "term_id" = $2',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            namespace, term_id,
                        )
                        await conn.execute(
                            f'DELETE FROM {table_name} WHERE "namespace" = $1 AND "term_id" = $2',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            namespace, term_id,
                        )
                    else:
                        # Soft delete (existing behavior)
                        await conn.execute(
                            f"""
                            UPDATE {table_name}
                            SET "status" = 'inactive',
                                "updated_at" = NOW(),
                                "updated_by" = $3
                            WHERE "namespace" = $1
                              AND "term_id" = $2
                            """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            namespace, term_id, event_data.get("changed_by"),
                        )
                elif event_type == "term.deprecated":
                    await conn.execute(
                        f"""
                        UPDATE {table_name}
                        SET "status" = 'deprecated',
                            "deprecated_reason" = $3,
                            "replaced_by_term_id" = $4,
                            "updated_at" = NOW(),
                            "updated_by" = $5
                        WHERE "namespace" = $1
                          AND "term_id" = $2
                        """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                        namespace,
                        term_id,
                        term_data.get("deprecated_reason"),
                        term_data.get("replaced_by_term_id"),
                        event_data.get("changed_by"),
                    )
                else:
                    # Upsert for create/update
                    await conn.execute(
                        f"""
                        INSERT INTO {table_name} (
                            "term_id", "namespace", "terminology_id",
                            "terminology_value", "value", "aliases",
                            "label", "description", "sort_order",
                            "parent_term_id", "status",
                            "deprecated_reason", "replaced_by_term_id",
                            "created_at", "created_by", "updated_at", "updated_by"
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
                        ON CONFLICT ("namespace", "term_id")
                        DO UPDATE SET
                            "terminology_value" = EXCLUDED."terminology_value",
                            "value" = EXCLUDED."value",
                            "aliases" = EXCLUDED."aliases",
                            "label" = EXCLUDED."label",
                            "description" = EXCLUDED."description",
                            "sort_order" = EXCLUDED."sort_order",
                            "parent_term_id" = EXCLUDED."parent_term_id",
                            "status" = EXCLUDED."status",
                            "deprecated_reason" = EXCLUDED."deprecated_reason",
                            "replaced_by_term_id" = EXCLUDED."replaced_by_term_id",
                            "updated_at" = EXCLUDED."updated_at",
                            "updated_by" = EXCLUDED."updated_by"
                        """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                        term_id,
                        namespace,
                        term_data.get("terminology_id"),
                        term_data.get("terminology_value"),
                        term_data.get("value"),
                        json.dumps(term_data.get("aliases", [])),
                        term_data.get("label"),
                        term_data.get("description"),
                        term_data.get("sort_order", 0),
                        term_data.get("parent_term_id"),
                        term_data.get("status", "active"),
                        term_data.get("deprecated_reason"),
                        term_data.get("replaced_by_term_id"),
                        _parse_datetime(term_data.get("created_at")),
                        term_data.get("created_by"),
                        _parse_datetime(term_data.get("updated_at")),
                        term_data.get("updated_by"),
                    )

                    # Refresh the term's name rows wholesale — a term's
                    # names are a set, replaced as one
                    names_table = await self.schema_manager.ensure_term_names_table(namespace)
                    await conn.execute(
                        f'DELETE FROM {names_table} WHERE "namespace" = $1 AND "term_id" = $2',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                        namespace, term_id,
                    )
                    rows = term_name_rows(term_data)
                    if rows:
                        await conn.executemany(
                            f"""
                            INSERT INTO {names_table} (
                                "namespace", "term_id", "terminology_id",
                                "value", "type", "language", "source", "preferred"
                            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                            """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            [
                                (
                                    namespace, term_id,
                                    term_data.get("terminology_id"),
                                    r["value"], r["type"], r["language"],
                                    r["source"], r["preferred"],
                                )
                                for r in rows
                            ],
                        )

            latency_ms = (time.perf_counter() - start_time) * 1000
            logger.info(
                f"Synced term {term_data.get('value')} ({term_id}) "
                f"to {table_name} ({latency_ms:.1f}ms)"
            )
            # Hierarchy may have moved (parent_term_id, term lifecycle) —
            # the debounce coalesces bursts into one closure rebuild
            self.closure.mark_dirty(namespace)
            return True

        except Exception as e:
            logger.error(f"Error syncing term: {e}")
            raise

    async def _has_active_version(self, template: dict[str, Any], namespace: str) -> bool:
        """Whether the template still has an active version, by Template
        Store. Raises when it cannot answer: the event is retried rather
        than marking a template inactive on no evidence."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{settings.template_store_url}/api/template-store/templates",
                params={"namespace": template.get("namespace") or namespace,
                        "value": template.get("value"), "status": "active", "page_size": 1},
                headers={"X-API-Key": settings.api_key},
            )
        if response.status_code != 200:
            raise RuntimeError(
                f"Template Store answered HTTP {response.status_code} for the active versions "
                f"of {template.get('value')}"
            )
        return bool(response.json().get("items"))

    async def _process_term_relation_event(self, event_data: dict[str, Any]) -> bool:
        """
        Process a term_relation event (created, deleted).

        Syncs the term_relation to the term_relations table in PostgreSQL.
        """
        start_time = time.perf_counter()
        event_type = event_data.get("event_type")
        rel = event_data.get("term_relation", {})

        namespace = rel["namespace"]
        source_term_id = rel.get("source_term_id")
        target_term_id = rel.get("target_term_id")
        relation_type = rel.get("relation_type")

        if not source_term_id or not target_term_id or not relation_type:
            logger.warning("Invalid term_relation event: missing required fields")
            return False

        # Ensure table exists
        table_name = await self.schema_manager.ensure_term_relations_table(namespace)

        try:
            async with self.pool.acquire() as conn:
                if event_type == "term_relation.deleted":
                    if rel.get("hard_delete"):
                        # Hard delete: remove from table
                        await conn.execute(
                            f"""
                            DELETE FROM {table_name}
                            WHERE "namespace" = $1
                              AND "source_term_id" = $2
                              AND "target_term_id" = $3
                              AND "relation_type" = $4
                            """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            namespace, source_term_id, target_term_id, relation_type,
                        )
                    else:
                        # Soft delete (existing behavior)
                        await conn.execute(
                            f"""
                            UPDATE {table_name}
                            SET "status" = 'inactive'
                            WHERE "namespace" = $1
                              AND "source_term_id" = $2
                              AND "target_term_id" = $3
                              AND "relation_type" = $4
                            """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                            namespace, source_term_id, target_term_id, relation_type,
                        )
                else:
                    # Upsert for create/reactivate
                    await conn.execute(
                        f"""
                        INSERT INTO {table_name} (
                            "namespace", "source_term_id", "target_term_id",
                            "relation_type", "source_term_value", "target_term_value",
                            "source_terminology_id", "target_terminology_id",
                            "metadata", "status", "created_at", "created_by"
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, NOW(), $11)
                        ON CONFLICT ("namespace", "source_term_id", "target_term_id", "relation_type")
                        DO UPDATE SET
                            "status" = EXCLUDED."status",
                            -- an event without the values keeps the stored ones
                            "source_term_value" = COALESCE(EXCLUDED."source_term_value", {table_name}."source_term_value"),
                            "target_term_value" = COALESCE(EXCLUDED."target_term_value", {table_name}."target_term_value"),
                            "metadata" = EXCLUDED."metadata",
                            "created_by" = EXCLUDED."created_by"
                        """,  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                        namespace,
                        source_term_id,
                        target_term_id,
                        relation_type,
                        rel.get("source_term_value"),
                        rel.get("target_term_value"),
                        rel.get("source_terminology_id"),
                        rel.get("target_terminology_id"),
                        json.dumps(rel.get("metadata", {})),
                        rel.get("status", "active"),
                        rel.get("created_by"),
                    )

            latency_ms = (time.perf_counter() - start_time) * 1000
            logger.info(
                f"Synced term_relation {source_term_id} --{relation_type}--> "
                f"{target_term_id} to {table_name} ({latency_ms:.1f}ms)"
            )
            self.closure.mark_dirty(namespace)
            return True

        except Exception as e:
            logger.error(f"Error syncing term_relation: {e}")
            raise

    async def _process_message(self, msg) -> None:
        """Process a single NATS message."""
        # The document handler counts most outcomes itself, with the template;
        # one it has not counted is counted here (metrics.record_message_*).
        counted = metrics.outcomes
        try:
            # Parse event data
            event_data = json.loads(msg.data.decode())
            event_type = event_data.get("event_type", "")

            logger.debug(f"Processing event: {event_type}")

            success = False

            if event_type.startswith("document."):
                success = await self._process_document_event(event_data)
            elif event_type.startswith("template."):
                success = await self._process_template_event(event_data)
            elif event_type.startswith("terminology."):
                success = await self._process_terminology_event(event_data)
            elif event_type.startswith("term."):
                success = await self._process_term_event(event_data)
            elif event_type.startswith("term_relation."):
                success = await self._process_term_relation_event(event_data)
            else:
                logger.warning(f"Unknown event type: {event_type}")
                success = True  # Don't retry unknown events

            if success:
                await self._ack(msg)
                metrics.record_message_processed(counted)
                self.status.events_processed += 1
                self.status.last_event_processed = datetime.now(UTC)
            else:
                metrics.record_message_failed(counted, _error_type(event_data))
                await self._nak_or_record_drop(msg, event_data, "processing returned failure")

        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON in message: {e}")
            metrics.record_message_failed(counted, "invalid_json")
            await self._ack(msg)  # Don't retry invalid messages
            self.status.events_failed += 1

        except NamespaceDeletedError as e:
            # The namespace was deleted after this event was published; its
            # data is gone everywhere, and a retry would meet the same answer.
            logger.info(f"Skipping event for deleted namespace {e.namespace!r}")
            await self._ack(msg)
            metrics.record_message_processed(counted)
            self.status.events_skipped_deleted_namespace += 1

        except Exception as e:
            logger.error(f"Error processing message: {e}", exc_info=True)
            event = None
            with contextlib.suppress(Exception):
                event = json.loads(msg.data.decode())
            metrics.record_message_failed(counted, _error_type(event))
            await self._nak_or_record_drop(msg, event, str(e))

    @staticmethod
    async def _ack(msg) -> None:
        """Acknowledge a message the worker has dealt with, then move the
        stall clock."""
        await msg.ack()
        metrics.record_message_acked()

    # Bounded ring of recent terminal drops kept on the status object.
    _RECENT_DROPS_MAX = 20

    async def _nak_or_record_drop(
        self, msg, event_data: dict | None, error: str
    ) -> None:
        """Nak for redelivery — and if this was the final permitted delivery,
        record the loss distinctly and terminate the message.

        JetStream stops delivering after the consumer's max_deliver, so a
        failure on that delivery means the entity is permanently absent from
        SQL. The aggregate events_failed counter cannot distinguish a retry
        that later succeeded from that permanent loss — the drop counter and
        ring exist so the loss is queryable via the status endpoint instead
        of only reconstructable from worker logs.
        """
        deliveries = 1
        try:
            nd = msg.metadata.num_delivered
            if isinstance(nd, int):
                deliveries = nd
        except Exception:
            pass

        if deliveries >= settings.retry_attempts:
            entity_id = None
            namespace = None
            for container, id_key in (
                ("document", "document_id"),
                ("template", "template_id"),
                ("terminology", "terminology_id"),
                ("term", "term_id"),
                # A relation has no id of its own; its source term names it.
                ("term_relation", "source_term_id"),
            ):
                obj = (event_data or {}).get(container)
                if isinstance(obj, dict) and obj.get(id_key):
                    entity_id = obj[id_key]
                    namespace = obj.get("namespace")
                    break

            drop = DroppedEvent(
                event_type=(event_data or {}).get("event_type", "unknown"),
                entity_id=entity_id,
                namespace=namespace,
                error=error[:500],
                deliveries=deliveries,
                dropped_at=datetime.now(UTC),
            )
            self.status.events_dropped += 1
            self.status.recent_drops.append(drop)
            del self.status.recent_drops[:-self._RECENT_DROPS_MAX]
            logger.error(
                "TERMINAL DROP after %d deliveries — %s %s (namespace=%s) "
                "will not be retried: %s",
                deliveries, drop.event_type, entity_id or "?", namespace, error,
            )

            # A nak would leave it in the consumer's num_ack_pending for good:
            # JetStream neither redelivers it nor lets it go.
            await msg.term()
        else:
            await msg.nak(delay=settings.retry_delay_ms / 1000)
        self.status.events_failed += 1

    async def start(self) -> None:
        """Start the sync worker."""
        logger.info("Starting sync worker...")
        self._running = True
        self.status.running = True

        # Create durable consumer
        try:
            consumer_config = ConsumerConfig(
                durable_name=settings.nats_durable_name,
                deliver_policy=DeliverPolicy.ALL,
                ack_policy=AckPolicy.EXPLICIT,
                max_deliver=settings.retry_attempts,
                ack_wait=30,  # seconds
            )

            # Subscribe to the stream
            sub = await self.js.pull_subscribe(
                subject="wip.>",
                durable=settings.nats_durable_name,
                stream=settings.nats_stream_name,
                config=consumer_config,
            )

            logger.info(
                f"Subscribed to stream {settings.nats_stream_name} "
                f"with consumer {settings.nats_durable_name}"
            )

            # Process messages
            fetch_errors = 0
            while self._running:
                try:
                    messages = await sub.fetch(batch=settings.batch_size, timeout=5)
                except TimeoutError:
                    # No messages available: a healthy, empty poll
                    fetch_errors = 0
                    continue
                except Exception as e:
                    # A subscription whose stream or consumer is gone fails
                    # every fetch. Give up after a run of failures so the
                    # supervisor re-subscribes, instead of spinning forever.
                    fetch_errors += 1
                    if fetch_errors >= MAX_CONSECUTIVE_FETCH_ERRORS:
                        raise RuntimeError(
                            f"{fetch_errors} consecutive fetch failures: {e}"
                        ) from e
                    logger.error(f"Error fetching messages: {e}")
                    await asyncio.sleep(1)
                    continue
                fetch_errors = 0
                try:
                    for msg in messages:
                        await self._process_message(msg)
                except Exception as e:
                    logger.error(f"Error processing messages: {e}")
                    await asyncio.sleep(1)

        except Exception as e:
            logger.error(f"Fatal error in sync worker: {e}", exc_info=True)
            self._running = False
            self.status.running = False
            raise

    async def stop(self) -> None:
        """Stop the sync worker."""
        logger.info("Stopping sync worker...")
        self._running = False
        self.status.running = False


async def run_sync_worker(
    nats_client: NATS,
    jetstream: JetStreamContext,
    postgres_pool: asyncpg.Pool,
    status: SyncStatus,
    closure: TermClosureMaintainer | None = None,
    batch_sync: BatchSyncService | None = None,
) -> None:
    """Run the sync worker."""
    worker = SyncWorker(
        nats_client, jetstream, postgres_pool, status, closure=closure, batch_sync=batch_sync,
    )
    await worker.start()
