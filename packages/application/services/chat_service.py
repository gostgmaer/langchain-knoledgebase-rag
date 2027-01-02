import re
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from packages.application.dto.chat import (
    ChatRequest,
    ChatResponse,
    CitationDTO,
    PendingApprovalDTO,
    PendingToolCallDTO,
)
from packages.application.dto.conversation import (
    ConversationResponse,
    CreateConversationRequest,
)
from packages.application.exceptions import ConflictError
from packages.application.services.conversation_service import (
    ConversationService,
)
from packages.application.services.message_service import (
    MessageService,
)
from packages.conversation.context import ConversationContextBuilder
from packages.domain.models.knowledge_source import KnowledgeSource
from packages.domain.models.message import Message
from packages.domain.models.message_citation import MessageCitation
from packages.graph.manager import GraphManager
from packages.infrastructure.repositories.unit_of_work import (
    UnitOfWork,
)
from packages.shared.logging import get_logger

logger = get_logger(__name__)

_GIVE_UP_RECOVERY_AFTER = timedelta(hours=1)


def _extract_turn_tool_activity(
    messages: list,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Collects the tool calls/results made during the current turn only,
    scanning `messages` (the graph's full, checkpoint-accumulated
    history — same list `_finalize_or_pause` reads `final_message`
    from) backward from the end until the most recent HumanMessage.

    A HumanMessage is what actually bounds "this turn" for both a
    fresh chat() call and a resume() call after a tool-approval
    interrupt — GraphToolNode (packages/graph/nodes/tool.py) always
    routes any tool call through interrupt() first, so a turn with
    real tool activity is never fully assembled in one invoke(): the
    AIMessage-with-tool_calls and its ToolMessage results only land in
    `messages` together once resume() completes it. Scanning from a
    HumanMessage boundary works correctly for that split just as well
    as for a single chat() call, without needing the new user
    message's own id threaded through separately.
    """
    tool_calls: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []

    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, ToolMessage):
            tool_results.append(
                {
                    "tool_call_id": message.tool_call_id,
                    "content": message.content if isinstance(message.content, str) else str(message.content),
                    "status": getattr(message, "status", None),
                }
            )
        elif isinstance(message, AIMessage) and message.tool_calls:
            tool_calls.extend(
                {"id": call.get("id"), "name": call.get("name"), "args": call.get("args")}
                for call in message.tool_calls
            )

    tool_calls.reverse()
    tool_results.reverse()
    return tool_calls, tool_results



_KNOWLEDGE_TOOLS = {"search_knowledge_base", "search_document"}


def _answer_came_from_tools(answer: str, tool_calls: list[dict[str, Any]]) -> bool:
    """
    Retrieval runs before the assistant decides to use a tool and always keeps its best match, so
    an answer from the calculator or the weather service would list an unrelated document as its
    source. The answer's own "[n]" markers show when it did use a document as well.
    """
    return (
        bool(tool_calls)
        and not any(call.get("name") in _KNOWLEDGE_TOOLS for call in tool_calls)
        and not re.search(r"\[\d+", answer)
    )


class ChatService:

    def __init__(
        self,
        uow: UnitOfWork,
        conversation_service: ConversationService,
        message_service: MessageService,
        graph: GraphManager,
        context: ConversationContextBuilder,
    ) -> None:

        self._uow = uow
        self._conversation_service = conversation_service
        self._message_service = message_service
        self._graph = graph
        self._context = context

    async def chat(
        self,
        request: ChatRequest,
    ) -> ChatResponse:
        processing_id: UUID | None = None
        try:
            conversation = await self._get_conversation(request)

            user_message = await self._save_user_message(
                conversation,
                request,
            )

            state = await self._build_state(conversation, stream=False)

            # Durable Execution (docs/mvpRAG.md v2.0): committed here,
            # not just flushed, so it durably survives a real process
            # crash during the graph.invoke() call below — a flush
            # alone lives only in this session's uncommitted
            # transaction, which a crashed connection simply discards,
            # leaving recover_stuck_conversations_job nothing to find.
            await self._mark_processing(conversation.id)
            await self._uow.commit()
            processing_id = conversation.id

            started = time.perf_counter()
            result = await self._graph.invoke(state)
            latency_ms = int((time.perf_counter() - started) * 1000)

            return await self._finalize_or_pause(conversation, user_message, result, latency_ms)

        except Exception:
            await self._uow.rollback()
            await self._abandon_turn(processing_id)
            raise

    async def resume(
        self,
        conversation_id: UUID,
        approved: bool,
    ) -> ChatResponse:
        """
        Resumes a conversation previously paused by the tool-approval
        gate (packages/graph/nodes/tool.py) — Phase 11 (Human in the
        Loop)'s approval workflow. No new user message is involved;
        this responds to a pending tool call from an earlier turn, not
        a fresh chat message. Deliberately non-streaming only, same as
        citations — the streaming path is a documented gap, not a
        silent omission.
        """

        processing_id: UUID | None = None
        try:
            conversation = await self._conversation_service.get(conversation_id)

            # Resuming a thread that isn't paused just replays its last state, which would be
            # saved as a second copy of the previous answer (a double-clicked "Approve").
            waiting = await self._graph.has_pending_interrupt(conversation_id)
            # The tool ran but the AI call after it failed: "Approve" again finishes that answer
            # instead of losing it, without running the tool twice.
            if not waiting and not (approved and await self._can_finish_after_tools(conversation_id)):
                raise ConflictError("This conversation has no tool call waiting for approval.")

            # Same reasoning as chat()'s own committed mark — durably
            # persisted before the potentially-crashing call, not just
            # flushed (docs/mvpRAG.md v2.0).
            await self._mark_processing(conversation_id)
            await self._uow.commit()
            processing_id = conversation_id

            started = time.perf_counter()
            if waiting:
                result = await self._graph.resume(conversation_id, {"approved": approved})
            else:
                result = await self._graph.recover(conversation_id)
            latency_ms = int((time.perf_counter() - started) * 1000)

            return await self._finalize_or_pause(conversation, None, result, latency_ms)

        except Exception:
            await self._uow.rollback()
            await self._abandon_turn(processing_id)
            raise

    async def recover(
        self,
        conversation_id: UUID,
    ) -> ChatResponse | None:
        """
        Continues a conversation whose invoke()/resume()/stream() call
        never returned — a real process crash, not a legitimate
        interrupt pause (which always clears PROCESSING via
        `_finalize_or_pause`'s own normal return; see
        `mark_processing`/`clear_processing`'s docstrings,
        packages/infrastructure/repositories/conversation.py, for why
        a *stuck* PROCESSING conversation can only mean a crash, never
        a legitimate pending-approval wait). Durable Execution,
        docs/mvpRAG.md v2.0 — only ever called by
        `recover_stuck_conversations_job` (packages/worker/jobs.py),
        never an HTTP route directly.

        Returns `None` if the underlying graph turn out to already be
        fully complete — confirmed live this happens for a narrow
        crash-timing edge case (a process dying in the brief window
        between `graph.invoke()` returning and this conversation's own
        `clear_processing()` commit landing): without this check,
        `GraphManager.recover()` doesn't error against an
        already-completed thread, it just re-returns the same final
        state, which would otherwise get persisted here as a second,
        duplicate assistant message.
        """

        try:
            conversation = await self._conversation_service.get(conversation_id)

            if not await self._graph.has_pending_work(conversation_id):
                await self._clear_processing(conversation_id)
                await self._uow.commit()
                return None

            started = time.perf_counter()
            result = await self._graph.recover(conversation_id)
            latency_ms = int((time.perf_counter() - started) * 1000)

            return await self._finalize_or_pause(conversation, None, result, latency_ms)

        except Exception:
            await self._uow.rollback()
            # Tried every few minutes: without an end, a turn that can never succeed would be
            # sent to the LLM forever.
            await self._abandon_turn(conversation_id, older_than=_GIVE_UP_RECOVERY_AFTER)
            raise

    async def _can_finish_after_tools(self, conversation_id: UUID) -> bool:
        entity = await self._uow.conversations.get(conversation_id)
        # Still marked: another request is writing this answer right now.
        if entity is None or entity.processing_started_at is not None:
            return False
        return await self._graph.stopped_after_tools(conversation_id)

    async def _abandon_turn(
        self,
        conversation_id: UUID | None,
        *,
        older_than: timedelta | None = None,
    ) -> None:
        """
        Clears PROCESSING after a turn failed with an ordinary error. The caller has been told, so
        the turn is over; left set, recover_stuck_conversations_job would mistake it for a crash
        and re-run it. `None` means the turn failed before it was marked. Never raises: this runs
        while the original error is being handled.
        """
        if conversation_id is None:
            return
        try:
            entity = await self._uow.conversations.get(conversation_id)
            started = entity.processing_started_at if entity is not None else None
            if started is None:
                return
            if older_than is not None and datetime.now(UTC).replace(tzinfo=None) - started < older_than:
                return
            await self._uow.conversations.clear_processing(entity)
            await self._uow.commit()
        except Exception:
            logger.exception("Could not clear a failed turn's marker", conversation_id=str(conversation_id))
            await self._uow.rollback()

    async def _mark_processing(
        self,
        conversation_id: UUID,
    ) -> None:
        entity = await self._uow.conversations.get(conversation_id)
        if entity is not None:
            await self._uow.conversations.mark_processing(entity)

    async def _clear_processing(
        self,
        conversation_id: UUID,
    ) -> None:
        entity = await self._uow.conversations.get(conversation_id)
        if entity is not None:
            await self._uow.conversations.clear_processing(entity)

    async def _finalize_or_pause(
        self,
        conversation: ConversationResponse,
        user_message: Message | None,
        result: dict,
        latency_ms: int,
    ) -> ChatResponse:
        """
        Shared tail for both chat() and resume(): a graph run either
        completed (a real assistant message to persist) or paused again
        on another tool-approval gate (nothing to persist yet — the
        checkpointer already holds everything, waiting for the next
        resume() call).
        """

        # Reaching this line at all means the invoke()/resume() call
        # itself returned — whether that's a completed turn or a
        # legitimate tool-approval pause below, neither is a crash, so
        # both clear back to ACTIVE uniformly (docs/mvpRAG.md v2.0).
        # Only a real process death mid-call skips this line entirely,
        # which is exactly the condition recover_stuck_conversations_job
        # looks for.
        await self._clear_processing(conversation.id)

        interrupts = result.get("__interrupt__")

        if interrupts:
            pending = interrupts[0].value
            return ChatResponse(
                conversation_id=conversation.id,
                user_message_id=user_message.id if user_message else None,
                pending_approval=PendingApprovalDTO(
                    tool_calls=[
                        PendingToolCallDTO(**call)
                        for call in pending.get("tool_calls", [])
                    ]
                ),
            )

        retrieval_id = result.get("retrieval_id")
        citations = await self._build_citations(
            [
                (citation.document_id, citation.chunk_id, citation.chunk_index, citation.score)
                for citation in result.get("citations") or []
            ]
        )

        final_message = result["messages"][-1]

        # A graph run can reach here with a syntactically successful but
        # genuinely empty final message (docs/BUGS.md item 57's F1 — a
        # provider or subgraph returning blank content with no exception
        # anywhere) — that must never be persisted/shown as a silent
        # "COMPLETED" success with nothing in it. Caught here, not at
        # each node, since this is the one place every path (single-
        # question LLMNode, multi-agent WriterNode, any future one)
        # converges before persistence.
        if not (final_message.content or "").strip():
            logger.warning(
                "Graph produced an empty assistant message; substituting a visible fallback",
                conversation_id=str(conversation.id),
            )
            final_message.content = (
                "I wasn't able to put together an answer to that from what I "
                "found. Could you try rephrasing the question?"
            )

        raw_response = {
            "response_metadata": getattr(final_message, "response_metadata", None) or {},
            "additional_kwargs": getattr(final_message, "additional_kwargs", None) or {},
            "usage_metadata": getattr(final_message, "usage_metadata", None) or {},
        }

        # result["usage"] is the graph-level accumulated total across
        # however many LLM calls this turn made (see merge_usage() in
        # packages/graph/state.py) — not final_message.usage_metadata,
        # which only ever reflects the *last* call and would undercount
        # a tool-calling turn's real token usage.
        usage = result.get("usage") or {}

        tool_calls, tool_results = _extract_turn_tool_activity(result["messages"])
        if _answer_came_from_tools(final_message.content, tool_calls):
            citations = []
            # Not counted as an answer from the documents either (Observability's citation coverage).
            retrieval_id = None

        assistant_message = await self._save_assistant_message(
            conversation,
            final_message.content,
            raw_response,
            usage=usage,
            latency_ms=latency_ms,
            tool_calls=tool_calls,
            tool_results=tool_results,
            answered_by=result.get("answered_by"),
        )

        await self._persist_answer_sources(assistant_message, citations, retrieval_id)

        await self._update_conversation(conversation)

        await self._uow.commit()

        return ChatResponse(
            conversation_id=conversation.id,
            user_message_id=user_message.id if user_message else None,
            assistant_message_id=assistant_message.id,
            response=final_message.content,
            model=(result.get("answered_by") or {}).get("model"),
            citations=citations,
        )

    async def stream(
        self,
        request: ChatRequest,
    ) -> AsyncIterator[dict]:
        """
        Same flow as chat(), but streams the assistant's response
        token-by-token as it's generated instead of waiting for the
        full response. The full text is still persisted as one
        assistant message once streaming completes.

        Yields `{"type": "token", "content": str}` for real content, a
        single terminal `{"type": "citations", "citations": [...]}`
        once the response is fully assembled (docs/mvpRAG.md v1.2 —
        previously a documented gap), then a single terminal
        `{"type": "interrupt", "tool_calls": [...]}` if the
        tool-approval gate paused the graph mid-stream instead — the
        caller (packages/api/routers/chat.py's `_sse_events`) must
        check for that type and skip persistence/the "done" event, the
        same way it already has to for a normal completion.
        """
        processing_id: UUID | None = None
        try:
            conversation = await self._get_conversation(request)

            await self._save_user_message(
                conversation,
                request,
            )

            chunks: list[str] = []
            raw_response: dict = {}
            pending_approval: dict = {}
            usage: dict = {}
            citations: list[dict[str, Any]] = []
            stream_meta: dict[str, Any] = {}

            # Built before the durable mark below, same ordering as chat()'s own
            # state = await self._build_state(...) before _mark_processing() —
            # a failure here (e.g. the conversation's agent no longer exists)
            # rolls back cleanly instead of leaving the conversation durably
            # committed as PROCESSING with no corresponding graph checkpoint for
            # recover_stuck_conversations_job to find (it would only ever
            # self-heal that by noticing no pending work and clearing it, not by
            # actually completing the turn).
            state = await self._build_state(conversation, stream=True)

            # Same reasoning as chat()/resume()'s own committed mark —
            # durably persisted before the potentially-crashing
            # streaming call, not just flushed (docs/mvpRAG.md v2.0).
            # A crash mid-stream leaves exactly the same kind of
            # recoverable checkpoint state as a crash mid-invoke().
            await self._mark_processing(conversation.id)
            await self._uow.commit()
            processing_id = conversation.id

            started = time.perf_counter()

            async for token in self._stream_runtime(
                state, raw_response, pending_approval, usage, citations, stream_meta
            ):
                chunks.append(token)
                yield {"type": "token", "content": token}

            latency_ms = int((time.perf_counter() - started) * 1000)

            # Reaching this line means the stream itself finished
            # without the process crashing — same "clear on any normal
            # return, not just success" reasoning as _finalize_or_pause.
            await self._clear_processing(conversation.id)

            if pending_approval:
                await self._uow.commit()
                yield {
                    "type": "interrupt",
                    "tool_calls": pending_approval.get("tool_calls", []),
                }
                return

            assistant_response = "".join(chunks)

            # Same guard as _finalize_or_pause's — and more easily hit here,
            # since a turn that routes into WriterNode (docs/BUGS.md item 57's
            # F1 path) never pushes stream tokens at all (only LLMNode does,
            # via get_stream_writer()), so `chunks` stays empty even on a
            # genuinely successful multi-agent synthesis.
            if not assistant_response.strip():
                logger.warning(
                    "Streamed turn produced no tokens; substituting a visible fallback",
                    conversation_id=str(conversation.id),
                )
                assistant_response = (
                    "I wasn't able to put together an answer to that from what "
                    "I found. Could you try rephrasing the question?"
                )
                yield {"type": "token", "content": assistant_response}

            assistant_message = await self._save_assistant_message(
                conversation,
                assistant_response,
                raw_response,
                usage=usage,
                latency_ms=latency_ms,
                answered_by=raw_response.pop("answered_by", None),
            )

            enriched = await self._build_citations(
                [
                    (UUID(c["document_id"]), UUID(c["chunk_id"]), c["chunk_index"], c["score"])
                    for c in citations
                ]
            )
            await self._persist_answer_sources(assistant_message, enriched, stream_meta.get("retrieval_id"))

            await self._update_conversation(conversation)

            await self._uow.commit()

            yield {
                "type": "citations",
                "citations": [
                    {**c.model_dump(mode="json")} for c in enriched
                ],
                "retrieval_id": stream_meta.get("retrieval_id"),
            }

        except Exception:
            await self._uow.rollback()
            await self._abandon_turn(processing_id)
            raise

    async def _get_conversation(
        self,
        request: ChatRequest,
    ) -> ConversationResponse:
        return await self._conversation_service.get_or_create(
            CreateConversationRequest(
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                agent_id=request.agent_id,
                session_id=request.session_id,
            )
        )

    async def _save_user_message(
        self,
        conversation: ConversationResponse,
        request: ChatRequest,
    ) -> Message:
        return await self._message_service.create_user_message(
            conversation_id=conversation.id,
            content=request.message,
        )

    async def _build_state(
        self,
        conversation: ConversationResponse,
        stream: bool,
    ) -> dict:

        agent = await self._uow.agents.get(conversation.agent_id)

        history = await self._context.build(
            conversation_id=conversation.id,
            system_prompt=agent.system_prompt,
        )

        return {
            "messages": history,
            "conversation_id": conversation.id,
            "thread_id": conversation.id,
            "tenant_id": conversation.tenant_id,
            "user_id": conversation.user_id,
            "model_profile_id": agent.model_profile_id,
            "system_prompt": agent.system_prompt,
            "sampling": agent.sampling,
            "retrieval_enabled": True,
            "tools_enabled": True,
            "stream": stream,
            "search_results": [],
            "context": None,
            "citations": [],
            "tool_calls": [],
            "tool_results": [],
            "memories": [],
            # None (not {}) is a deliberate reset signal merge_usage()
            # special-cases — see its own docstring in
            # packages/graph/state.py for why {} would be a no-op
            # merge against the prior turn's already-checkpointed
            # value instead of actually resetting it.
            "usage": None,
        }

    async def _stream_runtime(
        self,
        state: dict,
        raw_response: dict,
        pending_approval: dict,
        usage: dict,
        citations: list[dict[str, Any]],
        stream_meta: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """
        Runs the real LangGraph pipeline (planner, retrieval, tools,
        memory extraction) for this conversation, yielding each token
        chunk pushed by LLMNode's stream writer as it arrives, instead
        of waiting for the full graph run to finish. `state` is built by
        the caller (stream()), before the durable PROCESSING commit — see
        stream()'s own comment for why. `raw_response` is
        mutated in place with the one "metadata" event LLMNode emits
        after the token loop ends — stream_mode="custom" never
        surfaces the final graph state directly, so this is the only
        way the raw provider response reaches the caller once
        streaming completes. `pending_approval` is mutated the same
        way if the tool-approval gate (packages/graph/nodes/tool.py)
        paused the graph instead — see GraphManager.stream()'s own
        "interrupt" event. `usage` is mutated the same way from the
        "usage" event (Token Usage/Cost Tracking) — same reasoning,
        it's otherwise unreachable once the stream ends. `citations`
        the same way again, from the "citations" event (docs/mvpRAG.md
        v1.2 — previously a documented gap: streaming never surfaced
        retrieval citations at all).
        """

        async for event in self._graph.stream(state):
            if not isinstance(event, dict):
                continue
            if event.get("type") == "token":
                yield event["content"]
            elif event.get("type") == "metadata":
                raw_response["response_metadata"] = event.get("response_metadata", {})
                raw_response["additional_kwargs"] = event.get("additional_kwargs", {})
                raw_response["answered_by"] = {"provider": event.get("provider"), "model": event.get("model")}
            elif event.get("type") == "usage":
                usage.update(event.get("usage") or {})
            elif event.get("type") == "citations":
                if stream_meta is not None:
                    stream_meta["retrieval_id"] = event.get("retrieval_id")
                citations.extend(
                    {
                        "document_id": str(citation.document_id),
                        "chunk_id": str(citation.chunk_id),
                        "chunk_index": citation.chunk_index,
                        "score": citation.score,
                    }
                    for citation in event.get("citations") or []
                )
            elif event.get("type") == "interrupt":
                pending_approval["tool_calls"] = event.get("value", {}).get(
                    "tool_calls", []
                )

    async def _build_citations(
        self,
        raw: list[tuple[UUID, UUID, int, float]],
    ) -> list[CitationDTO]:
        """
        Turns retrieved (document, chunk, index, score) tuples into customer-facing citations:
        a "[n]" label plus the document's name and where in it the chunk sits. Tenant scoping
        is inherited from the chunks, which retrieval already filtered by tenant.
        """
        citations: list[CitationDTO] = []
        seen: set[UUID] = set()
        for document_id, chunk_id, chunk_index, score in raw:
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            document = await self._uow.documents.get(document_id)
            chunk = await self._uow.document_chunks.get(chunk_id)
            external = document is not None and document.source_id is not None
            source = await self._uow.session.get(KnowledgeSource, document.source_id) if external else None
            citations.append(
                CitationDTO(
                    document_id=document_id,
                    chunk_id=chunk_id,
                    chunk_index=chunk_index,
                    score=score,
                    label=f"[{len(citations) + 1}]",
                    document_name=document.file_name if document else None,
                    page_number=chunk.page_number if chunk else None,
                    section=chunk.section if chunk else None,
                    source_type=(document.source_type or "upload") if document else None,
                    source_name=source.name if source else None,
                    url=document.canonical_url if external else None,
                    updated_at=document.external_updated_at if external else None,
                )
            )
        return citations

    async def _persist_answer_sources(
        self,
        message: Message,
        citations: list[CitationDTO],
        retrieval_id: Any,
    ) -> None:
        """
        Links the saved answer to what produced it: the retrieval id on the message, and one
        MessageCitation row per source chunk. This is what lets an administrator go from an
        answer back to its retrieval, chunks, documents and versions.
        """
        if retrieval_id:
            message.retrieval_id = UUID(str(retrieval_id))
        for rank, citation in enumerate(citations, start=1):
            self._uow.session.add(
                MessageCitation(
                    message_id=message.id,
                    document_id=citation.document_id,
                    chunk_id=citation.chunk_id,
                    document_name=citation.document_name,
                    page_number=citation.page_number,
                    section=citation.section,
                    source_type=citation.source_type,
                    source_name=citation.source_name,
                    canonical_url=citation.url,
                    external_updated_at=citation.updated_at,
                    rank=rank,
                    score=max(-99.0, min(99.0, float(citation.score))),
                )
            )
        await self._uow.flush()

    async def _save_assistant_message(
        self,
        conversation: ConversationResponse,
        response: str,
        raw_response: dict | None = None,
        usage: dict | None = None,
        latency_ms: int | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        tool_results: list[dict[str, Any]] | None = None,
        answered_by: dict[str, str] | None = None,
    ) -> Message:
        provider, model = (answered_by or {}).get("provider"), (answered_by or {}).get("model")

        return await self._message_service.create_assistant_message(
            conversation_id=conversation.id,
            content=response,
            provider=provider,
            model=model,
            raw_response=raw_response,
            usage=usage,
            latency_ms=latency_ms,
            tool_calls=tool_calls,
            tool_results=tool_results,
        )

    async def _update_conversation(
        self,
        conversation: ConversationResponse,
    ) -> None:
        await self._conversation_service.touch(
            conversation.id,
        )
