"""A custom tool that may do something (POST) is not sent twice when the first attempt may have worked."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from packages.connectors.http import ResilientHttpClient
from packages.tools import webhook


def _tool(method: str) -> SimpleNamespace:
    return SimpleNamespace(
        name="Orders", slug="orders", description="Creates an order.", timeout_seconds=5, retry_count=3,
        configuration={"url": "https://shop.example.test/orders", "method": method},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "attempts"), [("POST", 1), ("GET", 4)])
async def test_only_a_get_is_repeated_after_a_timeout(monkeypatch, method, attempts):
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("slow")

    async def no_sleep(_seconds):
        return None

    def build(**kwargs):
        kwargs["allow_private"] = True
        return ResilientHttpClient(transport=httpx.MockTransport(handler), sleep=no_sleep, **kwargs)

    monkeypatch.setattr(webhook, "ResilientHttpClient", build)
    answer = await webhook.make_webhook_tool(_tool(method)).ainvoke({"input": "one lamp"})

    assert len(calls) == attempts
    assert ("do not call it again" in answer) is (method == "POST")
