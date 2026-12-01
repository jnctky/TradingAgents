import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI

from .api_key_env import get_api_key_env
from .base_client import BaseLLMClient, normalize_content
from .capabilities import get_capabilities
from .validators import validate_model

logger = logging.getLogger(__name__)


class NormalizedChatOpenAI(ChatOpenAI):
    """ChatOpenAI with normalized content output and capability-aware binding.

    The Responses API returns content as a list of typed blocks
    (reasoning, text, etc.). ``invoke`` normalizes to string for
    consistent downstream handling.

    ``with_structured_output`` consults the per-model capability table
    (``capabilities.get_capabilities``) to pick the method and to decide
    whether ``tool_choice`` may be sent. Models that reject ``tool_choice``
    (e.g. DeepSeek V4 and reasoner — per their official tool-calling
    guide) still bind the schema as a tool, but no ``tool_choice``
    parameter is sent.

    Provider-specific quirks beyond structured-output (e.g. DeepSeek's
    reasoning_content roundtrip) live in subclasses so this base class
    stays small.
    """

    def invoke(self, input, config=None, **kwargs):
        """LLM-call tracing for BOTH streaming and non-streaming paths.

        Rationale (2026-11-19): two consecutive SNDK pre runs stalled 60+
        minutes right after data prefetch with zero output — no way to tell
        WHICH call hung. This trace makes every call's wall time visible in
        daily.log, so a stall is attributable to a single (model, prompt-size)
        pair instead of "the LLM phase".

        Moved from ``_generate`` to ``invoke`` on 2026-11-26: responses are now
        streamed, which bypasses ``_generate`` entirely. Tracing at ``invoke``
        covers both transports with one record per call (no duplicates).
        """
        import json as _json
        import time as _time

        messages = _input_to_messages(input)
        if messages:
            chars = sum(len(str(getattr(m, "content", "") or "")) for m in messages)
            n_msgs = len(messages)
        else:
            # Runnable pipelines (with_structured_output, prompt | model) may
            # pass a plain string/dict that BaseChatModel converts internally.
            # Keep a useful size hint instead of logging a meaningless zero.
            raw = input if isinstance(input, str) else str(input)
            chars = len(raw)
            n_msgs = 1
        tools = bool(kwargs.get("tools") or getattr(self, "bound_tools", None))
        start_line = {
            "event": "start", "model": self.model_name, "n_msgs": n_msgs,
            "prompt_chars": chars, "tools_bound": bool(tools),
            "ts": _time.strftime("%H:%M:%S"),
        }
        print(f"[llm-call] {_json.dumps(start_line, ensure_ascii=False)}", flush=True)
        t0 = _time.time()
        try:
            result = normalize_content(super().invoke(input, config, **kwargs))
        except Exception as exc:
            fail_line = {"event": "fail", "model": self.model_name, "prompt_chars": chars,
                         "elapsed": round(_time.time() - t0, 1), "error": f"{type(exc).__name__}: {exc}"[:200],
                         "ts": _time.strftime("%H:%M:%S")}
            print(f"[llm-call] {_json.dumps(fail_line, ensure_ascii=False)}", flush=True)
            raise
        usage = getattr(result, "usage_metadata", None) or {}
        if not usage:
            usage = (getattr(result, "response_metadata", None) or {}).get("token_usage") or {}
        details = usage.get("output_token_details") or usage.get("completion_tokens_details") or {}
        done_line = {"event": "done", "model": self.model_name, "prompt_chars": chars,
                     "elapsed": round(_time.time() - t0, 1),
                     "out_tokens": usage.get("output_tokens") or usage.get("completion_tokens"),
                     "reasoning": details.get("reasoning") or details.get("reasoning_tokens"),
                     "ts": _time.strftime("%H:%M:%S")}
        print(f"[llm-call] {_json.dumps(done_line, ensure_ascii=False)}", flush=True)
        return result

    def with_structured_output(self, schema, *, method=None, **kwargs):
        caps = get_capabilities(self.model_name)
        if caps.preferred_structured_method == "none":
            raise NotImplementedError(
                f"{self.model_name} has no structured-output method available; "
                f"agent factories will fall back to free-text generation."
            )
        method = method or caps.preferred_structured_method
        # When the model rejects tool_choice, suppress langchain's hardcoded
        # value. The schema is still bound as a tool — exactly what
        # DeepSeek's official tool-calling examples do.
        if method == "function_calling" and not caps.supports_tool_choice:
            kwargs.setdefault("tool_choice", None)
        return super().with_structured_output(schema, method=method, **kwargs)


