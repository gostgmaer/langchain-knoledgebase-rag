from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from arq import Retry
from dependency_injector import providers

from packages.api.dependencies import request_scoped_session
from packages.application.services.ingestion_audit import audit_ingestion
from packages.application.services.reindex import run_reindex
from packages.application.services.stored_files import delete_stored_file
from packages.config.loader import settings
from packages.domain.enums.conversation_status import ConversationStatus
from packages.infrastructure.container import ApplicationContainer
from packages.infrastructure.container.graph import create_postgres_checkpointer
from packages.knowledge.schemas import IngestionRequest
from packages.shared.logging import get_logger

logger = get_logger(__name__)

# Scratch files are supposed to be deleted right after ingestion
# finishes (this module's own `ingest_document_job`, or
# packages/api/routers/documents.py's `_ingest_in_background` fallback
# when the queue is unreachable) — this is a defense-in-depth sweep for
# anything that survives a crash or a killed process mid-ingestion, not
# the primary cleanup mechanism. An hour is generous: real ingestion
# runs finish in seconds.
_MAX_AGE_SECONDS = 3600

# Stages that only depend on the file itself: running them again on the same bytes fails again.
_PERMANENT_STAGES = frozenset({"extracting", "cleaning", "chunking"})


def _utcnow_naive() -> datetime:
    """Conversation timestamps are TIMESTAMP WITHOUT TIME ZONE holding UTC; asyncpg rejects aware ones."""
    return datetime.now(UTC).replace(tzinfo=None)


async def cleanup_orphaned_scratch_files(ctx: dict[str, Any]) -> dict[str, int]:
    """
    Deletes any file under `settings.storage.temp_directory` older than
    `_MAX_AGE_SECONDS`. `ctx` is arq's per-job context (Redis pool, job
    id, etc.) — unused here since this job is self-contained, but arq
    always calls job functions with it as the first argument.
    """

    temp_dir = settings.storage.temp_directory

    if not temp_dir.exists():
        return {"checked": 0, "deleted": 0}

    now = time.time()
    checked = 0
    deleted = 0

    for path in temp_dir.iterdir():
        if not path.is_file():
            continue

        checked += 1

        if now - path.stat().st_mtime > _MAX_AGE_SECONDS:
            path.unlink(missing_ok=True)
            deleted += 1
            logger.info("Deleted orphaned scratch file", path=str(path))

    logger.info(
        "Scratch cleanup finished",
        checked=checked,
        deleted=deleted,
    )

    return {"checked": checked, "deleted": deleted}


