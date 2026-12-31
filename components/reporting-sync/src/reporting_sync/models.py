"""
Data models for the Reporting Sync service.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    """Base for API request models — rejects unknown fields."""
    model_config = ConfigDict(extra='forbid')


class EventType(StrEnum):
    """Types of events published to NATS."""

    # Document events
    DOCUMENT_CREATED = "document.created"
    DOCUMENT_UPDATED = "document.updated"
    DOCUMENT_DELETED = "document.deleted"

    # Template events
    TEMPLATE_CREATED = "template.created"
    TEMPLATE_UPDATED = "template.updated"
    TEMPLATE_DELETED = "template.deleted"
    TEMPLATE_ACTIVATED = "template.activated"

    # File events
    FILE_UPLOADED = "file.uploaded"
    FILE_UPDATED = "file.updated"
    FILE_DELETED = "file.deleted"

    # Terminology events (from def-store)
    TERMINOLOGY_CREATED = "terminology.created"
    TERMINOLOGY_UPDATED = "terminology.updated"
    TERMINOLOGY_DELETED = "terminology.deleted"
    TERMINOLOGY_RESTORED = "terminology.restored"

    # Term events (from def-store)
    TERM_CREATED = "term.created"
    TERM_UPDATED = "term.updated"
    TERM_DEPRECATED = "term.deprecated"
    TERM_DELETED = "term.deleted"

    # Term-relation events (from def-store)
    TERM_RELATION_CREATED = "term_relation.created"
    TERM_RELATION_DELETED = "term_relation.deleted"


class SyncStrategy(StrEnum):
    """Sync strategy for a template."""

    LATEST_ONLY = "latest_only"  # UPSERT - one row per document_id
    ALL_VERSIONS = "all_versions"  # INSERT all versions
    DISABLED = "disabled"  # Don't sync to PostgreSQL


class DocumentEvent(BaseModel):
    """A document change as published: the standard envelope.

    The envelope has no id of its own — every producer publishes
    `event_type`, `timestamp`, `changed_by` and the entity. A retried
    publish is deduplicated by JetStream: the producer sends the same
    `Nats-Msg-Id` on every retry, and the stream drops a repeat within its
    duplicate window. Consumers do not deduplicate.
    """

    event_type: EventType
    timestamp: datetime
    changed_by: str | None = None
    document: dict[str, Any] = Field(
        ..., description="Full document including data, term_references, metadata"
    )


class TemplateEvent(BaseModel):
    """A template change as published, in the same envelope as document
    events (`event_type`, `timestamp`, `changed_by`, the entity)."""

    event_type: EventType
    timestamp: datetime
    changed_by: str | None = None
    template: dict[str, Any] = Field(..., description="Full template definition")


class CrossVersionView(BaseModel):
    """Opt-in cross-version entity view config (template-level).

    Controls the bare-name view built over the per-version tables. The
    identity-core column set (typed intersection of the selected versions'
    tables) is always included; ``columns`` adds mappings beyond it —
    declared renames land here. Anything unmapped and not provably
    identical across the selected versions is absent from the view: the
    backend never silently merges columns it cannot prove compatible.

    ``columns`` maps a target column name to an optional ``{"from": <old>}``
    source; an empty mapping means "this column exists under its own name
    in the versions that have it, NULL elsewhere".
    """

    versions: Literal["all"] | list[int] = "all"
    columns: dict[str, dict[str, str] | None] = Field(default_factory=dict)


class ReportingConfig(BaseModel):
    """Reporting configuration for a template."""

    sync_enabled: bool = True
    sync_strategy: SyncStrategy = SyncStrategy.LATEST_ONLY
    table_name: str | None = None  # Auto-generated from template value if not set
    include_metadata: bool = True
    # Accepted from template configs, not implemented: arrays are stored as
    # JSONB columns, one row per document (see DocumentTransformer._expand_arrays).
    flatten_arrays: bool = True
    max_array_elements: int = 10
    cross_version_view: CrossVersionView | None = None

    @property
    def syncs(self) -> bool:
        """Whether documents of this template reach reporting at all:
        sync_enabled, and a strategy other than "disabled" (which means
        "don't sync", not a third table shape)."""
        return self.sync_enabled and self.sync_strategy != SyncStrategy.DISABLED


class FieldType(StrEnum):
    """Field types from template definitions."""

    STRING = "string"
    NUMBER = "number"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    DATE = "date"
    DATETIME = "datetime"
    TERM = "term"
    REFERENCE = "reference"
    FILE = "file"
    OBJECT = "object"
    ARRAY = "array"


class SemanticType(StrEnum):
    """Semantic types that provide meaning beyond base types."""

    EMAIL = "email"
    URL = "url"
    LATITUDE = "latitude"
    LONGITUDE = "longitude"
    PERCENTAGE = "percentage"
    DURATION = "duration"
    GEO_POINT = "geo_point"


class FileFieldConfig(BaseModel):
    """Configuration for file reference fields."""

    allowed_types: list[str] = Field(default_factory=lambda: ["*/*"])
    max_size_mb: float = 10.0
    multiple: bool = False


class TemplateField(BaseModel):
    """Field definition from a template."""

    name: str
    label: str | None = None
    type: FieldType
    mandatory: bool = False
    terminology_ref: str | None = None
    template_ref: str | None = None
    array_item_type: FieldType | None = None
    array_terminology_ref: str | None = None
    array_template_ref: str | None = None
    file_config: FileFieldConfig | None = None
    array_file_config: FileFieldConfig | None = None
    semantic_type: SemanticType | None = None
    full_text_indexed: bool | None = None


class DroppedEvent(BaseModel):
    """A sync event that exhausted its redeliveries and will never retry.

    JetStream stops delivering after the consumer's max_deliver; without
    this record the affected entity is simply absent from SQL with only
    worker-log evidence. Kept in a bounded in-memory ring on SyncStatus —
    visibility, not a durable dead-letter store.
    """

    event_type: str
    entity_id: str | None = None
    namespace: str | None = None
    error: str
    deliveries: int
    dropped_at: datetime


class SyncStatus(BaseModel):
    """Status of the sync worker."""

    running: bool
    connected_to_nats: bool
    connected_to_postgres: bool
    # True once the service runs on its own unprivileged PostgreSQL roles;
    # False when they are unusable (not configured, not provisionable, or
    # privileged); None before the first connection attempt.
    postgres_service_roles_ok: bool | None = None
    last_event_processed: datetime | None = None
    events_processed: int = 0
    # Counts every failed processing attempt, including retries that later
    # succeed. events_dropped counts only terminal losses — events that
    # exhausted max_deliver and will never be retried.
    events_failed: int = 0
    events_dropped: int = 0
    recent_drops: list[DroppedEvent] = Field(default_factory=list)
    # Events for a namespace deleted while they were in flight. Expected
    # after any deletion, not a failure: their data is gone everywhere.
    events_skipped_deleted_namespace: int = 0
    tables_managed: int = 0


class HealthResponse(BaseModel):
    """Health check response."""

    status: str  # "healthy", "degraded", "unhealthy"
    service: str
    version: str
    nats_connected: bool
    postgres_connected: bool
    details: dict[str, Any] = Field(default_factory=dict)


class BatchSyncStatus(StrEnum):
    """Status of a batch sync job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class BatchSyncJob(BaseModel):
    """Batch sync job status.

    `namespace` is the job's document scope: None = documents from every
    namespace; set = only that namespace's documents. `template_id` is the
    resolved canonical id — two namespaces can share a template value, so
    the value alone does not identify what a job is syncing.
    """

    job_id: str
    template_value: str
    template_id: str | None = None
    namespace: str | None = None
    status: BatchSyncStatus
    started_at: datetime | None = None
    completed_at: datetime | None = None
    total_documents: int = 0
    documents_synced: int = 0
    documents_failed: int = 0
    current_page: int = 0
    error_message: str | None = None
    # Per-phase wall-time accumulators (milliseconds) + row count. Permanent
    # instrumentation rather than one-off profiling: this path's regressions
    # were invisible until an operator timed a 13-minute sync by hand, and a
    # job that reports where its time went makes the next one a read of the
    # job record. rows_written counts rows physically written: an upsert the
    # write-counter guard turned into a no-op (the row already holds this or a
    # newer write) counts 0, so a re-run over current rows reads 0, not N.
    # documents_synced counts documents processed without error.
    fetch_ms: int = 0
    upsert_ms: int = 0
    sibling_ms: int = 0
    rows_written: int = 0
    # True once a duplicate trigger was answered with this job instead of a
    # second concurrent writer. The trigger response reads it to say honestly
    # whether it started a job or joined one — in particular, a force trigger
    # that lands on an active job must report that force was NOT applied.
    deduplicated: bool = False
    # Relations removed by a force rebuild before this job's sync ran
    # (schema-qualified). A destructive step must be auditable from the job
    # record, not only from service logs.
    dropped_relations: list[str] = []


