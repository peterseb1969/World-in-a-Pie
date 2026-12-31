"""
Tests for the MetricsCollector.

Covers event recording, latency statistics, per-template aggregation,
error tracking, uptime calculation, and the full alert lifecycle.
"""

from datetime import UTC, datetime, timedelta

import pytest

from reporting_sync.metrics import ERROR_RATE_QUIET_SECONDS, MetricsCollector
from reporting_sync.models import (
    AlertConfig,
    AlertSeverity,
    AlertThresholds,
    AlertType,
    ConsumerInfo,
)

# =========================================================================
# Fixtures
# =========================================================================


@pytest.fixture
def collector():
    """Fresh MetricsCollector for each test."""
    return MetricsCollector(max_latency_samples=100, max_alerts_history=50)


# =========================================================================
# record_event_processed
# =========================================================================


class TestRecordEventProcessed:
    """Tests for recording successfully processed events."""

    def test_increments_events_processed(self, collector: MetricsCollector):
        collector.record_event_processed("person", "doc_person", 5.0)
        assert collector.events_processed == 1

    def test_multiple_events_increment_correctly(self, collector: MetricsCollector):
        for i in range(5):
            collector.record_event_processed("person", "doc_person", float(i))
        assert collector.events_processed == 5

    def test_updates_last_event_at(self, collector: MetricsCollector):
        assert collector.last_event_at is None
        collector.record_event_processed("person", "doc_person", 10.0)
        assert collector.last_event_at is not None
        assert (datetime.now(UTC) - collector.last_event_at).total_seconds() < 2

    def test_appends_latency_sample(self, collector: MetricsCollector):
        collector.record_event_processed("person", "doc_person", 42.5)
        assert 42.5 in collector._latency_samples

    def test_creates_template_stats_entry(self, collector: MetricsCollector):
        collector.record_event_processed("person", "doc_person", 10.0)
        assert (None, "person") in collector._template_stats
        stats = collector._template_stats[(None, "person")]
        assert stats.template_value == "person"
        assert stats.table_name == "doc_person"
        assert stats.documents_synced == 1

    def test_increments_existing_template_stats(self, collector: MetricsCollector):
        collector.record_event_processed("person", "doc_person", 5.0)
        collector.record_event_processed("person", "doc_person", 8.0)
        assert collector._template_stats[(None, "person")].documents_synced == 2

    def test_tracks_multiple_templates_independently(self, collector: MetricsCollector):
        collector.record_event_processed("person", "doc_person", 5.0)
        collector.record_event_processed("address", "doc_address", 3.0)
        assert collector._template_stats[(None, "person")].documents_synced == 1
        assert collector._template_stats[(None, "address")].documents_synced == 1


# =========================================================================
# record_event_failed
# =========================================================================


class TestRecordEventFailed:
    """Tests for recording failed events."""

    def test_increments_events_failed(self, collector: MetricsCollector):
        collector.record_event_failed("person", "doc_person", "insert_error", "duplicate key")
        assert collector.events_failed == 1

    def test_tracks_error_type(self, collector: MetricsCollector):
        collector.record_event_failed("person", "doc_person", "insert_error", "bad data")
        assert collector._errors_by_type["insert_error"] == 1

    def test_accumulates_same_error_type(self, collector: MetricsCollector):
        collector.record_event_failed("person", None, "insert_error", "err1")
        collector.record_event_failed("person", None, "insert_error", "err2")
        assert collector._errors_by_type["insert_error"] == 2

    def test_tracks_multiple_error_types(self, collector: MetricsCollector):
        collector.record_event_failed(None, None, "invalid_event", "missing field")
        collector.record_event_failed(None, None, "template_not_found", "0190c000-0000-7000-0000-000000000999")
        assert collector._errors_by_type["invalid_event"] == 1
        assert collector._errors_by_type["template_not_found"] == 1

    def test_updates_template_stats_on_failure(self, collector: MetricsCollector):
        collector.record_event_failed("person", "doc_person", "insert_error", "oops")
        stats = collector._template_stats[(None, "person")]
        assert stats.documents_failed == 1
        assert stats.last_error == "oops"
        assert stats.last_error_at is not None

    def test_skips_template_stats_when_template_value_is_none(self, collector: MetricsCollector):
        collector.record_event_failed(None, None, "invalid_event", "bad payload")
        assert len(collector._template_stats) == 0

    def test_a_failure_is_no_progress(self, collector: MetricsCollector):
        collector.record_event_failed("person", "doc_person", "error", "msg")
        assert collector.last_event_at is None


# =========================================================================
# record_event_skipped
# =========================================================================