async def ingest_document_job(
    ctx: dict[str, Any],
    ingestion_request: IngestionRequest,
    scratch_path: str,
    upload_job_id: str,
) -> dict[str, Any]:
    """
    Real document ingestion (load, clean, chunk, embed, store), run as
    an arq job instead of a FastAPI `BackgroundTasks` callback — the
    queued counterpart to packages/api/routers/documents.py's
    `_ingest_in_background`, which now only runs when Redis was
    unreachable at API startup. `ctx["container"]` is the worker's own
    long-lived `ApplicationContainer`, set up once in
    packages/worker/main.py's `_on_startup` — `request_scoped_session`
    gives this job its own fresh DB session/transaction, same as every
    other background task in this app. `upload_job_id` identifies the
    real UploadJob row (packages/domain/models/upload_job.py) to update
    as this job progresses — looked up by our own primary key, not
    arq's job id, so the fallback in-process path can update the exact
    same kind of row without ever touching arq.

    The API's scratch file is only visible here when both share a
    filesystem (docker-compose.yml's bind mount). In production they are
    separate containers with no common volume, so a missing file is
    fetched from the Upload Service, which holds the durable copy.

    arq does not retry an ordinary exception, only `Retry`: a failure
    that may be temporary (Upload Service, embedding provider, database)
    is retried up to `max_retries`, and only the last one is reported.
    """

    container: ApplicationContainer = ctx["container"]
    path = Path(scratch_path)
    job_uuid = UUID(upload_job_id)
    keep_scratch = False

    try:
        async with request_scoped_session(container):
            upload_jobs = container.repositories.upload_job()
            upload_job = await upload_jobs.get(job_uuid)
            if upload_job is not None:
                await upload_jobs.mark_running(upload_job)

        if not path.exists():
            path = await _download_scratch(container, ingestion_request, job_uuid)
            ingestion_request = replace(ingestion_request, file=path)

        async with request_scoped_session(container):
            upload_jobs = container.repositories.upload_job()
            upload_job = await upload_jobs.get(job_uuid)

            pipeline = container.rag.ingestion_pipeline()
            response = await pipeline.ingest(ingestion_request)

            logger.info(
                "Queued ingestion finished",
                document_id=str(response.document_id),
                skipped=response.skipped,
                chunk_count=response.chunk_count,
            )

            if upload_job is not None:
                await upload_jobs.mark_succeeded(upload_job, response.document_id)

            await audit_ingestion(container.audit(), ingestion_request, response)

            return {
                "document_id": str(response.document_id),
                "skipped": response.skipped,
                "chunk_count": response.chunk_count,
            }

    except asyncio.CancelledError:
        # Worker shutting down: arq runs this job again on the next worker.
        keep_scratch = True
        raise

    except Exception as exc:
        attempt = ctx.get("job_try", 1)
        stage = getattr(exc, "ingestion_stage", None)
        if stage not in _PERMANENT_STAGES and attempt < settings.queue.max_retries:
            logger.warning(
                "Queued ingestion failed, will retry",
                document_name=ingestion_request.document_name,
                attempt=attempt,
                stage=stage,
                error=str(exc),
            )
            keep_scratch = True
            raise Retry(defer=settings.queue.retry_delay * attempt) from exc

        logger.exception(
            "Queued ingestion failed",
            document_name=ingestion_request.document_name,
            error=str(exc),
        )
        await audit_ingestion(container.audit(), ingestion_request, error=exc)

        try:
            async with request_scoped_session(container):
                upload_jobs = container.repositories.upload_job()
                upload_job = await upload_jobs.get(job_uuid)
                if upload_job is not None:
                    await upload_jobs.mark_failed(upload_job, f"[{stage or 'unknown'}] {exc}")
        except Exception:
            logger.exception("Could not record upload job failure")

        raise

    finally:
        if not keep_scratch:
            path.unlink(missing_ok=True)


async def _download_scratch(
    container: ApplicationContainer,
    ingestion_request: IngestionRequest,
    upload_job_id: UUID,
) -> Path:
    """Writes this worker's own scratch copy of an uploaded file, from the Upload Service."""
    if ingestion_request.file_id is None:
        raise FileNotFoundError(f"No local copy and no stored file for {ingestion_request.document_name}")

    content = await container.upload.client().files.download(
        ingestion_request.file_id,
        tenant_id=str(ingestion_request.tenant_id),
        user_id=str(ingestion_request.uploaded_by) if ingestion_request.uploaded_by else None,
    )
    temp_dir = settings.storage.temp_directory
    temp_dir.mkdir(parents=True, exist_ok=True)
    path = temp_dir / f"{upload_job_id}{ingestion_request.file.suffix}"
    path.write_bytes(content)
    return path


async def reindex_document_job(ctx: dict[str, Any], document_id: str, actor_id: str | None = None) -> bool:
    """Re-embeds one document on request (see POST /documents/{id}/reindex)."""
    container: ApplicationContainer = ctx["container"]
    return await run_reindex(container, UUID(document_id), UUID(actor_id) if actor_id else None)


async def delete_stored_file_job(ctx: dict[str, Any], file_id: str, tenant_id: str, user_id: str | None) -> bool:
    """Removes a deleted document's original file, trying again while the Upload Service is unavailable."""
    container: ApplicationContainer = ctx["container"]
    try:
        return await delete_stored_file(container, file_id, UUID(tenant_id), UUID(user_id) if user_id else None)
    except Exception as exc:
        attempt = ctx.get("job_try", 1)
        if attempt < settings.queue.max_retries:
            logger.warning("Could not delete a stored file, will retry", file_id=file_id, attempt=attempt, error=str(exc))
            raise Retry(defer=settings.queue.retry_delay * attempt) from exc
        logger.exception("Could not delete a stored file", file_id=file_id)
        raise


