"""POST /documents up to the hand-over to the worker, and the re-index guard for source documents."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from dependency_injector import providers
from redis.exceptions import ConnectionError as RedisConnectionError

from packages.api.routers import documents as documents_router

pytestmark = pytest.mark.api


@pytest.fixture
def world(container, monkeypatch, tmp_path):
    state = SimpleNamespace(jobs=[], open_transaction=None, queue_error=None, in_process=[])

    async def _upload(**_):
        return SimpleNamespace(id="file-1")

    async def _enqueue(_name, request, scratch_path, upload_job_id):
        state.open_transaction = container.database.session().in_transaction()
        if state.queue_error:
            raise state.queue_error
        state.jobs.append((request, scratch_path, upload_job_id))
        return SimpleNamespace(job_id="arq-1")

    async def _in_process(_container, request, _path, _job_id):
        state.in_process.append(request)

    monkeypatch.setattr(documents_router.settings.storage, "temp_directory", tmp_path)
    monkeypatch.setattr(documents_router, "_ingest_in_background", _in_process)
    container.upload.client.override(
        providers.Object(SimpleNamespace(uploads=SimpleNamespace(upload=_upload)))
    )
    container.queue.pool.override(providers.Object(SimpleNamespace(enqueue_job=_enqueue)))
    yield state
    container.upload.client.reset_override()
    container.queue.pool.reset_override()


async def _post(client, name="policy.txt", content=b"hello"):
    return await client.post("/api/v1/documents", files={"file": (name, content, "text/plain")})


@pytest.mark.asyncio
async def test_the_upload_job_is_committed_before_a_worker_can_pick_it_up(client, world):
    response = await _post(client)

    assert response.status_code == 202, response.text
    assert world.open_transaction is False
    job = await client.get(f"/api/v1/upload-jobs/{world.jobs[0][2]}")
    assert job.json()["data"]["status"] == "QUEUED"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["..\\..\\evil.txt", "C:\\docs\\evil.txt", "../../evil.txt"])
async def test_a_client_path_never_decides_where_the_scratch_file_goes(client, world, tmp_path, name):
    response = await _post(client, name=name)

    assert response.status_code == 202, response.text
    assert response.json()["data"]["document_name"] == "evil.txt"
    assert world.jobs[0][0].file.parent == tmp_path
    assert "evil" not in world.jobs[0][0].file.name


@pytest.mark.asyncio
async def test_an_oversized_file_is_refused(client, world, container):
    await container.platform_settings.service().set("max_file_size", 4)
    assert (await _post(client)).status_code == 413
    assert world.jobs == []


@pytest.mark.asyncio
async def test_losing_the_queue_falls_back_to_in_process_ingestion(client, world):
    world.queue_error = RedisConnectionError("gone")

    assert (await _post(client)).status_code == 202
    assert [r.document_name for r in world.in_process] == ["policy.txt"]


@pytest.mark.asyncio
async def test_a_knowledge_source_document_cannot_be_reindexed_by_hand(client, container, monkeypatch):
    document = SimpleNamespace(tenant_id=documents_router.DEFAULT_TENANT_ID, is_current=True, source_id=uuid4())

    async def _get(_id):
        return document

    container.repositories.document.override(providers.Object(SimpleNamespace(get=_get)))
    try:
        response = await client.post(f"/api/v1/documents/{uuid4()}/reindex")
    finally:
        container.repositories.document.reset_override()

    assert response.status_code == 409
    assert "Sync the source" in response.json()["message"]
