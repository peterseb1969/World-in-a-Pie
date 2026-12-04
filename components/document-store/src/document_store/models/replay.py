"""Replay session model."""

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from .api_models import StrictModel


class ReplayStatus(StrEnum):
    """Replay session status."""
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ReplayFilter(StrictModel):
    """Filter for replay — which documents to replay."""
    template_id: str | None = None
    template_value: str | None = None
    # Required: a replay republishes a namespace's documents downstream, so
    # which namespace is never implied.
    namespace: str = Field(..., min_length=1, description="Namespace whose documents are replayed")
    status: str = "active"


class ReplayRequest(StrictModel):
    """Request to start a replay session."""
    filter: ReplayFilter
    throttle_ms: int = Field(default=10, ge=0, le=5000, description="Delay between events in milliseconds")
    batch_size: int = Field(default=100, ge=10, le=1000, description="Documents per batch")


class ReplaySession(BaseModel):
    """A replay session tracking state."""
    session_id: str
    filter: ReplayFilter
    stream_name: str
    subject_prefix: str
    total_count: int = 0
    published: int = 0
    throttle_ms: int = 10
    batch_size: int = 100
    status: ReplayStatus = ReplayStatus.PENDING
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    # Whether NATS has let this session's stream go — deleted it, or answered
    # that it holds no such stream. Both the replay task at the end of its run
    # and cancel ask for the delete; this records that the stream is gone, so
    # the second one does not delete again or report the missing stream as a
    # failure.
    stream_released: bool = False


class ReplaySessionResponse(BaseModel):
    """API response for replay session."""
    session_id: str
    status: ReplayStatus
    namespace: str = Field(..., description="Namespace whose documents this session replays")
    total_count: int = 0
    published: int = 0
    throttle_ms: int = 10
    message: str = ""
    error: str | None = Field(
        default=None, description="Why the session failed (status 'failed')"
    )
