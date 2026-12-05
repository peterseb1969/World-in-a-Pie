"""Tests for MCP server tools — new functionality.

Tests the tool functions directly by mocking the WipClient.
"""

import asyncio
import json
import os
import tempfile
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from wip_mcp.client import WipClient
from wip_mcp.server import (
    cancel_replay,
    export_report_csv,
    export_table_csv,
    get_replay_status,
    get_table_view,
    get_template_fields,
    import_documents_csv,
    list_report_tables,
    query_by_template,
    run_report_query,
    start_replay,
    upload_file,
)


def _mock_client():
    """Create a mock WipClient."""
    return AsyncMock(spec=WipClient)


# =========================================================================
# P1: File Upload
# =========================================================================


@pytest.mark.asyncio
async def test_upload_file_success():
    """Upload a local file via MCP tool."""
    mock = _mock_client()
    mock.upload_file.return_value = {
        "file_id": "FILE-000001",
        "filename": "test.txt",
        "content_type": "text/plain",
        "size": 13,
    }

    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
        f.write(b"Hello, World!")
        tmp_path = f.name

    try:
        with patch("wip_mcp.server.get_client", return_value=mock):
            result = await upload_file(file_path=tmp_path, namespace="wip")

        data = json.loads(result)
        assert data["file_id"] == "FILE-000001"
        mock.upload_file.assert_awaited_once()
        call_kwargs = mock.upload_file.call_args.kwargs
        assert call_kwargs["filename"] == os.path.basename(tmp_path)
        assert call_kwargs["content_type"] == "text/plain"
    finally:
        os.unlink(tmp_path)


@pytest.mark.asyncio
async def test_upload_file_not_found():
    """Upload non-existent file returns error."""
    with patch("wip_mcp.server.get_client", return_value=_mock_client()):
        result = await upload_file(file_path="/nonexistent/file.txt")

    assert "not found" in result.lower()


# =========================================================================
# P3: Template-Aware Query
# =========================================================================


