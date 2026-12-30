"""Work an answer does not have to wait for, or pay for, twice."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from packages.graph.nodes.extract_memory import ExtractMemoryNode
from packages.knowledge.embeddings.rate_limited import RateLimitedEmbeddings
from packages.knowledge.embeddings.rate_limiter import EmbeddingRateLimiter
from packages.planner import planner as planner_module
from packages.planner.planner import GraphPlanner
from packages.planner.rules import is_simple_question


@pytest.mark.parametrize("text", [
    "How long is the X90 warranty?",
    "What is error code E47?",
    "How many days a week can I work remotely?",
])
def test_a_short_standalone_question_is_simple(text):
    assert is_simple_question([HumanMessage(text)])


@pytest.mark.parametrize("text", [
    "How long is the X90 warranty and how much parental leave do I get?",
    "What is the difference in warranty for X90 or X80?",
    "How long is the warranty? How do I claim?",
    "How long does it last?",
    "Compare the leave policies",
    "Hola",
    "\u0935\u093e\u0930\u0902\u091f\u0940 \u0915\u093f\u0924\u0928\u0940 \u0939\u0948?",
    "What " + "very " * 20 + "long question?",
])
def test_anything_else_is_analyzed(text):
    assert not is_simple_question([HumanMessage(text)])


def test_a_follow_up_is_analyzed():
    history = [HumanMessage("How long is the X90 warranty?"), AIMessage("7 years"), HumanMessage("What about routers?")]
    assert not is_simple_question(history)


class _Analyzer:
    def __init__(self, delay: float = 0) -> None:
        self.calls, self.delay = 0, delay

    async def analyze(self, _messages):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return SimpleNamespace(rewritten_query="r", expanded_queries=[], is_multi_part=False, sub_questions=[])


@pytest.mark.asyncio
async def test_the_planner_skips_the_ai_call_for_a_simple_question():
    analyzer = _Analyzer()
    result = await GraphPlanner(analyzer)({"messages": [HumanMessage("How long is the X90 warranty?")]})

    assert analyzer.calls == 0
    assert result["is_multi_part"] is False
    # Cleared, not left out: the graph would keep the previous question's value.
    assert result["rewritten_query"] is None
    assert result["expanded_queries"] == []


@pytest.mark.asyncio
async def test_a_stalled_analysis_does_not_hold_up_the_answer(monkeypatch):
    monkeypatch.setattr(planner_module, "ANALYSIS_TIMEOUT_SECONDS", 0.05)
    result = await asyncio.wait_for(GraphPlanner(_Analyzer(delay=30))({"messages": [HumanMessage("Compare a, b")]}), 2)

    assert result["is_multi_part"] is False
    # Cleared, not left out: the graph would keep the previous question's value.
    assert result["rewritten_query"] is None
    assert result["expanded_queries"] == []


@pytest.mark.asyncio
async def test_the_same_question_is_embedded_once():
    class _Client:
        calls = 0

        async def aembed_query(self, text):
            self.calls += 1
            return [float(len(text))]

    client = _Client()
    embeddings = RateLimitedEmbeddings(client, EmbeddingRateLimiter(100, 10_000), timeout=5)
    first = await embeddings.aembed_query("warranty")
    first.append(9.0)  # a caller changing its copy must not change the next one's

    assert await embeddings.aembed_query("warranty") == [8.0]
    assert client.calls == 1
    await embeddings.aembed_query("returns")
    assert client.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("questions", "summaries"), [(1, 0), (2, 0), (3, 1), (4, 0), (6, 1), (10, 1)])
async def test_facts_are_saved_every_time_but_the_summary_every_third_question(questions, summaries):
    calls = {"extract": 0, "summarize": 0}

    class _Memory:
        async def extract(self, **_):
            calls["extract"] += 1

        async def summarize(self, **_):
            calls["summarize"] += 1

    messages = [m for _ in range(questions) for m in (HumanMessage("q"), AIMessage("a"))]
    await ExtractMemoryNode(_Memory())(
        {"conversation_id": uuid4(), "tenant_id": uuid4(), "user_id": uuid4(), "messages": messages}
    )

    assert calls == {"extract": 1, "summarize": summaries}
