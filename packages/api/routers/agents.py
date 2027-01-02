# Router agents
from __future__ import annotations

import re
import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from packages.api.dependencies import (
    DEFAULT_TENANT_ID,
    DEFAULT_USER_ID,
    get_scoped_container,
    require_admin,
    require_permission,
    require_uuid_header,
)
from packages.api.permissions import Permission
from packages.api.responses import ApiResponse
from packages.api.schemas.agent import (
    AgentListResponseSchema,
    AgentResponseSchema,
    AgentWidgetRotateResponseSchema,
    CreateAgentRequestSchema,
    UpdateAgentRequestSchema,
)
from packages.conversation.bootstrap import DEFAULT_NAME
from packages.domain.enums.agent_status import AgentStatus
from packages.domain.models.agent import Agent
from packages.domain.models.model_profile import ModelProfile
from packages.infrastructure.ai.config import SAMPLING_FIELDS
from packages.infrastructure.container import ApplicationContainer

router = APIRouter(
    prefix="/agents",
    tags=["Agents"],
    dependencies=[Depends(require_admin())],
)


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "agent"


def _agent_response(agent: Agent, profile: ModelProfile | None) -> AgentResponseSchema:
    """The agent with the model settings its answers really use: its profile's, plus its own overrides."""
    response = AgentResponseSchema.model_validate(agent)
    sampling = agent.sampling
    response.sampling_overrides = list(sampling)
    response.is_default = agent.name.lower() == DEFAULT_NAME
    if profile is not None:
        response.llm_provider = str(profile.provider).lower()
        response.llm_model = profile.model
        response.temperature = float(sampling.get("temperature", profile.temperature))
        if "top_p" in sampling or profile.top_p is not None:
            response.top_p = float(sampling.get("top_p", profile.top_p))
        response.max_tokens = int(sampling.get("max_tokens", profile.max_tokens))
    return response


def _new_widget_public_id() -> str:
    # Not a secret — safe to sit in a customer's public page source (see agent.py's docstring on
    # the field). "wgt_" just makes it recognizable in logs, the same idea as API keys' prefix.
    return "wgt_" + secrets.token_urlsafe(16)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiResponse[AgentResponseSchema],
    dependencies=[Depends(require_admin()), Depends(require_permission(Permission.AGENTS_WRITE))],
    summary="Create an agent",
    description="Creates a new agent for the calling tenant, referencing an existing model profile.",
)
async def create_agent(
    payload: CreateAgentRequestSchema,
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)

    agents = container.repositories.agent()
    model_profiles = container.repositories.model_profile()

    existing = await agents.get_by_tenant_and_name(tenant_id, payload.name)
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"An agent named '{payload.name}' already exists for this tenant.",
        )

    model_profile = await model_profiles.get(payload.model_profile_id)
    if model_profile is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Model profile '{payload.model_profile_id}' does not exist.",
        )

    agent = Agent(
        tenant_id=tenant_id,
        name=payload.name,
        slug=_slugify(payload.name),
        description=payload.description,
        system_prompt=payload.system_prompt,
        llm_provider=str(model_profile.provider),
        llm_model=model_profile.model,
        model_profile_id=payload.model_profile_id,
        is_active=True,
        status=AgentStatus.ACTIVE,
    )
    for field in SAMPLING_FIELDS:
        agent.set_sampling(field, getattr(payload, field))

    created = await agents.create(agent)

    await container.audit().record(
        tenant_id=tenant_id,
        actor_id=require_uuid_header(request, "X-User-ID", default=DEFAULT_USER_ID),
        action="agent.created",
        resource_type="agent",
        resource_id=created.id,
        detail={"name": created.name, "model_profile_id": str(created.model_profile_id)},
    )

    return ApiResponse(
        message="Agent created.",
        data=_agent_response(created, model_profile),
    )


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[AgentListResponseSchema],
    dependencies=[Depends(require_permission(Permission.AGENTS_READ))],
    summary="List agents",
    description="Lists the calling tenant's agents, any status.",
)
async def list_agents(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)

    agents = container.repositories.agent()

    total = await agents.count_by_tenant(tenant_id)
    rows = await agents.list_by_tenant(tenant_id, limit=limit, offset=offset)
    model_profiles = container.repositories.model_profile()
    profiles = {pid: await model_profiles.get(pid) for pid in {a.model_profile_id for a in rows}}

    return ApiResponse(
        message="Agents retrieved.",
        data=AgentListResponseSchema(
            total=total,
            limit=limit,
            offset=offset,
            agents=[_agent_response(a, profiles.get(a.model_profile_id)) for a in rows],
        ),
    )