@pytest.mark.asyncio
async def test_get_template_fields():
    """Get template fields returns clean summary."""
    mock = _mock_client()
    mock.get_template_by_value.return_value = {
        "template_id": "0190c000-0000-7000-0000-000000000001",
        "value": "PATIENT",
        "version": 1,
        "namespace": "wip",
        "identity_fields": ["email"],
        "fields": [
            {"name": "name", "type": "string", "mandatory": True},
            {"name": "email", "type": "string", "mandatory": True, "semantic_type": "email"},
            {"name": "country", "type": "term", "mandatory": False, "terminology_ref": "COUNTRY"},
        ],
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await get_template_fields(template_value="PATIENT")

    data = json.loads(result)
    assert data["template_id"] == "0190c000-0000-7000-0000-000000000001"
    assert len(data["fields"]) == 3
    # Check that optional keys are only present when needed
    country_field = next(f for f in data["fields"] if f["name"] == "country")
    assert "terminology_ref" in country_field
    name_field = next(f for f in data["fields"] if f["name"] == "name")
    assert "terminology_ref" not in name_field


@pytest.mark.asyncio
async def test_query_by_template_auto_prefix():
    """query_by_template auto-prefixes field names with data."""
    mock = _mock_client()
    mock.get_template_by_value.return_value = {"template_id": "0190c000-0000-7000-0000-000000000001"}
    mock.query_documents.return_value = {"items": [], "total": 0}

    with patch("wip_mcp.server.get_client", return_value=mock):
        await query_by_template(
            template_value="PATIENT",
            field_filters=[{"field": "country", "operator": "eq", "value": "CH"}],
        )

    # Verify the filter was auto-prefixed
    call_args = mock.query_documents.call_args
    query = call_args.args[0] if call_args.args else call_args.kwargs.get("filters", {})
    filters = query.get("filters", [])
    assert len(filters) == 1
    assert filters[0]["field"] == "data.country"


@pytest.mark.asyncio
async def test_query_by_template_no_double_prefix():
    """query_by_template doesn't double-prefix data.* fields."""
    mock = _mock_client()
    mock.get_template_by_value.return_value = {"template_id": "0190c000-0000-7000-0000-000000000001"}
    mock.query_documents.return_value = {"items": [], "total": 0}

    with patch("wip_mcp.server.get_client", return_value=mock):
        await query_by_template(
            template_value="PATIENT",
            field_filters=[{"field": "data.country", "operator": "eq", "value": "CH"}],
        )

    call_args = mock.query_documents.call_args
    query = call_args.args[0] if call_args.args else call_args.kwargs.get("filters", {})
    filters = query.get("filters", [])
    assert filters[0]["field"] == "data.country"  # not data.data.country


# =========================================================================
# P4: Reporting SQL Query
# =========================================================================


@pytest.mark.asyncio
async def test_list_report_tables():
    """list_report_tables returns table info."""
    mock = _mock_client()
    mock.list_report_tables.return_value = {
        "tables": [{"name": "doc_patient", "columns": [{"name": "id", "type": "text"}], "row_count": 10}]
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await list_report_tables()

    data = json.loads(result)
    assert len(data["tables"]) == 1
    assert data["tables"][0]["name"] == "doc_patient"


@pytest.mark.asyncio
async def test_run_report_query():
    """run_report_query returns SQL results."""
    mock = _mock_client()
    mock.run_report_query.return_value = {
        "columns": ["name", "country"],
        "rows": [{"name": "Alice", "country": "CH"}],
        "row_count": 1,
        "truncated": False,
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await run_report_query(
            sql="SELECT name, country FROM doc_patient WHERE country = $1",
            params=["CH"],
        )

    data = json.loads(result)
    assert data["row_count"] == 1
    assert data["rows"][0]["country"] == "CH"
    mock.run_report_query.assert_awaited_once_with(
        sql="SELECT name, country FROM doc_patient WHERE country = $1",
        params=["CH"],
        max_rows=1000,
        namespace=None,
    )


@pytest.mark.asyncio
async def test_run_report_query_forwards_namespace():
    """A namespace argument reaches the client (per-namespace search_path)."""
    mock = _mock_client()
    mock.run_report_query.return_value = {
        "columns": ["name"],
        "rows": [{"name": "Alice"}],
        "row_count": 1,
        "truncated": False,
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        await run_report_query(
            sql="SELECT name FROM doc_patient",
            namespace="clinic-a",
        )

    mock.run_report_query.assert_awaited_once_with(
        sql="SELECT name FROM doc_patient",
        params=None,
        max_rows=1000,
        namespace="clinic-a",
    )


# =========================================================================
# P5: Replay
# =========================================================================


@pytest.mark.asyncio
async def test_start_replay():
    """start_replay passes filter to client."""
    mock = _mock_client()
    mock.start_replay.return_value = {
        "session_id": "abc123",
        "status": "running",
        "total_count": 50,
        "published": 0,
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await start_replay(template_value="PATIENT", namespace="wip")

    data = json.loads(result)
    assert data["session_id"] == "abc123"
    call_kwargs = mock.start_replay.call_args.kwargs
    assert call_kwargs["filter_config"]["template_value"] == "PATIENT"


@pytest.mark.asyncio
async def test_get_replay_status():
    """get_replay_status returns session info."""
    mock = _mock_client()
    mock.get_replay_session.return_value = {
        "session_id": "abc123",
        "status": "completed",
        "total_count": 50,
        "published": 50,
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await get_replay_status(session_id="abc123")

    data = json.loads(result)
    assert data["status"] == "completed"
    assert data["published"] == 50


@pytest.mark.asyncio
async def test_cancel_replay():
    """cancel_replay calls client cancel."""
    mock = _mock_client()
    mock.cancel_replay.return_value = {
        "session_id": "abc123",
        "status": "cancelled",
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await cancel_replay(session_id="abc123")

    data = json.loads(result)
    assert data["status"] == "cancelled"
    mock.cancel_replay.assert_awaited_once_with("abc123")


# =========================================================================
# P2: CSV/XLSX Import
# =========================================================================


def _import_job(**over):
    """An import job snapshot, complete by default; `over` moves its state."""
    job = {
        "job_id": "imp-0000000000000001",
        "kind": "import",
        "namespace": "wip",
        "status": "complete",
        "phase": "complete",
        "percent": 100.0,
        "result": {
            "result_kind": "import_report",
            "total_rows": 2,
            "succeeded": 2,
            "failed": 0,
            "skipped": 0,
            "results": [
                {"row": 2, "document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "is_new": True},
                {"row": 3, "document_id": "0190d000-0000-7000-0000-000000000002", "version": 1, "is_new": True},
            ],
            "errors": [],
        },
    }
    job.update(over)
    return job


def _running_job(**over):
    return _import_job(
        status="running", phase="phase_import", percent=40.0,
        message="imported 800/2000 row(s), 1 failed", result=None, **over,
    )


def _rows_csv(tmp_path, rows: int):
    f = tmp_path / "rows.csv"
    f.write_text("name\n" + "".join(f"A{i}\n" for i in range(rows)))
    return str(f)


@pytest.mark.asyncio
async def test_import_documents_csv_returns_the_job_and_its_report():
    """The route answers with a job; the report the tool used to get back
    directly is now the job's result, read at the same call when the run was
    quick enough to finish under the tool's watch."""
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "0190c000-0000-7000-0000-000000000001"}
    mock.import_documents.return_value = _import_job()

    csv_content = "name,email\nAlice,alice@test.com\nBob,bob@test.com\n"
    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False, mode="w") as f:
        f.write(csv_content)
        tmp_path = f.name

    try:
        with patch("wip_mcp.server.get_client", return_value=mock):
            result = await import_documents_csv(
                file_path=tmp_path,
                template_value="PATIENT",
                column_mapping={"name": "name", "email": "email"},
            )

        data = json.loads(result)
        assert data["kind"] == "import" and data["status"] == "complete"
        assert data["result"]["succeeded"] == 2
        mock.import_documents.assert_awaited_once()
        call_kwargs = mock.import_documents.call_args.kwargs
        assert call_kwargs["template_id"] == "0190c000-0000-7000-0000-000000000001"
        assert call_kwargs["column_mapping"] == {"name": "name", "email": "email"}
        # The job ends the request: nothing is waited for on the submission.
        assert "timeout" not in call_kwargs
        # A job already terminal needs no poll.
        mock.get_backup_job.assert_not_awaited()
    finally:
        os.unlink(tmp_path)


@pytest.mark.asyncio
async def test_import_documents_csv_polls_a_job_still_running(tmp_path, monkeypatch):
    """The tool watches the job it started and brings back the report, so a
    normal file is still one call for the agent."""
    from wip_mcp import server

    monkeypatch.setattr(server, "_IMPORT_POLL_INTERVAL_SECONDS", 0.01)
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "T1", "fields": []}
    mock.import_documents.return_value = _running_job()
    mock.get_backup_job.side_effect = [_running_job(), _import_job()]

    with patch("wip_mcp.server.get_client", return_value=mock):
        data = json.loads(await import_documents_csv(
            _rows_csv(tmp_path, 2), "PATIENT", column_mapping={"name": "name"},
        ))

    assert data["status"] == "complete"
    assert data["result"]["succeeded"] == 2
    assert [c.args[0] for c in mock.get_backup_job.await_args_list] == [
        "imp-0000000000000001", "imp-0000000000000001",
    ]


def _refused_job_probe() -> httpx.HTTPStatusError:
    """What the watch's poll raises when WIP answers it with an error."""
    request = httpx.Request(
        "GET", "http://wip/api/document-store/backup/jobs/imp-0000000000000001"
    )
    return httpx.HTTPStatusError(
        '503 Service Unavailable from '
        'http://wip/api/document-store/backup/jobs/imp-0000000000000001: '
        '{"detail":"document store unavailable"}',
        request=request,
        response=httpx.Response(
            503, request=request, json={"detail": "document store unavailable"}
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout("read timed out"),
    httpx.WriteTimeout("write timed out"),
    httpx.ConnectTimeout("connect timed out"),
    httpx.PoolTimeout("pool timed out"),
    _refused_job_probe(),
], ids=["read", "write", "connect", "pool", "http-503"])
async def test_a_watch_that_fails_names_the_job_that_goes_on(
    tmp_path, monkeypatch, failure
):
    """The job was submitted before the watch began, so whatever this call's poll
    meets the answer still hands the agent the job id to follow: a poll that
    never connected is not an import that never ran."""
    from wip_mcp import server

    monkeypatch.setattr(server, "_IMPORT_POLL_INTERVAL_SECONDS", 0.01)
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "T1", "fields": []}
    mock.import_documents.return_value = _running_job()
    mock.get_backup_job.side_effect = failure

    with patch("wip_mcp.server.get_client", return_value=mock):
        text = await import_documents_csv(
            _rows_csv(tmp_path, 2), "PATIENT", column_mapping={"name": "name"},
        )

    assert "imp-0000000000000001" in text
    assert "get_backup_job('imp-0000000000000001')" in text
    assert "list_backup_jobs" not in text
    assert "That was this call's watch, not the import" in text
    assert "does not depend on this call" in text
    if isinstance(failure, (httpx.ConnectTimeout, httpx.PoolTimeout)):
        assert f"WIP was not reached ({type(failure).__name__})" in text
    elif isinstance(failure, httpx.HTTPStatusError):
        assert "Error: 503" in text


@pytest.mark.asyncio
async def test_the_watch_hands_back_the_job_id_rather_than_nothing(tmp_path, monkeypatch):
    """When the watch runs out the answer is the live job: the rows keep being
    written either way, and the id is how the caller gets the report."""
    from wip_mcp import server

    # 0.5 s at a 0.01 s interval leaves room for tens of polls, so a slow
    # event-loop wakeup on a loaded runner cannot leave the count at one.
    monkeypatch.setattr(server, "_IMPORT_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(server, "_IMPORT_POLL_BUDGET_SECONDS", 0.5)
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "T1", "fields": []}
    mock.import_documents.return_value = _running_job()
    mock.get_backup_job.return_value = _running_job()

    with patch("wip_mcp.server.get_client", return_value=mock):
        data = json.loads(await import_documents_csv(
            _rows_csv(tmp_path, 2000), "PATIENT", column_mapping={"name": "name"},
        ))

    assert data["status"] == "running"
    assert data["job_id"] == "imp-0000000000000001"
    assert mock.get_backup_job.await_count >= 2


@pytest.mark.asyncio
async def test_a_slow_poll_spends_the_watch_budget(tmp_path, monkeypatch):
    """The budget is wall clock, not a poll count: one poll that answers after
    the deadline leaves no room for the next, so slow polls cannot stack up past
    the host's tool-call limit."""
    from wip_mcp import server

    monkeypatch.setattr(server, "_IMPORT_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(server, "_IMPORT_POLL_BUDGET_SECONDS", 0.05)
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "T1", "fields": []}
    mock.import_documents.return_value = _running_job()

    async def a_poll_that_answers_after_the_deadline(_job_id):
        await asyncio.sleep(0.06)
        return _running_job()

    mock.get_backup_job.side_effect = a_poll_that_answers_after_the_deadline

    with patch("wip_mcp.server.get_client", return_value=mock):
        data = json.loads(await import_documents_csv(
            _rows_csv(tmp_path, 2000), "PATIENT", column_mapping={"name": "name"},
        ))

    assert data["status"] == "running"
    assert data["job_id"] == "imp-0000000000000001"
    assert mock.get_backup_job.await_count == 1


@pytest.mark.asyncio
async def test_a_long_file_is_not_refused_and_needs_no_preview(tmp_path):
    """30,000 rows used to be refused before anything was written, because no
    call could wait for them. As a job they are simply started: the file is
    never parsed twice, so the preview goes when the row-count wait went."""
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "T1", "fields": []}
    mock.import_documents.return_value = _import_job(
        result={"result_kind": "import_report", "total_rows": 30000,
                "succeeded": 30000, "failed": 0, "skipped": 0},
    )

    with patch("wip_mcp.server.get_client", return_value=mock):
        data = json.loads(await import_documents_csv(
            _rows_csv(tmp_path, 30000), "PATIENT", column_mapping={"name": "name"},
        ))

    mock.preview_import.assert_not_awaited()
    assert data["result"]["total_rows"] == 30000


@pytest.mark.asyncio
async def test_import_documents_csv_reports_an_unusable_file():
    """The import routes refuse an unusable file with a 422; the tool reports
    it as an error carrying the service's message, never as a result."""
    import httpx

    mock = _mock_client()
    mock.get_template_by_value.return_value = {"template_id": "0190c000-0000-7000-0000-000000000001"}
    request = httpx.Request("POST", "http://wip/api/document-store/import/preview")
    response = httpx.Response(422, request=request, json={"detail": "Empty file"})
    mock.preview_import.side_effect = httpx.HTTPStatusError(
        '422 Unprocessable Entity from http://wip/api/document-store/import/preview: {"detail":"Empty file"}',
        request=request,
        response=response,
    )

    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False, mode="w") as f:
        f.write("")
        tmp_path = f.name
    try:
        with patch("wip_mcp.server.get_client", return_value=mock):
            result = await import_documents_csv(file_path=tmp_path, template_value="PATIENT")
        assert result.startswith("Error: 422")
        assert "Empty file" in result
        mock.import_documents.assert_not_awaited()
    finally:
        os.unlink(tmp_path)


@pytest.mark.asyncio
async def test_import_documents_csv_not_found():
    """import_documents_csv returns error for missing file."""
    mock = _mock_client()
    mock.get_template_by_value.return_value = {"template_id": "0190c000-0000-7000-0000-000000000001"}

    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await import_documents_csv(
            file_path="/nonexistent/data.csv",
            template_value="PATIENT",
        )

    assert "not found" in result.lower()


@pytest.mark.asyncio
async def test_a_timed_out_import_points_at_the_jobs_it_may_have_started(tmp_path):
    """A submission that never answered may still have started its job, so the
    error names where a lost import is found rather than the row count."""
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "T1", "fields": []}
    mock.import_documents.side_effect = httpx.ReadTimeout("")
    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await import_documents_csv(
            _rows_csv(tmp_path, 1), "PATIENT", column_mapping={"name": "name"},
        )
    assert "timed out waiting for WIP (ReadTimeout)" in result
    assert "may still be running" in result
    assert "To check: list the namespace's jobs" in result
    assert "list_backup_jobs" in result
    assert "adds a version, not a document" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["get_template_by_value", "preview_import"])