async def health_alerts_job(ctx: dict[str, Any]) -> list[str]:
    """Reports problems to ALERT_WEBHOOK_URL; does nothing without it."""
    from packages.application.services.health_alerts import send_health_alerts

    container: ApplicationContainer = ctx["container"]
    return await send_health_alerts(container.database.session_factory(), ctx["redis"])


async def source_sync_job(ctx: dict[str, Any], source_id: str, run_id: str) -> str:
    """Runs one queued knowledge-source sync. The engine records its own failures; this only
    raises on infrastructure errors."""
    from packages.connectors.sync import SyncEngine

    container: ApplicationContainer = ctx["container"]
    return await SyncEngine(container).run(UUID(source_id), UUID(run_id))


async def schedule_source_syncs_job(ctx: dict[str, Any]) -> int:
    """Every minute: queue a sync for each scheduled source that is due, and fail runs of crashed workers."""
    from packages.connectors.scheduling import schedule_due

    container: ApplicationContainer = ctx["container"]

    async def enqueue(source_id, run_id) -> None:
        await ctx["redis"].enqueue_job("source_sync_job", str(source_id), str(run_id))

    return await schedule_due(container, enqueue)


async def purge_expired_logs_job(ctx: dict[str, Any]) -> dict[str, int]:
    """Daily retention sweep: deletes retrieval logs and audit events past their retention window."""
    from packages.application.services.retention_service import purge_expired

    container: ApplicationContainer = ctx["container"]
    platform_settings = container.platform_settings.service()
    result = await purge_expired(
        container.database.session_factory(),
        retrieval_log_days=await platform_settings.get("retention_retrieval_log_days"),
        audit_days=await platform_settings.get("retention_audit_days"),
    )
    logger.info("Retention purge finished", **result)
    return result


async def reindex_stale_documents_job(ctx: dict[str, Any]) -> dict[str, int]:
    """
    Weekly sweep re-embedding documents not touched in
    the platform's reindex_stale_after_days setting (docs/BUGS.md item 38 —
    admin-configurable, not an env var) — Scheduled Re-indexing
    (docs/mvpRAG.md v1.1), picking up embedding model changes or
    quality improvements without waiting for a manual re-upload. Each
    document runs in its own transaction (`run_reindex`, which also
    audits the outcome), so one bad document (e.g. the Upload Service
    genuinely doesn't have its file anymore) is rolled back to its
    previous chunks and doesn't abort the whole sweep.
    """

    container: ApplicationContainer = ctx["container"]
    reindex_stale_after_days = await container.platform_settings.service().get("reindex_stale_after_days")
    cutoff = datetime.now(UTC) - timedelta(days=reindex_stale_after_days)

    reindexed = 0
    failed = 0

    async with request_scoped_session(container):
        stale_ids = [d.id for d in await container.repositories.document().list_stale(cutoff)]

    for document_id in stale_ids:
        if await run_reindex(container, document_id, None, trigger="scheduled"):
            reindexed += 1
        else:
            failed += 1

    logger.info("Scheduled reindex sweep finished", reindexed=reindexed, failed=failed)

    return {"reindexed": reindexed, "failed": failed}


async def cleanup_orphaned_chunks_job(ctx: dict[str, Any]) -> dict[str, int]:
    """
    Sweeps Chroma (the live vector-store backend — see
    packages/infrastructure/container/rag.py) for chunks whose
    document_id has no matching real Postgres `documents` row.
    `IngestionPipeline.ingest()` writes to Chroma before the enclosing
    Postgres transaction commits, so a crash between those two steps
    leaves real orphans; Postgres-side `DocumentChunk` orphans are
    already prevented by `ondelete="CASCADE"`, so only Chroma needs
    sweeping.

    Discovers candidate (tenant_id, document_id) pairs via
    `ChromaVectorStore.list_all_document_refs()` — a full collection
    scan, not derived from Postgres's own `documents` table. Confirmed
    live that deriving candidates from Postgres is wrong: a tenant
    whose *only* document's Postgres row is itself the orphan won't
    appear in that table at all, so it would silently never be swept.
    Falls back to a no-op (rather than raising) if the configured
    backend doesn't support this — only Chroma does; pgvector doesn't
    need it.
    """

    container: ApplicationContainer = ctx["container"]

    checked = 0
    orphaned_documents = 0

    async with request_scoped_session(container):
        documents = container.repositories.document()
        vectorstore = container.rag.vectorstore()
        store = vectorstore.store

        if not hasattr(store, "list_all_document_refs"):
            logger.info(
                "Vector store backend has no full-scan method — skipping orphan sweep",
                backend=type(store).__name__,
            )
            return {"checked": 0, "orphaned_documents": 0}

        refs = await store.list_all_document_refs(limit=100_000)
        checked = len(refs)

        document_ids = {document_id for _, document_id in refs}
        existing = await documents.exists_batch(list(document_ids)) if document_ids else set()

        for tenant_id, document_id in refs:
            if document_id in existing:
                continue

            await store.delete_document(tenant_id=tenant_id, document_id=document_id)
            orphaned_documents += 1
            logger.info(
                "Deleted orphaned chunks",
                tenant_id=str(tenant_id),
                document_id=str(document_id),
            )

    logger.info(
        "Orphaned chunk cleanup finished",
        checked=checked,
        orphaned_documents=orphaned_documents,
    )

    return {"checked": checked, "orphaned_documents": orphaned_documents}


