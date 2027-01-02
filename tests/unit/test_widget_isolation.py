"""What a website visitor may reach: public documents only, and never a member's memories or conversations."""

from __future__ import annotations

import contextvars
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response

from packages.api.exception_handlers import http_exception_handler
from packages.api.routers import documents, widget
from packages.api.schemas.widget import WidgetChatRequestSchema
from packages.knowledge.vectorstores.providers.chroma import ChromaVectorStore
from packages.knowledge.vectorstores.schema import SearchFilter, SearchOptions
from packages.shared.access import set_can_read_restricted, set_user

ORIGIN = "https://shop.example.test"


def _setup(monkeypatch, *, limited: tuple[str, ...] = ()):
    agent = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), widget_enabled=True, is_active=True, widget_allowed_origins=[ORIGIN])
    seen: dict = {"limits": []}

    async def chat(request):
        seen["request"] = request
        seen["filter"] = SearchFilter(tenant_id=agent.tenant_id, model_profile_id=uuid4())
        return SimpleNamespace(pending_approval=None, response="Hi", conversation_id=uuid4(), citations=[])

    async def is_rate_limited(name, key, maximum, **_):
        seen["limits"].append((name, key, maximum))
        return name in limited

    container = MagicMock()
    session = AsyncMock(info={})
    session.in_transaction = lambda: True
    container.database.session.return_value = session
    container.repositories.agent().get_by_widget_public_id = AsyncMock(return_value=agent)
    container.repositories.conversation().get = AsyncMock(return_value=None)
    container.feature_flags.service().get_effective = AsyncMock(return_value=True)
    container.platform_settings.service().get = AsyncMock(
        side_effect=lambda key: 1000 if key == "widget_daily_message_limit" else "hybrid"
    )
    container.chat_service.chat_service().chat = chat
    bootstrap = AsyncMock(return_value=SimpleNamespace(id=uuid4(), session_id="s"))
    monkeypatch.setattr(widget, "ensure_default_conversation", bootstrap)
    monkeypatch.setattr(widget, "is_rate_limited", is_rate_limited)
    return agent, container, seen, bootstrap


async def _send(container, visitor_id, conversation_id=None):
    request = SimpleNamespace(headers={"origin": ORIGIN}, client=SimpleNamespace(host="203.0.113.7"))
    payload = WidgetChatRequestSchema(message="Hello", visitor_id=visitor_id, conversation_id=conversation_id)
    return await widget.chat("wgt_x", payload, request, Response(), container)


@pytest.mark.asyncio
async def test_a_visitor_searches_public_documents_only(monkeypatch):
    _, container, seen, _ = _setup(monkeypatch)
    # Even when the visitor is signed in to the app as an administrator in the same browser.
    set_can_read_restricted(True)
    set_user(str(uuid4()), ("tenant_admin",))

    await _send(container, uuid4())

    assert seen["filter"].public_only is True
    assert seen["filter"].include_restricted is False
    assert seen["filter"].user_id is None and seen["filter"].user_roles == ()


@pytest.mark.asyncio
async def test_a_members_id_sent_as_visitor_id_does_not_become_that_member(monkeypatch):
    agent, container, seen, bootstrap = _setup(monkeypatch)
    member = uuid4()
    container.repositories.conversation().get = AsyncMock(
        return_value=SimpleNamespace(id=uuid4(), tenant_id=agent.tenant_id, user_id=member, session_id="members-own")
    )

    await _send(container, member, conversation_id=uuid4())
    first = seen["request"].user_id
    await _send(container, member)

    assert first != member
    assert bootstrap.await_count == 2 and bootstrap.await_args_list[0].args[1] == first  # not the member's conversation
    assert seen["request"].user_id == first  # the same visitor keeps the same conversation


@pytest.mark.asyncio
async def test_limits_count_each_visitor_and_the_whole_widget(monkeypatch):
    agent, container, seen, _ = _setup(monkeypatch)
    await _send(container, uuid4())
    assert seen["limits"] == [("widget", "wgt_x:203.0.113.7", 20), ("widget-day", str(agent.id), 1000)]

    _, container, seen, _ = _setup(monkeypatch, limited=("widget-day",))
    with pytest.raises(HTTPException) as refused:
        await _send(container, uuid4())
    assert refused.value.status_code == 429
    # The visitor's browser only shows the reason when the reply carries the CORS header.
    reply = await http_exception_handler(MagicMock(), refused.value)
    assert reply.headers["access-control-allow-origin"] == ORIGIN
    assert b"limit for today" in reply.body
    assert "request" not in seen


def _chroma(readable, *, chunks: int = 40):
    """A store holding `chunks` chunks, one document each; Postgres says which documents may be read."""
    documents = [uuid4() for _ in range(chunks)]
    tenant = uuid4()
    metadatas = [{"tenant_id": str(tenant), "document_id": str(d)} for d in documents]
    ids = [str(uuid4()) for _ in documents]
    client = MagicMock()
    collection = client.get_or_create_collection.return_value
    collection.query.side_effect = lambda n_results, **_: {
        "ids": [ids[:n_results]],
        "metadatas": [metadatas[:n_results]],
        "distances": [[0.1] * min(n_results, chunks)],
        "documents": [["text"] * min(n_results, chunks)],
    }
    collection.get.return_value = {"ids": ids, "metadatas": metadatas, "documents": ["text"] * chunks}
    allowed = {documents[i] for i in readable}
    session = AsyncMock()
    session.scalars = AsyncMock(return_value=allowed)
    store = ChromaVectorStore(client, "c", session)
    return store, session, allowed, SearchFilter(tenant_id=tenant, model_profile_id=uuid4(), public_only=True)


@pytest.mark.asyncio
async def test_chroma_returns_only_documents_the_caller_may_read():
    store, session, allowed, filters = _chroma(readable=[3, 30])

    found = await store.similarity_search([0.1], filters=filters, options=SearchOptions(limit=2))

    assert {r.chunk.document_id for r in found} == allowed  # looked past the 2 nearest, which are not public
    assert {r.chunk.document_id for r in await store.list_chunks(filters=filters)} == allowed
    sql = str(session.scalars.await_args.args[0])
    assert "documents.visibility =" in sql and "documents.tenant_id =" in sql


@pytest.mark.asyncio
async def test_chroma_returns_nothing_when_nothing_may_be_read():
    store, _, _, filters = _chroma(readable=[])
    assert await store.similarity_search([0.1], filters=filters) == []
    assert await store.list_chunks(filters=filters) == []


def test_only_an_administrator_can_make_a_document_public():
    def check(cleared: bool, visibility: str | None) -> None:
        set_can_read_restricted(cleared)
        documents._require_admin_to_publish(visibility)

    contextvars.copy_context().run(check, True, "public")
    contextvars.copy_context().run(check, False, "tenant")
    contextvars.copy_context().run(check, False, None)
    with pytest.raises(HTTPException) as refused:
        contextvars.copy_context().run(check, False, "public")
    assert refused.value.status_code == 403