class TestRecordEventSkipped:
    """Tests for recording skipped events."""

    def test_increments_events_processed(self, collector: MetricsCollector):
        """Skipped events still count as processed (not failures)."""
        collector.record_event_skipped("person", "sync_disabled")
        assert collector.events_processed == 1
        assert collector.events_failed == 0

    def test_updates_last_event_at(self, collector: MetricsCollector):
        collector.record_event_skipped("person", "sync_disabled")
        assert collector.last_event_at is not None

    def test_does_not_add_latency_sample(self, collector: MetricsCollector):
        collector.record_event_skipped("person", "sync_disabled")
        assert len(collector._latency_samples) == 0


# =========================================================================
# get_latency_stats
# =========================================================================


class TestGetLatencyStats:
    """Tests for latency statistics calculation."""

    def test_empty_returns_zeros(self, collector: MetricsCollector):
        stats = collector.get_latency_stats()
        assert stats.sample_count == 0
        assert stats.min_ms == 0.0
        assert stats.max_ms == 0.0
        assert stats.avg_ms == 0.0

    def test_single_sample(self, collector: MetricsCollector):
        collector.record_event_processed("t", "doc_t", 15.0)
        stats = collector.get_latency_stats()
        assert stats.sample_count == 1
        assert stats.min_ms == 15.0
        assert stats.max_ms == 15.0
        assert stats.avg_ms == 15.0
        assert stats.p50_ms == 15.0

    def test_min_max_avg(self, collector: MetricsCollector):
        latencies = [10.0, 20.0, 30.0, 40.0, 50.0]
        for lat in latencies:
            collector.record_event_processed("t", "doc_t", lat)
        stats = collector.get_latency_stats()
        assert stats.min_ms == 10.0
        assert stats.max_ms == 50.0
        assert stats.avg_ms == 30.0

    def test_p50_median(self, collector: MetricsCollector):
        # 10 samples: [1,2,3,4,5,6,7,8,9,10]
        for i in range(1, 11):
            collector.record_event_processed("t", "doc_t", float(i))
        stats = collector.get_latency_stats()
        # p50 = sorted_samples[10 // 2] = sorted_samples[5] = 6.0
        assert stats.p50_ms == 6.0

    def test_p95_with_enough_samples(self, collector: MetricsCollector):
        # Need >= 20 samples for p95 calculation
        for i in range(1, 101):
            collector.record_event_processed("t", "doc_t", float(i))
        stats = collector.get_latency_stats()
        # p95 = sorted_samples[int(100 * 0.95)] = sorted_samples[95] = 96.0
        assert stats.p95_ms == 96.0
        assert stats.sample_count == 100

    def test_p95_with_few_samples_uses_max(self, collector: MetricsCollector):
        """When fewer than 20 samples, p95 falls back to the last element."""
        for i in range(1, 6):
            collector.record_event_processed("t", "doc_t", float(i))
        stats = collector.get_latency_stats()
        assert stats.p95_ms == 5.0  # max value

    def test_p99_with_enough_samples(self, collector: MetricsCollector):
        # Need >= 100 samples for p99 calculation
        for i in range(1, 101):
            collector.record_event_processed("t", "doc_t", float(i))
        stats = collector.get_latency_stats()
        # p99 = sorted_samples[int(100 * 0.99)] = sorted_samples[99] = 100.0
        assert stats.p99_ms == 100.0

    def test_p99_with_few_samples_uses_max(self, collector: MetricsCollector):
        for i in range(1, 11):
            collector.record_event_processed("t", "doc_t", float(i))
        stats = collector.get_latency_stats()
        assert stats.p99_ms == 10.0  # max value

    def test_sliding_window_respects_max_samples(self):
        """Latency samples are capped at max_latency_samples."""
        collector = MetricsCollector(max_latency_samples=5)
        for i in range(10):
            collector.record_event_processed("t", "doc_t", float(i))
        stats = collector.get_latency_stats()
        assert stats.sample_count == 5
        # Only the last 5 samples should remain: [5, 6, 7, 8, 9]
        assert stats.min_ms == 5.0
        assert stats.max_ms == 9.0


# =========================================================================
# get_events_per_second
# =========================================================================


