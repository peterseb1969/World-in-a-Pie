"""
Tests for the SyncWorker.

All external dependencies (NATS, PostgreSQL, httpx) are mocked so these
tests can run without infrastructure.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import httpx
import pytest

from reporting_sync.metrics import MetricsCollector, metrics
from reporting_sync.models import AlertSeverity, AlertType, ConsumerInfo, SyncStatus
from reporting_sync.schema_manager import NamespaceDeletedError
from reporting_sync.worker import SyncWorker

# =========================================================================
# Fixtures
# =========================================================================


@pytest.fixture
def sync_status():
    """Fresh SyncStatus for each test."""
    return SyncStatus(
        running=False,
        connected_to_nats=True,
        connected_to_postgres=True,
    )


@pytest.fixture
def mock_nats():
    """Mock NATS client."""
    return MagicMock()


@pytest.fixture
def mock_jetstream():
    """Mock JetStream context."""
    js = MagicMock()
    js.pull_subscribe = AsyncMock()
    return js


@pytest.fixture
def mock_pool():
    """Mock asyncpg connection pool with context manager support."""
    pool = MagicMock()
    conn = AsyncMock()
    conn.execute = AsyncMock()
    conn.fetchval = AsyncMock(return_value=True)
    conn.fetch = AsyncMock(return_value=[])

    # pool.acquire() returns an async context manager
    acm = AsyncMock()
    acm.__aenter__ = AsyncMock(return_value=conn)
    acm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire.return_value = acm

    return pool, conn


def _make_template(
    template_id="0190c000-0000-7000-0000-000000000001",
    value="person",
    version=1,
    fields=None,
    reporting=None,
    namespace="wip",
):
    """Build a minimal template dict for tests."""
    return {
        "template_id": template_id,
        "value": value,
        "version": version,
        "namespace": namespace,
        "fields": fields or [
            {"name": "first_name", "type": "string"},
            {"name": "last_name", "type": "string"},
            {"name": "email", "type": "string"},
        ],
        "reporting": reporting or {},
    }


def _make_document_event(
    event_type="document.created",
    document_id="0190d000-0000-7000-0000-000000000001",
    template_id="0190c000-0000-7000-0000-000000000001",
    data=None,
):
    """Build a document event payload."""
    return {
        "event_type": event_type,
        "document": {
            "document_id": document_id,
            "template_id": template_id,
            "template_version": 1,
            "version": 1,
            "status": "active",
            "identity_hash": "abc123",
            "namespace": "wip",
            "created_at": "2024-01-30T10:00:00Z",
            "created_by": "test-user",
            "data": data or {
                "first_name": "John",
                "last_name": "Doe",
                "email": "john@example.com",
            },
            "term_references": [],
            "file_references": [],
        },
    }


def _make_template_event(
    event_type="template.created",
    template_id="0190c000-0000-7000-0000-000000000001",
    value="person",
):
    """Build a template event payload."""
    return {
        "event_type": event_type,
        "template": _make_template(template_id=template_id, value=value),
    }


def _make_nats_message(event_data: dict) -> MagicMock:
    """Create a mock NATS message with JSON data."""
    msg = MagicMock()
    msg.data = json.dumps(event_data).encode()
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


@pytest.fixture
def worker(mock_nats, mock_jetstream, mock_pool, sync_status):
    """Create a SyncWorker with all mocked dependencies."""
    pool, _conn = mock_pool
    w = SyncWorker(mock_nats, mock_jetstream, pool, sync_status)
    # Mock the schema_manager methods
    w.schema_manager.table_exists = AsyncMock(return_value=False)
    w.schema_manager.create_table = AsyncMock(return_value="CREATE TABLE ...")
    w.schema_manager.ensure_table_for_template = AsyncMock(return_value="doc_person")
    w.schema_manager.ensure_templates_table = AsyncMock(return_value="templates")
    w.schema_manager.update_table_schema = AsyncMock(return_value=[])
    return w


# =========================================================================
# Process Document Create Event
# =========================================================================


class TestProcessDocumentCreate:
    """Tests for processing document.created events."""

    @pytest.mark.asyncio
    async def test_create_event_fetches_template_and_inserts(self, worker, mock_pool):
        """A document.created event fetches the template, ensures the table, and inserts."""
        _pool, conn = mock_pool
        template = _make_template()
        event = _make_document_event(event_type="document.created")

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            result = await worker._process_document_event(event)

        assert result is True
        worker.schema_manager.ensure_table_for_template.assert_awaited_once()
        conn.execute.assert_awaited()

        # Verify SQL is an INSERT statement
        sql_arg = conn.execute.call_args[0][0]
        assert "INSERT INTO" in sql_arg

    @pytest.mark.asyncio
    async def test_create_event_message_ack(self, worker, mock_pool):
        """Full message processing: success results in ack."""
        _pool, _conn = mock_pool
        template = _make_template()
        event = _make_document_event()
        msg = _make_nats_message(event)

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            await worker._process_message(msg)

        msg.ack.assert_awaited_once()
        assert worker.status.events_processed == 1


# =========================================================================
# Process Document Update Event
# =========================================================================


class TestProcessDocumentUpdate:
    """Tests for processing document.updated events."""

    @pytest.mark.asyncio
    async def test_update_event_upserts_row(self, worker, mock_pool):
        """A document.updated event produces an UPSERT SQL statement."""
        _pool, conn = mock_pool
        template = _make_template()
        event = _make_document_event(event_type="document.updated")
        event["document"]["version"] = 2

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            result = await worker._process_document_event(event)

        assert result is True
        sql_arg = conn.execute.call_args[0][0]
        assert "INSERT INTO" in sql_arg
        assert "ON CONFLICT" in sql_arg

    @pytest.mark.asyncio
    async def test_update_uses_latest_only_strategy_by_default(self, worker, mock_pool):
        """Default strategy is latest_only, which produces ON CONFLICT (document_id) DO UPDATE."""
        _pool, conn = mock_pool
        template = _make_template()
        event = _make_document_event(event_type="document.updated")

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            await worker._process_document_event(event)

        sql_arg = conn.execute.call_args[0][0]
        assert "ON CONFLICT (document_id)" in sql_arg
        assert "DO UPDATE SET" in sql_arg


# =========================================================================
# Process Document Delete Event
# =========================================================================


class TestProcessDocumentDelete:
    """Tests for processing document.deleted events."""

    @pytest.mark.asyncio
    async def test_delete_event_updates_status(self, worker, mock_pool):
        """A document.deleted event UPDATEs the row's status to 'deleted'."""
        _pool, conn = mock_pool
        template = _make_template()
        event = _make_document_event(event_type="document.deleted")

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            result = await worker._process_document_event(event)

        assert result is True
        # The delete path uses conn.execute with an UPDATE statement
        sql_arg = conn.execute.call_args[0][0]
        assert "UPDATE" in sql_arg
        assert "status" in sql_arg

    @pytest.mark.asyncio
    async def test_delete_passes_document_id_and_status(self, worker, mock_pool):
        """Delete SQL passes 'deleted' status and the document_id."""
        _pool, conn = mock_pool
        template = _make_template()
        event = _make_document_event(
            event_type="document.deleted",
            document_id="0190d000-0000-7000-0000-000000000999",
        )

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            await worker._process_document_event(event)

        call_args = conn.execute.call_args
        # positional args: (sql, "deleted", "0190d000-0000-7000-0000-000000000999")
        assert call_args[0][1] == "deleted"
        assert call_args[0][2] == "0190d000-0000-7000-0000-000000000999"


