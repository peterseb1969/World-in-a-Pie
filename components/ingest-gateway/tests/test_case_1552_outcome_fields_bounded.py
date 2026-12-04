"""Every field an outcome carries verbatim is bounded, so the outcome fits.

- An outcome still over the bus's max_payload after its answer is cut to
  counts has its error cut to ERROR_DETAIL_MAX characters. A refused
  envelope's error lists every invalid field and was never cut before.
- A correlation_id is at most CORRELATION_ID_MAX characters. A longer one is
  refused, and no outcome is filed under it: the message is acked and counted
  without one, as a message with no correlation_id is.
"""

import json

import pytest
from pydantic import ValidationError

from ingest_gateway import worker as worker_module
from ingest_gateway.http_client import ERROR_DETAIL_MAX
from ingest_gateway.models import (
    CORRELATION_ID_MAX,
    IngestAction,
    IngestMessage,
    IngestResult,
    IngestResultStatus,
)
from ingest_gateway.result_publisher import ResultPublisher
from tests.test_case_1206_outcomes import _msg, _worker
from tests.test_case_1399_outcome_bound import _Bus


@pytest.fixture(autouse=True)
def no_publish_backoff(monkeypatch):
    monkeypatch.setattr(worker_module, "PUBLISH_RETRY_DELAYS", (0, 0))


@pytest.mark.asyncio
async def test_an_oversize_error_is_cut_when_counts_are_not_enough():
    bus = _Bus(max_payload=4096)
    result = IngestResult(
        correlation_id="c-1552", action=IngestAction.DOCUMENTS_CREATE,
        status=IngestResultStatus.FAILED, http_status_code=400, error="x" * 10_000,
    )

    assert await ResultPublisher(bus).publish(result)

    published = json.loads(bus.published[0])
    assert len(bus.published[0]) <= 4096
    assert published["error"] == "x" * ERROR_DETAIL_MAX
    assert published["status"] == "failed"


@pytest.mark.asyncio
async def test_a_small_error_is_kept_whole_when_counts_suffice():
    bus = _Bus(max_payload=4096)
    result = IngestResult(
        correlation_id="c-1552", action=IngestAction.DOCUMENTS_CREATE,
        status=IngestResultStatus.SUCCESS, http_status_code=200, error="y" * 600,
        response={"total": 1, "succeeded": 1, "failed": 0, "results": [{"pad": "z" * 8000}]},
    )

    assert await ResultPublisher(bus).publish(result)

    published = json.loads(bus.published[0])
    assert published["error"] == "y" * 600
    assert published["response"]["results"] == []


def test_the_envelope_bounds_its_correlation_id():
    IngestMessage(correlation_id="c" * CORRELATION_ID_MAX, payload={})
    with pytest.raises(ValidationError):
        IngestMessage(correlation_id="c" * (CORRELATION_ID_MAX + 1), payload={})


@pytest.mark.asyncio
async def test_an_over_long_correlation_id_gets_no_outcome(
    mock_http_client, mock_result_publisher,
):
    w = _worker(mock_http_client, mock_result_publisher, lambda _k: "apikey:p")
    msg = _msg(body={"correlation_id": "c" * (CORRELATION_ID_MAX + 1), "payload": {"x": 1}})

    await w._process_message(msg)

    mock_http_client.forward_request.assert_not_awaited()
    mock_result_publisher.publish.assert_not_awaited()
    msg.ack.assert_awaited_once()
    assert (w.messages_processed, w.messages_without_outcome) == (1, 1)
