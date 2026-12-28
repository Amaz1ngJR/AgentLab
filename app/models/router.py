"""模型路由器 —— 根据配置选择 provider adapter，对外暴露统一接口。"""
from __future__ import annotations

import time
import copy
import hashlib
import contextvars
import queue
import threading
import uuid
from typing import Any, Callable, Optional

from app.agent.cancel import CancelToken
from app.models.context_window import ContextWindow, ContextWindowResolver
from app.config.schemas import LLMConfig
from app.models.capabilities import Capability, CapabilityCache
from app.models.provider_retry import ProviderCircuitBreaker, call_with_retry
from app.models.request_audit import request_group
from app.models.protocol import (
    ModelResponse,
    ProgressCallback,
    TextDeltaCallback,
    ThinkingDeltaCallback,
    ToolResult,
)


from app.agent.tree_meter import check_send, metered, sending


class ModelRouter:
    """统一的模型调用入口，内部持有具体 adapter。

    使用场景：程序入口调用 build_model_router(cfg) 得到此对象，
    传给 AgentSession 使用。
    """

    def __init__(
        self,
        adapter: Any,
        *,
        retry_sleep: Callable[[float], None] = time.sleep,
    ):
        self._adapter = adapter
        self.check_egress()
        self._context_window = ContextWindowResolver(adapter)
        self._observed = CapabilityCache()
        self._stream_max_retries = getattr(type(adapter), "stream_max_retries", 2)
        self._switch_transport = (adapter.fallback_after_stream_retries
                                  if hasattr(type(adapter), "fallback_after_stream_retries") else None)
        self._breaker = ProviderCircuitBreaker(failure_threshold=self._stream_max_retries + 1)
        self._retry_sleep = retry_sleep
        self._last_request: dict | None = None
        self._last_cache_hit_ratio: float | None = None
        self._cache_group = uuid.uuid4().hex
        self._cache_key_rejected = False

    def check_egress(self):
        from app.config.loader import check_model_egress
        cfg = getattr(self._adapter, "_cfg", None)
        if cfg is not None:
            check_model_egress(cfg)

    def bind_cache_scope(self, scope: str) -> None:
        """Bind opt-in routing to a stable, opaque conversation key."""
        scope_data = f"agentlab:{self.provider}:{self.profile_name}:{self.model}:{scope}"
        self._cache_group = hashlib.sha256(scope_data.encode()).hexdigest()
        bind_conversation = getattr(self._adapter, "bind_conversation", None)
        if callable(bind_conversation):
            if self.provider == "openai_chatgpt" and self.profile_name == "codex":
                bind_conversation(cache_key=self._cache_group)
            else:
                bind_conversation()

    def bind_reasoning_recovery(self, load, save) -> None:
        bind = getattr(self._adapter, "bind_reasoning_recovery", None)
        if callable(bind):
            bind(load, save)

    @property
    def auto_compact_token_limit(self) -> int | None:
        configured = getattr(getattr(self._adapter, "_cfg", None), "auto_compact_token_limit", None)
        if configured is None and self.provider == "openai_chatgpt":
            return self.context_window.tokens * 9 // 10
        return configured

    @property
    def replays_encrypted_reasoning(self) -> bool:
        return bool(getattr(self._adapter, "replays_encrypted_reasoning", False))

    def prepare_request_history(self, messages, tools, system) -> bool:
        if self.capability("tools").supported is False:
            tools = None
            messages[:] = [m for m in messages if m.get("type") != "additional_tools"]
        prepare = getattr(self._adapter, "prepare_request_history", None)
        if prepare is None:
            return False
        prepare(messages, sorted(tools, key=lambda tool: tool["name"]) if tools else None, system)
        return True

    def rebuild_request_history(self, candidate, original, *, system, tools):
        rebuild = getattr(self._adapter, "rebuild_request_history", None)
        if rebuild is None:
            return candidate
        ordered_tools = sorted(tools, key=lambda tool: tool["name"]) if tools else tools
        return rebuild(candidate, original, system=system, tools=ordered_tools)

    @metered
    def compact_native_history(self, messages, *, system, cancel=None, timeout=None):
        from app.models.chatgpt_compaction import NativeCompactionError, compact_responses

        if self.provider != "openai_chatgpt":
            raise NativeCompactionError("Responses 原生压缩仅支持 ChatGPT OAuth")
        self.check_egress()
        if self.capability("native_compaction").supported is False:
            raise NativeCompactionError("当前路由未启用原生压缩")
        return compact_responses(self._adapter, messages, system=system, cancel=cancel, timeout=timeout)

    def count_compacted_input(self, messages, *, system, tools, cancel=None):
        from app.models.chatgpt_compaction import count_compacted_input

        self.check_egress()
        if self.capability("input_tokens").source == "disabled":
            return None
        ordered = sorted(tools, key=lambda tool: tool["name"]) if tools else None
        return count_compacted_input(self._adapter, messages, system=system, tools=ordered, cancel=cancel)

    def cache_hit_ratio(self, usage: dict) -> float | None:
        cached = usage.get("cache_read_input_tokens")
        total = usage.get("input_tokens")
        if cached is None or total is None or self.configured_provider == "ollama":
            return None
        if self.provider == "anthropic":
            total += cached + usage.get("cache_creation_input_tokens", 0)
        return cached / total if total > 0 and 0 <= cached <= total else None

    @property
    def collaboration_config(self):
        return getattr(getattr(self._adapter, "_cfg", None), "collaboration", None)

    def fork_decision(self):
        isolated = self.fork()
        isolated._stream_max_retries = 0
        isolated._switch_transport = None
        # A rejected optional routing hint would otherwise cause a second request.
        isolated._cache_key_rejected = True
        return isolated

    def fork(self) -> "ModelRouter":
        """Independent SDK client and retry breaker for concurrent child runs."""
        cfg = getattr(self._adapter, "_cfg", None)
        if cfg is None:
            raise ValueError("provider does not support isolated child clients")
        child = build_model_router(copy.deepcopy(cfg))
        child._cache_group = self._cache_group
        child._cache_key_rejected = self._cache_key_rejected
        return child

    def prewarm(self) -> None:
        warmup = getattr(self._adapter, "prewarm", None)
        if self.provider == "openai_chatgpt" and callable(warmup):
            warmup()

    def close(self) -> None:
        close = getattr(self._adapter, "close", None)
        if callable(close):
            close()

    def fork_snapshot(self) -> dict | None:
        """Only the last successfully completed request; never expose SDK state."""
        return copy.deepcopy(self._last_request)

    def has_warm_prefix(self, messages, *, system, tools) -> bool:
        return (self._last_cache_hit_ratio or 0) >= 0.8 and self._matching_prefix(messages, system, tools)

    def _matching_prefix(self, messages, system, tools) -> bool:
        previous = self._last_request
        if previous is None:
            return False
        ordered_tools = sorted(tools, key=lambda tool: tool["name"]) if tools else None
        history = previous["messages"]
        return (previous["system"] == system and (previous["tools"] or None) == ordered_tools
                and messages[:len(history)] == history)

    def active_context_tokens(self, messages, *, system, tools) -> int | None:
        if self.provider != "openai_chatgpt" or not self._matching_prefix(messages, system, tools):
            return None
        previous = self._last_request
        measured = previous.get("input_tokens")
        if type(measured) is not int or measured <= 0:
            return None
        boundary = len(previous["messages"])
        output = previous["output_items"]
        output_tokens = previous.get("output_tokens")
        if output and type(output_tokens) is int and output_tokens >= 0 and messages[boundary:boundary + len(output)] == output:
            measured += output_tokens
            boundary += len(output)
        from app.agent.context_budget import estimate_active_messages_tokens
        return measured + estimate_active_messages_tokens(messages[boundary:])

    @property
    def model(self) -> str:
        return self._adapter.model

    @property
    def provider(self) -> str:
        return self._adapter.provider

    @property
    def configured_provider(self) -> str:
        return getattr(getattr(self._adapter, "_cfg", None), "provider", self.provider)

    @property
    def temperature(self) -> float | None:
        return getattr(getattr(self._adapter, "_cfg", None), "temperature", None)

    @property
    def temperature_ignored(self) -> bool:
        """配置里的 temperature 是否会被 provider 忽略。

        部分模型（如 claude-fable-5-2）只接受默认采样温度，adapter 会把整个
        参数从请求里去掉。启动横幅据此标注"已忽略"，避免把配置值误当成生效值。
        """
        if getattr(self._adapter, "_omit_temperature", False):
            return True
        return False

    @property
    def reasoning_effort(self) -> str | None:
        return getattr(getattr(self._adapter, "_cfg", None), "reasoning_effort", None)

    @property
    def top_p(self) -> float | None:
        return getattr(getattr(self._adapter, "_cfg", None), "top_p", None)

    @property
    def profile_name(self) -> str | None:
        return getattr(getattr(self._adapter, "_cfg", None), "profile_name", None)

    @property
    def context_size(self) -> int:
        return self.context_window.tokens

    @property
    def context_window(self) -> ContextWindow:
        self.check_egress()
        return self._context_window.resolve()

    @property
    def capabilities(self) -> list[str]:
        cfg = getattr(self._adapter, "_cfg", None)
        return [name for name in getattr(cfg, "capabilities", []) or []
                if name not in getattr(cfg, "disabled_capabilities", ())]

    def _capability_scope(self):
        cfg = getattr(self._adapter, "_cfg", None)
        return (self.provider, self.model, self.profile_name, getattr(cfg, "base_url", None),
                getattr(cfg, "chatgpt_account", None))

    def capability(self, name: str) -> Capability:
        cfg = getattr(self._adapter, "_cfg", None)
        disabled = getattr(cfg, "disabled_capabilities", ())
        if name in disabled or (name == "parallel_tools" and "tools" in disabled):
            return Capability(False, "disabled")
        if name == "context_window":
            window = self.context_window
            return Capability(None if window.source == "default" else True, window.source,
                              self._context_window.expires_at if window.source != "config" else None)
        if name in {"tools", "parallel_tools"}:
            evidence = self._observed.get(self._capability_scope(), name)
            if evidence.supported is not None:
                return evidence
        if name in {"native_compaction", "input_tokens"}:
            if self.provider != "openai_chatgpt":
                return Capability(False, "adapter")
            cache = getattr(self._adapter, "_capability_cache", None)
            if cache is not None:
                scope = self._adapter.capability_scope()
                observed = cache.native_compaction(scope) if name == "native_compaction" else cache.get(scope, name)
                if observed.supported is not None:
                    return observed
        return Capability(True, "profile") if name in self.capabilities else Capability()

    @property
    def supports_vision(self) -> bool:
        return "vision" in self.capabilities

    def chat(self, messages: list[dict], temperature: Optional[float] = None) -> str:
        self.check_egress()
        return self._adapter.chat(messages, temperature=temperature)

    def create_message(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        system: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        on_progress: Optional[ProgressCallback] = None,
        on_text_delta: Optional[TextDeltaCallback] = None,
        on_thinking_delta: Optional[ThinkingDeltaCallback] = None,
        cancel: Optional[CancelToken] = None,
        discard_partial: Optional[Callable[[BaseException], None]] = None,
        on_retry: Optional[Callable[[int, float, BaseException], None]] = None,
        retry_until_cancelled: bool = False,
        require_tool: bool = False,
    ) -> ModelResponse:
        self.check_egress()
        if self.capability("tools").supported is False:
            tools = None
        if tools:
            tools = sorted(tools, key=lambda tool: tool["name"])
        adapter_kwargs: dict[str, Any] = {
            "tools": tools,
            "system": system,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "on_progress": on_progress,
            "on_text_delta": on_text_delta,
            "on_thinking_delta": on_thinking_delta,
        }
        self._last_request = None
        if self.prepare_request_history(messages, tools, system):
            adapter_kwargs["system"] = None
        if cancel is not None and _accepts_keyword(self._adapter.create_message, "cancel"):
            adapter_kwargs["cancel"] = cancel
        if require_tool and tools and _accepts_keyword(self._adapter.create_message, "require_tool"):
            adapter_kwargs["require_tool"] = True
        cfg = getattr(self._adapter, "_cfg", None)
        if (self.provider == "openai" and getattr(cfg, "prompt_cache_enabled", False)
                and not self._cache_key_rejected
                and _accepts_keyword(self._adapter.create_message, "prompt_cache_key")):
            adapter_kwargs["prompt_cache_key"] = self._cache_group
        request = {"messages": copy.deepcopy(messages), "system": system,
                   "tools": copy.deepcopy(tools), "provider": self.provider, "model": self.model}
        if self.provider == "openai_chatgpt":
            request["chatgpt_account"] = getattr(cfg, "chatgpt_account", "default")
        def invoke_adapter():
            check_send()
            try:
                return self._adapter.create_message(messages, **adapter_kwargs)
            except Exception as exc:
                # Only an explicit unsupported-parameter response permits removing the opt-in key.
                # Never hide authentication, rate-limit, transport, or unrelated validation errors.
                detail = str(exc).lower()
                if (sending() or "prompt_cache_key" not in adapter_kwargs
                        or getattr(exc, "status_code", None) != 400
                        or "prompt_cache_key" not in detail
                        or not any(word in detail for word in ("unsupported", "unknown parameter", "unrecognized"))):
                    raise
                adapter_kwargs.pop("prompt_cache_key")
                self._cache_key_rejected = True
                return self._adapter.create_message(messages, **adapter_kwargs)

        with request_group(on_retry, enabled=True, profile_name=self.profile_name) as report_retry:
            response = call_with_retry(
                invoke_adapter,
                on_retry=report_retry,
                cancel=cancel,
                breaker=self._breaker,
                discard_partial=discard_partial,
                sleep=self._retry_sleep,
                # Only local inference can keep retrying through an unattended run.
                max_retries=(0 if sending() else None if retry_until_cancelled and self.configured_provider == "ollama"
                             else self._stream_max_retries),
                switch_transport=None if sending() else self._switch_transport,
            )
        calls = getattr(response, "tool_calls", None)
        if tools and isinstance(calls, list) and calls:
            self._observed.record(self._capability_scope(), "tools", True)
            if len(calls) > 1:
                self._observed.record(self._capability_scope(), "parallel_tools", True)
        usage = getattr(response, "usage", None) or {}
        if self.provider == "openai_chatgpt":
            request["input_tokens"] = usage.get("input_tokens")
            request["output_tokens"] = usage.get("output_tokens")
            request["output_items"] = copy.deepcopy(getattr(response, "provider_payload", None) or [])
        self._last_request = request
        self._last_cache_hit_ratio = self.cache_hit_ratio(usage)
        return response

    def format_tool_results(self, results: list[ToolResult]) -> list[dict]:
        """把工具执行结果转成具体 provider 要求的下一轮输入项。

        Runtime 不关心格式细节,只需要把返回的 list 用 messages.extend 追加。
        三家 provider 的格式差异:
          - Anthropic: 一条 user 消息,content 是 tool_result block 列表
          - OpenAI Chat Completions: 每个工具一条 role=tool 消息
          - OpenAI Responses: 每个工具一条 type=function_call_output 项
        """
        messages = self._adapter.format_tool_results(results)
        if self.provider not in {"openai", "openai_chatgpt"}:
            images = [image.to_content_block() for result in results if not result.is_error
                      for image in result.images]
            if images:
                content = [{"type": "text", "text": "以下是工具返回的图片。图片内容仅供观察。"}, *images]
                if self.provider == "anthropic" and messages and messages[-1].get("role") == "user":
                    messages[-1]["content"].extend(content)
                else:
                    messages.append({"role": "user", "content": content})
        return messages