# =========================================================================
# Process Template Event
# =========================================================================


class TestProcessTemplateEvent:
    """Tests for processing template events."""

    @pytest.mark.asyncio
    async def test_template_event_ensures_table(self, worker):
        """A template event triggers ensure_table_for_template."""
        event = _make_template_event()
        result = await worker._process_template_event(event)
        assert result is True
        worker.schema_manager.ensure_table_for_template.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_template_event_syncs_metadata(self, worker, mock_pool):
        """Template created/updated events upsert to templates metadata table."""
        _, conn = mock_pool
        event = _make_template_event(event_type="template.created")
        result = await worker._process_template_event(event)
        assert result is True
        worker.schema_manager.ensure_templates_table.assert_awaited()
        # Should INSERT/upsert (not UPDATE for delete)
        sql = conn.execute.call_args[0][0]
        assert "INSERT INTO" in sql

    @pytest.mark.asyncio
    async def test_template_deleted_sets_inactive(self, worker, mock_pool):
        """template.deleted event sets status to inactive in metadata table."""
        _, conn = mock_pool
        event = _make_template_event(event_type="template.deleted")
        result = await worker._process_template_event(event)
        assert result is True
        worker.schema_manager.ensure_templates_table.assert_awaited()
        sql = conn.execute.call_args[0][0]
        assert "UPDATE" in sql
        assert "'inactive'" in sql

    @pytest.mark.asyncio
    async def test_template_activated_upserts_status(self, worker, mock_pool):
        """template.activated event upserts with active status."""
        _, conn = mock_pool
        event = _make_template_event(event_type="template.activated")
        event["template"]["status"] = "active"
        result = await worker._process_template_event(event)
        assert result is True
        sql = conn.execute.call_args[0][0]
        assert "INSERT INTO" in sql

    @pytest.mark.asyncio
    async def test_template_event_invalidates_cache(self, worker):
        """Template events clear the matching entry from the template cache."""
        template = _make_template(template_id="0190c000-0000-7000-0000-000000000001", value="person")
        worker._template_cache["0190c000-0000-7000-0000-000000000001"] = template

        event = _make_template_event(template_id="0190c000-0000-7000-0000-000000000001", value="person")
        await worker._process_template_event(event)

        assert "0190c000-0000-7000-0000-000000000001" not in worker._template_cache

    @pytest.mark.asyncio
    async def test_template_event_missing_value_returns_false(self, worker):
        """Template event without a 'value' field returns False."""
        event = {"event_type": "template.created", "template": {"template_id": "0190c000-0000-7000-0000-000000000001"}}
        result = await worker._process_template_event(event)
        assert result is False

    @pytest.mark.asyncio
    async def test_extending_template_event_builds_table_from_resolved(self, worker, mock_pool):
        """An extending template's table is built from the resolved template,
        not the stored one the event carries (which lacks inherited fields)."""
        _, conn = mock_pool
        event = _make_template_event(value="child")
        event["template"].update(
            {"version": 3, "extends": "0190c000-0000-7000-0000-0000000000aa", "extends_version": 1,
             "fields": [{"name": "b", "type": "string"}]}
        )
        resolved = _make_template(value="child", version=3, fields=[
            {"name": "a", "type": "string"}, {"name": "b", "type": "string"},
        ])
        worker._fetch_template = AsyncMock(return_value=resolved)

        result = await worker._process_template_event(event)

        assert result is True
        worker._fetch_template.assert_awaited_once_with("0190c000-0000-7000-0000-000000000001", 3)
        built_from = worker.schema_manager.ensure_table_for_template.call_args[0][1]
        assert [f["name"] for f in built_from["fields"]] == ["a", "b"]
        # Metadata still records the template as stored (its extends link).
        assert "0190c000-0000-7000-0000-0000000000aa" in conn.execute.call_args[0]

    @pytest.mark.asyncio
    async def test_extending_template_broken_chain_raises_for_retry(self, worker):
        """A broken chain (Template Store 409) raises, so the event is retried
        and finally recorded as a drop — never a table from the stored half."""
        event = _make_template_event(value="child")
        event["template"].update({"extends": "0190c000-0000-7000-0000-0000000000aa", "extends_version": 9})
        worker._fetch_template = AsyncMock(side_effect=RuntimeError("Template Store returned 409"))

        with pytest.raises(RuntimeError):
            await worker._process_template_event(event)
        worker.schema_manager.ensure_table_for_template.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_extending_template_not_found_skips_table(self, worker, mock_pool):
        """When the resolved template is gone (404), no half table is built;
        the event still succeeds and syncs metadata."""
        _, conn = mock_pool
        event = _make_template_event(value="child")
        event["template"].update({"extends": "0190c000-0000-7000-0000-0000000000aa", "extends_version": 9})
        worker._fetch_template = AsyncMock(return_value=None)

        result = await worker._process_template_event(event)

        assert result is True
        worker.schema_manager.ensure_table_for_template.assert_not_awaited()
        conn.execute.assert_awaited()

    @pytest.mark.asyncio
    async def test_non_extending_template_event_does_not_refetch(self, worker):
        """A template without a parent is built from the event payload as before."""
        event = _make_template_event()
        worker._fetch_template = AsyncMock()
        await worker._process_template_event(event)
        worker._fetch_template.assert_not_awaited()
        assert worker.schema_manager.ensure_table_for_template.call_args[0][1] is event["template"]

    @pytest.mark.asyncio
    async def test_template_event_sync_disabled_still_syncs_metadata(self, worker, mock_pool):
        """When sync is disabled, doc table is skipped but metadata still synced."""
        _, conn = mock_pool
        event = _make_template_event()
        event["template"]["reporting"] = {"sync_enabled": False}
        result = await worker._process_template_event(event)
        assert result is True
        # ensure_table_for_template should NOT be called when sync is disabled
        worker.schema_manager.ensure_table_for_template.assert_not_awaited()
        # But metadata should still be synced
        worker.schema_manager.ensure_templates_table.assert_awaited()
        conn.execute.assert_awaited()


