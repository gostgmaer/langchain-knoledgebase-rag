"""
packages/graph/nodes/extract_memory.py
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage, HumanMessage

from packages.graph.state import GraphState
from packages.memory.manager import MemoryManager

SUMMARIZE_EVERY = 3
# The history handed to this node holds at most 20 messages, so from here on the count stops growing.
_FULL_HISTORY_QUESTIONS = 10


def _summary_due(messages: list[BaseMessage]) -> bool:
    """Every third question; each summary is an extra AI call that rewrites the previous one."""
    questions = sum(isinstance(message, HumanMessage) for message in messages)
    return questions >= _FULL_HISTORY_QUESTIONS or (questions > 0 and questions % SUMMARIZE_EVERY == 0)


class ExtractMemoryNode:
    """
    Extracts long-term memories from the completed conversation.
    """

    def __init__(
        self,
        memory_manager: MemoryManager,
    ) -> None:
        self._memory = memory_manager

    async def __call__(
        self,
        state: GraphState,
    ) -> GraphState:

        await self._memory.extract(
            conversation_id=state["conversation_id"],
            tenant_id=state["tenant_id"],
            user_id=state["user_id"],
            messages=state["messages"],
        )

        if _summary_due(state["messages"]):
            await self._memory.summarize(
                conversation_id=state["conversation_id"],
                tenant_id=state["tenant_id"],
                user_id=state["user_id"],
                messages=state["messages"],
            )

        return state