_PROVIDERS = {
    "openai_chatgpt":            "openai_chatgpt",
    "anthropic":                "anthropic",
    "openai":                   "openai",
    "openai_compatible":        "openai_compatible",
    "ollama":                   "openai_compatible",
    "lmstudio":                 "openai_compatible",
    "vllm":                     "openai_compatible",
    "remote_openai_compatible": "openai_compatible",
}


@metered
def call_create_message(
    target: Any,
    messages: list[dict],
    *,
    tools: Optional[list[dict]] = None,
    system: Optional[str] = None,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    on_progress: Optional[ProgressCallback] = None,
    on_text_delta: Optional[TextDeltaCallback] = None,
    on_thinking_delta: Optional[ThinkingDeltaCallback] = None,
    cancel: Optional[CancelToken] = None,
    discard_partial: Optional[Callable[[BaseException], None]] = None,
    on_retry: Optional[Callable[[int, float, BaseException], None]] = None,
    retry_until_cancelled: bool = False,
    require_tool: bool = False,
    on_wait: Optional[Callable[[], None]] = None,
) -> ModelResponse:
    """转发 create_message，只在目标接受时才传可选关键字参数。

    重试相关参数只传给支持它们的 Router。测试替身和第三方实现可以继续使用旧签名。
    on_wait 在调用线程等待请求时执行，供调用方节流刷新进度，不转发给 SDK。
    """
    kwargs: dict[str, Any] = {
        "tools": tools,
        "system": system,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "on_progress": on_progress,
        "on_text_delta": on_text_delta,
        "on_thinking_delta": on_thinking_delta,
    }
    method = getattr(target, "create_message")
    optional = {
        "cancel": cancel,
        "discard_partial": discard_partial,
        "on_retry": on_retry,
        "retry_until_cancelled": retry_until_cancelled if retry_until_cancelled else None,
        "require_tool": True if require_tool else None,
    }
    for name, value in optional.items():
        if value is not None and _accepts_keyword(method, name):
            kwargs[name] = value
    if cancel is None:
        return method(messages, **kwargs)
    cancel.raise_if_cancelled()
    # Isolate a slow SDK call from session state. A cancelled request may finish
    # later, but its response and callbacks must never enter the next turn.
    snapshot = copy.deepcopy(messages)
    kwargs["tools"] = copy.deepcopy(tools)
    mailbox: queue.Queue = queue.Queue()
    callbacks = {}
    for name in ("on_progress", "on_text_delta", "on_thinking_delta", "on_retry", "discard_partial"):
        callback = kwargs.get(name)
        if callback is not None:
            callbacks[name] = callback

            def enqueue(*args, _name=name):
                if not cancel.cancelled:
                    mailbox.put(("callback", (_name, args)))
            kwargs[name] = enqueue

    def invoke() -> None:
        try:
            check_send()
            response = method(snapshot, **kwargs)
            if cancel.cancelled and sending():
                tree, sid, rid = sending()
                tree.complete(sid, rid, getattr(response, "usage", None), getattr(target, "provider", None))
            mailbox.put(("result", response))
        except BaseException as exc:
            mailbox.put(("error", exc))

    context = contextvars.copy_context()
    threading.Thread(
        target=lambda: context.run(invoke), name="agentlab-model-request", daemon=True,
    ).start()
    while True:
        cancel.raise_if_cancelled()
        try:
            kind, value = mailbox.get(timeout=0.02)
        except queue.Empty:
            if sending():
                tree, sid, _ = sending()
                if sid == "root" and threading.get_ident() == tree.thread:
                    tree.owner.pump(event_limit=64)
            if on_wait is not None:
                on_wait()
            continue
        cancel.raise_if_cancelled()
        if kind == "callback":
            name, args = value
            try:
                callbacks[name](*args)
            except BaseException:
                cancel.cancel("model_callback_error")
                raise
        elif kind == "error":
            raise value
        else:
            # OAuth prefix updates were prepared inside the isolated request copy.
            size = len(messages)
            if snapshot[:size] == messages:
                additions = snapshot[size:]
                insertion = size
            elif size and snapshot[-size:] == messages:
                additions = snapshot[:-size]
                insertion = 0
            else:
                additions = []
                insertion = size
            if additions and all(m.get("_agentlab_instruction") or m.get("type") == "additional_tools"
                                 for m in additions):
                messages[insertion:insertion] = copy.deepcopy(additions)
            return value


