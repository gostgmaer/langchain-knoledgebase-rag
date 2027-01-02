# Router conversations
from __future__ import annotations

from datetime import UTC
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select

from packages.api.dependencies import (
    DEFAULT_TENANT_ID,
    DEFAULT_USER_ID,
    conversation_visible_to,
    get_scoped_container,
    require_uuid_header,
)
from packages.api.responses import ApiResponse
from packages.api.schemas.conversation import (
    ConversationCreateSchema,
    ConversationHistoryResponseSchema,
    ConversationListItemSchema,
    ConversationListResponseSchema,
    ConversationResponseSchema,
    MessageResponseSchema,
    MessageSourceSchema,
)
from packages.application.exceptions import ConflictError
from packages.application.services.conversation_erasure import erase_conversation
from packages.conversation.bootstrap import (
    ensure_default_agent,
    ensure_default_model_profile,
)
from packages.domain.enums.conversation_status import ConversationStatus
from packages.domain.models.conversation import Conversation
from packages.domain.models.document import Document
from packages.domain.models.document_chunk import DocumentChunk
from packages.domain.models.message_citation import MessageCitation
from packages.infrastructure.container import ApplicationContainer

router = APIRouter(
    prefix="/conversations",
    tags=["Conversations"],
)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiResponse[ConversationResponseSchema],
    summary="Start a new conversation",
    description=(
        "Creates a conversation for the calling tenant/user against a "
        "default agent, auto-provisioning that default agent (and the "
        "default model profile it references) on first use."
    ),
)
async def create_conversation(
    payload: ConversationCreateSchema,
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)
    user_id = require_uuid_header(request, "X-User-ID", default=DEFAULT_USER_ID)

    model_profiles = container.repositories.model_profile()
    agents = container.repositories.agent()
    conversations = container.repositories.conversation()

    profile = await ensure_default_model_profile(model_profiles)
    agent = await ensure_default_agent(tenant_id, profile.id, agents)

    conversation = Conversation(
        tenant_id=tenant_id,
        agent_id=agent.id,
        user_id=user_id,
        session_id=str(uuid4()),
        title=payload.title,
        status=ConversationStatus.ACTIVE,
    )

    created = await conversations.create(conversation)

    return ApiResponse(
        message="Conversation created.",
        data=ConversationResponseSchema.model_validate(created),
    )


# Titles this app writes itself; the first question says more.
_PLACEHOLDER_TITLES = frozenset({"New conversation", "Default conversation"})


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[ConversationListResponseSchema],
    summary="List my conversations",
    description=(
        "The caller's own conversations, most recent first, whichever device they were started on. "
        "An administrator gets their own too, not everybody's."
    ),
)
async def list_conversations(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)
    user_id = require_uuid_header(request, "X-User-ID", default=DEFAULT_USER_ID)

    total, rows = await container.repositories.conversation().list_by_user(
        tenant_id, user_id, limit=limit, offset=offset
    )

    return ApiResponse(
        message="Conversations retrieved.",
        data=ConversationListResponseSchema(
            total=total,
            limit=limit,
            offset=offset,
            conversations=[
                ConversationListItemSchema(
                    id=row.id,
                    agent_id=row.agent_id,
                    title=row.title if row.title and row.title not in _PLACEHOLDER_TITLES else row.first_question,
                    # Stored as UTC without saying so; a browser would read it as local time.
                    updated_at=row.updated_at.replace(tzinfo=UTC),
                )
                for row in rows
            ],
        ),
    )


