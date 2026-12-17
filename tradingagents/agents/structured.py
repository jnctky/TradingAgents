"""Shared helpers for invoking an agent with structured output and a graceful fallback.

The Portfolio Manager, Trader, and Research Manager all follow the same
canonical pattern:

1. At agent creation, wrap the LLM with ``with_structured_output(Schema)``
   so the model returns a typed Pydantic instance. If the provider does
   not support structured output (rare; mostly older Ollama models), the
   wrap is skipped and the agent uses free-text generation instead.
2. At invocation, run the structured call and render the result back to
   markdown. If the structured call itself fails for any reason
   (malformed JSON from a weak model, transient provider issue), fall
   back to a plain ``llm.invoke`` so the pipeline never blocks.

Centralising the pattern here keeps the agent factories small and ensures
all three agents log the same warnings when fallback fires.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import BaseModel

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class StructuredOutputError(RuntimeError):
    """Structured output failed and the caller disabled the extra LLM fallback."""


def _allow_fallback() -> bool:
    """Read the run's fallback switch without making the helper config-global."""
    try:
        from tradingagents.dataflows.config import get_config

        return bool(get_config().get("structured_fallback", True))
    except Exception:  # noqa: BLE001 - standalone helpers/tests default to safe behavior
        return True

# Schema-only structured output binds exactly one tool (the schema itself), so a
# model that reaches for a search tool emits an unknown tool call and the whole
# structured attempt is discarded for a free-text retry. Agents on this path
# state the constraint explicitly rather than relying on the binding alone
# (#1130).
NO_EXTERNAL_TOOLS = (
    "Use only the evidence provided in this prompt. Do not call external tools "
    "or search the web; if something is missing, say so explicitly."
)

# Providers that cannot force a tool call (MiniMax M-series restrict
# ``tool_choice`` to {"none", "auto"}; local test 2026-10-21: with the schema
# bound as a tool but no instruction, M3 answered in plain text and the
# structured parse got nothing). The directive makes the model invoke the
# bound tool. Appended to the structured attempt only — the free-text
# fallback keeps the original prompt untouched.
_TOOL_CALL_DIRECTIVE = (
    "\n\n## Structured output requirement (mandatory)\n"
    "Deliver your result by invoking the function tool bound to this request, "
    "with every required field filled in. Do not answer in plain text: for "
    "this step the tool call itself is the only accepted output."
)


def _with_tool_directive(prompt: Any) -> Any:
    """Append the tool-call directive to string or message-list prompts."""
    if isinstance(prompt, str):
        return prompt + _TOOL_CALL_DIRECTIVE
    if isinstance(prompt, list) and prompt:
        # Trader prompts are message lists. Without this branch the schema
        # binding was never told to invoke its tool, causing an avoidable
        # structured miss and a second free-text LLM call.
        copied = list(prompt)
        last = copied[-1]
        if isinstance(last, dict):
            message = dict(last)
            content = message.get("content")
            if isinstance(content, str):
                message["content"] = content + _TOOL_CALL_DIRECTIVE
            copied[-1] = message
        elif isinstance(last, str):
            copied[-1] = last + _TOOL_CALL_DIRECTIVE
        else:
            content = getattr(last, "content", None)
            if isinstance(content, str):
                try:
                    copied[-1] = last.model_copy(update={"content": content + _TOOL_CALL_DIRECTIVE})
                except Exception:  # noqa: BLE001 - unsupported message object; leave it
                    pass
        return copied
    return prompt


def bind_structured(llm: Any, schema: type[T], agent_name: str) -> Any | None:
    """Return ``llm.with_structured_output(schema)`` or ``None`` if unsupported.

    Logs a warning when the binding fails so the user understands the agent
    will use free-text generation for every call instead of one-shot fallback.
    """
    try:
        return llm.with_structured_output(schema)
    except (NotImplementedError, AttributeError) as exc:
        logger.warning(
            "%s: provider does not support with_structured_output (%s); "
            "falling back to free-text generation",
            agent_name, exc,
        )
        return None


def invoke_structured(structured_llm: Any | None, prompt: Any, agent_name: str) -> T | None:
    """Run the structured call; ``None`` when there is none or it fails.

    ``prompt`` is whatever the underlying LLM accepts (a string for chat
    invocations, a list of message dicts for chat models that take that
    shape), so a caller can forward the same value to its free-text fallback.
    """
    if structured_llm is None:
        if not _allow_fallback():
            raise StructuredOutputError(
                f"{agent_name}: provider has no structured output and fallback is disabled"
            )
        return None
    try:
        result = structured_llm.invoke(_with_tool_directive(prompt))
        if result is None:
            # A thinking model can answer in plain text instead of calling
            # the tool, leaving the parser with nothing to return. Treat it
            # as a structured miss and fall back, with a clear reason.
            raise ValueError("structured output returned no parsed result")
        return result
    except Exception as exc:
        if not _allow_fallback():
            raise StructuredOutputError(
                f"{agent_name}: structured output failed and fallback is disabled: {exc}"
            ) from exc
        logger.warning(
            "%s: structured-output invocation failed (%s); retrying once as free text",
            agent_name, exc,
        )
        return None


def invoke_structured_or_freetext(
    structured_llm: Any | None,
    plain_llm: Any,
    prompt: Any,
    render: Callable[[T], str],
    agent_name: str,
) -> str:
    """Run the structured call and render to markdown; fall back to free-text on any failure."""
    result = invoke_structured(structured_llm, prompt, agent_name)
    if result is not None:
        return render(result)
    return plain_llm.invoke(prompt).content
