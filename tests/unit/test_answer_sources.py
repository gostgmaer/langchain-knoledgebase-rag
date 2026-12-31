"""Which answers list the retrieved documents as their sources."""

import pytest

from packages.application.services.chat_service import _answer_came_from_tools


@pytest.mark.parametrize(
    ("answer", "tools", "expected"),
    [
        ("The result is 22,569.", ["calculator"], True),
        ("It is 12 degrees in Paris.", ["get_weather"], True),
        ("With 27 days of leave [1], that makes 5.4 weeks.", ["calculator"], False),
        ("Leave is 27 days [1, 2] and pay is 100.", ["calculator"], False),
        ("Nothing was found.", ["search_knowledge_base"], False),
        ("Leave is 27 days.", [], False),
    ],
)
def test_documents_are_not_listed_for_an_answer_that_came_from_a_tool(answer, tools, expected):
    assert _answer_came_from_tools(answer, [{"name": name} for name in tools]) is expected