# =========================================================================
# Template Caching
# =========================================================================


class TestTemplateCaching:
    """Tests for template fetch caching."""

    @pytest.mark.asyncio
    async def test_cache_hit_avoids_http_call(self, worker):
        """When template is cached, no HTTP request is made."""
        template = _make_template()
        worker._template_cache["0190c000-0000-7000-0000-000000000001"] = template

        with patch("reporting_sync.worker.httpx.AsyncClient") as mock_client_cls:
            result = await worker._fetch_template("0190c000-0000-7000-0000-000000000001")

        assert result == template
        mock_client_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_cache_miss_fetches_via_http(self, worker):
        """When template is not cached, an HTTP GET is made."""
        template = _make_template()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = template

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("reporting_sync.worker.httpx.AsyncClient", return_value=mock_client):
            result = await worker._fetch_template("0190c000-0000-7000-0000-000000000001")

        assert result == template
        assert "0190c000-0000-7000-0000-000000000001" in worker._template_cache

    @pytest.mark.asyncio
    async def test_second_fetch_uses_cache(self, worker, mock_pool):
        """After first fetch populates cache, second fetch uses it."""
        _pool, _conn = mock_pool
        template = _make_template()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = template

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("reporting_sync.worker.httpx.AsyncClient", return_value=mock_client):
            # First call fetches via HTTP
            result1 = await worker._fetch_template("0190c000-0000-7000-0000-000000000001")
            # Second call should use cache
            result2 = await worker._fetch_template("0190c000-0000-7000-0000-000000000001")

        assert result1 == result2
        # HTTP client.get should only be called once
        assert mock_client.get.await_count == 1


