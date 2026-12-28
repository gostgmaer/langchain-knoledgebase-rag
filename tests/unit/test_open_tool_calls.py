"""A tool call the user never approved must not make the rest of the conversation unanswerable."""

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from packages.shared.messages import close_open_tool_calls


def _call(*ids):
    return AIMessage("", tool_calls=[{"id": i, "name": "calculator", "args": {}} for i in ids])


def test_an_ignored_call_gets_a_result_directly_after_it():
    messages = [HumanMessage("2+2?"), _call("a"), HumanMessage("never mind")]

    closed = close_open_tool_calls(messages)

    assert [type(m) for m in closed] == [HumanMessage, AIMessage, ToolMessage, HumanMessage]
    assert closed[2].tool_call_id == "a"
    assert len(messages) == 3  # the graph's own state is not touched


def test_only_the_unanswered_call_of_several_is_closed():
    closed = close_open_tool_calls([_call("a", "b"), ToolMessage("4", tool_call_id="a"), HumanMessage("ok")])

    assert [getattr(m, "tool_call_id", None) for m in closed] == [None, "a", "b", None]


def test_a_complete_history_is_unchanged():
    messages = [HumanMessage("q"), _call("a"), ToolMessage("4", tool_call_id="a"), AIMessage("4")]

    assert close_open_tool_calls(messages) == messages