class TestGetEventsPerSecond:
    """Tests for EPS calculation."""

    def test_returns_zero_when_elapsed_under_one_second(self, collector: MetricsCollector):
        """When less than 1 second has elapsed, returns 0.0."""
        eps = collector.get_events_per_second()
        assert eps == 0.0

    def test_calculates_rate_after_processing(self, collector: MetricsCollector):
        """After processing events, EPS reflects the delta."""
        # Backdate the last measurement time so elapsed > 1 second
        collector._last_events_time = datetime.now(UTC) - timedelta(seconds=2)
        collector._last_events_count = 0
        collector.events_processed = 10

        eps = collector.get_events_per_second()
        # 10 events in ~2 seconds = ~5 EPS
        assert eps > 0.0
        assert eps <= 10.0  # upper bound sanity check

    def test_updates_baseline_after_call(self, collector: MetricsCollector):
        """Calling get_events_per_second resets the baseline for next call."""
        collector._last_events_time = datetime.now(UTC) - timedelta(seconds=2)
        collector._last_events_count = 0
        collector.events_processed = 10

        collector.get_events_per_second()

        # Baseline should now be updated
        assert collector._last_events_count == 10

    def test_second_call_reflects_only_new_events(self, collector: MetricsCollector):
        """Consecutive calls compute delta from last measurement."""
        collector._last_events_time = datetime.now(UTC) - timedelta(seconds=2)
        collector._last_events_count = 0
        collector.events_processed = 10

        collector.get_events_per_second()  # resets baseline

        # Simulate no new events and elapsed < 1s
        eps = collector.get_events_per_second()
        assert eps == 0.0  # elapsed < 1 second, returns 0


# =========================================================================
# get_template_stats
# =========================================================================


class TestGetTemplateStats:
    """Tests for per-template aggregation."""

    def test_empty_when_no_events(self, collector: MetricsCollector):
        assert collector.get_template_stats() == []

    def test_returns_stats_for_processed_templates(self, collector: MetricsCollector):
        collector.record_event_processed("person", "doc_person", 5.0)
        collector.record_event_processed("address", "doc_address", 3.0)
        stats = collector.get_template_stats()
        assert len(stats) == 2
        values = {s.template_value for s in stats}
        assert values == {"person", "address"}

    def test_includes_failed_template_stats(self, collector: MetricsCollector):
        collector.record_event_failed("person", "doc_person", "error", "msg")
        stats = collector.get_template_stats()
        assert len(stats) == 1
        assert stats[0].documents_failed == 1

    def test_mixed_success_and_failure(self, collector: MetricsCollector):
        collector.record_event_processed("person", "doc_person", 5.0)
        collector.record_event_processed("person", "doc_person", 8.0)
        collector.record_event_failed("person", "doc_person", "error", "msg")
        stats = collector.get_template_stats()
        assert len(stats) == 1
        assert stats[0].documents_synced == 2
        assert stats[0].documents_failed == 1


# =========================================================================
# get_errors_by_type
# =========================================================================


class TestGetErrorsByType:
    """Tests for error type breakdown."""

    def test_empty_when_no_errors(self, collector: MetricsCollector):
        assert collector.get_errors_by_type() == {}

    def test_returns_error_counts(self, collector: MetricsCollector):
        collector.record_event_failed(None, None, "invalid_event", "a")
        collector.record_event_failed(None, None, "invalid_event", "b")
        collector.record_event_failed(None, None, "template_not_found", "c")
        errors = collector.get_errors_by_type()
        assert errors == {"invalid_event": 2, "template_not_found": 1}

    def test_returns_copy_not_reference(self, collector: MetricsCollector):
        collector.record_event_failed(None, None, "error", "msg")
        errors = collector.get_errors_by_type()
        errors["error"] = 999
        assert collector.get_errors_by_type()["error"] == 1


# =========================================================================
# get_uptime_seconds
# =========================================================================


class TestGetUptimeSeconds:
    """Tests for uptime calculation."""

    def test_uptime_is_positive(self, collector: MetricsCollector):
        assert collector.get_uptime_seconds() >= 0.0

    def test_uptime_increases_over_time(self, collector: MetricsCollector):
        # Backdate started_at to ensure measurable uptime
        collector.started_at = datetime.now(UTC) - timedelta(seconds=10)
        uptime = collector.get_uptime_seconds()
        assert uptime >= 9.0  # allow small timing variance

    def test_uptime_reflects_started_at(self, collector: MetricsCollector):
        collector.started_at = datetime.now(UTC) - timedelta(hours=1)
        uptime = collector.get_uptime_seconds()
        assert 3590 < uptime < 3610  # approximately 3600 seconds


# =========================================================================
# Alert Configuration
# =========================================================================


class TestAlertConfig:
    """Tests for alert configuration get/update."""

    def test_default_config_is_enabled(self, collector: MetricsCollector):
        config = collector.get_alert_config()
        assert config.enabled is True

    def test_update_alert_config(self, collector: MetricsCollector):
        new_config = AlertConfig(
            enabled=False,
            check_interval_seconds=60,
            thresholds=AlertThresholds(queue_lag_warning=200),
        )
        collector.update_alert_config(new_config)
        config = collector.get_alert_config()
        assert config.enabled is False
        assert config.check_interval_seconds == 60
        assert config.thresholds.queue_lag_warning == 200

    def test_update_preserves_full_config(self, collector: MetricsCollector):
        new_config = AlertConfig(
            enabled=True,
            webhook_url="https://hooks.example.com/alert",
            webhook_headers={"Authorization": "Bearer abc"},
        )
        collector.update_alert_config(new_config)
        config = collector.get_alert_config()
        assert config.webhook_url == "https://hooks.example.com/alert"
        assert config.webhook_headers["Authorization"] == "Bearer abc"


