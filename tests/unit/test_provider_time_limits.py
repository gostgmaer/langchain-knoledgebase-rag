"""A provider that accepts the connection and never answers must not hold up a request forever."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.config.loader import settings
from packages.infrastructure.ai.providers.anthropic import AnthropicProvider
from packages.infrastructure.ai.providers.google import GoogleProvider
from packages.infrastructure.ai.providers.groq import GroqProvider
from packages.infrastructure.ai.providers.openai import OpenAIProvider
from packages.knowledge.embeddings.rate_limited import RateLimitedEmbeddings


async def _never(_):
    await asyncio.sleep(60)


@pytest.mark.asyncio
async def test_embedding_calls_give_up_after_the_timeout():
    stalled = SimpleNamespace(aembed_query=_never, aembed_documents=_never)
    embeddings = RateLimitedEmbeddings(wrapped=stalled, limiter=AsyncMock(), timeout=0.01)

    with pytest.raises(TimeoutError):
        await embeddings.aembed_query("question")
    with pytest.raises(TimeoutError):
        await embeddings.aembed_documents(["chunk"])


@pytest.mark.parametrize(
    ("provider", "key", "field"),
    [
        (GoogleProvider, "google_api_key", "timeout"),
        (OpenAIProvider, "openai_api_key", "request_timeout"),
        (AnthropicProvider, "anthropic_api_key", "default_request_timeout"),
        (GroqProvider, "groq_api_key", "request_timeout"),
    ],
)
def test_every_chat_provider_gets_the_configured_timeout(provider, key, field, monkeypatch):
    monkeypatch.setattr(settings.ai, key, "key")
    monkeypatch.setattr(settings.ai, "request_timeout_seconds", 12.0)
    config = SimpleNamespace(model="some-model", temperature=0.2, max_tokens=100, top_p=0.9, top_k=5)

    assert getattr(provider(config).model, field) == 12.0
