"""Builds the Retrieval Log entry for one search, for single questions and for each part of a multi-part one."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import structlog

from packages.application.services.retrieval_log_service import (
    CandidateRecord,
    RetrievalLogService,
    RetrievalRecord,
)
from packages.knowledge.reranking.cross_encoder import CrossEncoderReranker
from packages.shared.access import current_retrieval_strategy


async def log_retrieval(
    retrieval_log: RetrievalLogService | None,
    reranker: CrossEncoderReranker,
    state: Mapping[str, Any],
    *,
    primary_query: str,
    query_count: int,
    candidates: list,
    reranked: list,
    top_k: int,
    config,
    search_ms: int,
    rerank_ms: int,
    total_ms: int,
):
    """Records this retrieval (ids and scores only). Returns its retrieval id, or None when logging is off."""
    if retrieval_log is None:
        return None

    context = structlog.contextvars.get_contextvars()
    by_rerank = {r.chunk.id: (rank, r.score) for rank, r in enumerate(reranked, start=1)}
    ordered = sorted(candidates, key=lambda r: r.score, reverse=True)

    record = RetrievalRecord(
        tenant_id=state["tenant_id"],
        user_id=state.get("user_id"),
        conversation_id=state.get("conversation_id"),
        model_profile_id=state.get("model_profile_id"),
        trace_id=context.get("trace_id"),
        request_id=context.get("request_id"),
        query=primary_query,
        sub_query_count=query_count,
        strategy=current_retrieval_strategy(),
        top_k=top_k,
        min_relevance_score=config.min_relevance_score if config.reranking_enabled else None,
        reranking_enabled=config.reranking_enabled,
        reranker_model=getattr(reranker, "_model_name", None) if config.reranking_enabled else None,
        search_latency_ms=search_ms,
        rerank_latency_ms=rerank_ms,
        latency_ms=total_ms,
        filters={"tenant_scoped": True},
        candidates=[
            CandidateRecord(
                chunk_id=r.chunk.id,
                document_id=r.chunk.document_id,
                chunk_index=r.chunk.chunk_index,
                retrieval_rank=position,
                retrieval_score=float(r.score),
                vector_score=r.vector_score,
                keyword_score=r.keyword_score,
                reranker_score=(
                    by_rerank[r.chunk.id][1] if config.reranking_enabled and r.chunk.id in by_rerank else None
                ),
                final_rank=by_rerank[r.chunk.id][0] if r.chunk.id in by_rerank else None,
                selected=r.chunk.id in by_rerank,
            )
            for position, r in enumerate(ordered, start=1)
        ],
    )
    await retrieval_log.record(record)
    return record.retrieval_id