# =========================================================================
# check_alerts - Queue Lag
# =========================================================================


class TestCheckAlertsQueueLag:
    """Tests for queue lag alert conditions."""

    @pytest.mark.asyncio
    async def test_queue_lag_warning(self, collector: MetricsCollector):
        """Pending messages exceeding warning threshold triggers warning alert."""
        consumer = ConsumerInfo(
            stream_name="WIP_EVENTS",
            consumer_name="reporting-sync",
            pending_messages=150,  # default warning = 100
            ack_pending=0,
        )
        alerts = await collector.check_alerts(consumer, True, True)
        assert len(alerts) == 1
        assert alerts[0].alert_type == AlertType.QUEUE_LAG
        assert alerts[0].severity == AlertSeverity.WARNING

    @pytest.mark.asyncio
    async def test_queue_lag_critical(self, collector: MetricsCollector):
        """Pending messages exceeding critical threshold triggers critical alert."""
        consumer = ConsumerInfo(
            stream_name="WIP_EVENTS",
            consumer_name="reporting-sync",
            pending_messages=500,
            ack_pending=600,  # total pending = 1100, default critical = 1000
        )
        alerts = await collector.check_alerts(consumer, True, True)
        lag_alerts = [a for a in alerts if a.alert_type == AlertType.QUEUE_LAG]
        assert len(lag_alerts) == 1
        assert lag_alerts[0].severity == AlertSeverity.CRITICAL

    @pytest.mark.asyncio
    async def test_queue_lag_below_threshold_no_alert(self, collector: MetricsCollector):
        """Pending messages below warning threshold triggers no alert."""
        consumer = ConsumerInfo(
            stream_name="WIP_EVENTS",
            consumer_name="reporting-sync",
            pending_messages=10,
            ack_pending=5,
        )
        alerts = await collector.check_alerts(consumer, True, True)
        lag_alerts = [a for a in alerts if a.alert_type == AlertType.QUEUE_LAG]
        assert len(lag_alerts) == 0

    @pytest.mark.asyncio
    async def test_queue_lag_resolution(self, collector: MetricsCollector):
        """Alert resolves when pending messages drop below threshold."""
        # First trigger a warning
        consumer_high = ConsumerInfo(
            stream_name="WIP_EVENTS",
            consumer_name="reporting-sync",
            pending_messages=150,
            ack_pending=0,
        )
        await collector.check_alerts(consumer_high, True, True)
        assert len(collector.get_active_alerts()) == 1

        # Now messages drop below threshold
        consumer_low = ConsumerInfo(
            stream_name="WIP_EVENTS",
            consumer_name="reporting-sync",
            pending_messages=5,
            ack_pending=0,
        )
        await collector.check_alerts(consumer_low, True, True)
        assert len(collector.get_active_alerts()) == 0
        assert len(collector.get_resolved_alerts()) == 1
        resolved = collector.get_resolved_alerts()[0]
        assert resolved.alert_type == AlertType.QUEUE_LAG
        assert resolved.resolved_at is not None


# =========================================================================
# check_alerts - Connection Lost
# =========================================================================


class TestCheckAlertsConnectionLost:
    """Tests for connection loss alert conditions."""

    @pytest.mark.asyncio
    async def test_nats_connection_lost(self, collector: MetricsCollector):
        alerts = await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
        conn_alerts = [a for a in alerts if a.alert_type == AlertType.CONNECTION_LOST]
        assert len(conn_alerts) == 1
        assert conn_alerts[0].severity == AlertSeverity.CRITICAL
        assert "NATS" in conn_alerts[0].message

    @pytest.mark.asyncio
    async def test_postgres_connection_lost(self, collector: MetricsCollector):
        # The probe's 1 s budget includes waiting for a pool connection, so
        # one miss may be a busy pool: two in a row are an outage.
        first = await collector.check_alerts(None, nats_connected=True, postgres_connected=False)
        assert [a for a in first if a.alert_type == AlertType.CONNECTION_LOST] == []
        alerts = await collector.check_alerts(None, nats_connected=True, postgres_connected=False)
        conn_alerts = [a for a in alerts if a.alert_type == AlertType.CONNECTION_LOST]
        assert len(conn_alerts) == 1
        assert conn_alerts[0].severity == AlertSeverity.CRITICAL
        assert "PostgreSQL" in conn_alerts[0].message

    @pytest.mark.asyncio
    async def test_connection_restored_resolves_alert(self, collector: MetricsCollector):
        # Trigger connection lost
        await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
        assert len(collector.get_active_alerts()) == 1

        # Connection restored
        await collector.check_alerts(None, nats_connected=True, postgres_connected=True)
        assert len(collector.get_active_alerts()) == 0
        assert len(collector.get_resolved_alerts()) == 1

    @pytest.mark.asyncio
    async def test_no_duplicate_connection_alert(self, collector: MetricsCollector):
        """Second check while still disconnected should not create duplicate."""
        await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
        alerts2 = await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
        # No new alerts on second check since alert already exists
        conn_alerts = [a for a in alerts2 if a.alert_type == AlertType.CONNECTION_LOST]
        assert len(conn_alerts) == 0
        assert len(collector.get_active_alerts()) == 1


