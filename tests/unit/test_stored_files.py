"""Deleting a document also deletes the uploaded original, without touching a file that is still needed."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from arq import Retry

from packages.application.services.stored_files import delete_stored_file, has_stored_file
from packages.config.loader import settings
from packages.sdk.common.exceptions import ForbiddenException, NotFoundException, ServerException
from packages.worker.jobs import delete_stored_file_job

TENANT, USER = uuid4(), uuid4()


def _container(*, used_by=None, error=None):
    container = MagicMock()
    session = container.database.session_factory.return_value.return_value
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.scalar = AsyncMock(return_value=used_by)
    delete = container.upload.client.return_value.files.permanent_delete = AsyncMock(side_effect=error)
    return container, delete


def test_items_of_connected_sources_have_no_stored_file():
    assert has_stored_file("66f0c0ffee")
    assert not has_stored_file("ext:abc") and not has_stored_file(None) and not has_stored_file("")


@pytest.mark.asyncio
async def test_the_file_is_deleted_as_its_tenant():
    container, delete = _container()
    assert await delete_stored_file(container, "f1", TENANT, USER) is True
    delete.assert_awaited_once_with("f1", tenant_id=str(TENANT), user_id=str(USER))


@pytest.mark.asyncio
async def test_a_file_another_document_uses_is_kept():
    container, delete = _container(used_by=uuid4())
    assert await delete_stored_file(container, "f1", TENANT, USER) is False
    delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_already_gone_counts_as_deleted_and_a_refusal_does_not():
    assert await delete_stored_file(_container(error=NotFoundException("x"))[0], "f1", TENANT, USER) is True
    assert await delete_stored_file(_container(error=ForbiddenException("x"))[0], "f1", TENANT, USER) is False


@pytest.mark.asyncio
async def test_the_job_tries_again_while_the_upload_service_is_down_then_reports_it():
    ctx = {"container": _container(error=ServerException("down"))[0], "job_try": 1}
    with pytest.raises(Retry):
        await delete_stored_file_job(ctx, "f1", str(TENANT), str(USER))
    with pytest.raises(ServerException):
        await delete_stored_file_job({**ctx, "job_try": settings.queue.max_retries}, "f1", str(TENANT), None)
