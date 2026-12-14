"""OpenAI 原生 adapter —— 调用 OpenAI Responses API (推荐的新接口)。

为什么单独做一个 adapter:
  Responses API 不是 Chat Completions 的"超集",输入 / 输出 / 工具调用结构
  都跟 Chat 不同。把它塞进 OpenAICompatibleAdapter 会让那个 adapter 长出
  分支来回切,不如分开干净。

  OpenAICompatibleAdapter -> Chat Completions (Ollama / LM Studio / vLLM)
  OpenAIAdapter           -> Responses API (官方 GPT-5 / GPT-4.1 等)

关键结构差异(对比 Chat Completions):
  - 输入字段叫 input,不是 messages
  - 工具是扁平 dict: {type: "function", name, description, parameters}
    (Chat 是嵌套 {type: function, function: {name, ...}})
  - 模型上轮的"调用了哪些工具"用 type=function_call 项 + role=assistant
    message 项 *分开* 表示,不像 Chat 把 tool_calls 塞进 assistant message
  - 工具结果用 type=function_call_output 项,不是 role=tool 消息
  - 流式事件类型用 "response.output_text.delta" 等,跟 Chat 完全不同
"""
from __future__ import annotations

import json
from typing import Any, Optional

from app.agent.cancel import CancelToken, close_on_cancel
from app.config.schemas import LLMConfig
from app.attachments import image_block_to_data_url
from app.models.request_audit import ResponsesRequestPrefix, audited_request, record_attempt, record_stream, record_usage
from app.models.token_progress import StreamingTokenProgress
from app.models.stream_normalizer import StreamDeltaNormalizer
from app.models.protocol import (
    ModelResponse,
    ProgressCallback,
    TextDeltaCallback,
    ThinkingDeltaCallback,
    ToolCall,
    ToolResult,
)