# =========================================================================
# check_alerts - Processing Stalled
# =========================================================================


def _waiting(pending: int, ack_pending: int = 0) -> ConsumerInfo:
    return ConsumerInfo(
        stream_name="WIP_EVENTS", consumer_name="reporting-sync",
        pending_messages=pending, ack_pending=ack_pending,
    )


def _stalls(alerts: list) -> list:
    return [a for a in alerts if a.alert_type == AlertType.PROCESSING_STALLED]


def _stuck_for(collector: MetricsCollector, seconds: int) -> None:
    """Messages were first seen waiting this long ago; the worker has
    processed none since."""
    since = datetime.now(UTC) - timedelta(seconds=seconds)
    collector._waiting_since = since
    collector.last_event_at = since - timedelta(seconds=1)


class TestCheckAlertsProcessingStalled:
    """Stalled means messages wait and the worker processes none."""

    @pytest.mark.asyncio
    async def test_stall_warning(self, collector: MetricsCollector):
        _stuck_for(collector, 350)
        [stall] = _stalls(await collector.check_alerts(_waiting(3), True, True))
        assert stall.severity == AlertSeverity.WARNING

    @pytest.mark.asyncio
    async def test_stall_critical(self, collector: MetricsCollector):
        """Delivered but unacknowledged messages wait too."""
        _stuck_for(collector, 700)
        [stall] = _stalls(await collector.check_alerts(_waiting(0, ack_pending=1), True, True))
        assert stall.severity == AlertSeverity.CRITICAL

    @pytest.mark.asyncio
    async def test_an_idle_service_is_not_stalled(self, collector: MetricsCollector):
        collector.last_event_at = datetime.now(UTC) - timedelta(hours=5)
        assert _stalls(await collector.check_alerts(_waiting(0), True, True)) == []

    @pytest.mark.asyncio
    async def test_the_first_message_after_a_quiet_time_is_not_a_stall(self, collector: MetricsCollector):
        """The wait counts from when messages were first seen waiting."""
        collector.last_event_at = datetime.now(UTC) - timedelta(hours=5)
        assert _stalls(await collector.check_alerts(_waiting(4), True, True)) == []
        collector._waiting_since -= timedelta(seconds=350)
        assert len(_stalls(await collector.check_alerts(_waiting(4), True, True))) == 1

    @pytest.mark.asyncio
    async def test_a_drained_queue_restarts_the_count(self, collector: MetricsCollector):
        _stuck_for(collector, 5000)
        await collector.check_alerts(_waiting(0), True, True)
        assert _stalls(await collector.check_alerts(_waiting(1), True, True)) == []

    @pytest.mark.asyncio
    async def test_stall_resolves_when_event_received(self, collector: MetricsCollector):
        _stuck_for(collector, 350)
        await collector.check_alerts(_waiting(3), True, True)
        assert len(collector.get_active_alerts()) == 1
        collector.last_event_at = datetime.now(UTC)
        await collector.check_alerts(_waiting(3), True, True)
        assert len(collector.get_active_alerts()) == 0
        assert len(collector.get_resolved_alerts()) == 1

    @pytest.mark.asyncio
    async def test_unknown_consumer_state_leaves_the_alert_as_it_is(self, collector: MetricsCollector):
        collector.last_event_at = datetime.now(UTC) - timedelta(seconds=700)
        assert _stalls(await collector.check_alerts(None, True, True)) == []
        _stuck_for(collector, 700)
        await collector.check_alerts(_waiting(3), True, True)
        await collector.check_alerts(None, True, True)
        assert len(_stalls(collector.get_active_alerts())) == 1

    @pytest.mark.asyncio
    async def test_a_stall_since_the_start_is_reported(self, collector: MetricsCollector):
        """No message processed yet: the wait alone says how long."""
        assert collector.last_event_at is None
        assert _stalls(await collector.check_alerts(_waiting(50), True, True)) == []
        collector._waiting_since -= timedelta(seconds=700)
        [stall] = _stalls(await collector.check_alerts(_waiting(50), True, True))
        assert stall.severity == AlertSeverity.CRITICAL
        assert stall.details["pending_messages"] == 50
        assert 700 <= stall.details["seconds_stalled"] < 710

    @pytest.mark.asyncio
    async def test_a_worker_that_processes_messages_is_not_stalled(self, collector: MetricsCollector):
        """However long a backlog lasts."""
        _stuck_for(collector, 5000)
        collector.record_message_acked()
        assert _stalls(await collector.check_alerts(_waiting(50), True, True)) == []

    @pytest.mark.asyncio
    async def test_a_worker_that_only_fails_is_stalled(self, collector: MetricsCollector):
        _stuck_for(collector, 700)
        collector.record_event_failed("person", "doc_person", "insert_error", "msg")
        [stall] = _stalls(await collector.check_alerts(_waiting(5), True, True))
        assert stall.severity == AlertSeverity.CRITICAL

    @pytest.mark.asyncio
    async def test_a_message_dropped_long_ago_does_not_wait(self, collector: MetricsCollector):
        """JetStream keeps one that was nak'd on its last try among the
        unacknowledged and redelivered for good."""
        _stuck_for(collector, 700)
        left = _waiting(0, ack_pending=2)
        left.redelivered = 2
        assert _stalls(await collector.check_alerts(left, True, True)) == []
        _stuck_for(collector, 700)
        left.ack_pending = 3  # one on its first try, stuck
        [stall] = _stalls(await collector.check_alerts(left, True, True))
        assert stall.details["pending_messages"] == 1

    @pytest.mark.asyncio
    async def test_an_old_wait_that_was_worked_off_unseen_does_not_count(self, collector: MetricsCollector):
        """No check ran while the queue drained (alerting was off, say). An
        hour later one new message waits: it has only just arrived."""
        _stuck_for(collector, 7200)
        collector.last_event_at = datetime.now(UTC) - timedelta(seconds=3600)
        assert _stalls(await collector.check_alerts(_waiting(1), True, True)) == []