class LocalCompatibleChatOpenAI(NormalizedChatOpenAI):
    """OpenAI-compatible client for arbitrary local servers (LM Studio, vLLM,
    llama.cpp via the generic ``openai_compatible`` provider).

    Their tool-calling support varies, and many reject the object-form
    ``tool_choice`` langchain sends for function-calling structured output. Bind
    the schema as a tool but don't force tool_choice, so structured output works
    across local servers regardless of the model ID's capabilities (#1057).
    """

    def with_structured_output(self, schema, *, method=None, **kwargs):
        resolved = method or get_capabilities(self.model_name).preferred_structured_method
        if resolved == "function_calling":
            kwargs.setdefault("tool_choice", None)
        return super().with_structured_output(schema, method=method, **kwargs)


def _input_to_messages(input_: Any) -> list:
    """Normalise a langchain LLM input to a list of message objects.

    Accepts a list of messages, a ``ChatPromptValue`` (from a
    ChatPromptTemplate), or anything else (treated as no messages).
    Used by providers that need to walk the outgoing message history;
    in particular DeepSeek thinking-mode propagation must work for
    both bare-list invocations and ChatPromptTemplate-driven ones, so
    treating only ``list`` here would silently skip half the call sites.
    """
    if isinstance(input_, list):
        return input_
    if hasattr(input_, "to_messages"):
        return input_.to_messages()
    return []


class DeepSeekChatOpenAI(NormalizedChatOpenAI):
    """DeepSeek-specific overrides on top of the OpenAI-compatible client.

    Thinking-mode round-trip is the only DeepSeek-specific behavior that
    stays here. When DeepSeek's thinking models return a response with
    ``reasoning_content``, that field must be echoed back as part of the
    assistant message on the next turn or the API fails with HTTP 400.
    ``_create_chat_result`` captures it on receive and
    ``_get_request_payload`` re-attaches it on send.

    Tool-choice handling for V4 and reasoner — those models reject the
    ``tool_choice`` parameter — is handled by the capability dispatch in
    ``NormalizedChatOpenAI.with_structured_output``, not here.
    """

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        outgoing = payload.get("messages", [])
        for message_dict, message in zip(outgoing, _input_to_messages(input_), strict=False):
            if not isinstance(message, AIMessage):
                continue
            reasoning = message.additional_kwargs.get("reasoning_content")
            if reasoning is not None:
                message_dict["reasoning_content"] = reasoning
        return payload

    def _create_chat_result(self, response, generation_info=None):
        chat_result = super()._create_chat_result(response, generation_info)
        response_dict = (
            response
            if isinstance(response, dict)
            else response.model_dump(
                exclude={"choices": {"__all__": {"message": {"parsed"}}}}
            )
        )
        for generation, choice in zip(
            chat_result.generations, response_dict.get("choices", []), strict=False
        ):
            reasoning = choice.get("message", {}).get("reasoning_content")
            if reasoning is not None:
                generation.message.additional_kwargs["reasoning_content"] = reasoning
        return chat_result


