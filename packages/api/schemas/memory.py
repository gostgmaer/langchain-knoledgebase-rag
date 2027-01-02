# Schema memory
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class MemoryResponseSchema(BaseModel):
    """One thing the assistant remembers about the caller."""

    model_config = ConfigDict(
        from_attributes=True,
    )

    id: UUID
    type: str
    content: str
    conversation_id: UUID | None
    created_at: datetime
    updated_at: datetime


class MemoryListResponseSchema(BaseModel):
    """A page of the caller's memories, newest first."""

    total: int
    limit: int
    offset: int
    memories: list[MemoryResponseSchema]


class MemoriesDeletedSchema(BaseModel):
    deleted: int