# =========================================================================
# check_alerts - Error Rate
# =========================================================================


class TestCheckAlertsErrorRate:
    """Tests for error rate alert conditions."""

    @pytest.mark.asyncio
    async def test_error_rate_warning(self, collector: MetricsCollector):
        """Error rate exceeding warning threshold triggers warning."""
        # Default warning is 5%. Set 6% error rate.
        collector.events_processed = 94
        collector.events_failed = 6  # 6/(94+6) = 6%
        alerts = await collector.check_alerts(None, True, True)
        error_alerts = [a for a in alerts if a.alert_type == AlertType.ERROR_RATE]
        assert len(error_alerts) == 1
        assert error_alerts[0].severity == AlertSeverity.WARNING

    @pytest.mark.asyncio
    async def test_error_rate_critical(self, collector: MetricsCollector):
        """Error rate exceeding critical threshold triggers critical."""
        # Default critical is 20%. Set 25% error rate.
        collector.events_processed = 75
        collector.events_failed = 25  # 25/(75+25) = 25%
        alerts = await collector.check_alerts(None, True, True)
        error_alerts = [a for a in alerts if a.alert_type == AlertType.ERROR_RATE]
        assert len(error_alerts) == 1
        assert error_alerts[0].severity == AlertSeverity.CRITICAL

    @pytest.mark.asyncio
    async def test_error_rate_below_threshold(self, collector: MetricsCollector):
        """Error rate below warning threshold triggers no alert."""
        collector.events_processed = 99
        collector.events_failed = 1  # 1%
        alerts = await collector.check_alerts(None, True, True)
        error_alerts = [a for a in alerts if a.alert_type == AlertType.ERROR_RATE]
        assert len(error_alerts) == 0

    @pytest.mark.asyncio
    async def test_error_rate_resolves_when_rate_drops(self, collector: MetricsCollector):
        """Error rate alert resolves when error rate drops below threshold."""
        # Trigger error rate alert
        collector.events_processed = 80
        collector.events_failed = 20  # 20%
        await collector.check_alerts(None, True, True)
        assert len(collector.get_active_alerts()) >= 1

        # Error rate drops (more successful events come in)
        collector.events_processed = 980
        collector.events_failed = 20  # 2%
        await collector.check_alerts(None, True, True)
        error_active = [
            a for a in collector.get_active_alerts()
            if a.alert_type == AlertType.ERROR_RATE
        ]
        assert len(error_active) == 0

    @pytest.mark.asyncio
    async def test_no_error_rate_alert_with_zero_events(self, collector: MetricsCollector):
        """No alert when no events have been processed at all."""
        alerts = await collector.check_alerts(None, True, True)
        error_alerts = [a for a in alerts if a.alert_type == AlertType.ERROR_RATE]
        assert len(error_alerts) == 0


# =========================================================================
# Alert Resolution
# =========================================================================


