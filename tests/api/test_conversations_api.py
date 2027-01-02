"""A member's own chats and memories: the same list everywhere, really deleted, never somebody else's."""

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from packages.domain.enums.message_role import MessageRole
from packages.domain.models.conversation import Conversation
from packages.domain.models.memory import Memory
from packages.domain.models.message import Message
from packages.memory.schemas import MemoryType

pytestmark = pytest.mark.api


def _as(tenant=None, user=None):
    return {"X-Tenant-ID": str(tenant or uuid4()), "X-User-ID": str(user or uuid4())}


@pytest.fixture
def seed(client, container):
    """A chat with one question, and one memory learned from it."""

    async def _seed(headers, question="Where is my order?"):
        created = (await client.post("/api/v1/conversations", json={}, headers=headers)).json()["data"]
        async with container.database.session() as session:
            session.add(Message(conversation_id=created["id"], role=MessageRole.USER, content=question))
            session.add(
                Memory(
                    tenant_id=headers["X-Tenant-ID"], user_id=headers["X-User-ID"], conversation_id=created["id"],
                    type=MemoryType.FACT, content=f"Asked: {question}", importance=0.5, vector=[0.0] * 1536,
                )
            )
            await session.commit()
        return created["id"]

    return _seed


async def _rows_of_tenant(container, headers, model):
    async with container.database.session() as session:
        return await session.scalar(
            select(func.count()).select_from(model).where(model.tenant_id == headers["X-Tenant-ID"])
        )


@pytest.mark.asyncio
async def test_the_list_holds_only_my_own_chats_that_have_a_question(client, seed):
    me = _as()
    colleague = _as(tenant=me["X-Tenant-ID"])
    mine = await seed(me)
    await seed(colleague)
    await client.post("/api/v1/conversations", json={}, headers=me)  # opened, nothing asked

    data = (await client.get("/api/v1/conversations", headers=me)).json()["data"]
    assert (data["total"], [c["id"] for c in data["conversations"]]) == (1, [mine])
    assert data["conversations"][0]["title"] == "Where is my order?"
    assert data["conversations"][0]["updated_at"].endswith(("Z", "+00:00"))


@pytest.mark.asyncio
async def test_deleting_a_chat_removes_its_messages_memories_and_saved_state(client, container, seed):
    me = _as()
    chat = await seed(me)
    other_tenant = _as(user=me["X-User-ID"])

    assert (await client.delete(f"/api/v1/conversations/{chat}", headers=other_tenant)).status_code == 404
    response = await client.delete(f"/api/v1/conversations/{chat}", headers=me)
    assert response.status_code == 200, response.text

    assert await _rows_of_tenant(container, me, Conversation) == 0
    assert await _rows_of_tenant(container, me, Memory) == 0
    async with container.database.session() as session:
        assert await session.scalar(select(func.count()).where(Message.conversation_id == chat)) == 0
    assert (await client.delete(f"/api/v1/conversations/{chat}", headers=me)).status_code == 404


@pytest.mark.asyncio
async def test_looking_at_an_unknown_chat_creates_nothing(client, container):
    me = _as()
    response = await client.get(f"/api/v1/conversations/{uuid4()}/messages", headers=me)
    assert response.status_code == 200 and response.json()["data"]["messages"] == []
    assert await _rows_of_tenant(container, me, Conversation) == 0


@pytest.mark.asyncio
async def test_memories_are_listed_and_forgotten_by_their_owner_only(client, seed):
    me = _as()
    colleague = _as(tenant=me["X-Tenant-ID"])
    await seed(me, "First?")
    await seed(me, "Second?")
    await seed(colleague, "Private?")

    listed = (await client.get("/api/v1/memories", headers=me)).json()["data"]
    assert sorted(m["content"] for m in listed["memories"]) == ["Asked: First?", "Asked: Second?"]

    url = f"/api/v1/memories/{listed['memories'][0]['id']}"
    assert (await client.delete(url, headers=colleague)).status_code == 404
    assert (await client.delete(url, headers=me)).json()["data"]["deleted"] == 1
    assert (await client.delete("/api/v1/memories", headers=me)).json()["data"]["deleted"] == 1
    assert (await client.get("/api/v1/memories", headers=me)).json()["data"]["total"] == 0
    assert (await client.get("/api/v1/memories", headers=colleague)).json()["data"]["total"] == 1


@pytest.mark.asyncio
async def test_members_can_pick_active_agents_and_the_default_cannot_be_switched_off(client):
    me = _as()
    profile = (
        await client.post(
            "/api/v1/model-profiles",
            json={"name": f"p-{uuid4()}", "provider": "google", "model": f"m-{uuid4()}", "context_window": 1000},
        )
    ).json()["data"]
    body = {"name": "Sales", "system_prompt": "Sell.", "model_profile_id": profile["id"], "temperature": 1.1}
    sales = (await client.post("/api/v1/agents", json=body, headers=me)).json()["data"]
    assert (sales["llm_model"], sales["sampling_overrides"]) == (profile["model"], ["temperature"])

    agents = (await client.get("/api/v1/chat/agents", headers=me)).json()["data"]
    assert [(a["name"], a["is_default"]) for a in agents] == [("default", True), ("Sales", False)]

    off = {"is_active": False}
    assert (await client.patch(f"/api/v1/agents/{agents[0]['id']}", json=off, headers=me)).status_code == 409
    assert (await client.patch(f"/api/v1/agents/{sales['id']}", json=off, headers=me)).status_code == 200
    agents = (await client.get("/api/v1/chat/agents", headers=me)).json()["data"]
    assert [a["name"] for a in agents] == ["default"]