class BatchSyncResponse(BaseModel):
    """Response from starting a batch sync.

    `template_id` is the job's resolved template id, as on BatchSyncJob: the
    template list is instance-wide and two namespaces can share a value, so
    a caller matching an answer to its own template needs the id.
    """

    job_id: str
    template_value: str
    template_id: str | None = None
    namespace: str | None = None
    status: BatchSyncStatus
    message: str


# =============================================================================
# MONITORING & METRICS MODELS
# =============================================================================


class PerTemplateStats(BaseModel):
    """Statistics for a specific template."""

    template_value: str
    namespace: str | None = Field(
        default=None, description="Namespace whose documents these are (null: not known)"
    )
    table_name: str | None = Field(
        default=None,
        description="Table the latest event wrote (null: no event named one)",
    )
    documents_synced: int = 0
    documents_failed: int = 0
    last_sync_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None


class ConsumerInfo(BaseModel):
    """NATS consumer information."""

    stream_name: str
    consumer_name: str
    pending_messages: int = 0
    pending_bytes: int | None = Field(
        default=None,
        description="Not measured: JetStream's consumer info carries no byte count. Always null.",
    )
    delivered_messages: int = Field(
        default=0,
        description=(
            "Messages this consumer has delivered, redeliveries included "
            "(JetStream's consumer sequence) — a count, not a stream position."
        ),
    )
    ack_pending: int = 0
    redelivered: int = 0
    last_delivered: datetime | None = Field(
        default=None, description="When this consumer last delivered a message."
    )