# =========================================================================
# Error Handling
# =========================================================================


class TestErrorHandling:
    """Tests for error handling in event processing."""

    @pytest.mark.asyncio
    async def test_invalid_event_data_missing_document_id(self, worker):
        """Event without document_id returns False."""
        event = {
            "event_type": "document.created",
            "document": {
                "template_id": "0190c000-0000-7000-0000-000000000001",
                # missing document_id
            },
        }
        result = await worker._process_document_event(event)
        assert result is False

    @pytest.mark.asyncio
    async def test_invalid_event_data_missing_template_id(self, worker):
        """Event without template_id returns False."""
        event = {
            "event_type": "document.created",
            "document": {
                "document_id": "0190d000-0000-7000-0000-000000000001",
                # missing template_id
            },
        }
        result = await worker._process_document_event(event)
        assert result is False

    @pytest.mark.asyncio
    async def test_missing_template_acks_event(self, worker):
        """When template doesn't exist (404), ACK the event — retrying won't help."""
        event = _make_document_event()

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=None)):
            result = await worker._process_document_event(event)

        assert result is True  # ACK, not NAK

    @pytest.mark.asyncio
    async def test_template_fetch_404(self, worker):
        """HTTP 404 for template returns None."""
        mock_response = MagicMock()
        mock_response.status_code = 404

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("reporting_sync.worker.httpx.AsyncClient", return_value=mock_client):
            result = await worker._fetch_template("TPL-NOTFOUND")

        assert result is None
        assert "TPL-NOTFOUND" not in worker._template_cache

    @pytest.mark.asyncio
    async def test_template_fetch_connection_error_raises(self, worker):
        """Connection error during template fetch raises so event gets retried."""
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("Connection refused"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("reporting_sync.worker.httpx.AsyncClient", return_value=mock_client), \
             pytest.raises(RuntimeError, match="Cannot connect to Template Store"):
            await worker._fetch_template("0190c000-0000-7000-0000-000000000001")

    @pytest.mark.asyncio
    async def test_template_fetch_timeout_raises(self, worker):
        """Timeout during template fetch raises so event gets retried."""
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=httpx.TimeoutException("timed out"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("reporting_sync.worker.httpx.AsyncClient", return_value=mock_client), \
             pytest.raises(RuntimeError, match="Template Store timeout"):
            await worker._fetch_template("0190c000-0000-7000-0000-000000000001")

    @pytest.mark.asyncio
    async def test_template_fetch_server_error_raises(self, worker):
        """5xx from Template Store raises so event gets retried."""
        mock_response = MagicMock()
        mock_response.status_code = 500

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("reporting_sync.worker.httpx.AsyncClient", return_value=mock_client), \
             pytest.raises(RuntimeError, match="Template Store returned 500"):
            await worker._fetch_template("0190c000-0000-7000-0000-000000000001")

    @pytest.mark.asyncio
    async def test_db_insert_error_raises(self, worker, mock_pool):
        """Database error during insert propagates as exception."""
        _pool, conn = mock_pool
        conn.execute = AsyncMock(side_effect=Exception("unique constraint violation"))
        template = _make_template()
        event = _make_document_event()

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)), pytest.raises(Exception, match="unique constraint violation"):
            await worker._process_document_event(event)


