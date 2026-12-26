"""
ingest_document_job: where the file comes from when the API's scratch copy isn't visible to the
worker (separate containers in production), and which failures are tried again.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from arq import Retry

from packages.knowledge.schemas import IngestionRequest, IngestionResponse
from packages.worker import jobs


class _World:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.ingested: list[bytes] = []
        self.downloads: list[dict] = []
        self.job_events: list[str] = []
        self.audited: list[str] = []
        self.container = SimpleNamespace(
            repositories=SimpleNamespace(upload_job=lambda: self),
            rag=SimpleNamespace(ingestion_pipeline=lambda: self),
            upload=SimpleNamespace(client=lambda: SimpleNamespace(files=self)),
            audit=lambda: SimpleNamespace(record=self._audit),
        )

    # upload job repository
    async def get(self, _id):
        return SimpleNamespace()

    async def mark_running(self, _job):
        self.job_events.append("running")

    async def mark_succeeded(self, _job, _document_id):
        self.job_events.append("succeeded")

    async def mark_failed(self, _job, error):
        self.job_events.append(f"failed: {error}")

    # Upload Service
    async def download(self, file_id, **identity):
        self.downloads.append({"file_id": file_id, **identity})
        return b"durable copy"

    # pipeline
    async def ingest(self, request):
        self.ingested.append(request.file.read_bytes())
        if self.error is not None:
            raise self.error
        return IngestionResponse(document_id=uuid4(), chunk_count=1, embedding_count=1)

    async def _audit(self, **event):
        self.audited.append(event["action"])


@pytest.fixture(autouse=True)
def _environment(monkeypatch, tmp_path):
    @asynccontextmanager
    async def _noop(_container):
        yield None

    monkeypatch.setattr(jobs, "request_scoped_session", _noop)
    monkeypatch.setattr(jobs.settings.storage, "temp_directory", tmp_path / "worker")


def _request(path: Path) -> IngestionRequest:
    return IngestionRequest(
        tenant_id=uuid4(), model_profile_id=uuid4(), knowledge_base_id=uuid4(), file=path,
        document_name="policy.pdf", file_id="file-1", uploaded_by=uuid4(),
    )


async def _run(world: _World, path: Path, attempt: int = 1):
    request = _request(path)
    result = await jobs.ingest_document_job(
        {"container": world.container, "job_try": attempt}, request, str(path), str(uuid4())
    )
    return request, result


def _stage_error(stage: str) -> Exception:
    error = RuntimeError("boom")
    error.ingestion_stage = stage
    return error


@pytest.mark.asyncio
async def test_a_file_the_worker_cannot_see_is_downloaded_from_the_upload_service(tmp_path):
    world = _World()

    request, _ = await _run(world, tmp_path / "only-in-the-api-container.pdf")

    assert world.ingested == [b"durable copy"]
    assert world.downloads == [
        {"file_id": "file-1", "tenant_id": str(request.tenant_id), "user_id": str(request.uploaded_by)}
    ]
    assert world.job_events == ["running", "succeeded"]
    assert list((tmp_path / "worker").iterdir()) == []


@pytest.mark.asyncio
async def test_a_visible_scratch_file_is_used_directly_and_removed(tmp_path):
    world, scratch = _World(), tmp_path / "shared.pdf"
    scratch.write_bytes(b"scratch copy")

    await _run(world, scratch)

    assert world.ingested == [b"scratch copy"]
    assert world.downloads == []
    assert not scratch.exists()


@pytest.mark.asyncio
async def test_a_temporary_failure_is_retried_without_reporting_the_upload_as_failed(tmp_path):
    world, scratch = _World(_stage_error("embedding")), tmp_path / "shared.pdf"
    scratch.write_bytes(b"x")

    with pytest.raises(Retry):
        await _run(world, scratch)

    assert world.job_events == ["running"]
    assert world.audited == []
    assert scratch.exists()


@pytest.mark.asyncio
async def test_the_last_attempt_reports_the_failure(tmp_path):
    world, scratch = _World(_stage_error("embedding")), tmp_path / "shared.pdf"
    scratch.write_bytes(b"x")

    with pytest.raises(RuntimeError):
        await _run(world, scratch, attempt=jobs.settings.queue.max_retries)

    assert world.job_events == ["running", "failed: [embedding] boom"]
    assert world.audited == ["document.processing_failed"]
    assert not scratch.exists()


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_read_is_not_retried(tmp_path):
    world, scratch = _World(_stage_error("extracting")), tmp_path / "corrupt.pdf"
    scratch.write_bytes(b"x")

    with pytest.raises(RuntimeError):
        await _run(world, scratch)

    assert world.job_events[-1] == "failed: [extracting] boom"


@pytest.mark.asyncio
async def test_a_worker_shutdown_keeps_the_file_for_the_next_worker(tmp_path):
    world, scratch = _World(asyncio.CancelledError()), tmp_path / "shared.pdf"
    scratch.write_bytes(b"x")

    with pytest.raises(asyncio.CancelledError):
        await _run(world, scratch)

    assert scratch.exists()