async def test_a_timeout_before_the_import_carries_no_import_check(tmp_path, step):
    """The template lookup and the preview write nothing and submit no job: a
    timeout there points at no job list, and the import is never sent."""
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "T1", "fields": [{"name": "name"}]}
    mock.preview_import.return_value = {"headers": ["name"]}
    getattr(mock, step).side_effect = httpx.ReadTimeout("")
    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await import_documents_csv(_rows_csv(tmp_path, 1), "PATIENT")
    mock.import_documents.assert_not_awaited()
    assert "timed out waiting for WIP (ReadTimeout)" in result
    assert "To check" not in result
    assert "Do not retry" not in result
    assert "no import was submitted" in result
    assert "calling again is safe" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["get_template_by_value", "preview_import"])
@pytest.mark.parametrize("exc", [httpx.ConnectTimeout(""), httpx.PoolTimeout("")])
async def test_no_connection_before_the_import_still_says_nothing_was_sent(
    tmp_path, step, exc
):
    """The steps before the submit keep _error's answer: no connection, so no
    request ran — and, as before, no import was submitted."""
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {"template_id": "T1", "fields": [{"name": "name"}]}
    mock.preview_import.return_value = {"headers": ["name"]}
    getattr(mock, step).side_effect = exc
    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await import_documents_csv(_rows_csv(tmp_path, 1), "PATIENT")
    mock.import_documents.assert_not_awaited()
    assert f"WIP was not reached ({type(exc).__name__})" in result
    assert "nothing was sent" in result