class MinimaxChatOpenAI(NormalizedChatOpenAI):
    """MiniMax-specific overrides on top of the OpenAI-compatible client.

    M2.x reasoning models embed ``<think>...</think>`` blocks directly in
    ``message.content`` by default, which would pollute saved reports.
    Per platform.minimax.io/docs/api-reference/text-openai-api,
    ``reasoning_split=True`` redirects the thinking block into
    ``reasoning_details`` so ``content`` stays clean. It is sent via
    ``extra_body`` (not a top-level kwarg) because the openai SDK validates
    top-level params and rejects unknown ones like reasoning_split (#826).

    The flag is gated by ``ModelCapabilities.requires_reasoning_split`` so
    only M2.x reasoning models receive it; non-reasoning MiniMax endpoints
    (Coding Plan, MiniMax-Text-01) never see it.

    Tool-choice handling for M2.x — those models accept only the string
    enum ``{"none", "auto"}`` and reject langchain's function-spec dict —
    is handled by the capability dispatch in
    ``NormalizedChatOpenAI.with_structured_output``, not here.
    """

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        # MiniMax only honors `max_tokens`. The openai SDK renames the
        # configured cap to `max_completion_tokens`, which MiniMax silently
        # ignores — reasoning models then run unbounded and hang the run
        # (local test 2026-10-21: max_completion_tokens=64 produced 523
        # tokens; same payload with `max_tokens` caps correctly).
        cap = payload.pop("max_completion_tokens", None)
        if cap is not None:
            payload.setdefault("max_tokens", cap)
        if get_capabilities(self.model_name).requires_reasoning_split:
            # Pass via extra_body, not as a top-level kwarg: the openai SDK
            # (>=1.56) validates top-level params against Completions.create
            # and rejects unknown ones like reasoning_split (#826). extra_body
            # is forwarded into the request body untouched.
            extra_body = payload.setdefault("extra_body", {})
            extra_body.setdefault("reasoning_split", True)
        return payload


# Settings a ChatGPT plan refuses.
_PLAN_REFUSED = ("temperature", "top_p", "max_tokens")


class ChatGPTPlanChatOpenAI(NormalizedChatOpenAI):
    """The person's ChatGPT plan through OpenAI's Responses API.

    Plan usage accepts no stored responses and no ``system`` role, and refuses
    sampling and length settings. Responses stream and are not stored; system
    instructions are sent as ``developer`` messages, OpenAI's name for the same
    role; refused settings are dropped with a warning; no API organization or
    project is sent.
    """

    def __init__(self, **kwargs):
        for name in _PLAN_REFUSED:
            if kwargs.pop(name, None) is not None:
                logger.warning("A ChatGPT plan does not accept %s; it is not sent.", name)
        kwargs.setdefault("streaming", True)
        kwargs.setdefault("store", False)
        super().__init__(**kwargs)
        # The sign-in names the account; an organization or project set for API
        # keys (OPENAI_ORG_ID, OPENAI_PROJECT_ID) must not travel with it.
        self.openai_organization = None
        for client in (self.root_client, self.root_async_client):
            client.organization = None
            client.project = None

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        for item in payload.get("input") or []:
            if isinstance(item, dict) and item.get("role") == "system":
                item["role"] = "developer"
        return payload


def _chatgpt_credential() -> Callable[[], str]:
    from .chatgpt_auth import credential

    return credential()


# Kwargs forwarded from user config to ChatOpenAI
_PASSTHROUGH_KWARGS = (
    "timeout", "max_retries", "reasoning_effort", "temperature", "max_tokens",
    "api_key", "callbacks", "http_client", "http_async_client",
)

# OpenAI's ``reasoning_effort`` is only accepted by reasoning models — GPT-5 and
# later, and the o-series. Non-reasoning models (gpt-4.1, gpt-4o, ...) 400 with
# "Unsupported parameter: 'reasoning.effort' is not supported with this model".
# Drop the kwarg for those rather than crash the run.
_OPENAI_REASONING_MODEL = re.compile(r"^(?:gpt-(?:[5-9]|[1-9]\d)|o[1-9])(?:[.-]|$)")


def _supports_reasoning_effort(model: str) -> bool:
    """Whether the (native OpenAI) model accepts ``reasoning_effort``."""
    return bool(_OPENAI_REASONING_MODEL.match(model.lower().strip()))