class TestAlertResolution:
    """Tests for alert lifecycle (active vs resolved)."""

    @pytest.mark.asyncio
    async def test_get_active_alerts_empty_initially(self, collector: MetricsCollector):
        assert collector.get_active_alerts() == []

    @pytest.mark.asyncio
    async def test_get_resolved_alerts_empty_initially(self, collector: MetricsCollector):
        assert collector.get_resolved_alerts() == []

    @pytest.mark.asyncio
    async def test_active_alert_appears_in_get_active(self, collector: MetricsCollector):
        await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
        active = collector.get_active_alerts()
        assert len(active) == 1
        assert active[0].alert_type == AlertType.CONNECTION_LOST

    @pytest.mark.asyncio
    async def test_resolved_alert_moves_from_active_to_resolved(self, collector: MetricsCollector):
        # Create then resolve
        await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
        await collector.check_alerts(None, nats_connected=True, postgres_connected=True)
        assert len(collector.get_active_alerts()) == 0
        assert len(collector.get_resolved_alerts()) == 1

    @pytest.mark.asyncio
    async def test_resolved_alert_has_resolved_at_timestamp(self, collector: MetricsCollector):
        await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
        await collector.check_alerts(None, nats_connected=True, postgres_connected=True)
        resolved = collector.get_resolved_alerts()[0]
        assert resolved.resolved_at is not None
        assert resolved.triggered_at < resolved.resolved_at

    @pytest.mark.asyncio
    async def test_alerts_disabled_returns_empty(self, collector: MetricsCollector):
        """When alerts are disabled, check_alerts returns no alerts."""
        collector.update_alert_config(AlertConfig(enabled=False))
        # Conditions that would otherwise trigger alerts
        collector.last_event_at = datetime.now(UTC) - timedelta(seconds=700)
        alerts = await collector.check_alerts(None, nats_connected=False, postgres_connected=False)
        assert alerts == []

    @pytest.mark.asyncio
    async def test_resolved_alerts_capped_at_max_history(self):
        """Resolved alerts deque respects max_alerts_history limit."""
        collector = MetricsCollector(max_alerts_history=3)
        # Create and resolve 5 connection alerts by toggling connection
        for _ in range(5):
            await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
            await collector.check_alerts(None, nats_connected=True, postgres_connected=True)
        # Only last 3 resolved alerts should be retained
        assert len(collector.get_resolved_alerts()) == 3

    @pytest.mark.asyncio
    async def test_multiple_alert_types_simultaneously(self, collector: MetricsCollector):
        """Multiple different alert conditions can fire in one check."""
        _stuck_for(collector, 700)
        collector.events_processed = 75
        collector.events_failed = 25  # 25% error rate

        consumer = ConsumerInfo(
            stream_name="WIP_EVENTS",
            consumer_name="reporting-sync",
            pending_messages=2000,
            ack_pending=0,
        )
        alerts = await collector.check_alerts(consumer, nats_connected=True, postgres_connected=True)

        alert_types = {a.alert_type for a in alerts}
        assert AlertType.PROCESSING_STALLED in alert_types
        assert AlertType.ERROR_RATE in alert_types
        assert AlertType.QUEUE_LAG in alert_types
        assert len(collector.get_active_alerts()) >= 3


def test_same_value_in_two_namespaces_is_two_rows():
    """Two namespaces' templates can share a value; their stats do not merge,
    and a row's table follows the latest event."""
    collector = MetricsCollector()
    collector.record_event_processed("person", '"a"."doc_person__v1"', 1.0, "a")
    collector.record_event_processed("person", '"b"."doc_person__v1"', 1.0, "b")
    collector.record_event_processed("person", '"a"."doc_person__v2"', 1.0, "a")
    rows = {(s.namespace, s.template_value): s for s in collector.get_template_stats()}
    assert rows[("a", "person")].documents_synced == 2
    assert rows[("a", "person")].table_name == '"a"."doc_person__v2"'
    assert rows[("b", "person")].documents_synced == 1


def test_an_escalated_warning_is_recorded_as_resolved():
    from reporting_sync.models import AlertType

    collector = MetricsCollector()
    kw = {"critical": ("crit", {}), "warning": ("warn", {})}
    warning = collector._tiered_alert(AlertType.QUEUE_LAG, 5, 10, 5, **kw)
    critical = collector._tiered_alert(AlertType.QUEUE_LAG, 20, 10, 5, **kw)
    assert warning is not None and critical is not None
    assert [a.alert_id for a in collector.get_resolved_alerts()] == [warning.alert_id]
    assert [a.alert_id for a in collector.get_active_alerts()] == [critical.alert_id]


