# Permanent deletion of one conversation
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.application.exceptions import ConflictError
from packages.domain.models.conversation import Conversation
from packages.domain.models.memory import Memory
from packages.domain.models.retrieval_log import RetrievalLog, RetrievalResultLog

# A turn marked longer ago than this belongs to a crashed process, not to an answer being written.
_ANSWERING_FOR = timedelta(minutes=5)


async def erase_conversation(
    session: AsyncSession,
    checkpointer: BaseCheckpointSaver,
    conversation_id: UUID,
) -> None:
    """
    Deletes the conversation and everything derived from it: messages with their citations, feedback and
    raw AI responses (database cascade), the graph's saved state, retrieval logs, and the memories learned
    from it. The caller commits.

    Raises ConflictError while an answer is being written: saving that answer would fail halfway.
    """
    # Locked first: memories are extracted in the background after an answer, and inserting one needs this
    # row. It waits here and then fails, instead of leaving a memory of a deleted chat behind.
    row = (
        await session.execute(
            select(Conversation.processing_started_at).where(Conversation.id == conversation_id).with_for_update()
        )
    ).one_or_none()
    if row is None:
        return
    started = row.processing_started_at
    if started is not None and datetime.now(UTC).replace(tzinfo=None) - started < _ANSWERING_FOR:
        raise ConflictError("The assistant is still answering in this chat. Try again when it has finished.")

    # Before the rows: if a later step fails, the chat still works without this state, and can be deleted again.
    await checkpointer.adelete_thread(str(conversation_id))

    await session.execute(delete(Memory).where(Memory.conversation_id == conversation_id))
    logs = select(RetrievalLog.id).where(RetrievalLog.conversation_id == conversation_id)
    await session.execute(delete(RetrievalResultLog).where(RetrievalResultLog.retrieval_id.in_(logs)))
    await session.execute(delete(RetrievalLog).where(RetrievalLog.conversation_id == conversation_id))
    await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
