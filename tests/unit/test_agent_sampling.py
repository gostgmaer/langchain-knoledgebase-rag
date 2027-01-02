"""An agent's own temperature/top_p/max_tokens: used only when somebody set them on the agent."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.api.routers.agents import _agent_response
from packages.application.services.model_profile_service import ModelProfileService
from packages.domain.models.agent import Agent
from packages.infrastructure.ai.config import get_default_llm_config


def _agent(**fields):
    return Agent(
        id=uuid4(), tenant_id=uuid4(), model_profile_id=uuid4(), name="Shop", slug="shop", system_prompt="x",
        llm_provider="google", llm_model="typed-by-hand", temperature=0.2, top_p=0.95, max_tokens=4096,
        is_active=True, status="ACTIVE", widget_enabled=False, widget_allowed_origins=[], metadata_={}, **fields,
    )


def test_old_column_values_count_only_once_they_are_set_on_purpose():
    agent = _agent()
    assert agent.sampling == {}
    agent.set_sampling("temperature", 0.9)
    agent.set_sampling("max_tokens", 500)
    assert agent.sampling == {"temperature": 0.9, "max_tokens": 500}
    agent.set_sampling("temperature", None)
    assert agent.sampling == {"max_tokens": 500}


@pytest.mark.asyncio
async def test_the_model_call_gets_the_profile_with_the_agents_values_on_top():
    profile = get_default_llm_config()
    service = ModelProfileService.__new__(ModelProfileService)
    service.resolve_llm_config = AsyncMock(return_value=profile)
    assert await service.resolve_for_agent(uuid4(), {}) is profile
    changed = await service.resolve_for_agent(uuid4(), {"temperature": 1.5})
    assert changed.temperature == 1.5
    assert (changed.model, changed.max_tokens) == (profile.model, profile.max_tokens)
    service.resolve_llm_config.return_value = None  # no usable profile: the platform's default model
    assert (await service.resolve_for_agent(uuid4(), {"max_tokens": 7})).max_tokens == 7


def test_the_api_shows_the_model_and_values_that_really_answer():
    agent = _agent()
    agent.set_sampling("top_p", 0.5)
    profile = SimpleNamespace(provider="GROQ", model="llama", temperature=0.7, top_p=None, max_tokens=1000)
    shown = _agent_response(agent, profile)
    assert (shown.llm_provider, shown.llm_model) == ("groq", "llama")
    assert (shown.temperature, shown.top_p, shown.max_tokens) == (0.7, 0.5, 1000)
    assert shown.sampling_overrides == ["top_p"] and shown.is_default is False