class ProviderStreamError(RuntimeError):
    """Provider 流式协议异常，不能伪装成正常模型响应。

    ``retryable`` 明确告诉重试层这个失败是不是瞬时故障。协议/参数类失败
    （例如网关拒绝非法输入）是确定性的，重试只会重复同一个失败；中途断流
    这类失败才值得退避重试。默认 False：宁可不重试，也不要让确定的错误
    反复打满重试预算。
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


# SDK 状态机要求首个事件必须是 response.created，否则抛这个前缀的 RuntimeError。
# 部分网关（Codex 风格代理、自建转发）会跳过它直接推标准增量事件，事件名各不相同，
# 因此只匹配前缀、不绑定 before 后面挂的是哪一个。
_MISSING_CREATED_MARKER = "Expected to have received `response.created` before"

# SDK 在流里没看到 response.completed 时抛这个。网关改用 response.failed 收尾时，
# typed 流不会把失败事件转发给消费者，只剩这句泛化文案 —— 真实原因必须重跑原始流
# 才能拿到，否则用户只会看到 "gateway 没发完成事件" 这种指不到病根的报错。
_MISSING_COMPLETED_MARKER = "Didn't receive a `response.completed` event"


def _is_sdk_stream_state_error(exc: BaseException) -> bool:
    """Recognize SDK accumulator failures, never application/callback attribute errors."""
    if isinstance(exc, AttributeError):
        if exc.name != "append" or exc.obj is not None:
            return False
    elif isinstance(exc, TypeError):
        if str(exc) != "'NoneType' object is not subscriptable":
            return False
    elif isinstance(exc, AssertionError):
        # SDK 累加器在 output/content 缺失时用裸 assert 兜底（如
        # ``assert output.type == "message"``），没有消息文本。和 IndexError 同源：
        # 网关事件序列不全，不是业务断言，必须同样改走原始流重跑。
        if str(exc) != "":
            return False
    elif not isinstance(exc, IndexError):
        return False
    tb = exc.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:
        tb = tb.tb_next
    return (
        tb.tb_frame.f_globals.get("__name__") == "openai.lib.streaming.responses._responses"
        and tb.tb_frame.f_code.co_name in {"accumulate_event", "handle_event"}
    )


class _SynthesizedResponse:
    """原始流缺少 response.completed 时，用已累积内容拼出的等价响应。

    网关只推增量事件、不发终止事件时，不能把已经流式收到的正文和工具调用丢掉
    ——那会让上层误判成"模型没有输出"。这里把累积到的事件封装成正常解析逻辑
    能直接消费的最终响应，status 标为 incomplete 以如实反映协议不完整。
    """

    def __init__(self, items: list[Any], usage: Any, model: Optional[str]):
        self.output = items
        self.usage = usage
        self.status = "incomplete"
        self.incomplete_details = None
        self.model = model


_MISSING_TOOL_OUTPUT = "[历史中的工具结果缺失，状态未知，请勿假设工具已执行]"


# 网关用这些事件替代 response.completed 来报告失败。SDK 的 typed 流不把它们
# 转发给消费者，只有原始流能看到。
_STREAM_FAILURE_EVENT_TYPES = frozenset({
    "response.failed", "response.error", "error",
})

# 明确表示 "服务端瞬时故障" 的失败码。命中即退避重试；未知或参数校验类失败码
# 按确定性错误处理（重试只会重复同一个失败，白等一个退避周期）。
_RETRYABLE_STREAM_FAILURE_CODES = frozenset({
    "server_error", "internal_error", "overloaded", "overloaded_error",
    "rate_limit_exceeded", "rate_limit", "timeout", "unavailable",
    "service_unavailable", "upstream_stream_read_error",
})

# 失败消息里出现这些字眼同样按瞬时故障处理。
_RETRYABLE_STREAM_FAILURE_MARKERS = (
    "overload", "rate limit", "timed out", "timeout",
    "temporarily unavailable", "server error", "try again",
)


def _stream_failure(event: Any) -> tuple[str, bool] | None:
    """把流式失败事件解析成 ``(原因文本, 是否可按瞬时故障重试)``。

    非失败事件返回 None。原因文本优先取网关给的 ``error.code`` /
    ``error.message``，这样上层看到的是 "annotations 非法" 这类真实病因，
    而不是 SDK 那句泛化的 "Didn't receive a response.completed event"。
    """
    if getattr(event, "type", None) not in _STREAM_FAILURE_EVENT_TYPES:
        return None
    response = getattr(event, "response", None)
    error = getattr(response, "error", None) if response is not None else None
    if error is None:
        error = getattr(event, "error", None)
    code = getattr(error, "code", None) if error is not None else None
    if code is None:
        code = getattr(event, "code", None)
    message = getattr(error, "message", None) if error is not None else None
    if message is None:
        message = getattr(event, "message", None)
    detail = " | ".join(str(part) for part in (code, message) if part) or "网关未提供失败详情"
    retryable = (
        str(code).lower() in _RETRYABLE_STREAM_FAILURE_CODES
        if code is not None else False
    ) or any(
        marker in str(message).lower() for marker in _RETRYABLE_STREAM_FAILURE_MARKERS
    )
    return detail, retryable


# Responses API 输入接受这几个 content part 字段。annotations / logprobs 是
# 网关在输出里附带的：给数组（含空数组）没问题，但给 null 会被直接拒绝
# ("Invalid type for 'input[N].content[0].annotations': expected an array of
# objects, but got null instead")，且错误以 response.failed 形式返回。因此这里
# 不是一刀切删掉这两个字段，而是保留非 null 值、只剔除 null；parsed / phase
# 等纯输出字段则整体丢弃（输入不接受，且没有回放价值）。
_CONTENT_PART_ALLOWED_KEYS = frozenset({
    "type", "text", "image_url", "detail", "refusal", "file_id", "file_data",
    "filename", "annotations", "logprobs",
})


def _sanitize_content_parts(parts: Any) -> Any:
    """清理 message item 的 content 数组：只保留输入接受的字段。

    网关流式返回的 assistant message 带 annotations=null / logprobs=null /
    parsed=null 这类残留字段。它们既不是输入必需的，也没有回放价值，却会在
    下一轮请求里被网关判为非法输入。这里统一剥离；值为 None 的字段一并去掉。
    非列表项原样返回，交给调用方的既有逻辑处理。
    """
    if not isinstance(parts, list):
        return parts
    cleaned: list[Any] = []
    for part in parts:
        if isinstance(part, dict):
            cleaned.append({
                key: value for key, value in part.items()
                if key in _CONTENT_PART_ALLOWED_KEYS and value is not None
            })
        else:
            cleaned.append(part)
    return cleaned


def _repair_responses_tool_pairs(items: list[dict]) -> list[dict]:
    """返回满足 Responses API 工具调用配对约束的新列表。

    历史会话可能因中断或旧版持久化损坏而丢失 function_call_output。
    给悬空调用补一个合成结果；同时丢弃没有调用方的孤立结果。这里不修改
    session.messages，避免模型输入清理意外改写审计历史。
    """
    call_ids = {
        item.get("call_id")
        for item in items
        if item.get("type") == "function_call" and item.get("call_id")
    }
    output_ids = {
        item.get("call_id")
        for item in items
        if item.get("type") == "function_call_output" and item.get("call_id")
    }
    # 保留原顺序：在每个 function_call 后插入缺失的结果，避免把旧调用的
    # 合成 output 统一堆到当前用户消息之后。
    repaired: list[dict] = []
    for item in items:
        item_type = item.get("type")
        call_id = item.get("call_id")
        if item_type == "function_call":
            repaired.append(item)
            if call_id:
                if call_id not in output_ids:
                    repaired.append({
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": _MISSING_TOOL_OUTPUT,
                    })
        elif item_type != "function_call_output" or call_id in call_ids:
            repaired.append(item)
    return repaired


class OpenAIAdapter:
    """走 OpenAI Responses API 的 adapter,用于 GPT-5 等 OpenAI 原生模型。"""

    def __init__(self, cfg: LLMConfig):
        from openai import OpenAI

        self._cfg = cfg
        self._raw_stream_required = bool(cfg.base_url)
        self._request_prefix = ResponsesRequestPrefix()
        if not cfg.api_key:
            raise RuntimeError("openai provider 需要 OPENAI_API_KEY")

        kwargs: dict[str, Any] = {"timeout": cfg.timeout_seconds, "api_key": cfg.api_key, "max_retries": 0}
        if cfg.base_url:
            kwargs["base_url"] = cfg.base_url
        self._client = OpenAI(**kwargs)

    @property
    def model(self) -> str:
        return self._cfg.model

    @property
    def provider(self) -> str:
        return "openai"

    def _base_params(self, messages: list[dict], temperature: Optional[float],
                     system: Optional[str]) -> dict[str, Any]:
        # 转换后统一修复工具调用配对。旧会话可能因中断或旧版持久化
        # 损坏而缺少 output；上下文切分也可能留下孤立 output。
        cleaned_input = _repair_responses_tool_pairs(
            _convert_messages_to_responses_format(messages)
        )

        params: dict[str, Any] = {
            "model": self._cfg.model,
            "input": cleaned_input,
            "temperature": self._cfg.temperature if temperature is None else temperature,
        }
        if system and self.model.startswith("gpt-6.2-"):
            # GPT-6.2 processes top-level instructions after the cacheable input.
            cleaned_input.insert(0, {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": system}],
            })
        elif system:
            params["instructions"] = system
        if self._cfg.top_p is not None:
            params["top_p"] = self._cfg.top_p
        if self._cfg.reasoning_effort is not None:
            # Responses API 的字段是 reasoning={"effort": ...}，不是
            # Chat Completions 风格的顶级 reasoning_effort。
            params["reasoning"] = {"effort": self._cfg.reasoning_effort}
        if "responses_lite" in self._cfg.capabilities:
            params.setdefault("reasoning", {})["context"] = "all_turns"
        return params

    def _responses_sdk_params(self, params: dict[str, Any]) -> dict[str, Any]:
        if "responses_lite" not in self._cfg.capabilities:
            return params
        sdk_params = dict(params)
        # Pass the provider extension through older SDK versions as well.
        sdk_params["extra_body"] = {"reasoning": sdk_params.pop("reasoning")}
        return sdk_params

    def chat(self, messages: list[dict], temperature: Optional[float] = None) -> str:
        """简单对话,不带工具。返回纯文本。"""
        params = self._base_params(messages, temperature, system=None)
        resp = self._client.responses.create(**self._responses_sdk_params(params))
        # SDK 提供 output_text 便捷属性,自动拼接所有 text 段
        return getattr(resp, "output_text", "") or ""

    @audited_request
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
        reasoning_effort_override: Optional[str] = None,
        _use_raw_stream: bool = False,
        prompt_cache_key: Optional[str] = None,
    ) -> ModelResponse:
        """带工具调用的完整对话,供 Agent 循环使用。"""
        _use_raw_stream = _use_raw_stream or self._raw_stream_required
        max_tokens = max_tokens or self._cfg.max_tokens
        params = self._base_params(messages, temperature, system)
        if prompt_cache_key:
            params["prompt_cache_key"] = prompt_cache_key
        if reasoning_effort_override is not None:
            params.setdefault("reasoning", {})["effort"] = reasoning_effort_override
        params["max_output_tokens"] = max_tokens
        if tools:
            # Responses API 的工具定义是扁平结构,直接 name / parameters,不嵌套 function
            params["tools"] = [_to_responses_tool(t) for t in tools]
        self._request_prefix.record(params, base_url=getattr(self._client, "base_url", self._cfg.base_url))
        params = self._responses_sdk_params(params)

        # ── 流式累积状态 ────────────────────────────────────────────────────
        # 输入 token 只能在服务端 usage 到达时确定。Responses API 通常只在
        # response.completed 返回真值；在此之前显示 0，避免把粗略字符估算误标成
        # 已消费 token（例如 planning 一上来固定显示 3.9k）。
        in_tokens = 0
        out_tokens = 0
        progress = StreamingTokenProgress(on_progress, in_tokens)
        normalizer = StreamDeltaNormalizer()
        streamed_text_parts: list[str] = []
        completed_items: dict[int, Any] = {}
        saw_reasoning_delta = False
        progress.emit(force=True)

        # 流式事件中累计正文、reasoning summary 和 function arguments。厂商通常只在
        #结束时返回真实 usage，期间用增量估算让 spinner 持续变化。
        def consume_event(event: Any) -> Any | None:
            nonlocal in_tokens, out_tokens, saw_reasoning_delta
            etype = getattr(event, "type", None)
            delta_text = getattr(event, "delta", "") or ""
            response = getattr(event, "response", None)
            event_usage = getattr(response, "usage", None) if response is not None else None
            if response is not None:
                record_usage(event_usage, provider="openai", response=response)
            if event_usage is not None:
                event_input = getattr(event_usage, "input_tokens", None)
                event_output = getattr(event_usage, "output_tokens", None)
                if event_input is not None:
                    in_tokens = event_input
                if event_output is not None:
                    out_tokens = event_output
                progress.set_usage(input_tokens=event_input, output_tokens=event_output)
            if etype == "response.output_text.delta":
                delta_text = normalizer.normalize("output_text", delta_text)
                if delta_text:
                    streamed_text_parts.append(delta_text)
                    if on_text_delta:
                        on_text_delta(delta_text)
                    progress.add_text(delta_text)
            elif etype in {
                "response.reasoning_text.delta", "response.reasoning_summary_text.delta",
            }:
                saw_reasoning_delta = True
                delta_text = normalizer.normalize("reasoning", delta_text)
                if delta_text:
                    if on_thinking_delta:
                        on_thinking_delta(delta_text)
                    progress.add_reasoning(delta_text)
            elif etype in {
                "response.function_call_arguments.delta", "response.custom_tool_call_input.delta",
            }:
                progress.add_text(normalizer.normalize("tool_arguments", delta_text))
            elif etype == "response.output_item.done":
                item = getattr(event, "item", None)
                index = getattr(event, "output_index", None)
                if item is not None and isinstance(index, int):
                    completed_items[index] = item
            return response if etype in {"response.completed", "response.incomplete"} else None

        try:
            if _use_raw_stream:
                final = None
                last_response = None
                failure: tuple[str, bool] | None = None
                raw_stream = self._client.responses.create(**params, stream=True)
                record_stream(raw_stream)
                try:
                    with close_on_cancel(cancel, raw_stream):
                        for event in raw_stream:
                            if cancel is not None:
                                cancel.raise_if_cancelled()
                            if failure is None:
                                failure = _stream_failure(event)
                            completed = consume_event(event)
                            if completed is not None:
                                final = completed
                            # 有些网关只在增量事件上带 response 外壳，没有 completed。
                            # 记下最后见到的一个，供兜底取 usage / model。
                            candidate = getattr(event, "response", None)
                            if candidate is not None:
                                last_response = candidate
                finally:
                    close = getattr(raw_stream, "close", None)
                    if callable(close):
                        close()
                if failure is not None:
                    # 网关用 response.failed 收尾：这是真失败，不能拿累积的半截
                    # 内容伪装成完成。把网关给的原因透出去，并按失败码决定是否
                    # 值得退避重试。
                    detail, retryable = failure
                    raise ProviderStreamError(
                        f"OpenAI Responses 流以失败终止: {detail}",
                        retryable=retryable,
                    )
                if final is None:
                    # 网关没发 response.completed：不丢已收到的内容，用累积结果兜底。
                    recovered = [
                        completed_items[i] for i in sorted(completed_items)
                    ]
                    if not recovered and not streamed_text_parts:
                        raise ProviderStreamError(
                            "OpenAI Responses 原始流既无 response.completed，"
                            "也未收到任何可用内容，网关协议不完整",
                            retryable=True,
                        )
                    final = _SynthesizedResponse(
                        items=recovered,
                        usage=getattr(last_response, "usage", None),
                        model=getattr(last_response, "model", None),
                    )
            else:
                with self._client.responses.stream(**params) as stream:
                    record_stream(stream)
                    with close_on_cancel(cancel, stream):
                        for event in stream:
                            if cancel is not None:
                                cancel.raise_if_cancelled()
                            consume_event(event)
                        if cancel is not None:
                            cancel.raise_if_cancelled()
                        # 仍在 with 内取最终响应：stream 关闭后 SDK 不保证还能取到。
                        final = stream.get_final_response()
        except ProviderStreamError:
            # Already classified by the raw stream parser. Rewrapping would erase
            # retryability (notably for rate_limit_exceeded, a RuntimeError subclass).
            raise
        except (RuntimeError, IndexError, AttributeError, TypeError, AssertionError) as exc:
            if cancel is not None:
                cancel.raise_if_cancelled()
            sdk_state_error = _is_sdk_stream_state_error(exc)
            if isinstance(exc, (IndexError, AttributeError, TypeError, AssertionError)) and not sdk_state_error:
                raise
            # SDK 状态机异常通常来自代理的事件顺序不兼容；不能返回空的正常响应，
            # 否则 Orchestrator 会误判为任务完成并停止继续处理。
            # 凡是「首个事件不是 response.created」都走原始流兼容解析 —— 网关漏掉
            # response.created 时，后面挂的事件名可能是 codex.* 也可能是标准事件
            # （response.output_text.delta 等），根因相同，不该区别对待。
            message = str(exc)
            # 漏 response.created（SDK 状态机直接报错）和漏 response.completed
            # （SDK 吞掉 response.failed 后只剩泛化文案）根因相同：typed 流看不全
            # 网关事件。都改走原始流重跑，既能拿到真实失败原因，也能兜住内容。
            # 漏 output_item.added / content_part.added 时，SDK 会按尚不存在的
            # 下标取 output/content；仅 SDK 状态机自身的越界也走这一次回退。
            # output/content 为 null 时也会在 SDK 的 append 处失败，原始流
            # 无需该累积列表。仅按 traceback 来源和属性名匹配，不吞回调异常。
            # 同样覆盖直接对 null 做下标访问的状态机 TypeError。
            if not _use_raw_stream and (
                sdk_state_error
                or _MISSING_CREATED_MARKER in message
                or _MISSING_COMPLETED_MARKER in message
            ):
                self._raw_stream_required = True
                record_attempt(status="stream_fallback")
                return self.create_message(
                    messages=messages,
                    tools=tools,
                    system=system,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    on_progress=on_progress,
                    on_text_delta=on_text_delta,
                    on_thinking_delta=on_thinking_delta,
                    cancel=cancel,
                    reasoning_effort_override=reasoning_effort_override,
                    _use_raw_stream=True,
                    prompt_cache_key=prompt_cache_key,
                )
            if _MISSING_CREATED_MARKER in message or "rate_limit" in message.lower():
                raise ProviderStreamError(
                    f"OpenAI Responses 流式协议异常: {message}",
                    retryable="rate_limit" in message.lower(),
                ) from exc
            raise

        # ── 从 final.output 解析最终结果 ────────────────────────────────────
        # output 是混合 item 列表:可能含 ResponseOutputMessage 与
        # ResponseFunctionToolCall。用 model_dump() 转 dict 方便后续 JSON 化与回放。
        output_items: list[dict] = []
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        final_items = final.output or [completed_items[i] for i in sorted(completed_items)]
        for item in final_items:
            item_type = getattr(item, "type", None)
            if (getattr(final, "status", None) == "incomplete"
                    and not isinstance(final, _SynthesizedResponse)
                    and item_type == "function_call" and getattr(item, "status", None) != "completed"):
                continue
            item_dict = item.model_dump() if hasattr(item, "model_dump") else dict(item)
            output_items.append(item_dict)

            if item_type == "message":
                # message item 的 content 是一个列表,每项可能是 output_text / refusal
                for part in getattr(item, "content", []) or []:
                    if getattr(part, "type", None) == "output_text":
                        text_parts.append(getattr(part, "text", "") or "")
                    elif getattr(part, "type", None) == "refusal":
                        text_parts.append(getattr(part, "refusal", "") or "")
            elif item_type == "function_call":
                # 工具调用项:call_id 用于回传结果时对应,arguments 是 JSON 字符串
                call_id = getattr(item, "call_id", "")
                name = getattr(item, "name", "")
                args_raw = getattr(item, "arguments", "") or "{}"
                try:
                    args = json.loads(args_raw)
                except json.JSONDecodeError:
                    args = {}
                tool_calls.append(ToolCall(id=call_id, name=name, arguments=args))

        # 如果流式输出了文本但 final.output 没有对应的 message item，恢复文本。
        # 某些推理模型在高推理强度下可能 status 不是 "completed" 但确实输出了文本。
        if not text_parts and streamed_text_parts:
            recovered_text = "".join(streamed_text_parts)
            text_parts.append(recovered_text)
            output_items.append({
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": recovered_text}],
            })

        # 真实 usage 覆盖估算值(若 SDK 提供)
        usage_obj = getattr(final, "usage", None)
        if usage_obj is not None:
            in_tokens = getattr(usage_obj, "input_tokens", in_tokens) or in_tokens
            out_tokens = getattr(usage_obj, "output_tokens", progress.output_tokens)
            if out_tokens is None:
                out_tokens = progress.output_tokens
            progress.set_usage(
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                force=True,
                final=True,
            )
        else:
            out_tokens = progress.output_tokens

        output_types = [item.get("type", "unknown") for item in output_items]
        record_usage(usage_obj, provider="openai", response=final)
        empty_result = not text_parts and not tool_calls
        if empty_result:
            effort = reasoning_effort_override or self._cfg.reasoning_effort
            if (reasoning_effort_override is None and effort not in (None, "none")
                    and getattr(usage_obj, "output_tokens", None) == 0
                    and getattr(final, "status", None) == "completed"):
                # An explicit empty completion can be a gateway quirk. Avoid replaying
                # the prompt after the provider already produced output or usage is unknown.
                fallback_effort = (
                    "low" if output_types and effort in ("medium", "high", "xhigh", "max")
                    else "none"
                )
                record_attempt(status="empty_fallback")
                retry = self.create_message(
                    messages=messages,
                    tools=tools,
                    system=system,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    on_progress=on_progress,
                    on_text_delta=on_text_delta,
                    on_thinking_delta=on_thinking_delta,
                    cancel=cancel,
                    reasoning_effort_override=fallback_effort,
                    prompt_cache_key=prompt_cache_key,
                )
                if not retry.text.strip() and not retry.tool_calls:
                    retry_types = [
                        item.get("type", "unknown") for item in retry.provider_payload
                    ]
                    raise ProviderStreamError(
                        "OpenAI Responses 降低推理强度后仍无正文或工具调用"
                        f" (status={retry.finish_reason}, output_types={retry_types})"
                    )
                retry.usage["input_tokens"] += in_tokens
                from app.models.cache_usage import cache_usage
                for key, value in cache_usage(usage_obj, provider="openai").items():
                    retry.usage[key] = retry.usage.get(key, 0) + value
                retry.usage["output_tokens"] += out_tokens
                return retry
            status = getattr(final, "status", None)
            details = getattr(final, "incomplete_details", None)
            reason = getattr(details, "reason", None) if details is not None else None
            raise ProviderStreamError(
                "OpenAI Responses 仅返回推理内容或空输出、没有正文或工具调用"
                f" (status={status}, reason={reason}, output_types={output_types}, "
                f"reasoning_delta={saw_reasoning_delta})"
            )

        from app.models.cache_usage import cache_usage
        return ModelResponse(
            text="".join(text_parts),
            tool_calls=tool_calls,
            usage={"input_tokens": in_tokens, "output_tokens": out_tokens, **cache_usage(usage_obj, provider="openai")},
            # provider_payload 是 list,Runtime 用 messages.extend 追加。
            # Responses API 把 message item 与 function_call item 拆开放,
            # 下一轮把这些 item 原样作为 input 一起发,模型才能理解上下文。
            provider_payload=output_items,
            finish_reason=getattr(final, "status", None),
            # 真实模型 ID:同 Anthropic 的 message.model,代理静默映射时这里
            # 会和请求时写的 model 不同,把它向上暴露
            actual_model=getattr(final, "model", None),
        )

    @staticmethod
    def format_tool_results(results: list[ToolResult]) -> list[dict]:
        """把工具执行结果转成 Responses API 的 function_call_output input items。

        Responses API 规定:
          - 每个工具结果是一条独立的 input item,type=function_call_output
          - call_id 必须对应上一轮 function_call item 的 call_id
          - output 是工具输出字符串(Responses API 不区分 is_error,错误信息
            直接写在 output 里加 ERROR 前缀让模型识别)
        """
        return [
            {
                "type": "function_call_output",
                "call_id": r.tool_call_id,
                "output": (
                    [{"type": "input_text", "text": r.output},
                     *(image.to_content_block() for image in r.images)]
                    if r.images and not r.is_error else
                    (f"ERROR: {r.output}" if r.is_error else r.output)
                ),
            }
            for r in results
        ]


def _to_responses_tool(t: dict) -> dict:
    """把 Anthropic 风格 input_schema 工具描述转成 Responses API 的扁平结构。

    Anthropic / 内部统一格式:
        {"name": ..., "description": ..., "input_schema": {...}}
    Responses API 期望:
        {"type": "function", "name": ..., "description": ..., "parameters": {...}}
    """
    return {
        "type": "function",
        "name": t["name"],
        "description": t.get("description", ""),
        "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
    }


def _convert_messages_to_responses_format(messages: list[dict]) -> list[dict]:
    """将 Anthropic/通用消息格式转换为 OpenAI Responses API 格式。

    AgentLab 内部使用混合格式:
      - 用户消息: {"role": "user", "content": "..."}
      - Anthropic assistant: {"role": "assistant", "content": [{"type": "text", ...}, {"type": "tool_use", ...}]}
      - Anthropic tool_result: {"role": "user", "content": [{"type": "tool_result", ...}]}
      - OpenAI Responses items: {"type": "message", "role": "assistant", "content": [...]}

    Responses API 需要的格式:
      - 用户文本: {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "..."}]}
      - Assistant 文本: {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "..."}]}
      - 工具调用: {"type": "function_call", "call_id": "...", "name": "...", "arguments": {...}}
      - 工具结果: {"type": "function_call_output", "call_id": "...", "output": "..."}
    """
    from app.models.append_prefix import INSTRUCTION

    result = []

    for msg in messages:
        if msg.get(INSTRUCTION):
            # OAuth reconstructs this as a wire-format developer message itself.
            continue
        # 如果已经是 Responses API 格式 (有 type 字段), 清理并验证
        if "type" in msg:
            msg_type = msg.get("type")

            # reasoning: 推理过程，丢弃（Responses API 不接受作为输入）
            if msg_type == "reasoning":
                continue

            # function_call: 工具调用，保留必需字段
            if msg_type == "function_call":
                cleaned = {
                    "type": "function_call",
                    "call_id": msg.get("call_id", ""),
                    "name": msg.get("name", ""),
                    "arguments": msg.get("arguments", "{}"),
                }
                result.append(cleaned)
                continue

            # function_call_output: 工具结果，保留必需字段
            if msg_type == "function_call_output":
                output = msg.get("output", "")
                if isinstance(output, list):
                    output = [
                        {"type": "input_image", "image_url": image_block_to_data_url(item)}
                        if item.get("type") == "image" else item
                        for item in output
                    ]
                cleaned = {
                    "type": "function_call_output",
                    "call_id": msg.get("call_id", ""),
                    "output": output,
                }
                result.append(cleaned)
                continue

            # message: 用户或助手消息，保留
            if msg_type == "message":
                # 移除内部字段
                cleaned = {k: v for k, v in msg.items()
                          if not k.startswith("_agentlab_")
                          and k not in ('parsed_arguments', 'status', 'namespace',
                                      'internal_chat_message_metadata_passthrough',
                                      'metadata', 'id', 'summary', 'encrypted_content',
                                      'phase')}

                # 规范化 content: Responses API 要求 content 必须是数组
                if "content" in cleaned:
                    content = cleaned["content"]
                    if isinstance(content, str):
                        # 字符串转数组（根据 role 决定 input_text 或 output_text）
                        msg_role = cleaned.get("role", "user")
                        text_type = "output_text" if msg_role == "assistant" else "input_text"
                        cleaned["content"] = [{"type": text_type, "text": content}]
                    elif isinstance(content, list):
                        # 已经是数组：清掉网关流式残留的 annotations / logprobs /
                        # parsed / phase 等回灌会被拒的字段（含值为 None 的）。
                        cleaned["content"] = _sanitize_content_parts(content)
                    else:
                        # 其他类型（如None），转空数组
                        cleaned["content"] = []

                result.append(cleaned)
                continue

            # 其他未知类型：跳过
            continue

        role = msg.get("role")
        content = msg.get("content")

        # 处理用户消息
        if role == "user":
            if isinstance(content, str):
                # 简单文本消息
                result.append({
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": content}]
                })
            elif isinstance(content, list):
                # 多模态内容 (文本 + 图片) 或 工具结果
                converted_content = []
                tool_results = []

                for item in content:
                    if isinstance(item, dict):
                        item_type = item.get("type")
                        if item_type == "text":
                            converted_content.append({"type": "input_text", "text": item.get("text", "")})
                        elif item_type == "image":
                            # 内部图片块可能是受控 file 引用，也兼容旧版 base64；
                            # 发请求时才读取编码，SQLite 中不会保存大段 base64。
                            converted_content.append({
                                "type": "input_image",
                                "image_url": image_block_to_data_url(item),
                            })
                        elif item_type == "tool_result":
                            # Anthropic tool_result 转为 Responses API function_call_output
                            tool_results.append({
                                "type": "function_call_output",
                                "call_id": item.get("tool_use_id", ""),
                                "output": item.get("content", "") if isinstance(item.get("content"), str) else str(item.get("content", ""))
                            })
                        else:
                            # 其他类型尝试直接保留
                            converted_content.append(item)

                # 如果有普通内容，添加为 message
                if converted_content:
                    result.append({
                        "type": "message",
                        "role": "user",
                        "content": converted_content
                    })

                # 如果有工具结果，添加为 function_call_output items
                result.extend(tool_results)

        # 处理 assistant 消息
        elif role == "assistant":
            if isinstance(content, str):
                # 简单文本回复
                result.append({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content}]
                })
            elif isinstance(content, list):
                # Anthropic 格式: content 是 block 列表
                text_blocks = []
                tool_calls = []

                for block in content:
                    if isinstance(block, dict):
                        block_type = block.get("type")
                        if block_type == "text":
                            text_blocks.append({"type": "output_text", "text": block.get("text", "")})
                        elif block_type == "tool_use":
                            # Anthropic tool_use 转为 Responses API function_call
                            # 注意: arguments 必须是 JSON 字符串, 不是对象
                            tool_calls.append({
                                "type": "function_call",
                                "call_id": block.get("id", ""),
                                "name": block.get("name", ""),
                                "arguments": json.dumps(block.get("input", {}))
                            })

                # 添加 assistant message (文本部分)
                if text_blocks:
                    result.append({
                        "type": "message",
                        "role": "assistant",
                        "content": text_blocks
                    })

                # 添加 function_call items (工具调用)
                result.extend(tool_calls)

    return result