async def expire_stale_conversations_job(ctx: dict[str, Any]) -> dict[str, int]:
    """
    Archives ACTIVE conversations with no activity for the platform's session_expiry_days
    setting (docs/BUGS.md item 38 — admin-configurable, not an env var), and frees their LangGraph
    checkpoint data. The worker's own `ApplicationContainer` does not
    have the real Postgres checkpointer wired the way
    packages/api/lifespan.py wires it for the API process — this opens
    its own dedicated connection, mirroring lifespan.py's exact
    open/use/close pattern rather than going through
    `ctx["container"].graph.checkpointer()` (which would resolve to
    the in-memory default here, a no-op against an empty store).
    """

    container: ApplicationContainer = ctx["container"]
    session_expiry_days = await container.platform_settings.service().get("session_expiry_days")
    # Conversation.last_message_at is TIMESTAMP WITHOUT TIME ZONE (this
    # app's established naive-UTC convention — see
    # ConversationService.touch()) — a timezone-aware cutoff here
    # raises asyncpg.exceptions.DataError, confirmed live.
    cutoff = _utcnow_naive() - timedelta(days=session_expiry_days)

    expired = 0
    checkpointer = None

    try:
        checkpointer = await create_postgres_checkpointer()

        async with request_scoped_session(container):
            conversations = container.repositories.conversation()
            stale = await conversations.list_stale_active(cutoff)

            for conversation in stale:
                # .status directly, NOT conversations.archive() — that
                # method sets a column-less is_archived attribute that
                # never actually persists (see mark_status()'s own
                # docstring in packages/infrastructure/repositories/
                # conversation.py).
                await conversations.mark_status(conversation, ConversationStatus.ARCHIVED)
                await checkpointer.adelete_thread(str(conversation.id))
                expired += 1

    finally:
        if checkpointer is not None:
            await asyncio.to_thread(checkpointer.conn.close)

    logger.info("Expired stale conversations", expired=expired)

    return {"expired": expired}