@pytest.mark.parametrize(("exc", "expected"), [
    (httpx.ReadTimeout(""), "timed out waiting for WIP (ReadTimeout)"),
    (httpx.WriteTimeout(""), "timed out waiting for WIP (WriteTimeout)"),
    (RuntimeError(""), "Error: RuntimeError"),
    (ValueError("boom"), "Error: boom"),
])
def test_error_names_a_timeout_and_an_empty_message(exc, expected):
    from wip_mcp.server import _error

    assert expected in _error(exc)
    assert "To check" not in _error(exc)
    if isinstance(exc, httpx.TimeoutException):
        assert _error(exc, check="look").endswith("To check: look")
    else:
        assert "To check" not in _error(exc, check="look")


@pytest.mark.parametrize("exc", [httpx.ConnectTimeout(""), httpx.PoolTimeout("")])
def test_a_timeout_before_any_connection_says_nothing_was_sent(exc):
    """No connection, nothing sent: no "may still be running", no check."""
    from wip_mcp.server import _error

    text = _error(exc, check="look")
    assert f"WIP was not reached ({type(exc).__name__})" in text
    assert "nothing was sent" in text
    assert "may still be running" not in text and "To check" not in text


@pytest.mark.asyncio
async def test_import_documents_csv_auto_mapping():
    """import_documents_csv with no mapping auto-maps columns to fields."""
    mock = _mock_client()
    mock.timeout = 30.0
    mock.get_template_by_value.return_value = {
        "template_id": "0190c000-0000-7000-0000-000000000001",
        "fields": [{"name": "name", "type": "string"}],
    }
    mock.preview_import.return_value = {
        "headers": ["name"],
        "sample_rows": [{"name": "Alice"}],
        "total_rows": 1,
        "format": "csv",
    }
    mock.import_documents.return_value = _import_job(
        result={"result_kind": "import_report", "total_rows": 1, "succeeded": 1,
                "failed": 0, "skipped": 0},
    )

    csv_content = "name\nAlice\n"
    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False, mode="w") as f:
        f.write(csv_content)
        tmp_path = f.name

    try:
        with patch("wip_mcp.server.get_client", return_value=mock):
            result = await import_documents_csv(
                file_path=tmp_path,
                template_value="PATIENT",
                # No column_mapping — should auto-map
            )

        data = json.loads(result)
        assert data["result"]["succeeded"] == 1
        assert mock.import_documents.call_args.kwargs["column_mapping"] == {"name": "name"}
    finally:
        os.unlink(tmp_path)