@dataclass(frozen=True)
class ProviderSpec:
    """Declarative config for one OpenAI-compatible provider.

    The OpenAI-compatible family (OpenAI, xAI, DeepSeek, Qwen, GLM, MiniMax,
    OpenRouter, Ollama, and any user endpoint) all speak the same Chat
    Completions API and differ only by these fields — so one row here replaces
    the former per-provider base-URL dict, auth handling, and client-class
    branches. Native Anthropic / Google use their own clients (genuinely
    different APIs) and are intentionally NOT in this registry.

    The API-key env var stays in ``api_key_env.PROVIDER_API_KEY_ENV`` (the single
    source consulted by both this client and the CLI prompt); only behavior that
    is provider-specific (base URL, key optionality, wire-format quirks via
    ``chat_class``) lives here.
    """

    chat_class: type = NormalizedChatOpenAI   # provider quirks live in the subclass
    base_url: str | None = None            # default endpoint (None -> SDK default)
    base_url_env: str | None = None        # env var that overrides base_url (e.g. OLLAMA_BASE_URL)
    key_optional: bool = False                # don't require/prompt; send a placeholder if unset
    placeholder_key: str = "EMPTY"            # sent when no key is available (keyless local servers)
    require_base_url: bool = False            # error if no base_url is resolved (generic endpoint)
    use_responses_api: bool = False           # native OpenAI Responses API
    # A provider the user signs in to: ``credential()`` returns the api_key callable
    # (a fresh token per request) or raises when nobody is signed in. Its token goes
    # only to its pinned base_url, and never alongside an API key.
    credential: Callable[[], Callable[[], str]] | None = None
    pinned_base_url: bool = False             # refuse any other endpoint for this provider


