"""
Tells someone when the platform needs attention, through ALERT_WEBHOOK_URL (a Slack-style incoming webhook:
it receives {"text": "..."}). Messages hold counts only, never names or content of documents.

This runs in the worker, so it cannot report that the whole server, Redis or the worker itself is down:
that needs an uptime monitor outside the server (docs/DEPLOYMENT.md).
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import func, select

from packages.config.loader import settings
from packages.domain.enums.upload_job_status import UploadJobStatus
from packages.domain.models.knowledge_source import SourceSyncRun
from packages.domain.models.upload_job import UploadJob
from packages.shared.logging import get_logger

logger = get_logger(__name__)

WINDOW = timedelta(hours=1)
REPEAT_SECONDS = 6 * 3600  # the same problem is reported again after this long


async def _api_problem(client: httpx.AsyncClient, url: str) -> str | None:
    try:
        response = await client.get(url)
        if response.status_code != 200:
            return f"The API health check answered {response.status_code}."
        data = response.json().get("data") or {}
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        return f"The API does not answer its health check ({type(exc).__name__})."
    if data.get("status") == "healthy":
        return None
    return f"The API is degraded: database {data.get('database')}, Redis {data.get('redis')}."


def backup_problem(directory: Path, max_age_hours: int) -> str | None:
    """Empty files do not count: the dump command creates its file before it succeeds."""
    times = [f.stat().st_mtime for f in directory.glob("*.dump") if f.stat().st_size > 0]
    if not times:
        return "There is no database backup."
    age = (time.time() - max(times)) / 3600
    return f"The newest database backup is {age:.0f} hours old." if age > max_age_hours else None


async def _failures(session_factory) -> dict[str, str]:
    since = datetime.now(UTC) - WINDOW
    problems = {}
    async with session_factory() as session:
        uploads = await session.scalar(
            select(func.count()).select_from(UploadJob).where(UploadJob.status == UploadJobStatus.FAILED, UploadJob.finished_at >= since)
        )
        syncs = await session.scalar(
            select(func.count())
            .select_from(SourceSyncRun)
            .where(SourceSyncRun.status == "failed", SourceSyncRun.completed_at >= since)
        )
    if uploads:
        problems["uploads"] = f"{uploads} document upload(s) failed in the last hour."
    if syncs:
        problems["syncs"] = f"{syncs} knowledge source sync(s) failed in the last hour."
    return problems


async def find_problems(session_factory, client: httpx.AsyncClient) -> dict[str, str]:
    config = settings.observability
    problems: dict[str, str] = {}
    if config.alert_api_health_url and (problem := await _api_problem(client, config.alert_api_health_url)):
        problems["api"] = problem
    if config.alert_backup_dir and (problem := backup_problem(Path(config.alert_backup_dir), config.alert_backup_max_age_hours)):
        problems["backup"] = problem
    try:
        problems |= await _failures(session_factory)
    except Exception as exc:  # noqa: BLE001 - a database that is down is itself the thing to report
        logger.warning("Health alerts could not read the database", error=str(exc))
        problems["database"] = f"The worker cannot read the database ({type(exc).__name__})."
    return problems


async def send_health_alerts(session_factory, redis, client: httpx.AsyncClient | None = None) -> list[str]:
    """Reports each new problem once, and again every few hours while it lasts. Returns what was sent."""
    url = settings.observability.alert_webhook_url
    if not url:
        return []

    own_client = client is None
    client = client or httpx.AsyncClient(timeout=10)
    claimed: list[str] = []
    try:
        problems = await find_problems(session_factory, client)
        for key in problems:
            if await redis.set(f"health-alert:{key}", "1", nx=True, ex=REPEAT_SECONDS):
                claimed.append(key)
        if not claimed:
            return []
        try:
            lines = "\n".join(f"- {problems[key]}" for key in claimed)
            (await client.post(url, json={"text": f"{settings.observability.otel_service_name} needs attention:\n{lines}"})).raise_for_status()
        except httpx.HTTPError as exc:
            # Not delivered: try again at the next run. The URL is a secret, so it is not logged.
            await redis.delete(*(f"health-alert:{key}" for key in claimed))
            logger.error("Could not deliver a health alert", error=type(exc).__name__, problems=sorted(claimed))
            return []
        return claimed
    finally:
        if own_client:
            await client.aclose()
