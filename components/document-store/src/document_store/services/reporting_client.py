"""Thin client for reporting-sync, used by the restore's reporting phase.

The restore engine writes directly to MongoDB and bypasses the NATS event
path, so the reporting layer only learns about restored data when told. This
client carries the three verbs the restore needs: parity (what postgres
reflects for a namespace, including the verdict reporting-sync computed for
it), trigger (kick a namespace batch sync), and drop (clear a stale reporting
schema, gated by the caller's explicit opt-in).

Reporting-sync is an optional module (the core preset deploys without it), so
every method degrades instead of raising: to None/False on unreachability and on
an answer it cannot read, and — for parity — to a marked refusal when the
service answered but would not check. The engine turns those into an unverified
verdict and a logged warning, and keeps the consequence with the namespace it
happened to: a reporting-sync that is answering is not a reporting-sync that is
gone. A restore never fails because the convenience layer is absent, and never
fails on the state of the reporting layer either: what the tables look like is
reported, not acted on.
"""

import logging
import os
from typing import Any, cast

import httpx

from wip_auth import service_api_key

logger = logging.getLogger(__name__)

# The key this service presents to reporting-sync: the Registry key, else its
# own service key, else API_KEY, the last link of every outbound chain (an
# empty WIP_AUTH_LEGACY_API_KEY is not filled from API_KEY by wip-auth's
# config, so without it API_KEY alone could not satisfy this chain). Read
# through service_api_key, so none set is reported as missing rather than
# sent as an empty X-API-Key.
REPORTING_SYNC_KEY: tuple[str, ...] = ("REGISTRY_API_KEY", "WIP_AUTH_LEGACY_API_KEY", "API_KEY")

# Marks an answer that is a refusal rather than a result. reporting-sync can be
# up and still not answer this question (PostgreSQL is still connecting, the
# request is refused for the caller's key). That is an answer about reporting,
# not an absence of the service, and a caller must not conclude from it that no
# further question will be answered.
REFUSED_KEY = "_refused"


def refused_parity(namespace: str, status: int, reason: str) -> dict[str, Any]:
    """The answer of a reporting-sync that answered and refused.

    It carries the verdict an un-checked parity can only ever mean
    (``unverified``) and one reason naming the refusal, so it reads through the
    same path a parity result does.
    """
    return {
        "namespace": namespace,
        REFUSED_KEY: True,
        "http_status": status,
        "verdict": "unverified",
        "reasons": [{"issue": "reporting_refused", "detail": f"HTTP {status}: {reason}"}],
    }


def is_refused(answer: dict[str, Any] | None) -> bool:
    """Whether a parity answer is reporting-sync saying no, rather than a
    result it computed or the silence of a service that did not answer."""
    return bool(answer and answer.get(REFUSED_KEY))


def _refusal_reason(resp: httpx.Response) -> str:
    """One line saying why an error answer refused, from its body if it has
    one and from its text if not."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str) and detail:
            return detail
    return (resp.text or "").strip()[:200] or f"HTTP {resp.status_code}"


class ReportingSyncClient:
    """Best-effort HTTP client for reporting-sync's restore-facing verbs."""

    def __init__(self) -> None:
        self._base = os.getenv("REPORTING_SYNC_URL", "http://wip-reporting-sync:8005")
        self._api_key: str = service_api_key(*REPORTING_SYNC_KEY)

    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self._api_key}

    async def parity(
        self, namespace: str, include_counts: bool = False
    ) -> dict[str, Any] | None:
        """Namespace parity as a dict: the result, or an answered refusal.

        None means nothing came back that reads as reporting-sync's answer: it
        is unreachable, or its body is not the JSON a result is made of (a
        proxy's error page, a mispointed REPORTING_SYNC_URL, a truncated body).
        A status that refuses the question while the service is answering comes
        back marked as a refusal instead — reporting-sync is there and said no,
        which is this namespace's news and not a reason to stop asking about the
        next one. This verb runs after the documents are written, so a reporting
        answer that cannot be read is recorded as unverified, never raised into a
        failed restore."""
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    f"{self._base}/api/reporting-sync/parity",
                    params={
                        "namespace": namespace,
                        "include_counts": str(include_counts).lower(),
                    },
                    headers=self._headers(),
                )
        except httpx.HTTPError as e:
            logger.warning("reporting-sync unreachable for parity(%s): %s", namespace, e)
            return None
        if resp.status_code >= 400:
            reason = _refusal_reason(resp)
            logger.warning(
                "reporting parity for %s refused: HTTP %s %s",
                namespace, resp.status_code, reason,
            )
            return refused_parity(namespace, resp.status_code, reason)
        try:
            body = resp.json()
        except ValueError:
            logger.warning(
                "reporting parity for %s: unreadable answer %s", namespace, resp.text[:200],
            )
            return None
        if not isinstance(body, dict):
            logger.warning(
                "reporting parity for %s: answer is a %s, not a result",
                namespace, type(body).__name__,
            )
            return None
        return cast(dict[str, Any], body)

    async def trigger_batch_sync(self, namespace: str) -> bool:
        """Kick a full namespace batch sync. True when it queued a job.

        The namespace travels as a query parameter — reporting-sync's
        route reads it from the query string; a JSON body is silently
        ignored by FastAPI and the sync degrades to whole-instance.

        The route only acknowledges: its jobs run after it answers, so their
        outcome is not known here. What the answer does say is which jobs it
        started, one per template; an empty list (no template syncs) started
        nothing, and a job already failed when it answered did not start.
        """
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    f"{self._base}/api/reporting-sync/sync/batch",
                    params={"namespace": namespace},
                    headers=self._headers(),
                )
                if 200 <= resp.status_code < 300:
                    return self._queued_any(namespace, resp)
                logger.warning(
                    "reporting batch sync for %s refused: HTTP %s %s",
                    namespace, resp.status_code, resp.text[:200],
                )
                return False
        except httpx.HTTPError as e:
            logger.warning("reporting-sync unreachable for batch sync(%s): %s", namespace, e)
            return False

    @staticmethod
    def _queued_any(namespace: str, resp: httpx.Response) -> bool:
        """Whether a batch-sync answer started at least one job; logs those
        that failed to start and an answer that started none."""
        try:
            jobs = resp.json()
        except ValueError:
            jobs = None
        if not isinstance(jobs, list):
            logger.warning(
                "reporting batch sync for %s: unexpected answer %s",
                namespace, resp.text[:200],
            )
            return False
        failed = [j for j in jobs if isinstance(j, dict) and j.get("status") == "failed"]
        for job in failed:
            logger.warning(
                "reporting batch sync for %s: template %s did not start: %s",
                namespace, job.get("template_value"), job.get("message"),
            )
        if len(jobs) == len(failed):
            logger.warning("reporting batch sync for %s queued no job", namespace)
            return False
        return True

    async def drop_namespace_schema(self, namespace: str) -> bool:
        """Drop the namespace's reporting schema. True on success."""
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.delete(
                    f"{self._base}/api/reporting-sync/namespace/{namespace}",
                    headers=self._headers(),
                )
                if resp.status_code < 300:
                    return True
                logger.warning(
                    "reporting schema drop for %s refused: HTTP %s %s",
                    namespace, resp.status_code, resp.text[:200],
                )
                return False
        except httpx.HTTPError as e:
            logger.warning("reporting-sync unreachable for drop(%s): %s", namespace, e)
            return False