# Single source of truth for the OpenAI-compatible provider family. Dual-region
# providers (qwen/glm/minimax) keep separate endpoints because international and
# China accounts cannot share credentials (#758).
OPENAI_COMPATIBLE_PROVIDERS: dict[str, ProviderSpec] = {
    "openai":     ProviderSpec(use_responses_api=True),
    "xai":        ProviderSpec(base_url="https://api.x.ai/v1"),
    "deepseek":   ProviderSpec(base_url="https://api.deepseek.com", chat_class=DeepSeekChatOpenAI),
    "qwen":       ProviderSpec(base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    "qwen-cn":    ProviderSpec(base_url="https://dashscope.aliyuncs.com/compatible-mode/v1"),
    "glm":        ProviderSpec(base_url="https://api.z.ai/api/paas/v4/"),
    "glm-cn":     ProviderSpec(base_url="https://open.bigmodel.cn/api/paas/v4/"),
    "minimax":    ProviderSpec(base_url="https://api.minimax.io/v1", chat_class=MinimaxChatOpenAI),
    "minimax-cn": ProviderSpec(base_url="https://api.minimaxi.com/v1", chat_class=MinimaxChatOpenAI),
    "openrouter": ProviderSpec(base_url="https://openrouter.ai/api/v1"),
    # Router.one gateway routes to upstream vendors; DeepSeek answers carry
    # reasoning_content, so reuse the DeepSeek chat adapter.
    "router-one": ProviderSpec(base_url="https://api.router.one/v1",
                               chat_class=DeepSeekChatOpenAI),
    # Ark (Volcengine 火山方舟): OpenAI-compatible coding gateway serving
    # DeepSeek models — same reasoning_content round-trip as Router.one, so
    # reuse the DeepSeek chat adapter. API key stays in the system
    # environment variable ARK_API_KEY (never persisted to any file).
    "ark":        ProviderSpec(base_url="https://ark.cn-beijing.volces.com/api/coding/v3",
                               chat_class=DeepSeekChatOpenAI),
    "mistral":    ProviderSpec(base_url="https://api.mistral.ai/v1"),
    "kimi":       ProviderSpec(base_url="https://api.moonshot.ai/v1"),
    "groq":       ProviderSpec(base_url="https://api.groq.com/openai/v1"),
    "nvidia":     ProviderSpec(base_url="https://integrate.api.nvidia.com/v1"),
    "ollama":     ProviderSpec(base_url="http://localhost:11434/v1", base_url_env="OLLAMA_BASE_URL",
                               key_optional=True, placeholder_key="ollama",
                               chat_class=LocalCompatibleChatOpenAI),
    # The person's ChatGPT plan, through their own sign-in.
    "chatgpt":    ProviderSpec(base_url="https://api.openai.com/v1", chat_class=ChatGPTPlanChatOpenAI,
                               use_responses_api=True, credential=_chatgpt_credential,
                               pinned_base_url=True),
    # Generic endpoint: user supplies base_url; key optional (keyless local).
    "openai_compatible": ProviderSpec(
        require_base_url=True, key_optional=True, chat_class=LocalCompatibleChatOpenAI
    ),
}


# Providers the user signs in to instead of setting an API key.
SIGNED_IN_PROVIDERS = tuple(key for key, spec in OPENAI_COMPATIBLE_PROVIDERS.items() if spec.credential)


def check_endpoint(provider: str, base_url: str | None) -> None:
    """Raise ValueError when a provider pinned to its own endpoint is pointed elsewhere."""
    spec = OPENAI_COMPATIBLE_PROVIDERS.get(provider.lower())
    if spec is not None and spec.pinned_base_url and base_url and base_url != spec.base_url:
        raise ValueError(f"Provider '{provider}' only connects to {spec.base_url}; "
                         "unset backend_url / TRADINGAGENTS_LLM_BACKEND_URL for it.")


def is_openai_compatible(provider: str) -> bool:
    """Whether ``provider`` is served by the OpenAI-compatible registry."""
    return provider.lower() in OPENAI_COMPATIBLE_PROVIDERS


def _is_native_openai_base_url(base_url: str | None) -> bool:
    """True when ``base_url`` is unset or points at api.openai.com.

    The Responses API (/v1/responses) only exists on native OpenAI. A custom
    base_url on the ``openai`` provider (a proxy, gateway, or local server)
    speaks only Chat Completions, so the Responses API must stay off there even
    though the provider spec enables it (#1024).
    """
    if not base_url:
        return True
    if "://" not in base_url:
        base_url = "https://" + base_url
    host = urlparse(base_url).hostname or ""
    return host == "api.openai.com" or host.endswith(".openai.com")


# Default per-request wall time for OpenAI-compatible providers. Empirically the
# slowest legitimate ark call (32K-token cap, reasoning on) lands ~340s, and a
# 12K-token generation ~126s. 420s covers those; anything longer is a stall.
#
# 2026-11-26: non-streaming 420s reads + SDK retry (max_retries=4) produced
# 750-1150s stalls on long reasoning calls. Streaming alone removes the
# "zero bytes for the whole generation" failure mode, so the timeout is kept
# at 420: an A/B trial at 200s MISFIT legitimate 300s+ reasoning calls and
# caused a real `OpenAITimeoutError` -> batch exit=2. 11/20 max 303s, AMZN
# 309s, AAPL 300.7s — all under 420. The fix is streaming + NO_PROXY +
# max_retries=2, NOT a shorter timeout.
_DEFAULT_REQUEST_TIMEOUT = 420


def _default_http_client() -> Any:
    """Build an httpx client that never reuses connections across calls.

    Rationale (2026-11-19): two SNDK pre runs stalled 60+ minutes in the LLM
    phase after ~10 fast, healthy calls. Tracing pinned it to a single call
    hanging 265s into `OpenAITimeoutError` — while identical-size requests via
    plain urllib (fresh connection each time) never reproduced. The difference
    is httpx's connection pool: a keepalive connection the server has silently
    half-closed (ark closes idle keeps) accepts the request but never returns
    bytes, and the client waits out the full read timeout per retry attempt.

    TA makes a handful of LLM calls per run, seconds-to-minutes apart, so the
    TLS-handshake cost of `keepalive_expiry=0` is negligible next to a multi-
    minute stall. Each call opens a fresh connection — the stale-pool failure
    mode disappears entirely.
    """
    import httpx

    return httpx.Client(
        transport=httpx.HTTPTransport(
            trust_env=True,        # honor HTTPS_PROXY/NO_PROXY exactly as before
            verify=True,
            retries=2,             # retry transient TCP connect failures
            # httpx >=0.28: keepalive tuning lives in Limits. Zero keepalive
            # slots = every response closes its connection, so no request ever
            # reuses one the server may have silently half-closed.
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=0),
        ),
        timeout=httpx.Timeout(_DEFAULT_REQUEST_TIMEOUT, connect=10.0),
    )