@router.delete(
    "/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[None],
    summary="Delete a conversation for good",
    description=(
        "Removes the conversation, its messages, feedback and citations, the assistant's working state, its "
        "retrieval logs and every memory learned from it. Cannot be undone. Owner or administrator only."
    ),
)
async def delete_conversation(
    conversation_id: UUID,
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)
    user_id = require_uuid_header(request, "X-User-ID", default=DEFAULT_USER_ID)

    conversation = await container.repositories.conversation().get(conversation_id)
    if conversation is None or not conversation_visible_to(
        conversation, tenant_id, getattr(request.state, "current_user", None)
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")

    try:
        await erase_conversation(
            container.database.session(), container.graph.checkpointer(), conversation_id
        )
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    await container.audit().record(
        tenant_id=tenant_id,
        actor_id=user_id,
        action="conversation.deleted",
        resource_type="conversation",
        resource_id=conversation_id,
        detail={"own": conversation.user_id == user_id},
    )

    return ApiResponse(message="Conversation deleted.")


@router.get(
    "/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[ConversationResponseSchema],
    summary="Fetch a conversation",
    description="Fetches a single conversation's metadata by ID.",
)
async def get_conversation(
    conversation_id: UUID,
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)

    conversations = container.repositories.conversation()

    conversation = await conversations.get(conversation_id)

    if conversation is None or not conversation_visible_to(
        conversation, tenant_id, getattr(request.state, "current_user", None)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )

    return ApiResponse(
        message="Conversation retrieved.",
        data=ConversationResponseSchema.model_validate(conversation),
    )


async def _with_sources(container: ApplicationContainer, history) -> list[MessageResponseSchema]:
    """Messages plus the customer-visible sources (label, document, page, section) of each answer."""
    ids = [m.id for m in history]
    by_message: dict[UUID, list[MessageSourceSchema]] = {}

    if ids:
        rows = (
            await container.database.session().execute(
                select(
                    MessageCitation.message_id,
                    MessageCitation.rank,
                    func.coalesce(MessageCitation.document_name, Document.file_name),
                    func.coalesce(MessageCitation.page_number, DocumentChunk.page_number),
                    func.coalesce(MessageCitation.section, DocumentChunk.section),
                    MessageCitation.source_type,
                    MessageCitation.source_name,
                    MessageCitation.canonical_url,
                    MessageCitation.external_updated_at,
                )
                .join(Document, Document.id == MessageCitation.document_id, isouter=True)
                .join(DocumentChunk, DocumentChunk.id == MessageCitation.chunk_id, isouter=True)
                .where(MessageCitation.message_id.in_(ids))
                .order_by(MessageCitation.rank)
            )
        ).all()
        for message_id, rank, name, page, section, source_type, source_name, url, updated in rows:
            by_message.setdefault(message_id, []).append(
                MessageSourceSchema(
                    label=f"[{rank}]", document_name=name, page_number=page, section=section,
                    source_type=source_type, source_name=source_name, url=url, updated_at=updated,
                )
            )

    out = []
    for message in history:
        schema = MessageResponseSchema.model_validate(message)
        schema.sources = by_message.get(message.id, [])
        out.append(schema)
    return out


@router.get(
    "/{conversation_id}/messages",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[ConversationHistoryResponseSchema],
    summary="Fetch a conversation's message history",
    description=(
        "Closes Session Management's Conversation History gap — messages "
        "were always persisted, but had no HTTP-reachable read path until "
        "this route. Returns a page of messages oldest-first, matching the "
        "order they're fed into the LLM as context.\n\n"
        "A conversation_id that doesn't exist yet answers with an empty history "
        "rather than 404, since a client generates this ID itself and may ask "
        "before ever sending a first message. Nothing is created by asking."
    ),
)
async def get_conversation_history(
    conversation_id: UUID,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)

    conversations = container.repositories.conversation()
    messages = container.repositories.message()

    conversation = await conversations.get(conversation_id)

    # An existing conversation that belongs to another tenant still 404s —
    # distinguishing "doesn't exist" from "exists but isn't yours" would
    # leak whether a given conversation_id is real to a caller who doesn't
    # own it.
    if conversation is not None and not conversation_visible_to(
        conversation, tenant_id, getattr(request.state, "current_user", None)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )

    total = await messages.count_by_conversation(conversation_id)

    history = await messages.list_by_conversation(
        conversation_id,
        limit=limit,
        offset=offset,
    )

    return ApiResponse(
        message="Conversation history retrieved.",
        data=ConversationHistoryResponseSchema(
            conversation_id=conversation_id,
            total=total,
            limit=limit,
            offset=offset,
            messages=await _with_sources(container, history),
        ),
    )