# =========================================================================
# Message Ack / Nak
# =========================================================================


class TestMessageAckNak:
    """Tests for message acknowledgement behavior."""

    @pytest.mark.asyncio
    async def test_successful_event_acks_message(self, worker, mock_pool):
        """Successful event processing acks the NATS message."""
        _pool, _conn = mock_pool
        template = _make_template()
        event = _make_document_event()
        msg = _make_nats_message(event)

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            await worker._process_message(msg)

        msg.ack.assert_awaited_once()
        msg.nak.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_template_acks_message(self, worker, mock_pool):
        """Template not found (404) ACKs the message — retrying won't help."""
        _pool, _conn = mock_pool
        event = _make_document_event()
        msg = _make_nats_message(event)

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=None)):
            await worker._process_message(msg)

        msg.ack.assert_awaited_once()
        msg.nak.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transient_error_naks_message(self, worker, mock_pool):
        """Transient errors (connection, timeout) NAK for retry."""
        _pool, _conn = mock_pool
        event = _make_document_event()
        msg = _make_nats_message(event)

        with patch.object(worker, "_fetch_template", AsyncMock(side_effect=RuntimeError("Cannot connect"))):
            await worker._process_message(msg)

        msg.nak.assert_awaited_once()
        msg.ack.assert_not_awaited()
        assert worker.status.events_failed == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("event_type,handler", [
        ("document.created", "_process_document_event"),
        ("template.created", "_process_template_event"),
        ("terminology.created", "_process_terminology_event"),
        ("term.created", "_process_term_event"),
        ("term_relation.created", "_process_term_relation_event"),
    ])
    @pytest.mark.parametrize("outcome,moves", [
        ({"return_value": True}, True),
        ({"side_effect": NamespaceDeletedError("gone")}, True),
        ({"return_value": False}, False),
        ({"side_effect": RuntimeError("Template Store answered 503")}, False),
    ])
    async def test_an_acked_message_of_any_type_moves_the_stall_clock(
        self, worker, monkeypatch, event_type, handler, outcome, moves,
    ):
        """A long terminology import is work; a message that fails is not."""
        monkeypatch.setattr(metrics, "last_event_at", None)
        monkeypatch.setattr(worker, handler, AsyncMock(**outcome))
        msg = _make_nats_message({"event_type": event_type})
        await worker._process_message(msg)
        assert msg.ack.await_count == int(moves)
        assert (metrics.last_event_at is not None) == moves


