"""What the startup reconciler writes on a job a previous process left behind.

Provenance: CASE-1547. A job the reconciler marks FAILED gets ``phase:
"error"`` like every other FAILED writer, and a PENDING import, whose record
took no event of its run, gets the plain terminated message: it never wrote a
row, so it is not told to count the template's documents.
"""

import pytest
from httpx import AsyncClient

from document_store.models.backup_job import BackupJob, BackupJobKind, BackupJobStatus
from document_store.services import backup_service


async def _job(job_id: str, kind: BackupJobKind, status: BackupJobStatus) -> None:
    await BackupJob(
        job_id=job_id, kind=kind, namespace="wip", namespaces=["wip"],
        status=status, created_by="apikey:test", phase="phase_documents",
    ).insert()


@pytest.mark.asyncio
async def test_a_pending_import_is_not_told_to_count_documents(client: AsyncClient):
    await _job("imp-1547pending", BackupJobKind.IMPORT, BackupJobStatus.PENDING)

    await backup_service.reconcile_orphaned_jobs()

    job = await BackupJob.find_one(BackupJob.job_id == "imp-1547pending")
    assert job.status == BackupJobStatus.FAILED
    assert job.error == backup_service._TERMINATED


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BackupJobKind.IMPORT, BackupJobKind.BACKUP])
@pytest.mark.parametrize("status", [BackupJobStatus.RUNNING, BackupJobStatus.PENDING])
async def test_a_reconciled_job_is_left_in_the_error_phase(client: AsyncClient, kind, status):
    job_id = f"job-1547-{kind.value}-{status.value}"
    await _job(job_id, kind, status)

    await backup_service.reconcile_orphaned_jobs()

    job = await BackupJob.find_one(BackupJob.job_id == job_id)
    assert job.status == BackupJobStatus.FAILED
    assert job.phase == "error"