@router.get(
    "/{agent_id}",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[AgentResponseSchema],
    dependencies=[Depends(require_permission(Permission.AGENTS_READ))],
    summary="Fetch an agent",
    description="Fetches a single agent's configuration by ID.",
)
async def get_agent(
    agent_id: UUID,
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)

    agents = container.repositories.agent()
    agent = await agents.get(agent_id)

    if agent is None or agent.tenant_id != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found.",
        )

    return ApiResponse(
        message="Agent retrieved.",
        data=_agent_response(agent, await container.repositories.model_profile().get(agent.model_profile_id)),
    )


@router.patch(
    "/{agent_id}",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[AgentResponseSchema],
    dependencies=[Depends(require_admin()), Depends(require_permission(Permission.AGENTS_WRITE))],
    summary="Edit an agent",
    description="Partial update — only the fields sent are changed. Renaming re-derives the slug.",
)
async def update_agent(
    agent_id: UUID,
    payload: UpdateAgentRequestSchema,
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)

    agents = container.repositories.agent()
    agent = await agents.get(agent_id)

    if agent is None or agent.tenant_id != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found.",
        )

    updates = payload.model_dump(exclude_unset=True)

    if "name" in updates and updates["name"] != agent.name:
        existing = await agents.get_by_tenant_and_name(tenant_id, updates["name"])
        if existing is not None and existing.id != agent.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An agent named '{updates['name']}' already exists for this tenant.",
            )
        agent.slug = _slugify(updates["name"])

    # Both come from the model profile; a value sent here never had an effect.
    updates.pop("llm_provider", None)
    updates.pop("llm_model", None)
    if updates.get("model_profile_id", ...) is None:
        del updates["model_profile_id"]

    if updates.get("is_active") is False and agent.name.lower() == DEFAULT_NAME:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The default agent answers every chat that did not pick another one, so it cannot be deactivated.",
        )

    if "model_profile_id" in updates:
        model_profile = await container.repositories.model_profile().get(updates["model_profile_id"])
        if model_profile is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Model profile '{updates['model_profile_id']}' does not exist.",
            )

    if updates.get("widget_enabled") and not agent.widget_public_id:
        # First time the widget is turned on: mint its public id. Turning it off again leaves the
        # id in place (re-enabling doesn't silently change a customer's already-embedded snippet).
        agent.widget_public_id = _new_widget_public_id()

    for field, value in updates.items():
        if field in SAMPLING_FIELDS:
            agent.set_sampling(field, value)
        else:
            setattr(agent, field, value)

    updated = await agents.update(agent)

    await container.audit().record(
        tenant_id=tenant_id,
        actor_id=require_uuid_header(request, "X-User-ID", default=DEFAULT_USER_ID),
        action="agent.updated",
        resource_type="agent",
        resource_id=updated.id,
        detail={"name": updated.name, "fields": sorted(updates)},
    )

    return ApiResponse(
        message="Agent updated.",
        data=_agent_response(updated, await container.repositories.model_profile().get(updated.model_profile_id)),
    )


@router.post(
    "/{agent_id}/widget/rotate",
    status_code=status.HTTP_200_OK,
    response_model=ApiResponse[AgentWidgetRotateResponseSchema],
    dependencies=[Depends(require_admin()), Depends(require_permission(Permission.AGENTS_WRITE))],
    summary="Rotate the widget's public id",
    description=(
        "Mints a new widget_public_id and invalidates the old one immediately — any page still "
        "embedding the previous snippet stops working. Use after the id leaked somewhere it "
        "shouldn't have, or before reusing an agent for a different public site."
    ),
)
async def rotate_widget_id(
    agent_id: UUID,
    request: Request,
    container: ApplicationContainer = Depends(get_scoped_container, scope="function"),
):
    tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)

    agents = container.repositories.agent()
    agent = await agents.get(agent_id)

    if agent is None or agent.tenant_id != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found.")

    agent.widget_public_id = _new_widget_public_id()
    updated = await agents.update(agent)

    await container.audit().record(
        tenant_id=tenant_id,
        actor_id=require_uuid_header(request, "X-User-ID", default=DEFAULT_USER_ID),
        action="agent.widget_id_rotated",
        resource_type="agent",
        resource_id=updated.id,
        detail={"name": updated.name},
    )

    return ApiResponse(
        message="Widget id rotated — the previous embed snippet no longer works.",
        data=AgentWidgetRotateResponseSchema.model_validate(updated),
    )