# =========================================================================
# CASE-288: create_edge_type — identity_fields default substitution
# =========================================================================

from wip_mcp.server import create_edge_type  # noqa: E402


def _edge_type_fields():
    """Standard source_ref + target_ref pair with the right shape."""
    return [
        {
            "name": "source_ref",
            "label": "Source",
            "type": "reference",
            "reference_type": "document",
            "target_templates": ["PERSON"],
            "mandatory": True,
        },
        {
            "name": "target_ref",
            "label": "Target",
            "type": "reference",
            "reference_type": "document",
            "target_templates": ["PERSON"],
            "mandatory": True,
        },
    ]


@pytest.mark.asyncio
async def test_create_edge_type_default_identity_fields():
    """When identity_fields is omitted, the wrapper substitutes the
    documented default `[source_ref, target_ref]` before forwarding to
    create_template. Without this, PoNIF #8's versioned=false
    overwrite-in-place contract is silently broken — every duplicate
    write becomes a new document instead of overwriting."""
    mock = _mock_client()
    mock.default_namespace = None
    mock.create_template.return_value = {"template_id": "T-IMPACTS", "version": 1}

    with patch("wip_mcp.server.get_client", return_value=mock):
        await create_edge_type(
            value="IMPACTS",
            label="Impacts",
            source_templates=["LESSON"],
            target_templates=["DECISION"],
            fields=[
                {**_edge_type_fields()[0], "target_templates": ["LESSON"]},
                {**_edge_type_fields()[1], "target_templates": ["DECISION"]},
            ],
            versioned=False,
        )

    mock.create_template.assert_awaited_once()
    template = mock.create_template.call_args.args[0]
    assert template["identity_fields"] == ["source_ref", "target_ref"]