@pytest.mark.asyncio
async def test_error_rate_is_over_the_events_since_the_previous_check():
    """A long clean history does not hide a burst, and an old burst does not
    keep alerting."""
    from reporting_sync.models import AlertType

    collector = MetricsCollector()
    collector.events_processed = 10_000  # a clean history
    await collector.check_alerts(None, True, True)
    collector.events_processed += 5
    collector.events_failed += 5  # a burst: 50% of the recent events
    await collector.check_alerts(None, True, True)
    assert AlertType.ERROR_RATE.value in collector._active_alerts
    collector.events_processed += 100  # clean again
    await collector.check_alerts(None, True, True)
    assert AlertType.ERROR_RATE.value not in collector._active_alerts


@pytest.mark.asyncio
async def test_an_error_rate_alert_ends_after_a_quiet_time():
    """One try fails, its retry succeeds, nothing else arrives. The alert
    stays long enough to be seen, then goes without a new event."""
    collector = MetricsCollector()
    collector.events_processed, collector.events_failed = 1, 1
    [alert] = await collector.check_alerts(None, True, True)
    assert (alert.alert_type, alert.severity) == (AlertType.ERROR_RATE, AlertSeverity.CRITICAL)

    collector._rate_seen_at -= timedelta(seconds=ERROR_RATE_QUIET_SECONDS - 60)
    await collector.check_alerts(None, True, True)
    assert collector.get_active_alerts() == [alert]

    collector._rate_seen_at -= timedelta(seconds=60)
    # A manual check only looks.
    await collector.check_alerts(None, True, True, advance_window=False)
    assert collector.get_active_alerts() == [alert]
    assert await collector.check_alerts(None, True, True) == []
    assert collector.get_active_alerts() == []
    assert collector.get_resolved_alerts() == [alert]


@pytest.mark.asyncio
async def test_failures_that_go_on_keep_the_error_rate_alert():
    """The quiet time counts from the last event, not from the alert."""
    collector = MetricsCollector()
    for _ in range(3):
        collector.events_failed += 1
        await collector.check_alerts(None, True, True)
        collector._rate_seen_at -= timedelta(seconds=ERROR_RATE_QUIET_SECONDS - 60)
        await collector.check_alerts(None, True, True)
        assert len(collector.get_active_alerts()) == 1


@pytest.mark.asyncio
async def test_a_connection_alert_names_what_is_down_now():
    from reporting_sync.models import AlertType

    collector = MetricsCollector()
    await collector.check_alerts(None, nats_connected=False, postgres_connected=True)
    await collector.check_alerts(None, nats_connected=False, postgres_connected=False)
    alert = collector._active_alerts[AlertType.CONNECTION_LOST.value]
    assert alert.message == "Lost connection to NATS"  # one PostgreSQL miss is not yet an outage
    await collector.check_alerts(None, nats_connected=False, postgres_connected=False)
    assert alert.message == "Lost connection to NATS and PostgreSQL"
    await collector.check_alerts(None, nats_connected=True, postgres_connected=False)
    assert alert.details == {"connection": "postgres"}


def test_alert_interval_has_a_floor():
    from pydantic import ValidationError

    from reporting_sync.models import AlertConfig

    with pytest.raises(ValidationError):
        AlertConfig(check_interval_seconds=0)


@pytest.mark.asyncio
async def test_a_postgres_miss_between_successes_never_alerts():
    from reporting_sync.models import AlertType

    collector = MetricsCollector()
    for ok in (False, True, False, True, False):
        await collector.check_alerts(None, nats_connected=True, postgres_connected=ok)
        assert AlertType.CONNECTION_LOST.value not in collector._active_alerts


@pytest.mark.asyncio
async def test_a_manual_check_does_not_count_toward_the_misses():
    from reporting_sync.models import AlertType

    collector = MetricsCollector()
    await collector.check_alerts(None, True, False, advance_window=False)
    await collector.check_alerts(None, True, False, advance_window=False)
    assert AlertType.CONNECTION_LOST.value not in collector._active_alerts
    await collector.check_alerts(None, True, False)
    assert AlertType.CONNECTION_LOST.value not in collector._active_alerts
    alerts = await collector.check_alerts(None, True, False)
    assert [a.alert_type for a in alerts] == [AlertType.CONNECTION_LOST]


@pytest.mark.asyncio
async def test_a_manual_check_that_resolves_the_alert_ends_the_streak():
    """A manual check whose probe succeeds resolves the connection-lost
    alert; it kept the loop's miss count, so the loop's next single miss was
    past the threshold and paged again."""
    from reporting_sync.models import AlertType

    collector = MetricsCollector()
    await collector.check_alerts(None, True, False)
    alerts = await collector.check_alerts(None, True, False)
    assert [a.alert_type for a in alerts] == [AlertType.CONNECTION_LOST]

    await collector.check_alerts(None, True, True, advance_window=False)
    assert AlertType.CONNECTION_LOST.value not in collector._active_alerts

    assert await collector.check_alerts(None, True, False) == []
    assert AlertType.CONNECTION_LOST.value not in collector._active_alerts