class LatencyStats(BaseModel):
    """Latency statistics."""

    sample_count: int = 0
    min_ms: float = 0.0
    max_ms: float = 0.0
    avg_ms: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0


class MetricsResponse(BaseModel):
    """Comprehensive metrics response."""

    # Uptime
    started_at: datetime
    uptime_seconds: float

    # Connection status
    nats_connected: bool
    postgres_connected: bool

    # Event processing
    events_processed: int = 0
    events_failed: int = 0
    events_per_second: float = 0.0

    # Queue info
    consumer_info: ConsumerInfo | None = None

    # Latency
    processing_latency: LatencyStats = Field(default_factory=LatencyStats)

    # Per-template stats
    template_stats: list[PerTemplateStats] = Field(default_factory=list)

    # Error breakdown
    errors_by_type: dict[str, int] = Field(default_factory=dict)


class AlertSeverity(StrEnum):
    """Alert severity levels."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class AlertType(StrEnum):
    """Types of alerts."""

    QUEUE_LAG = "queue_lag"
    ERROR_RATE = "error_rate"
    PROCESSING_STALLED = "processing_stalled"
    CONNECTION_LOST = "connection_lost"


class Alert(BaseModel):
    """An active alert."""

    alert_id: str
    alert_type: AlertType
    severity: AlertSeverity
    message: str
    triggered_at: datetime
    resolved_at: datetime | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class AlertThresholds(StrictModel):
    """Configurable alert thresholds."""

    # Queue lag alert
    queue_lag_warning: int = Field(default=100, description="Pending messages for warning")
    queue_lag_critical: int = Field(default=1000, description="Pending messages for critical")

    # Error rate alert: % of the events since the previous check that failed
    error_rate_warning: float = Field(
        default=5.0, description="% of events failed since the previous check, for warning"
    )
    error_rate_critical: float = Field(
        default=20.0, description="% of events failed since the previous check, for critical"
    )

    # Processing stalled (seconds messages wait while the worker processes none)
    stall_warning_seconds: int = Field(default=300, description="Seconds for stall warning")
    stall_critical_seconds: int = Field(default=600, description="Seconds for stall critical")


class AlertConfig(StrictModel):
    """Alert configuration."""

    enabled: bool = True
    check_interval_seconds: int = Field(
        default=30, ge=1, description="How often to check alerts (at least 1 s)"
    )
    thresholds: AlertThresholds = Field(default_factory=AlertThresholds)
    webhook_url: str | None = Field(default=None, description="Webhook URL for notifications")
    webhook_headers: dict[str, str] = Field(default_factory=dict)


class AlertsResponse(BaseModel):
    """Response containing alerts and config."""

    config: AlertConfig
    active_alerts: list[Alert] = Field(default_factory=list)
    resolved_alerts: list[Alert] = Field(default_factory=list)