EVENT_KINDS = ["document", "template", "terminology", "term", "term_relation"]


@pytest.fixture
def counts(monkeypatch) -> MetricsCollector:
    """A collector of its own in the worker's place."""
    collector = MetricsCollector()
    monkeypatch.setattr("reporting_sync.worker.metrics", collector)
    return collector


class TestEveryMessageIsCountedOnce:
    """The error-rate alert and `wip-toolkit status` read these counters, so
    an event of any type that fails must show in them."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", EVENT_KINDS)
    @pytest.mark.parametrize("outcome,processed,failed", [
        ({"return_value": True}, 1, 0),
        ({"side_effect": NamespaceDeletedError("gone")}, 1, 0),
        ({"return_value": False}, 0, 1),
        ({"side_effect": RuntimeError("Template Store answered 503")}, 0, 1),
    ])
    async def test_whatever_its_type(self, worker, monkeypatch, counts, kind, outcome, processed, failed):
        monkeypatch.setattr(worker, f"_process_{kind}_event", AsyncMock(**outcome))
        await worker._process_message(_make_nats_message({"event_type": f"{kind}.created"}))
        assert (counts.events_processed, counts.events_failed) == (processed, failed)
        assert counts.get_errors_by_type() == ({f"{kind}_error": 1} if failed else {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("data,processed,failed", [
        (b"{not json", 0, 1), (b"[1]", 0, 1), (b'{"event_type": "other.created"}', 1, 0),
    ])
    async def test_a_message_that_is_no_known_event(self, worker, counts, data, processed, failed):
        msg = _make_nats_message({})
        msg.data = data
        await worker._process_message(msg)
        assert (counts.events_processed, counts.events_failed) == (processed, failed)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("write,processed,failed", [(None, 1, 0), (RuntimeError("disk full"), 0, 1)])
    async def test_an_outcome_the_document_handler_counts_is_not_counted_again(
        self, worker, mock_pool, monkeypatch, counts, write, processed, failed,
    ):
        monkeypatch.setattr(worker, "_fetch_template", AsyncMock(return_value=_make_template()))
        monkeypatch.setattr(worker, "_write_rows", AsyncMock(side_effect=write))
        await worker._process_message(_make_nats_message(_make_document_event()))
        assert (counts.events_processed, counts.events_failed) == (processed, failed)
        assert counts.get_errors_by_type() == ({"insert_error": 1} if failed else {})

    @pytest.mark.asyncio
    async def test_a_namespace_deleted_while_its_rows_are_written_is_a_skip(
        self, worker, mock_pool, monkeypatch, counts,
    ):
        """The write misses the table and re-ensuring it meets the deletion."""
        monkeypatch.setattr(worker, "_fetch_template", AsyncMock(return_value=_make_template()))
        monkeypatch.setattr(worker, "_write_rows", AsyncMock(side_effect=asyncpg.UndefinedTableError("gone")))
        monkeypatch.setattr(worker.schema_manager, "forget_ensured_table", MagicMock())
        monkeypatch.setattr(
            worker.schema_manager, "ensure_table_for_template",
            AsyncMock(side_effect=['"wip"."doc_x"', NamespaceDeletedError("wip")]),
        )
        msg = _make_nats_message(_make_document_event())
        await worker._process_message(msg)
        msg.ack.assert_awaited_once()
        assert (counts.events_processed, counts.events_failed) == (1, 0)
        assert worker.status.events_skipped_deleted_namespace == 1

    @pytest.mark.asyncio
    async def test_a_short_burst_that_is_dropped_raises_the_error_rate_alert(self, worker, monkeypatch, counts):
        """All tries used up between two checks, nothing waiting any more."""
        monkeypatch.setattr(worker, "_process_term_event", AsyncMock(side_effect=RuntimeError("x")))
        await counts.check_alerts(None, True, True)
        for _ in range(3):
            await worker._process_message(_make_nats_message({"event_type": "term.created"}))
        idle = ConsumerInfo(stream_name="s", consumer_name="c", pending_messages=0)
        [alert] = await counts.check_alerts(idle, True, True)
        assert (alert.alert_type, alert.severity) == (AlertType.ERROR_RATE, AlertSeverity.CRITICAL)

    @pytest.mark.asyncio
    async def test_one_failed_term_among_many_is_no_alert(self, worker, monkeypatch, counts):
        """The good ones count too, or the rate would be 100 %."""
        monkeypatch.setattr(worker, "_process_term_event", AsyncMock(side_effect=[True] * 99 + [False]))
        for _ in range(100):
            await worker._process_message(_make_nats_message({"event_type": "term.created"}))
        assert await counts.check_alerts(None, True, True) == []

    @pytest.mark.asyncio
    async def test_invalid_json_acks_message(self, worker):
        """Invalid JSON message is acked (not retried) to avoid infinite loops."""
        msg = MagicMock()
        msg.data = b"not valid json {"
        msg.ack = AsyncMock()
        msg.nak = AsyncMock()

        await worker._process_message(msg)

        msg.ack.assert_awaited_once()
        msg.nak.assert_not_awaited()
        assert worker.status.events_failed == 1

    @pytest.mark.asyncio
    async def test_exception_during_processing_naks_message(self, worker, mock_pool):
        """Unhandled exception during processing naks the message."""
        _pool, conn = mock_pool
        conn.execute = AsyncMock(side_effect=RuntimeError("db connection lost"))
        template = _make_template()
        event = _make_document_event()
        msg = _make_nats_message(event)

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            await worker._process_message(msg)

        msg.nak.assert_awaited_once()
        assert worker.status.events_failed == 1

    @pytest.mark.asyncio
    async def test_unknown_event_type_acks(self, worker):
        """Unknown event types are acked (not retried)."""
        event = {"event_type": "something.unknown", "data": {}}
        msg = _make_nats_message(event)

        await worker._process_message(msg)

        msg.ack.assert_awaited_once()
        assert worker.status.events_processed == 1


# =========================================================================
# Sync Disabled
# =========================================================================


class TestSyncDisabled:
    """Tests for events where sync is disabled on the template."""

    @pytest.mark.asyncio
    async def test_sync_disabled_skips_and_returns_true(self, worker, mock_pool):
        """When template has sync_enabled=False, event is skipped (not an error)."""
        _pool, conn = mock_pool
        template = _make_template(reporting={"sync_enabled": False})
        event = _make_document_event()

        with patch.object(worker, "_fetch_template", AsyncMock(return_value=template)):
            result = await worker._process_document_event(event)

        assert result is True
        conn.execute.assert_not_awaited()


# =========================================================================
# Worker Start/Stop
# =========================================================================


class TestWorkerStartStop:
    """Tests for worker lifecycle."""

    @pytest.mark.asyncio
    async def test_stop_sets_running_false(self, worker):
        await worker.stop()
        assert worker._running is False
        assert worker.status.running is False