class OpenAIClient(BaseLLMClient):
    """Client for OpenAI, Ollama, OpenRouter, and xAI providers.

    For native OpenAI models, uses the Responses API (/v1/responses) which
    supports reasoning_effort with function tools across all model families
    (GPT-4.1, GPT-5). Third-party compatible providers (xAI, OpenRouter,
    Ollama) use standard Chat Completions.
    """

    def __init__(
        self,
        model: str,
        base_url: str | None = None,
        provider: str = "openai",
        **kwargs,
    ):
        super().__init__(model, base_url, **kwargs)
        self.provider = provider.lower()

    def get_llm(self) -> Any:
        """Return a configured ChatOpenAI instance, driven by the provider registry."""
        self.warn_if_unknown_model()
        llm_kwargs = {"model": self.model}
        spec = OPENAI_COMPATIBLE_PROVIDERS.get(self.provider)
        chat_cls = NormalizedChatOpenAI

        if spec is not None:
            chat_cls = spec.chat_class

            # base_url precedence: explicit client base_url (carries the config /
            # TRADINGAGENTS_LLM_BACKEND_URL value) > provider env override (e.g.
            # OLLAMA_BASE_URL) > provider default. None means use the SDK default.
            env_base_url = os.environ.get(spec.base_url_env) if spec.base_url_env else None
            base_url = self.base_url or env_base_url or spec.base_url
            check_endpoint(self.provider, base_url)
            if spec.require_base_url and not base_url:
                raise ValueError(
                    f"Provider '{self.provider}' requires a base_url. Set it via "
                    "backend_url / TRADINGAGENTS_LLM_BACKEND_URL to your endpoint, "
                    "e.g. http://localhost:8000/v1 (vLLM) or http://localhost:1234/v1 "
                    "(LM Studio)."
                )
            if base_url:
                llm_kwargs["base_url"] = base_url

            # API key: required unless key_optional; keyless local servers get a
            # placeholder. The env-var name is the single source in api_key_env.
            # A signed-in provider sends its own credential, and only that.
            api_key_env = get_api_key_env(self.provider)
            api_key = os.environ.get(api_key_env) if api_key_env else None
            if spec.credential is not None:
                if "api_key" in self.kwargs:
                    raise ValueError(f"Provider '{self.provider}' uses its sign-in, not an api_key.")
                llm_kwargs["api_key"] = spec.credential()
            elif api_key:
                llm_kwargs["api_key"] = api_key
            elif spec.key_optional:
                llm_kwargs["api_key"] = spec.placeholder_key
            elif api_key_env:
                raise ValueError(
                    f"API key for provider '{self.provider}' is not set. "
                    f"Please set the {api_key_env} environment variable "
                    f"(e.g. add {api_key_env}=your_key to your .env file)."
                )

            # The Responses API only exists on native OpenAI; if the user points
            # the openai provider at a custom base_url (proxy/gateway/local), it
            # only speaks Chat Completions, so keep Responses off there (#1024).
            if spec.use_responses_api and _is_native_openai_base_url(base_url):
                llm_kwargs["use_responses_api"] = True
        elif self.base_url:
            llm_kwargs["base_url"] = self.base_url

        # Forward user-provided kwargs
        for key in _PASSTHROUGH_KWARGS:
            if key not in self.kwargs:
                continue
            if key == "reasoning_effort" and not _supports_reasoning_effort(self.model):
                continue
            llm_kwargs[key] = self.kwargs[key]

        # OpenAI-compatible defaults: fresh-connection http client + bounded
        # request timeout (see _default_http_client rationale). Only injected
        # when the user did not supply their own.
        if spec is not None:
            if "http_client" not in llm_kwargs:
                llm_kwargs["http_client"] = _default_http_client()
            if "timeout" not in llm_kwargs:
                llm_kwargs["timeout"] = _DEFAULT_REQUEST_TIMEOUT
            # Stream chat completions. A non-streaming request returns no bytes
            # until the whole (up to 32K-token) generation finishes; when a
            # gateway silently half-closes such an idle connection, the call
            # burns the full read timeout before the SDK retries with a fresh
            # connection. With SSE the first byte arrives in <1s and `timeout`
            # becomes the gap between chunks, so a stall fails in seconds while
            # legitimate ~300s generations are never cut off. Verified against
            # plain invoke / with_structured_output(function_calling) /
            # bind_tools on ark deepseek-v4.1-flash (2026-11-26).
            llm_kwargs.setdefault("streaming", True)

            # Silence a *false* langchain-openai proxy warning (2026-11-27).
            # With proxy env vars present, langchain-openai 1.7.2 logs
            # "injected a custom httpx transport ... HTTP_PROXY/HTTPS_PROXY set
            # in environment" whenever its computed socket options are non-empty.
            # That message is wrong for us: we always pass our own http_client
            # (see _default_http_client), so the library never builds or injects
            # any transport and the request's route is entirely ours. An empty
            # tuple is the library's documented "explicitly disabled" signal —
            # _warn_if_proxy_env_shadowed() returns early on `not socket_options`
            # and http_client still wins in base.py's client construction.
            # Net effect: one misleading log line disappears; streaming,
            # timeout, extra_body and the actual httpx client are unchanged.
            llm_kwargs.setdefault("http_socket_options", ())

            # Ark thinking effort — ONE five-step knob (2026-11-27).
            #
            # The OpenAlice cockpit owns the value: it lives in schedule.json,
            # is written into every run's manifest (options.reasoningEffort),
            # and is injected into the child environment by taChildEnv(). Both
            # paths arrive here as TRADINGAGENTS_ARK_REASONING_EFFORT. When TA
            # runs standalone, .env carries the same default ("low");
            # load_dotenv uses override=False, so an injected value wins.
            #
            #   low (default) / medium / high / max -> reasoning_effort
            #   none                               -> thinking: disabled
            #
            # 2026-11-30: default moved high -> low after the 11/26~27
            # single-ticker A/B (high 14.08min / low 10.04min per AAPL,
            # ~-28.7%). This IS a quality change: low flipped AAPL
            # Hold -> Overweight in that A/B. Validate ratings and decision
            # text on a real batch before treating it as production.
            #
            # `none` deliberately maps onto the *measured* "close thinking"
            # switch (single-ticker A/B 2026-11-26: 27.04min -> 7.47min,
            # reasoning 0, decision still valid), NOT an untested
            # reasoning_effort="none" request. Ark's documented legal values
            # are none/low/high/max and medium/xhigh fold into high on the
            # gateway, so `medium` is offered as a UI value but is NOT a
            # distinct intermediate tier. Whether the gateway itself changed
            # vs 11/20 is NOT established — this is a config lever, not a
            # proven root-cause fix.
            #
            # The old TRADINGAGENTS_ARK_THINKING=disabled switch is retired;
            # `none` replaces it.
            if self.provider == "ark":
                _effort = (os.environ.get("TRADINGAGENTS_ARK_REASONING_EFFORT") or "").strip().lower()
                # 合法档顺序统一 max→high→medium→low→none（UI/TA/后端一致）；
                # 这是成员校验，顺序不影响行为，默认值仍是 low。
                if _effort not in ("max", "high", "medium", "low", "none"):
                    _effort = "low"
                _eb = dict(llm_kwargs.get("extra_body") or {})
                if _effort == "none":
                    _eb.setdefault("thinking", {"type": "disabled"})
                else:
                    _eb.setdefault("reasoning_effort", _effort)
                llm_kwargs["extra_body"] = _eb

        # The subclass (provider quirks) comes from the registry spec.
        return chat_cls(**llm_kwargs)

    def validate_model(self) -> bool:
        """Validate model for the provider."""
        return validate_model(self.provider, self.model)
