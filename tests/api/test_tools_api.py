"""Real HTTP requests against the real FastAPI app (see tests/api/test_feature_flags_api.py's
module docstring for the shared `client` fixture's guarantees)."""

from uuid import uuid4

import pytest

pytestmark = pytest.mark.api


def _payload(**overrides):
    body = {
        "name": f"api-test-tool-{uuid4()}",
        "category": "UTILITY",
        "provider": "internal",
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_create_then_list_then_get_tool(client):
    created = (await client.post("/api/v1/tool-definitions", json=_payload())).json()["data"]

    listed = (await client.get("/api/v1/tool-definitions")).json()["data"]
    assert any(t["id"] == created["id"] for t in listed["tools"])

    fetched = await client.get(f"/api/v1/tool-definitions/{created['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["data"]["id"] == created["id"]


@pytest.mark.asyncio
async def test_create_duplicate_name_returns_409(client):
    payload = _payload()
    first = await client.post("/api/v1/tool-definitions", json=payload)
    assert first.status_code == 201

    second = await client.post("/api/v1/tool-definitions", json=payload)
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_create_rejects_invalid_category(client):
    response = await client.post("/api/v1/tool-definitions", json=_payload(category="NOT_REAL"))
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_get_nonexistent_tool_returns_404(client):
    response = await client.get(f"/api/v1/tool-definitions/{uuid4()}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_tool_can_be_switched_off_edited_and_deleted(client):
    created = (await client.post("/api/v1/tool-definitions", json=_payload(description="old"))).json()["data"]
    url = f"/api/v1/tool-definitions/{created['id']}"

    off = (await client.patch(url, json={"is_active": False})).json()["data"]
    assert (off["is_active"], off["status"], off["description"]) == (False, "DISABLED", "old")

    on = (await client.patch(url, json={"is_active": True, "description": None, "provider": None})).json()["data"]
    assert (on["is_active"], on["status"], on["description"], on["provider"]) == (True, "ACTIVE", None, "internal")

    assert (await client.patch(url, json={"name": "renamed"})).status_code == 422

    assert (await client.delete(url)).status_code == 200
    assert (await client.get(url)).status_code == 404


@pytest.mark.asyncio
async def test_another_tenants_tool_cannot_be_changed_or_deleted(client):
    created = (await client.post("/api/v1/tool-definitions", json=_payload())).json()["data"]
    url, other = f"/api/v1/tool-definitions/{created['id']}", {"X-Tenant-ID": str(uuid4())}

    assert (await client.patch(url, json={"is_active": False}, headers=other)).status_code == 404
    assert (await client.delete(url, headers=other)).status_code == 404
    assert (await client.get(url)).json()["data"]["is_active"] is True


@pytest.mark.asyncio
async def test_header_values_are_never_returned(client):
    configuration = {"url": "https://example.com/hook", "headers": {"X-Api-Key": "s3cret"}}
    response = await client.post("/api/v1/tool-definitions", json=_payload(category="CUSTOM", configuration=configuration))
    assert response.status_code == 201, response.text
    url = f"/api/v1/tool-definitions/{response.json()['data']['id']}"
    fetched = await client.get(url)
    assert fetched.json()["data"]["configuration"]["headers"] == {"X-Api-Key": "********"}
    assert "s3cret" not in response.text + fetched.text

    unknown = {**configuration, "headers": {"Other": "********"}}
    assert (await client.patch(url, json={"configuration": unknown})).status_code == 400
