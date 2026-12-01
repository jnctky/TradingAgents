import threading
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import LLMResult


class StatsCallbackHandler(BaseCallbackHandler):
    """Callback handler that tracks LLM calls, tool calls, and token usage."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.llm_calls = 0
        self.tool_calls = 0
        self.tokens_in = 0
        self.tokens_out = 0
        # Reasoning (thinking) tokens, when the provider reports them in
        # usage_metadata.output_token_details.reasoning. 0 when unavailable —
        # report headers must say "unknown", never fabricate a number.
        self.reasoning_tokens = 0

    def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        **kwargs: Any,
    ) -> None:
        """Increment LLM call counter when an LLM starts."""
        with self._lock:
            self.llm_calls += 1

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        **kwargs: Any,
    ) -> None:
        """Increment LLM call counter when a chat model starts."""
        with self._lock:
            self.llm_calls += 1

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        """Extract token usage from LLM response.

        The read path mirrors the ``[llm-call]`` metering in
        ``openai_client.invoke`` so both sources agree on provider usage
        shapes: prefer ``usage_metadata``, fall back to
        ``response_metadata.token_usage``; reasoning is reported either as
        ``output_token_details.reasoning`` (LangChain normalized) or
        ``completion_tokens_details.reasoning_tokens`` (Ark/DeepSeek native).
        """
        try:
            generation = response.generations[0][0]
        except (IndexError, TypeError):
            return

        message = getattr(generation, "message", None)
        if not isinstance(message, AIMessage):
            return

        usage = getattr(message, "usage_metadata", None) or {}
        if not usage:
            usage = (getattr(message, "response_metadata", None) or {}).get("token_usage") or {}

        details = usage.get("output_token_details") or usage.get("completion_tokens_details") or {}
        if not isinstance(details, dict):
            details = {}
        reasoning = details.get("reasoning") or details.get("reasoning_tokens") or 0

        with self._lock:
            self.tokens_in += usage.get("input_tokens") or usage.get("prompt_tokens") or 0
            self.tokens_out += usage.get("output_tokens") or usage.get("completion_tokens") or 0
            if isinstance(reasoning, (int, float)):
                self.reasoning_tokens += int(reasoning)

    def on_tool_start(
        self,
        serialized: dict[str, Any],
        input_str: str,
        **kwargs: Any,
    ) -> None:
        """Increment tool call counter when a tool starts."""
        with self._lock:
            self.tool_calls += 1

    def get_stats(self) -> dict[str, Any]:
        """Return current statistics."""
        with self._lock:
            return {
                "llm_calls": self.llm_calls,
                "tool_calls": self.tool_calls,
                "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out,
                "reasoning_tokens": self.reasoning_tokens,
            }
