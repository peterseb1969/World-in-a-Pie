"""An import job says, per row and in its counts, whether a row created a
document, wrote a new version of one, or changed nothing.

Re-importing a file unchanged used to read "248/249 row(s) written", and the
row results carried only is_new and version: a row that matched the current
version could not be told from one that wrote a new version. Each row now
carries the status the single-document create route reports (created,
updated, unchanged), and the report counts each.
"""

import pytest
from httpx import AsyncClient

from .test_case_1140_import import finish_job, start_import

ROWS = [("163600001", "Ann", "Lee"), ("163600002", "Bob", "Lee")]


async def _run(client: AsyncClient, headers: dict, rows) -> dict:
    job = await start_import(client, headers, rows)
    return await finish_job(client, headers, job["job_id"])


@pytest.mark.asyncio
async def test_rows_report_created_updated_and_unchanged(client: AsyncClient, auth_headers):
    first = (await _run(client, auth_headers, ROWS))["result"]
    assert [r["status"] for r in first["results"]] == ["created", "created"]
    assert (first["created"], first["updated"], first["unchanged"]) == (2, 0, 0)

    again = await _run(client, auth_headers, [ROWS[0], ("163600002", "Bea", "Lee")])
    report = again["result"]
    assert [r["status"] for r in report["results"]] == ["unchanged", "updated"]
    assert (report["created"], report["updated"], report["unchanged"]) == (0, 1, 1)
    assert report["succeeded"] == 2