@pytest.mark.asyncio
async def test_create_edge_type_explicit_identity_fields_preserved():
    """A caller passing identity_fields explicitly (e.g., adding a third
    field for multi-edge dedup) must have their value forwarded as-is —
    not overridden by the default."""
    mock = _mock_client()
    mock.default_namespace = None
    mock.create_template.return_value = {"template_id": "T", "version": 1}

    fields = [
        *_edge_type_fields(),
        {"name": "role", "label": "Role", "type": "string"},
    ]

    with patch("wip_mcp.server.get_client", return_value=mock):
        await create_edge_type(
            value="COLLAB",
            label="Collaboration",
            source_templates=["PERSON"],
            target_templates=["PERSON"],
            fields=fields,
            identity_fields=["source_ref", "target_ref", "role"],
        )

    template = mock.create_template.call_args.args[0]
    assert template["identity_fields"] == ["source_ref", "target_ref", "role"]


@pytest.mark.asyncio
async def test_create_edge_type_explicit_empty_respected():
    """`identity_fields=[]` is an explicit opt-out into truly
    append-only semantics — rare, but the caller's intent must be
    preserved (FR-YAC's pushback #4 on CASE-288 — distinguish "not
    provided" from "explicitly empty")."""
    mock = _mock_client()
    mock.default_namespace = None
    mock.create_template.return_value = {"template_id": "T", "version": 1}

    with patch("wip_mcp.server.get_client", return_value=mock):
        await create_edge_type(
            value="LOGS",
            label="Append-only edge log",
            source_templates=["PERSON"],
            target_templates=["EVENT"],
            fields=[
                {**_edge_type_fields()[0], "target_templates": ["PERSON"]},
                {**_edge_type_fields()[1], "target_templates": ["EVENT"]},
            ],
            identity_fields=[],
        )

    template = mock.create_template.call_args.args[0]
    assert template["identity_fields"] == []


