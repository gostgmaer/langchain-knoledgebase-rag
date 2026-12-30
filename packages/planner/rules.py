from __future__ import annotations

import re

from langchain_core.messages import BaseMessage, HumanMessage

TOOL_KEYWORDS = (
    "weather",
    "temperature",
    "news",
    "calculator",
    "Google Search",
    "Web Search"
)

_MAX_SIMPLE_WORDS = 16
_QUESTION_START = re.compile(
    r"^(how|what|when|where|who|which|is|are|do|does|can|may)\b", re.IGNORECASE
)
# Anything that may join two questions, compare things, or point at something said earlier.
_NEEDS_ANALYSIS = re.compile(
    r"[,;:&/\n]|\?.*\S"
    r"|\b(and|or|but|versus|vs|compared?|comparison|differ\w*|between|both|each|also|then|than"
    r"|it|its|they|them|their|this|that|these|those|same|other|others|above|previous)\b",
    re.IGNORECASE,
)


def is_simple_question(messages: list[BaseMessage]) -> bool:
    """
    True for a short, single, standalone question that opens a conversation. Rewriting it or looking
    for sub-questions cannot help, and that AI call is the slowest step before an answer starts.
    Unsure (another language, a statement, a follow-up) means False: the question is analyzed.
    """
    human = [message for message in messages if isinstance(message, HumanMessage)]
    if len(human) != 1 or not isinstance(human[0].content, str):
        return False
    text = human[0].content.strip()
    return (
        len(text.split()) <= _MAX_SIMPLE_WORDS
        and _QUESTION_START.match(text) is not None
        and _NEEDS_ANALYSIS.search(text) is None
    )
