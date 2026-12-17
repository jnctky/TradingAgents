"""Screening-verification helpers: list-prompt directive and strict fallback."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from tradingagents.agents.structured import (
    StructuredOutputError,
    _with_tool_directive,
    invoke_structured_or_freetext,
)


def test_list_prompt_gets_the_tool_directive_without_mutating_input():
    prompt = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "make a decision"},
    ]
    out = _with_tool_directive(prompt)

    assert "Structured output requirement" in out[-1]["content"]
    assert "Structured output requirement" not in prompt[-1]["content"]
    assert out is not prompt
    assert out[-1] is not prompt[-1]


def test_strict_structured_mode_does_not_spend_a_second_llm_call(monkeypatch):
    monkeypatch.setattr(
        "tradingagents.agents.structured._allow_fallback", lambda: False,
    )
    structured = MagicMock()
    structured.invoke.return_value = None
    plain = MagicMock()

    with pytest.raises(StructuredOutputError):
        invoke_structured_or_freetext(
            structured,
            plain,
            "prompt",
            render=lambda r: r.rating,
            agent_name="Trader",
        )

    plain.invoke.assert_not_called()