async def recover_stuck_conversations_job(ctx: dict[str, Any]) -> dict[str, int]:
    """
    Durable Execution's crash-detection sweep (docs/mvpRAG.md v2.0):
    finds conversations left `PROCESSING` since before the cutoff —
    ChatService.mark_processing() committed right before invoking/
    resuming/streaming the graph, and the matching clear_processing()
    (packages/application/services/chat_service.py) never ran, which
    only happens if the process genuinely crashed mid-call. A
    legitimate tool-approval pause always returns normally from that
    call and clears the marker on its own — see mark_processing/
    clear_processing's own docstrings (packages/infrastructure/
    repositories/conversation.py) for why a *stuck* PROCESSING
    conversation can only mean a crash, never a real pending-approval
    wait.

    Re-drives each stuck thread via ChatService.recover() (which calls
    GraphManager.recover() → a bare `graph.ainvoke(None, config=...)`,
    letting LangGraph continue from wherever its last checkpoint left
    off — no fresh input, no Command(resume=...) payload needed), then
    runs the result through the exact same `_finalize_or_pause` path a
    normal turn uses, so a real assistant message gets persisted and
    the user's original request actually completes instead of quietly
    vanishing.

    Same checkpointer-wiring problem as `expire_stale_conversations_job`
    above, but this job actually needs to *execute* the graph (not
    just delete a thread), so it overrides `container.graph.checkpointer`
    with the real Postgres-backed instance — mirroring
    packages/api/lifespan.py's own override pattern — rather than using
    the checkpointer object directly.

    Scheduled every ~5 minutes (not daily like the other Cleanup Jobs)
    — this is about detecting a crash promptly, not a nightly sweep.
    Threshold: stuck for >5 minutes, matching this app's existing
    "something genuinely got stuck" precedent (scratch files, upload
    jobs, both 1hr — 5 minutes here since a real chat turn normally
    finishes in seconds, not the ~minutes those two allow for).

    One explicit, documented limit, not silently swept under: can only
    recover a crash that happens *after* at least one node has already
    completed and checkpointed. A crash before the very first
    checkpoint (e.g. between ChatService marking PROCESSING and the
    graph's first node finishing) has nothing to resume from —
    LangGraph just re-runs the graph from scratch on the next invoke,
    still correct/safe (idempotent from the user's perspective, not a
    data-loss case), just redoes slightly more work.

    A second, narrower edge case was found live while verifying this
    job and is now guarded, not just documented: a crash in the brief
    window between `graph.invoke()` actually returning and this
    conversation's own `clear_processing()` commit landing left a
    conversation stuck `PROCESSING` on an *already-fully-completed*
    thread — `ChatService.recover()` checks
    `GraphManager.has_pending_work()` first and, if the graph already
    reached END, just clears the marker without re-invoking, instead
    of persisting a second, duplicate assistant message (confirmed
    live: this exact scenario produced a real duplicate message before
    the check was added).
    """

    container: ApplicationContainer = ctx["container"]
    cutoff = _utcnow_naive() - timedelta(minutes=5)

    recovered = 0
    already_complete = 0
    failed = 0
    checkpointer = None

    try:
        checkpointer = await create_postgres_checkpointer()
        container.graph.checkpointer.override(providers.Object(checkpointer))

        # Ids only, then one session per conversation: a failed recovery rolls its session back,
        # which would expire every other row loaded in it and abort the rest of the sweep.
        async with request_scoped_session(container):
            stuck = await container.repositories.conversation().list_stuck_processing(cutoff)
            stuck_ids = [conversation.id for conversation in stuck]

        for conversation_id in stuck_ids:
            try:
                async with request_scoped_session(container):
                    response = await container.chat_service.chat_service().recover(conversation_id)
                if response is None:
                    already_complete += 1
                    logger.info(
                        "Stuck conversation was already complete, marker cleared",
                        conversation_id=str(conversation_id),
                    )
                else:
                    recovered += 1
                    logger.info("Recovered a stuck conversation", conversation_id=str(conversation_id))
            except Exception as exc:
                failed += 1
                logger.exception(
                    "Failed to recover a stuck conversation",
                    conversation_id=str(conversation_id),
                    error=str(exc),
                )

    finally:
        container.graph.checkpointer.reset_override()
        if checkpointer is not None:
            await asyncio.to_thread(checkpointer.conn.close)

    logger.info(
        "Stuck-conversation recovery sweep finished",
        recovered=recovered,
        already_complete=already_complete,
        failed=failed,
    )

    return {"recovered": recovered, "already_complete": already_complete, "failed": failed}


async def cleanup_stale_upload_jobs_job(ctx: dict[str, Any]) -> dict[str, int]:
    """
    Marks `UploadJob` rows stuck in QUEUED/RUNNING for over an hour as
    FAILED — matches the existing scratch-file cleanup's own 1hr
    threshold precedent (real ingestion finishes in seconds; an hour
    is a generous "something genuinely got stuck" signal).
    """

    container: ApplicationContainer = ctx["container"]
    cutoff = datetime.now(UTC) - timedelta(hours=1)

    failed = 0

    async with request_scoped_session(container):
        upload_jobs = container.repositories.upload_job()
        stale = await upload_jobs.list_stale(cutoff)

        for job in stale:
            await upload_jobs.mark_failed(job, "Stale — exceeded max processing time")
            failed += 1

    logger.info("Marked stale upload jobs failed", failed=failed)

    return {"failed": failed}
