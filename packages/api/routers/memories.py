# Router memories
"""
What the assistant remembers about the person asking, and the means to make it forget. Always the caller's
own memories: an administrator has no route here to read or delete somebody else's.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from packages.api.dependencies import (
    DEFAULT_TENANT_ID,
    DEFAULT_USER_ID,
    get_scoped_container,
    require_uuid_header,
)
from packages.api.responses import ApiResponse
from packages.api.schemas.memory import MemoriesDeletedSchema, MemoryListResponseSchema, MemoryResponseSchema
from packages.infrastructure.container import ApplicationContainer

router = APIRouter(prefix="/memories", tags=["Memories"])


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[MemoryListResponseSchema],
    summary="List what the assistant remembers about me",
    description="The caller's own long-term memories, most recently updated first.",
)
async def list_memories(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)
    user_id = require_uuid_header(request, "X-User-ID", default=DEFAULT_USER_ID)

    total, rows = await container.repositories.memory().list_by_user(
        tenant_id, user_id, limit=limit, offset=offset
    )

    return ApiResponse(
        message="Memories retrieved.",
        data=MemoryListResponseSchema(
            total=total,
            limit=limit,
            offset=offset,
            memories=[MemoryResponseSchema.model_validate(row) for row in rows],
        ),
    )


async def _forget(
    request: Request, container: ApplicationContainer, memory_id: UUID | None
) -> int:
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)
    user_id = require_uuid_header(request, "X-User-ID", default=DEFAULT_USER_ID)
    deleted = await container.repositories.memory().delete_for_user(tenant_id, user_id, memory_id)
    if deleted:
        await container.audit().record(
            tenant_id=tenant_id,
            actor_id=user_id,
            action="memory.deleted",
            resource_type="memory",
            resource_id=memory_id,
            detail={"count": deleted},
        )
    return deleted


@router.delete(
    "",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[MemoriesDeletedSchema],
    summary="Forget everything about me",
    description="Deletes all of the caller's memories for good. Their chats stay.",
)
async def delete_all_memories(
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    deleted = await _forget(request, container, None)
    return ApiResponse(message="Memories deleted.", data=MemoriesDeletedSchema(deleted=deleted))


@router.delete(
    "/{memory_id}",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[MemoriesDeletedSchema],
    summary="Forget one thing about me",
    description="Deletes one of the caller's memories for good.",
)
async def delete_memory(
    memory_id: UUID,
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    deleted = await _forget(request, container, memory_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found.")
    return ApiResponse(message="Memory deleted.", data=MemoriesDeletedSchema(deleted=deleted))
