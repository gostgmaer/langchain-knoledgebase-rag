"""
packages/graph/nodes/retrieve.py
"""

from __future__ import annotations

import asyncio
import time

from packages.application.services.retrieval_log_service import RetrievalLogService
from packages.application.services.retrieval_settings_service import (
    RetrievalSettingsService,
    platform_defaults,
)
from packages.graph.retrieval_logging import log_retrieval
from packages.graph.state import GraphState
from packages.knowledge.manager import KnowledgeManager
from packages.knowledge.reranking.cross_encoder import (
    CrossEncoderReranker,
    apply_relevance_floor,
)
from packages.knowledge.schemas import Citation
from packages.knowledge.schemas import SearchResult as FlatSearchResult
from packages.knowledge.vectorstores.schema import SearchFilter, SearchOptions
from packages.shared.access import retrieval_filters

# Candidate pool fetched per sub-query, before merge + rerank narrows
# down to settings.rag.max_results.
CANDIDATE_LIMIT = 10


class RetrieveNode:
    """
    Retrieves relevant knowledge for the current user query.

    Responsibilities:
    - Search the knowledge base using the planner's rewritten/expanded
      queries (falling back to the raw last message if the planner
      didn't run or found no query to rewrite)
    - Merge and dedupe multi-query results by chunk id
    - Rerank the merged candidates via a cross-encoder
    - Update graph state with context, flat search results, and
      citations

    This node does not build prompts or invoke the LLM.
    """

    def __init__(
        self,
        knowledge_manager: KnowledgeManager,
        reranker: CrossEncoderReranker,
        retrieval_log: RetrievalLogService | None = None,
        retrieval_settings: RetrievalSettingsService | None = None,
    ) -> None:
        self._knowledge = knowledge_manager
        self._reranker = reranker
        self._retrieval_log = retrieval_log
        self._retrieval_settings = retrieval_settings

    async def __call__(
        self,
        state: GraphState,
    ) -> GraphState:

        started = time.perf_counter()
        primary_query = state.get("rewritten_query") or state["messages"][-1].content
        queries = [primary_query, *state.get("expanded_queries", [])]

        config = (
            await self._retrieval_settings.get_effective(state["tenant_id"])
            if self._retrieval_settings is not None
            else platform_defaults()
        )

        filters = SearchFilter(
            tenant_id=state["tenant_id"],
            model_profile_id=state["model_profile_id"],
            **retrieval_filters(),
        )

        # Independent sub-queries, fetched concurrently rather than
        # awaited one at a time — none depends on another's result,
        # only the merge below does (Advanced LangGraph's "Parallel
        # Execution", docs/mvpRAG.md v2.0).
        per_query_results = await asyncio.gather(
            *(
                self._knowledge.search(
                    query=query,
                    filters=filters,
                    options=SearchOptions(limit=CANDIDATE_LIMIT),
                )
                for query in queries
            )
        )

        search_done = time.perf_counter()
        merged: dict[object, object] = {}

        for results in per_query_results:
            for result in results:
                existing = merged.get(result.chunk.id)
                if existing is None or result.score > existing.score:
                    merged[result.chunk.id] = result

        candidates = list(merged.values())

        top_k = config.max_results

        rerank_started = time.perf_counter()
        if config.reranking_enabled:
            reranked = await self._reranker.rerank(
                primary_query,
                candidates,
                top_k=top_k,
            )
            reranked = apply_relevance_floor(reranked, config.min_relevance_score)
        else:
            # Reranking switched off for this workspace: keep the search ranking. The relevance
            # floor is defined on reranker scores, so it does not apply here.
            reranked = sorted(candidates, key=lambda r: r.score, reverse=True)[:top_k]
        rerank_done = time.perf_counter()

        retrieval_id = await log_retrieval(
            self._retrieval_log,
            self._reranker,
            state,
            primary_query=primary_query,
            query_count=len(queries),
            candidates=candidates,
            reranked=reranked,
            top_k=top_k,
            config=config,
            search_ms=int((search_done - started) * 1000),
            rerank_ms=int((rerank_done - rerank_started) * 1000),
            total_ms=int((time.perf_counter() - started) * 1000),
        )
        state["retrieval_id"] = retrieval_id

        state["context"] = [result.chunk.content for result in reranked]

        state["search_results"] = [
            FlatSearchResult(
                document_id=result.chunk.document_id,
                chunk_id=result.chunk.id,
                chunk_index=result.chunk.chunk_index,
                content=result.chunk.content,
                score=result.score,
            )
            for result in reranked
        ]

        state["citations"] = [
            Citation(
                document_id=result.chunk.document_id,
                chunk_id=result.chunk.id,
                chunk_index=result.chunk.chunk_index,
                score=result.score,
            )
            for result in reranked
        ]

        return state
