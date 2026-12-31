"""
What a conversation looks like after a turn fails, with the real ChatService and Postgres and a
scripted graph: an ordinary error ends the turn, only a crash leaves it for the recovery job.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from dependency_injector import providers
from langchain_core.messages import AIMessage

from packages.application.dto.chat import ChatRequest
from packages.application.exceptions import ConflictError
from packages.conversation.bootstrap import ensure_default_agent, ensure_default_model_profile
from packages.domain.enums.conversation_status import ConversationStatus
from packages.domain.models.conversation import Conversation
from packages.infrastructure.repositories.agent import AgentRepository
from packages.infrastructure.repositories.conversation import ConversationRepository
from packages.infrastructure.repositories.model_profile import ModelProfileRepository
from packages.worker import jobs

pytestmark = pytest.mark.integration


class _Graph:
    def __init__(self) -> None:
        self.failing: set = set()
        self.recovered: list = []
        self.pending_interrupt = False
        self.after_tools = False

    async def invoke(self, state):
        raise RuntimeError("provider down")

    async def stream(self, state):
        yield {"type": "token", "content": "Hel"}
        raise RuntimeError("provider down")

    async def has_pending_work(self, _conversation_id):
        return True

    async def has_pending_interrupt(self, _conversation_id):
        return self.pending_interrupt

    async def stopped_after_tools(self, _conversation_id):
        return self.after_tools

    async def recover(self, conversation_id):
        self.recovered.append(conversation_id)
        if conversation_id in self.failing:
            raise RuntimeError("still down")
        return {"messages": [AIMessage("recovered answer")]}


@pytest.fixture
def graph(container):
    fake = _Graph()
    container.graph.manager.override(providers.Object(fake))
    yield fake
    container.graph.manager.reset_override()


@pytest.fixture
def make(db_session):
    async def _make(*, stuck_for: timedelta | None = None) -> Conversation:
        tenant_id = uuid4()
        profile = await ensure_default_model_profile(ModelProfileRepository(db_session))
        agent = await ensure_default_agent(tenant_id, profile.id, AgentRepository(db_session))
        conversation = Conversation(tenant_id=tenant_id, agent_id=agent.id, user_id=uuid4(), session_id=str(uuid4()))
        if stuck_for is not None:
            conversation.status = ConversationStatus.PROCESSING
            conversation.processing_started_at = datetime.now(UTC).replace(tzinfo=None) - stuck_for
        await ConversationRepository(db_session).create(conversation)
        await db_session.commit()
        return conversation

    return _make


async def _status(db_session, conversation_id):
    conversation = await ConversationRepository(db_session).get(conversation_id)
    await db_session.refresh(conversation)
    return conversation.status


def _chat_request(conversation: Conversation) -> ChatRequest:
    return ChatRequest(
        tenant_id=conversation.tenant_id, user_id=conversation.user_id, agent_id=conversation.agent_id,
        session_id=conversation.session_id, conversation_id=conversation.id, message="hi", stream=False,
    )


@pytest.mark.asyncio
async def test_a_failed_turn_is_over_and_not_left_for_the_recovery_job(container, db_session, graph, make):
    conversation = await make()
    conversation_id, request = conversation.id, _chat_request(conversation)

    with pytest.raises(RuntimeError):
        await container.chat_service.chat_service().chat(request)

    assert await _status(db_session, conversation_id) == ConversationStatus.ACTIVE


@pytest.mark.asyncio
async def test_a_failed_stream_is_over_too(container, db_session, graph, make):
    conversation = await make()
    conversation_id, request = conversation.id, _chat_request(conversation)

    with pytest.raises(RuntimeError):
        async for _event in container.chat_service.chat_service().stream(request):
            pass

    assert await _status(db_session, conversation_id) == ConversationStatus.ACTIVE


@pytest.mark.asyncio
async def test_resuming_a_conversation_that_is_not_waiting_is_a_conflict(container, db_session, graph, make):
    conversation_id = (await make()).id

    with pytest.raises(ConflictError):
        await container.chat_service.chat_service().resume(conversation_id, True)


@pytest.mark.asyncio
async def test_approving_again_finishes_an_answer_that_failed_after_the_tool_ran(container, db_session, graph, make):
    conversation_id = (await make()).id
    graph.after_tools = True

    with pytest.raises(ConflictError):  # too late to refuse: the tool has run
        await container.chat_service.chat_service().resume(conversation_id, False)

    response = await container.chat_service.chat_service().resume(conversation_id, True)

    assert response.response == "recovered answer"
    assert graph.recovered == [conversation_id]
    assert await _status(db_session, conversation_id) == ConversationStatus.ACTIVE


@pytest.mark.asyncio
async def test_a_second_click_while_the_answer_is_being_written_is_a_conflict(container, db_session, graph, make):
    conversation_id = (await make(stuck_for=timedelta(seconds=5))).id
    graph.after_tools = True

    with pytest.raises(ConflictError):
        await container.chat_service.chat_service().resume(conversation_id, True)
    assert graph.recovered == []


@pytest.mark.asyncio
async def test_recovery_continues_past_failures_and_gives_up_after_an_hour(
    container, db_session, graph, make, monkeypatch
):
    recent = (await make(stuck_for=timedelta(minutes=50))).id
    hopeless = (await make(stuck_for=timedelta(hours=2))).id
    fine = (await make(stuck_for=timedelta(minutes=10))).id
    graph.failing = {recent, hopeless}

    async def _checkpointer():
        return SimpleNamespace(conn=SimpleNamespace(close=lambda: None))

    monkeypatch.setattr(jobs, "create_postgres_checkpointer", _checkpointer)

    result = await jobs.recover_stuck_conversations_job({"container": container})

    assert set(graph.recovered) >= {recent, hopeless, fine}
    assert result["failed"] == 2
    assert result["recovered"] == 1
    assert await _status(db_session, recent) == ConversationStatus.PROCESSING  # tried again next time
    assert await _status(db_session, hopeless) == ConversationStatus.ACTIVE
    assert await _status(db_session, fine) == ConversationStatus.ACTIVE