# =========================================================================
# CASE-290: upsert_namespace — PUT-based namespace upsert MCP tool
# =========================================================================

from wip_mcp.server import upsert_namespace  # noqa: E402


@pytest.mark.asyncio
async def test_upsert_namespace_creates_on_missing():
    """PUT creates the namespace per the upsert contract.

    `create_namespace` (POST) returns 409 if the namespace exists; the
    PUT-based `upsert_namespace` is the idempotent path. The wrapper's
    job is to forward to client.upsert_namespace with the supplied
    fields — no extra logic, no policy."""
    mock = _mock_client()
    mock.upsert_namespace.return_value = {
        "prefix": "dev-kb",
        "description": "KB dev namespace",
        "isolation_mode": "open",
        "deletion_mode": "retain",
        "allowed_external_refs": [],
        "status": "active",
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await upsert_namespace(
            prefix="dev-kb",
            description="KB dev namespace",
        )

    data = json.loads(result)
    assert data["prefix"] == "dev-kb"
    mock.upsert_namespace.assert_awaited_once()
    call_kwargs = mock.upsert_namespace.call_args.kwargs
    assert call_kwargs["prefix"] == "dev-kb"
    assert call_kwargs["description"] == "KB dev namespace"


@pytest.mark.asyncio
async def test_upsert_namespace_updates_existing_fields():
    """Re-running PUT with the same body is a no-op (idempotent).

    The wrapper just forwards; the registry's `exclude_unset=True`
    semantics + setattr-only-non-None loop guarantee re-runs are
    no-ops. This test verifies the wrapper passes the body through
    faithfully on every call."""
    mock = _mock_client()
    mock.upsert_namespace.return_value = {
        "prefix": "dev-kb",
        "deletion_mode": "full",
        "status": "active",
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        await upsert_namespace(prefix="dev-kb", deletion_mode="full")
        await upsert_namespace(prefix="dev-kb", deletion_mode="full")

    assert mock.upsert_namespace.await_count == 2
    for call in mock.upsert_namespace.call_args_list:
        assert call.kwargs["prefix"] == "dev-kb"
        assert call.kwargs["deletion_mode"] == "full"


@pytest.mark.asyncio
async def test_upsert_namespace_preserves_untouched_fields():
    """Caller flipping just `deletion_mode` must leave other fields alone.

    The wrapper passes `None` for unspecified params; the *client*
    method is responsible for not putting Nones in the HTTP body
    (covered separately by test_client.py). This test verifies the
    wrapper hands through Nones faithfully — no fabricated defaults."""
    mock = _mock_client()
    mock.upsert_namespace.return_value = {
        "prefix": "dev-kb",
        "deletion_mode": "full",
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        await upsert_namespace(prefix="dev-kb", deletion_mode="full")

    mock.upsert_namespace.assert_awaited_once()
    call_kwargs = mock.upsert_namespace.call_args.kwargs
    assert call_kwargs["prefix"] == "dev-kb"
    assert call_kwargs["deletion_mode"] == "full"
    assert call_kwargs["description"] is None
    assert call_kwargs["isolation_mode"] is None
    assert call_kwargs["allowed_external_refs"] is None


@pytest.mark.asyncio
async def test_upsert_namespace_forwards_confirm_enable_deletion():
    """CASE-291: confirm_enable_deletion=True passes through to the client.

    The MCP tool's default is False (opt-in), and callers flipping
    retain→full on an existing namespace must explicitly pass True.
    The wrapper just forwards — the registry enforces the policy."""
    mock = _mock_client()
    mock.upsert_namespace.return_value = {
        "prefix": "dev-kb",
        "deletion_mode": "full",
    }

    with patch("wip_mcp.server.get_client", return_value=mock):
        await upsert_namespace(
            prefix="dev-kb",
            deletion_mode="full",
            confirm_enable_deletion=True,
        )

    call_kwargs = mock.upsert_namespace.call_args.kwargs
    assert call_kwargs["confirm_enable_deletion"] is True


# =========================================================================
# CASE-584: _error() must surface error_code
# =========================================================================

from wip_mcp.client import BulkError  # noqa: E402
from wip_mcp.server import _error  # noqa: E402


def test_error_includes_error_code():
    """CASE-584: single-item tools must surface the machine-readable
    error_code, per wip://conventions ("branch on the code, not the
    message string")."""
    e = BulkError("Identity fields cannot be changed", error_code="identity_field_change")
    assert _error(e) == "WIP error [identity_field_change]: Identity fields cannot be changed"


def test_error_without_error_code_keeps_plain_format():
    """A BulkError with no error_code keeps the original format."""
    e = BulkError("something went wrong")
    assert _error(e) == "WIP error: something went wrong"


def test_error_non_bulk_exception():
    """Non-BulkError exceptions keep the generic format."""
    assert _error(ValueError("boom")) == "Error: boom"


# =========================================================================
# get_term_hierarchy: relation_type reaches every direction
# =========================================================================

from wip_mcp.server import get_term_hierarchy  # noqa: E402


@pytest.mark.asyncio
async def test_get_term_hierarchy_forwards_relation_type_to_children():
    """The children branch must forward relation_type — dropping it silently
    returns is_a-only rows while the caller believes their filter applied."""
    mock = _mock_client()
    mock.get_term_children.return_value = []

    with patch("wip_mcp.server.get_client", return_value=mock):
        await get_term_hierarchy("T-1", direction="children", relation_type="part_of")

    call_kwargs = mock.get_term_children.call_args.kwargs
    assert call_kwargs["relation_type"] == "part_of"


@pytest.mark.asyncio
async def test_get_term_hierarchy_forwards_relation_type_to_parents():
    """The parents branch must forward relation_type, same as children."""
    mock = _mock_client()
    mock.get_term_parents.return_value = []

    with patch("wip_mcp.server.get_client", return_value=mock):
        await get_term_hierarchy("T-1", direction="parents", relation_type="part_of")

    call_kwargs = mock.get_term_parents.call_args.kwargs
    assert call_kwargs["relation_type"] == "part_of"


# =========================================================================
# export_report_csv
# =========================================================================


@pytest.mark.asyncio
async def test_export_report_csv_table_mode_requires_namespace():
    mock = _mock_client()
    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await export_report_csv(table="doc_patient")
    assert "requires 'namespace'" in result
    mock.export_report_csv.assert_not_awaited()


@pytest.mark.asyncio
async def test_export_report_csv_passes_namespace_through():
    mock = _mock_client()
    mock.export_report_csv.return_value = "n\r\n1\r\n"
    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await export_report_csv(sql="SELECT 1 AS n", namespace="clinic-a")
    assert result == "n\r\n1\r\n"
    assert mock.export_report_csv.await_args.kwargs["namespace"] == "clinic-a"


@pytest.mark.asyncio
async def test_table_tools_limit_documents_to_the_namespace_given():
    """The table tools' namespace narrows the documents, not only the
    template lookup: it reaches the REST call as its namespace parameter."""
    mock = _mock_client()
    mock.get_template_by_value.return_value = {"template_id": "T-1"}
    mock.get_table_view.return_value = {"rows": []}
    mock.export_table_csv.return_value = "a\n"

    with patch("wip_mcp.server.get_client", return_value=mock):
        await get_table_view(template_value="PATIENT", namespace="clinic-a")
        await export_table_csv(template_value="PATIENT", namespace="clinic-a")

    assert mock.get_table_view.call_args.kwargs["namespace"] == "clinic-a"
    assert mock.export_table_csv.call_args.kwargs["namespace"] == "clinic-a"


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "method", "kwargs", "check"), [
    ("migrate_documents", "migrate_documents",
     {"template_id": "T", "from_version": 1, "to_version": 2, "dry_run": False}, "dry_run=true"),
    ("delete_namespace", "delete_namespace", {"prefix": "scratch", "dry_run": False},
     "delete_namespace('scratch', dry_run=true)"),
    ("start_restore", "start_restore", {"namespace": "scratch", "archive_path": "/tmp/a.zip"},
     "list_backup_jobs"),
])
async def test_a_timed_out_long_write_says_how_to_check(tool, method, kwargs, check):
    from wip_mcp import server

    mock = _mock_client()
    getattr(mock, method).side_effect = httpx.ReadTimeout("")
    with patch("wip_mcp.server.get_client", return_value=mock):
        result = await getattr(server, tool)(**kwargs)
    assert "may still be running" in result, result
    assert "To check: " in result and check in result, result