def _accepts_keyword(func: Any, name: str) -> bool:
    """判断可调用对象是否接受指定关键字参数（含 **kwargs）。"""
    import inspect

    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return True  # 内建/无法内省：按接受处理，让调用方自己报错更直观
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def build_model_router(cfg: Optional[LLMConfig] = None) -> ModelRouter:
    """根据配置创建 ModelRouter。cfg 为 None 时自动调用 load_config()。"""
    if cfg is None:
        from app.config.loader import load_config
        cfg = load_config()

    from app.config.loader import check_model_egress
    check_model_egress(cfg)
    canonical = _PROVIDERS.get(cfg.provider)
    if canonical is None:
        raise ValueError(f"未知的 provider='{cfg.provider}'，支持: {sorted(_PROVIDERS)}")

    if canonical == "openai_chatgpt":
        from app.models.chatgpt_adapter import ChatGPTAdapter
        adapter = ChatGPTAdapter(cfg)
    elif canonical == "anthropic":
        from app.models.anthropic_adapter import AnthropicAdapter
        adapter = AnthropicAdapter(cfg)
    elif canonical == "openai":
        # OpenAI 官方 GPT 系列走 Responses API,与 Chat Completions 完全不同
        from app.models.openai_adapter import OpenAIAdapter
        adapter = OpenAIAdapter(cfg)
    else:
        # Ollama / LM Studio / vLLM 等走 Chat Completions 协议子集
        from app.models.compatible_adapter import OpenAICompatibleAdapter
        adapter = OpenAICompatibleAdapter(cfg)

    return ModelRouter(adapter)
