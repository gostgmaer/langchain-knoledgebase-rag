"""Health alerts: each problem is reported once, nothing private is in them, and a lost message is sent again."""

from __future__ import annotations

import json
import os
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from packages.application.services import health_alerts
from packages.application.services.health_alerts import backup_problem, send_health_alerts
from packages.config.loader import settings

HOOK = "https://hooks.example.test/secret"
HEALTH = "http://api.example.test/health"


class _Redis:
    def __init__(self):
        self.keys = set()

    async def set(self, key, _value, nx, ex):
        if key in self.keys:
            return None
        self.keys.add(key)
        return True

    async def delete(self, *keys):
        self.keys -= set(keys)


@pytest.fixture
def world(monkeypatch):
    config = settings.observability
    monkeypatch.setattr(config, "alert_webhook_url", HOOK)
    monkeypatch.setattr(config, "alert_api_health_url", HEALTH)
    monkeypatch.setattr(config, "alert_backup_dir", None)
    state = {"health": httpx.Response(200, json={"data": {"status": "healthy"}}), "hook": 200, "sent": []}
    monkeypatch.setattr(health_alerts, "_failures", AsyncMock(return_value={}))

    def handle(request):
        if str(request.url) == HOOK:
            if state["hook"] == 200:
                state["sent"].append(json.loads(request.content)["text"])
            return httpx.Response(state["hook"])
        return state["health"]

    state["client"] = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    return state


@pytest.mark.asyncio
async def test_nothing_is_sent_while_all_is_well_or_without_an_address(world, monkeypatch):
    assert await send_health_alerts(None, _Redis(), world["client"]) == []
    world["health"] = httpx.Response(503)
    monkeypatch.setattr(settings.observability, "alert_webhook_url", None)
    assert await send_health_alerts(None, _Redis(), world["client"]) == []
    assert world["sent"] == []


@pytest.mark.asyncio
async def test_a_lasting_problem_is_reported_once(world):
    world["health"] = httpx.Response(200, json={"data": {"status": "degraded", "database": "healthy", "redis": "unhealthy"}})
    redis = _Redis()
    assert await send_health_alerts(None, redis, world["client"]) == ["api"]
    assert await send_health_alerts(None, redis, world["client"]) == []
    assert len(world["sent"]) == 1 and "Redis unhealthy" in world["sent"][0]


@pytest.mark.asyncio
async def test_an_alert_that_was_not_delivered_is_sent_at_the_next_run(world):
    world["health"], world["hook"] = httpx.Response(503), 500
    redis = _Redis()
    assert await send_health_alerts(None, redis, world["client"]) == []
    world["hook"] = 200
    assert await send_health_alerts(None, redis, world["client"]) == ["api"]


@pytest.mark.asyncio
async def test_a_database_that_cannot_be_read_is_reported(world, monkeypatch):
    monkeypatch.setattr(health_alerts, "_failures", AsyncMock(side_effect=OSError("password=hunter2")))
    assert await send_health_alerts(MagicMock(), _Redis(), world["client"]) == ["database"]
    assert "hunter2" not in world["sent"][0]


def test_a_missing_old_or_empty_backup_is_a_problem(tmp_path):
    assert "no database backup" in backup_problem(tmp_path, 36)
    (tmp_path / "empty.dump").touch()
    assert "no database backup" in backup_problem(tmp_path, 36)
    dump = tmp_path / "db.dump"
    dump.write_bytes(b"x")
    assert backup_problem(tmp_path, 36) is None
    old = time.time() - 50 * 3600
    os.utime(dump, (old, old))
    assert "50 hours" in backup_problem(tmp_path, 36)
