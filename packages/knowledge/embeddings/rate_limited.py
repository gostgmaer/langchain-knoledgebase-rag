"""
Wraps a real LangChain Embeddings client so every outgoing call goes
through an EmbeddingRateLimiter first — see rate_limiter.py for why — and
has a time limit. The limit lives here because the Google client ignores its
own timeout option, so a stalled connection would hold up an answer or an
ingestion job for as long as it lasted.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict

from langchain_core.embeddings import Embeddings

from .rate_limiter import EmbeddingRateLimiter

# One question is embedded for the memory search and again for the document search.
_QUERY_CACHE_SIZE = 256


class RateLimitedEmbeddings(Embeddings):
    """Async-only proxy — this app never calls the sync embed methods."""

    def __init__(self, wrapped: Embeddings, limiter: EmbeddingRateLimiter, timeout: float) -> None:
        self._wrapped = wrapped
        self._limiter = limiter
        self._timeout = timeout
        self._queries: OrderedDict[str, list[float]] = OrderedDict()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError("Synchronous embedding is not used in this app — call aembed_documents.")

    def embed_query(self, text: str) -> list[float]:
        raise NotImplementedError("Synchronous embedding is not used in this app — call aembed_query.")

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        await self._limiter.acquire(EmbeddingRateLimiter.count_tokens(texts))
        return await asyncio.wait_for(self._wrapped.aembed_documents(texts), self._timeout)

    async def aembed_query(self, text: str) -> list[float]:
        if (cached := self._queries.get(text)) is not None:
            self._queries.move_to_end(text)
            return list(cached)

        await self._limiter.acquire(EmbeddingRateLimiter.count_tokens([text]))
        vector = await asyncio.wait_for(self._wrapped.aembed_query(text), self._timeout)

        self._queries[text] = list(vector)
        if len(self._queries) > _QUERY_CACHE_SIZE:
            self._queries.popitem(last=False)
        return vector
