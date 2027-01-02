"""Removal of a deleted document's original file from the Upload Service."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from packages.domain.models.document import Document
from packages.infrastructure.container import ApplicationContainer
from packages.sdk.common.exceptions import (
    BadRequestException,
    ForbiddenException,
    NotFoundException,
    UnauthorizedException,
)
from packages.shared.logging import get_logger

logger = get_logger(__name__)

# Items of a connected source get an id of this form; their original stays in that source.
EXTERNAL_PREFIX = "ext:"


def has_stored_file(file_id: str | None) -> bool:
    return bool(file_id) and not file_id.startswith(EXTERNAL_PREFIX)


async def delete_stored_file(container: ApplicationContainer, file_id: str, tenant_id: UUID, user_id: UUID | None) -> bool:
    """
    Deletes the file for good, unless a document still uses it. True when no copy is left. Raises on
    errors that may pass (network, 5xx), so a queued caller can try again; the rest are logged.
    """
    async with container.database.session_factory()() as session:
        if await session.scalar(select(Document.id).where(Document.file_id == file_id).limit(1)):
            logger.info("Stored file kept: another document uses it", file_id=file_id)
            return False

    try:
        await container.upload.client().files.permanent_delete(
            file_id, tenant_id=str(tenant_id), user_id=str(user_id) if user_id else None
        )
    except NotFoundException:
        logger.info("Stored file was already gone", file_id=file_id)
    except (BadRequestException, ForbiddenException, UnauthorizedException) as exc:
        logger.error("The Upload Service refused to delete a stored file", file_id=file_id, error=str(exc))
        return False
    return True


async def delete_stored_file_in_process(container: ApplicationContainer, file_id: str, tenant_id: UUID, user_id: UUID | None) -> None:
    """Fallback without a job queue: one attempt, after the response."""
    try:
        await delete_stored_file(container, file_id, tenant_id, user_id)
    except Exception:
        logger.exception("Could not delete a stored file", file_id=file_id)
