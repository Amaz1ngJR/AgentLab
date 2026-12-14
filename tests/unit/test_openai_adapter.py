"""离线测试：OpenAI Responses API adapter。用 mock 替代真实 HTTP 调用。

OpenAI Responses API 的关键差异需要 mock 反映:
  - client.responses.stream(...) 返回上下文管理器,支持 for event in stream
  - 流式事件 type 是 "response.output_text.delta" 这种串
  - stream.get_final_response() 返回 Response 对象,有 output (list of items)
    和 usage (.input_tokens / .output_tokens)
  - output item 类型: type=message 含 content (output_text part 列表),
    或 type=function_call (call_id, name, arguments JSON 字符串)
"""
import pytest
from unittest.mock import MagicMock, patch

from app.config.schemas import LLMConfig
from app.attachments import build_user_content
from app.models.openai_adapter import (
    OpenAIAdapter,
    ProviderStreamError,
    _MISSING_TOOL_OUTPUT,
    _convert_messages_to_responses_format,
    _repair_responses_tool_pairs,
    _sanitize_content_parts,
    _stream_failure,
)
from app.models.protocol import ToolResult


def _cfg() -> LLMConfig:
    return LLMConfig(
        provider="openai",
        model="gpt-5",
        base_url=None,
        api_key="sk-test",
        auth_token=None,
        temperature=0.2,
        top_p=None,
        context_size=None,
        timeout_seconds=30,
        stream=False,
    )


@pytest.mark.parametrize("lite", [False, True])
@pytest.mark.parametrize("model", ["gpt-5", "gpt-6.2-astra"])
def test_responses_request_preserves_cacheable_instructions_and_reasoning_context(lite, model):
    import json

    import httpx
    from openai import OpenAI

    bodies = []

    def handle(request):
        body = json.loads(request.content)
        bodies.append(body)
        if body.get("stream"):
            event = {"type": "response.completed", "response": {
                "status": "completed", "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "OK"}]}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=f"data: {json.dumps(event)}\n\n")
        return httpx.Response(200, json={"output": []})

    cfg = _cfg()
    cfg.model = model
    cfg.reasoning_effort = "high"
    cfg.capabilities = ["responses_lite"] if lite else []
    client = OpenAI(api_key=cfg.api_key, http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    with client, patch("openai.OpenAI", return_value=client):
        adapter = OpenAIAdapter(cfg)
        adapter.chat([])
        messages = [{"role": "user", "content": "First request"}]
        adapter.create_message(messages, system="Reusable system prompt",
                               reasoning_effort_override="medium", _use_raw_stream=True)
        adapter.create_message([*messages, {"role": "user", "content": "Follow-up"}],
                               system="Reusable system prompt",
                               reasoning_effort_override="medium", _use_raw_stream=True)
    context = {"context": "all_turns"} if lite else {}
    assert [body["reasoning"] for body in bodies] == [
        {"effort": "high", **context}, {"effort": "medium", **context}, {"effort": "medium", **context},
    ]
    first, second = bodies[1:]
    assert second["input"][:-1] == first["input"]
    assert messages == [{"role": "user", "content": "First request"}]
    if model == "gpt-6.2-astra":
        for body in (first, second):
            assert "instructions" not in body
            assert body["input"][0] == {
                "type": "message", "role": "developer",
                "content": [{"type": "input_text", "text": "Reusable system prompt"}],
            }
    else:
        assert first["instructions"] == second["instructions"] == "Reusable system prompt"
        assert first["input"][0]["role"] == "user"


def _output_text_part(text: str) -> MagicMock:
    """构造 message item 内的一个 output_text content part。"""
    part = MagicMock()
    part.type = "output_text"
    part.text = text
    return part


def _message_item(text: str) -> MagicMock:
    """构造 type=message 的 output item。"""
    item = MagicMock()
    item.type = "message"
    item.content = [_output_text_part(text)]
    item.model_dump.return_value = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }
    return item


def _refusal_item(text: str) -> MagicMock:
    part = MagicMock()
    part.type = "refusal"
    part.refusal = text
    item = MagicMock()
    item.type = "message"
    item.content = [part]
    item.model_dump.return_value = {
        "type": "message", "role": "assistant",
        "content": [{"type": "refusal", "refusal": text}],
    }
    return item


def _function_call_item(call_id: str, name: str, arguments_json: str) -> MagicMock:
    """构造 type=function_call 的 output item。"""
    item = MagicMock()
    item.type = "function_call"
    item.call_id = call_id
    item.name = name
    item.arguments = arguments_json
    item.model_dump.return_value = {
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": arguments_json,
    }
    return item


def _reasoning_item() -> MagicMock:
    item = MagicMock()
    item.type = "reasoning"
    item.model_dump.return_value = {"type": "reasoning", "summary": []}
    return item


def _delta_event(text: str) -> MagicMock:
    """构造 response.output_text.delta 流式事件。

    SDK 的 delta 类事件不带 response 外壳（只有 created/completed 带），显式置
    None，否则 MagicMock 会自动造出 response.usage 污染真实 usage 断言。
    """
    ev = MagicMock()
    ev.type = "response.output_text.delta"
    ev.delta = text
    ev.response = None
    return ev


def _reasoning_delta_event(text: str, *, summary: bool = False) -> MagicMock:
    ev = MagicMock()
    ev.type = (
        "response.reasoning_summary_text.delta"
        if summary else "response.reasoning_text.delta"
    )
    ev.delta = text
    ev.response = None
    return ev


def _output_item_done_event(item: MagicMock, index: int = 0) -> MagicMock:
    event = MagicMock()
    event.type = "response.output_item.done"
    event.item = item
    event.output_index = index
    event.response = None
    return event


def _completed_event(final: MagicMock) -> MagicMock:
    event = MagicMock()
    event.type = "response.completed"
    event.response = final
    return event


def _function_args_delta_event(text: str) -> MagicMock:
    ev = MagicMock()
    ev.type = "response.function_call_arguments.delta"
    ev.delta = text
    ev.response = None
    return ev


class _FakeStream:
    """模拟 client.responses.stream() 返回的上下文管理器。

    SDK 真实对象支持: with ... as s: for event in s: ...; s.get_final_response()
    """

    def __init__(self, events: list, final: MagicMock):
        self._events = events
        self._final = final

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def __iter__(self):
        return iter(self._events)

    def get_final_response(self):
        return self._final


def _build_final(output_items: list, in_tokens: int = 12, out_tokens: int = 8) -> MagicMock:
    """构造 stream.get_final_response() 返回的 Response 对象。"""
    final = MagicMock()
    final.output = output_items
    final.usage = MagicMock()
    final.usage.input_tokens = in_tokens
    final.usage.output_tokens = out_tokens
    final.status = "completed"
    return final


def test_file_image_converts_to_responses_input_image(tmp_path, monkeypatch):
    from app import attachments
    from app.attachments import AttachmentStore
    monkeypatch.setattr(attachments, "DEFAULT_ATTACHMENT_ROOT", tmp_path)
    from PIL import Image
    image_path = tmp_path / "source.png"
    Image.new("RGB", (4, 4), "red").save(image_path)
    attachment = AttachmentStore(tmp_path).add_path(
        "s1", image_path, workspace_root=tmp_path,
    )
    converted = _convert_messages_to_responses_format([{
        "role": "user",
        "content": build_user_content("看图", [attachment]),
    }])
    blocks = converted[0]["content"]
    assert blocks[0] == {"type": "input_text", "text": "看图"}
    assert blocks[1]["type"] == "input_image"
    assert blocks[1]["image_url"].startswith("data:image/png;base64,")


    cfg = _cfg()
    cfg.reasoning_effort = "high"
    with patch("openai.OpenAI") as MockOpenAI:
        adapter = OpenAIAdapter(cfg)
        params = adapter._base_params(
            [{"role": "user", "content": "solve"}],
            temperature=None,
            system=None,
        )
    assert params["reasoning"] == {"effort": "high"}


def test_reasoning_parameter_omitted_when_not_configured():
    with patch("openai.OpenAI"):
        adapter = OpenAIAdapter(_cfg())
        params = adapter._base_params([], temperature=None, system=None)
    assert "reasoning" not in params


def test_zero_output_usage_with_reasoning_item_retries_with_lower_effort():
    cfg = _cfg()
    cfg.reasoning_effort = "high"
    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.side_effect = [
            _FakeStream([], _build_final([_reasoning_item()], out_tokens=0)),
            _FakeStream([], _build_final([_message_item("OK")], out_tokens=6)),
        ]
        response = OpenAIAdapter(cfg).create_message(
            messages=[{"role": "user", "content": "只回复 OK"}],
            max_tokens=512,
        )

    assert response.text == "OK"
    assert response.usage == {"input_tokens": 24, "output_tokens": 6}
    assert response.provider_payload[0]["type"] == "message"
    assert client.responses.stream.call_args_list[0].kwargs["reasoning"] == {"effort": "high"}
    assert client.responses.stream.call_args_list[1].kwargs["reasoning"] == {"effort": "low"}


def test_empty_final_output_recovers_completed_stream_item():
    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.return_value = _FakeStream(
            [_output_item_done_event(_message_item("OK"))], _build_final([], out_tokens=9),
        )
        response = OpenAIAdapter(_cfg()).create_message(
            messages=[{"role": "user", "content": "test"}],
        )

    assert response.text == "OK"
    assert response.provider_payload[0]["type"] == "message"
    assert client.responses.stream.call_count == 1


def test_empty_final_output_recovers_structured_tool_call():
    tool_item = _function_call_item("call-1", "edit_file", '{"path":"a.py"}')
    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.return_value = _FakeStream(
            [_output_item_done_event(tool_item)], _build_final([], out_tokens=12),
        )
        response = OpenAIAdapter(_cfg()).create_message(
            messages=[{"role": "user", "content": "修复代码"}],
            tools=[{
                "name": "edit_file", "description": "Edit a file",
                "input_schema": {"type": "object", "properties": {}},
            }],
        )

    assert response.tool_calls[0].name == "edit_file"
    assert response.tool_calls[0].arguments == {"path": "a.py"}
    assert response.provider_payload[0]["type"] == "function_call"
    assert client.responses.stream.call_count == 1


def test_empty_final_output_without_output_usage_retries_lower_effort():
    cfg = _cfg()
    cfg.reasoning_effort = "high"
    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.side_effect = [
            _FakeStream([], _build_final([], out_tokens=0)),
            _FakeStream([], _build_final([_message_item("OK")], out_tokens=8)),
        ]
        response = OpenAIAdapter(cfg).create_message(
            messages=[{"role": "user", "content": "test"}],
        )

    assert response.text == "OK"
    assert response.usage["output_tokens"] == 8
    assert client.responses.stream.call_args_list[1].kwargs["reasoning"] == {"effort": "none"}


def test_empty_final_output_still_empty_after_fallback_reports_state():
    cfg = _cfg()
    cfg.reasoning_effort = "high"
    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.side_effect = [
            _FakeStream([], _build_final([], out_tokens=0)),
            _FakeStream([], _build_final([], out_tokens=30)),
        ]
        with pytest.raises(ProviderStreamError, match="空输出") as exc:
            OpenAIAdapter(cfg).create_message(messages=[{"role": "user", "content": "test"}])

    assert "output_types=[]" in str(exc.value)
    assert client.responses.stream.call_count == 2


@pytest.mark.parametrize("status,output_tokens", [("completed", 99), ("incomplete", 0)])
def test_empty_gateway_response_is_audited_without_replaying_prompt(status, output_tokens):
    from types import SimpleNamespace
    from app.models.request_audit import observe_model_requests

    cfg = _cfg()
    cfg.base_url = "https://gateway.example/v1"
    cfg.reasoning_effort = "high"
    final = _build_final([], in_tokens=10000, out_tokens=output_tokens)
    final.id = "resp_gateway"
    final.status = status
    events = []
    with patch("openai.OpenAI") as sdk, observe_model_requests(lambda kind, data: events.append(data)):
        client = sdk.return_value
        client.responses.create.return_value = iter([
            SimpleNamespace(type=f"response.{status}", response=final),
        ])
        with pytest.raises(ProviderStreamError, match="空输出"):
            OpenAIAdapter(cfg).create_message([{"role": "user", "content": "test"}])
        client.responses.create.assert_called_once()
        client.responses.stream.assert_not_called()
        assert sdk.call_args.kwargs["max_retries"] == 0

    assert len(events) == 1
    assert (events[0]["response_id"], events[0]["input_tokens"], events[0]["output_tokens"]) == (
        "resp_gateway", 10000, output_tokens,
    )


def test_streamed_text_survives_missing_final_message_item():
    cfg = _cfg()
    cfg.reasoning_effort = "high"
    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.return_value = _FakeStream(
            [_delta_event("OK")], _build_final([_reasoning_item()]),
        )
        response = OpenAIAdapter(cfg).create_message(
            messages=[{"role": "user", "content": "test"}],
        )

    assert response.text == "OK"
    assert response.provider_payload[-1]["content"][0]["text"] == "OK"
    assert client.responses.stream.call_count == 1


def test_paid_reasoning_only_response_reports_provider_state_without_retry():
    cfg = _cfg()
    cfg.reasoning_effort = "high"
    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.return_value = _FakeStream([], _build_final([_reasoning_item()]))
        with pytest.raises(ProviderStreamError, match="仅返回推理内容") as exc:
            OpenAIAdapter(cfg).create_message(messages=[{"role": "user", "content": "test"}])

    assert "status=completed" in str(exc.value)
    assert "output_types=['reasoning']" in str(exc.value)
    assert client.responses.stream.call_count == 1


def test_refusal_is_returned_as_visible_text_without_reasoning_retry():
    cfg = _cfg()
    cfg.reasoning_effort = "high"
    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.return_value = _FakeStream(
            [], _build_final([_reasoning_item(), _refusal_item("无法协助")]),
        )
        response = OpenAIAdapter(cfg).create_message(
            messages=[{"role": "user", "content": "test"}],
        )

    assert response.text == "无法协助"
    assert client.responses.stream.call_count == 1


def test_create_message_text_only():
    """纯文本回复: 流式 delta 触发 on_text_delta + 最终从 message item 拼出 text。"""
    final = _build_final([_message_item("hello world")])
    stream = _FakeStream(events=[_delta_event("hello "), _delta_event("world")], final=final)

    seen_text: list[str] = []

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = stream

        adapter = OpenAIAdapter(_cfg())
        resp = adapter.create_message(
            messages=[{"role": "user", "content": "hi"}],
            on_text_delta=seen_text.append,
        )

    assert resp.text == "hello world"
    assert resp.tool_calls == []
    assert "".join(seen_text) == "hello world"
    assert resp.usage["input_tokens"] == 12
    assert resp.usage["output_tokens"] == 8


def test_cumulative_text_snapshots_are_not_duplicated():
    final = _build_final([_message_item("目前可确定：蓝屏无信号对应容器退出")])
    stream = _FakeStream(events=[
        _delta_event("目前可确定：蓝屏无信号"),
        _delta_event("目前可确定：蓝屏无信号对应容器退出"),
    ], final=final)
    seen = []
    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = stream
        OpenAIAdapter(_cfg()).create_message(
            messages=[{"role": "user", "content": "分析"}],
            on_text_delta=seen.append,
        )
    assert seen == ["目前可确定：蓝屏无信号", "对应容器退出"]
    assert "".join(seen) == "目前可确定：蓝屏无信号对应容器退出"


    """工具调用: final.output 含 function_call item,被解析成 ToolCall。"""
    final = _build_final([
        _function_call_item("call_abc", "read_file", '{"path": "README.md"}'),
    ])
    stream = _FakeStream(events=[], final=final)

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = stream

        adapter = OpenAIAdapter(_cfg())
        resp = adapter.create_message(
            messages=[{"role": "user", "content": "read README"}],
            tools=[{
                "name": "read_file",
                "description": "...",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            }],
        )

    assert len(resp.tool_calls) == 1
    tc = resp.tool_calls[0]
    assert tc.id == "call_abc"
    assert tc.name == "read_file"
    assert tc.arguments == {"path": "README.md"}


def test_provider_payload_is_list_of_output_items():
    """provider_payload 是 list[dict],每项是 final.output 的 model_dump 结果。

    Runtime 用 messages.extend(provider_payload) 追加,所以必须是 list,
    且每个元素是合法的 Responses API input item dict。
    """
    final = _build_final([
        _message_item("ok"),
        _function_call_item("call_x", "list_dir", "{}"),
    ])
    stream = _FakeStream(events=[], final=final)

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = stream

        adapter = OpenAIAdapter(_cfg())
        resp = adapter.create_message(messages=[{"role": "user", "content": "?"}])

    assert isinstance(resp.provider_payload, list)
    assert len(resp.provider_payload) == 2
    assert resp.provider_payload[0]["type"] == "message"
    assert resp.provider_payload[1]["type"] == "function_call"
    assert resp.provider_payload[1]["call_id"] == "call_x"


def test_format_tool_results_emits_function_call_output():
    """format_tool_results 把 ToolResult 列表转成 type=function_call_output input items。"""
    out = OpenAIAdapter.format_tool_results([
        ToolResult(tool_call_id="c1", output="hi", is_error=False),
        ToolResult(tool_call_id="c2", output="boom", is_error=True),
    ])
    assert len(out) == 2
    assert out[0] == {"type": "function_call_output", "call_id": "c1", "output": "hi"}
    # 错误时 output 加 ERROR 前缀让模型识别(协议本身不区分)
    assert out[1]["type"] == "function_call_output"
    assert out[1]["call_id"] == "c2"
    assert out[1]["output"].startswith("ERROR:")


def test_streaming_progress_callback():
    """流式过程中 on_progress 至少被调用 2 次:开始时与 final usage 到达后。"""
    final = _build_final([_message_item("hi")], in_tokens=20, out_tokens=4)
    stream = _FakeStream(events=[_delta_event("hi")], final=final)

    progress_log: list[dict] = []

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = stream

        adapter = OpenAIAdapter(_cfg())
        adapter.create_message(
            messages=[{"role": "user", "content": "hi"}],
            on_progress=progress_log.append,
        )

    assert progress_log[0] == {"input_tokens": 0, "output_tokens": 0}
    assert len(progress_log) >= 2
    # 最终值应该是真实 usage,不是估算
    final_progress = progress_log[-1]
    assert final_progress["input_tokens"] == 20
    assert final_progress["output_tokens"] == 4


def test_streaming_progress_includes_reasoning_and_tool_arguments():
    """长时间 reasoning/tool-call 阶段也应持续增长，而不是固定在输入 token。"""
    final = _build_final([_message_item("ok")], in_tokens=30, out_tokens=20)
    stream = _FakeStream(events=[
        _reasoning_delta_event("推理第一段"),
        _reasoning_delta_event("推理第二段", summary=True),
        _function_args_delta_event('{"path":"README.md"}'),
    ], final=final)
    progress_log = []
    thinking = []
    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = stream
        OpenAIAdapter(_cfg()).create_message(
            messages=[{"role": "user", "content": "分析"}],
            on_progress=progress_log.append,
            on_thinking_delta=thinking.append,
        )
    live_values = [entry["output_tokens"] for entry in progress_log[:-1]]
    assert len(set(live_values)) >= 3
    assert "".join(thinking) == "推理第一段推理第二段"
    assert progress_log[-1] == {
        "input_tokens": 30, "output_tokens": 20, "final": True,
    }


    messages = [
        {"type": "function_call", "call_id": "call_missing", "name": "read_file",
         "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_orphan", "output": "x"},
        {"role": "user", "content": "continue"},
    ]
    with patch("openai.OpenAI"):
        params = OpenAIAdapter(_cfg())._base_params(messages, None, None)

    items = params["input"]
    assert [item.get("call_id") for item in items if item.get("type") == "function_call_output"] == [
        "call_missing"
    ]
    assert items[1] == {
        "type": "function_call_output",
        "call_id": "call_missing",
        "output": _MISSING_TOOL_OUTPUT,
    }
    assert messages[1]["call_id"] == "call_orphan"  # 清理不改写原始审计历史


def test_repair_responses_tool_pairs_keeps_complete_pairs_unchanged():
    items = [
        {"type": "function_call", "call_id": "call_ok", "name": "shell", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_ok", "output": "done"},
    ]
    assert _repair_responses_tool_pairs(items) == items


def test_codex_metadata_before_created_falls_back_to_raw_stream():
    """网关的 codex.* 前置事件绕过 SDK 状态机，由原始流兼容解析。"""
    class BrokenStream:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def __iter__(self):
            raise RuntimeError(
                "Expected to have received `response.created` before `codex.response.metadata`"
            )
            yield  # pragma: no cover

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = BrokenStream()
        final = _build_final([_message_item("OK")])
        metadata = MagicMock()
        metadata.type = "codex.response.metadata"
        client.responses.create.return_value = iter([
            metadata,
            _output_item_done_event(_message_item("OK")),
            _completed_event(final),
        ])
        adapter = OpenAIAdapter(_cfg())

        response = adapter.create_message(messages=[{"role": "user", "content": "hello"}])

    assert response.text == "OK"
    assert client.responses.create.call_args.kwargs["stream"] is True


def test_standard_event_before_created_falls_back_to_raw_stream():
    """标准事件乱序（缺 response.created）与 codex.* 同根因，同样降级 raw stream。

    网关漏发 response.created 时，紧接着的事件名可能是私有 codex.*，也可能是
    标准增量事件；SDK 状态机一视同仁地报错，因此重试策略也必须一视同仁。
    """
    class BrokenStream:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def __iter__(self):
            raise RuntimeError(
                "Expected to have received `response.created` before `response.output_text.delta`"
            )
            yield  # pragma: no cover

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = BrokenStream()
        final = _build_final([_message_item("OK")])
        client.responses.create.return_value = iter([
            _delta_event("OK"),
            _output_item_done_event(_message_item("OK")),
            _completed_event(final),
        ])
        adapter = OpenAIAdapter(_cfg())

        response = adapter.create_message(messages=[{"role": "user", "content": "hello"}])

    assert response.text == "OK"
    assert client.responses.create.call_args.kwargs["stream"] is True


def test_raw_stream_without_completed_recovers_accumulated_content():
    """网关连 response.completed 都不发时，用已收到的内容兜底，不能丢掉输出。"""
    class BrokenStream:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def __iter__(self):
            raise RuntimeError(
                "Expected to have received `response.created` before `response.output_text.delta`"
            )
            yield  # pragma: no cover

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = BrokenStream()
        # 只有增量事件与 output_item.done，没有 response.completed
        client.responses.create.return_value = iter([
            _delta_event("你好"),
            _output_item_done_event(_message_item("你好")),
        ])

        response = OpenAIAdapter(_cfg()).create_message(
            messages=[{"role": "user", "content": "hello"}],
        )

    assert response.text == "你好"
    assert response.finish_reason == "incomplete"
    # usage 回落到流式累计值，不能是 mock 对象混进真实 token 计数。
    assert isinstance(response.usage["input_tokens"], int)
    assert isinstance(response.usage["output_tokens"], int)


def test_raw_stream_without_any_content_still_raises():
    """降级后既无终止事件也无任何内容时必须报错，不能静默返回空响应。"""
    class BrokenStream:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def __iter__(self):
            raise RuntimeError(
                "Expected to have received `response.created` before `response.output_item.added`"
            )
            yield  # pragma: no cover

    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.return_value = BrokenStream()
        client.responses.create.return_value = iter([])
        with pytest.raises(ProviderStreamError, match="网关协议不完整"):
            OpenAIAdapter(_cfg()).create_message(
                messages=[{"role": "user", "content": "hello"}],
            )


def test_convert_messages_filters_unsupported_fields():
    """确保转换过程中过滤掉不支持的字段，如 status、parsed_arguments 等。
    
    这修复了 'Unknown parameter: input[N].status' 的 400 错误。
    """
    messages = [
        # 已经是 Responses API 格式，但包含不支持的字段
        {
            "type": "function_call",
            "call_id": "call_123",
            "name": "read_file",
            "arguments": '{"path": "test.py"}',
            "status": "completed",  # 不支持的字段
            "parsed_arguments": {"path": "test.py"},  # 不支持的字段
        },
        {
            "type": "function_call_output",
            "call_id": "call_123",
            "output": "file content",
            "status": "success",  # 不支持的字段
        },
        # 普通消息格式
        {"role": "user", "content": "继续"},
    ]
    
    converted = _convert_messages_to_responses_format(messages)
    
    # 验证不支持的字段被移除
    assert "status" not in converted[0]
    assert "parsed_arguments" not in converted[0]
    assert "status" not in converted[1]
    
    # 验证支持的字段保留
    assert converted[0]["type"] == "function_call"
    assert converted[0]["call_id"] == "call_123"
    assert converted[0]["name"] == "read_file"
    assert converted[0]["arguments"] == '{"path": "test.py"}'
    
    assert converted[1]["type"] == "function_call_output"
    assert converted[1]["call_id"] == "call_123"
    assert converted[1]["output"] == "file content"
    
    # 验证普通消息正确转换
    assert converted[2]["type"] == "message"
    assert converted[2]["role"] == "user"


def test_convert_messages_normalizes_string_content_to_array():
    """修复 'content: Input should be a valid array' 错误。

    当历史消息中的 type=message 项的 content 是字符串时（可能来自旧版本
    或跨 provider 转换），应规范化为数组格式，避免 API 验证失败。
    """
    messages = [
        # 用户消息，content 是字符串（应该是数组）
        {
            "type": "message",
            "role": "user",
            "content": "请帮我检查代码",  # 字符串，应转为 [{"type": "input_text", "text": "..."}]
        },
        # 助手消息，content 是字符串
        {
            "type": "message",
            "role": "assistant",
            "content": "好的，我来看一下",  # 字符串，应转为 [{"type": "output_text", "text": "..."}]
        },
        # 正常的数组格式（不应改变）
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "继续"}],
        },
    ]

    converted = _convert_messages_to_responses_format(messages)

    # 验证字符串被转为数组
    assert converted[0]["type"] == "message"
    assert converted[0]["role"] == "user"
    assert isinstance(converted[0]["content"], list)
    assert len(converted[0]["content"]) == 1
    assert converted[0]["content"][0]["type"] == "input_text"
    assert converted[0]["content"][0]["text"] == "请帮我检查代码"

    assert converted[1]["type"] == "message"
    assert converted[1]["role"] == "assistant"
    assert isinstance(converted[1]["content"], list)
    assert len(converted[1]["content"]) == 1
    assert converted[1]["content"][0]["type"] == "output_text"
    assert converted[1]["content"][0]["text"] == "好的，我来看一下"

    # 验证已经是数组的保持不变
    assert converted[2]["type"] == "message"
    assert converted[2]["role"] == "user"
    assert isinstance(converted[2]["content"], list)
    assert converted[2]["content"][0]["type"] == "input_text"
    assert converted[2]["content"][0]["text"] == "继续"


# ── 网关以 response.failed 收尾 + 流式残留字段回灌 ──────────────────────


def test_convert_messages_strips_null_content_part_fields():
    """回归：网关流式返回的 assistant message 带 annotations/logprobs/parsed=null。

    这些字段回灌进下一轮请求时会被 CRS 网关判为非法输入并被拒
    ("Invalid type for 'input[1].content[0].annotations': expected an array
    of objects, but got null instead")，且错误以 response.failed 形式返回，
    让用户看到毫不相关的 "Didn't receive a response.completed event"。
    """
    messages = [
        {"role": "user", "content": "继续"},
        {
            "type": "message",
            "role": "assistant",
            "id": "item_abc",
            "status": "completed",
            "phase": None,
            "content": [{
                "type": "output_text",
                "text": " ",
                "annotations": None,
                "logprobs": None,
                "parsed": None,
            }],
        },
    ]
    converted = _convert_messages_to_responses_format(messages)
    part = converted[1]["content"][0]
    assert part == {"type": "output_text", "text": " "}
    assert "phase" not in converted[1]
    assert "id" not in converted[1]
    assert "status" not in converted[1]


def test_convert_messages_keeps_non_null_annotations():
    """有真实注释时不能一刀切删掉整个字段，只该剔除 None。"""
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{
            "type": "output_text",
            "text": "见引用",
            "annotations": [{"type": "url_citation", "url": "https://example.com"}],
            "logprobs": None,
        }],
    }
    converted = _convert_messages_to_responses_format([message])
    part = converted[0]["content"][0]
    assert part["annotations"] == [{"type": "url_citation", "url": "https://example.com"}]
    assert "logprobs" not in part


def test_sanitize_content_parts_passes_through_non_list():
    """非列表输入原样返回，交给调用方既有逻辑处理。"""
    assert _sanitize_content_parts("plain string") == "plain string"
    assert _sanitize_content_parts(None) is None


def test_stream_failure_parses_response_failed_event():
    """response.failed 事件解析出真实病因，且不是瞬时故障。"""
    err = MagicMock()
    err.code = "invalid_type"
    err.message = "Invalid type for 'input[1].content[0].annotations': expected an array of objects, but got null instead."
    resp = MagicMock()
    resp.error = err
    event = MagicMock()
    event.type = "response.failed"
    event.response = resp
    event.error = None

    detail, retryable = _stream_failure(event)
    assert "annotations" in detail
    assert "invalid_type" in detail
    assert retryable is False


def test_stream_failure_treats_server_error_as_retryable():
    """服务端瞬时故障码应当可重试。"""
    err = MagicMock()
    err.code = "server_error"
    err.message = "upstream model error"
    resp = MagicMock()
    resp.error = err
    event = MagicMock()
    event.type = "response.failed"
    event.response = resp
    event.error = None

    detail, retryable = _stream_failure(event)
    assert "upstream model error" in detail
    assert retryable is True


def test_stream_failure_ignores_non_terminal_events():
    event = MagicMock()
    event.type = "response.output_text.delta"
    assert _stream_failure(event) is None


def test_response_failed_surfaces_real_gateway_error():
    """回归：typed 流吞掉 response.failed，必须重跑原始流并透出真实原因。

    修复前会抛出 SDK 那句泛化的 "Didn't receive a response.completed event"，
    用户看不到 annotations 非法这个真实病因。
    """
    def _fake_raw_stream():
        err = MagicMock()
        err.code = "invalid_type"
        err.message = "Invalid type for 'input[1].content[0].annotations'"
        resp = MagicMock()
        resp.error = err
        resp.usage = None
        resp.model = "gpt-5"
        created = MagicMock()
        created.type = "response.created"
        created.response = resp
        created.delta = ""
        failed = MagicMock()
        failed.type = "response.failed"
        failed.response = resp
        failed.error = None
        failed.delta = ""
        return iter([created, failed])

    class TypedStreamBroken:
        """typed 流：消费到 response.failed 时 SDK 抛泛化 RuntimeError。"""
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def __iter__(self):
            raise RuntimeError("Didn't receive a `response.completed` event.")
            yield  # pragma: no cover

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = TypedStreamBroken()
        client.responses.create.return_value = _fake_raw_stream()

        with pytest.raises(ProviderStreamError) as caught:
            OpenAIAdapter(_cfg()).create_message(
                messages=[{"role": "user", "content": "hello"}],
            )

    # 透出的是网关真实原因，不是 SDK 的泛化文案。
    assert "annotations" in str(caught.value)
    assert "response.completed" not in str(caught.value)
    # 参数非法是确定性失败，不该重试。
    assert caught.value.retryable is False


@pytest.mark.parametrize("code,message", [
    ("server_error", "upstream model error"),
    ("rate_limit_exceeded", "Upstream rate limit exceeded, please retry later"),
    ("upstream_stream_read_error", "Upstream response stream was interrupted"),
])
def test_response_failed_raw_stream_is_retryable_for_server_error(code, message):
    """原始流里的服务端瞬时故障要标成可重试。"""
    def _fake_raw_stream():
        err = MagicMock()
        err.code = code
        err.message = message
        resp = MagicMock()
        resp.error = err
        resp.usage = None
        resp.model = "gpt-5"
        created = MagicMock()
        created.type = "response.created"
        created.response = resp
        created.delta = ""
        failed = MagicMock()
        failed.type = "response.failed"
        failed.response = resp
        failed.error = None
        failed.delta = ""
        return iter([created, failed])

    class TypedStreamBroken:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def __iter__(self):
            raise RuntimeError("Didn't receive a `response.completed` event.")
            yield  # pragma: no cover

    with patch("openai.OpenAI") as MockOpenAI:
        client = MagicMock()
        MockOpenAI.return_value = client
        client.responses.stream.return_value = TypedStreamBroken()
        client.responses.create.return_value = _fake_raw_stream()

        with pytest.raises(ProviderStreamError) as caught:
            OpenAIAdapter(_cfg()).create_message(
                messages=[{"role": "user", "content": "hello"}],
            )

    assert message in str(caught.value)
    assert "流式协议异常" not in str(caught.value)
    assert caught.value.retryable is True


@pytest.mark.parametrize("missing_part", ["output_item", "content_part", "function_call"])
def test_sdk_stream_index_error_falls_back_to_raw_stream(missing_part):
    """用真实 SDK 状态机复现缺前置事件，而非手工抛同名异常。"""
    from openai import omit
    from openai.lib.streaming.responses._responses import ResponseStreamState
    from openai.types.responses import (
        Response, ResponseCreatedEvent, ResponseFunctionCallArgumentsDeltaEvent,
        ResponseOutputMessage, ResponseTextDeltaEvent,
    )

    output = []
    if missing_part == "content_part":
        output = [ResponseOutputMessage.model_construct(
            id="msg-1", type="message", role="assistant", content=[],
        )]
    created = ResponseCreatedEvent.model_construct(
        type="response.created", sequence_number=0,
        response=Response.model_construct(id="resp-1", output=output),
    )
    if missing_part == "function_call":
        delta = ResponseFunctionCallArgumentsDeltaEvent.model_construct(
            type="response.function_call_arguments.delta", output_index=0,
            item_id="fc-1", delta="{}", sequence_number=1,
        )
    else:
        delta = ResponseTextDeltaEvent.model_construct(
            type="response.output_text.delta", output_index=0, content_index=0,
            item_id="msg-1", delta="OK", sequence_number=1, logprobs=[],
        )

    class BrokenSDKStream(_FakeStream):
        def __iter__(self):
            state = ResponseStreamState(input_tools=omit, text_format=omit)
            yield from state.handle_event(created)
            yield from state.handle_event(delta)

    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.return_value = BrokenSDKStream([], None)
        raw = MagicMock()
        raw.__iter__.return_value = iter([
            _delta_event("OK"),
            _completed_event(_build_final([_message_item("OK")])),
        ])
        client.responses.create.return_value = raw
        response = OpenAIAdapter(_cfg()).create_message(messages=[])

    assert response.text == "OK"
    assert client.responses.stream.call_count == 1
    assert client.responses.create.call_count == 1
    assert client.responses.create.call_args.kwargs["stream"] is True
    raw.close.assert_called_once()


def test_callback_index_error_is_not_treated_as_sdk_protocol_error():
    def broken_callback(text):
        return [][0]

    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.stream.return_value = _FakeStream(
            [_delta_event("OK")], _build_final([_message_item("OK")]),
        )
        with pytest.raises(IndexError):
            OpenAIAdapter(_cfg()).create_message(
                messages=[], on_text_delta=broken_callback,
            )
    client.responses.create.assert_not_called()


def test_raw_stream_index_error_does_not_repeat_fallback():
    def broken_raw_stream():
        yield _delta_event("partial")
        raise IndexError("list index out of range")

    with patch("openai.OpenAI") as MockOpenAI:
        client = MockOpenAI.return_value
        client.responses.create.return_value = broken_raw_stream()
        with pytest.raises(IndexError):
            OpenAIAdapter(_cfg()).create_message(messages=[], _use_raw_stream=True)
    assert client.responses.create.call_count == 1
    client.responses.stream.assert_not_called()


@pytest.mark.parametrize("null_field", ["output", "content"])
@pytest.mark.parametrize("tool_result", [False, True])
@pytest.mark.parametrize("operation", ["append", "subscript"])
def test_sdk_null_list_state_error_falls_back_once(null_field, tool_result, operation):
    from openai import omit
    from openai.lib.streaming.responses._responses import ResponseStreamState
    from openai.types.responses import (
        Response, ResponseCreatedEvent, ResponseOutputItemAddedEvent,
        ResponseOutputMessage, ResponseContentPartAddedEvent, ResponseOutputText,
        ResponseReasoningItem,
        ResponseTextDeltaEvent, ResponseFunctionCallArgumentsDeltaEvent,
    )

    message = ResponseOutputMessage.model_construct(
        id="msg-1", type="message", role="assistant", content=None,
    )
    created = ResponseCreatedEvent.model_construct(
        type="response.created", sequence_number=0,
        response=Response.model_construct(id="resp-1", output=None if null_field == "output" else [message]),
    )
    added = (ResponseOutputItemAddedEvent.model_construct(
        type="response.output_item.added", output_index=0, sequence_number=1,
        item=ResponseReasoningItem.model_construct(id="reason-1", type="reasoning", summary=[]),
    ) if null_field == "output" else ResponseContentPartAddedEvent.model_construct(
        type="response.content_part.added", output_index=0, content_index=0,
        item_id="msg-1", sequence_number=1,
        part=ResponseOutputText.model_construct(type="output_text", text="", annotations=[]),
    ))
    if operation == "subscript":
        if null_field == "output" and tool_result:
            added = ResponseFunctionCallArgumentsDeltaEvent.model_construct(
                type="response.function_call_arguments.delta", output_index=0,
                item_id="fc-1", delta="{}", sequence_number=1,
            )
        else:
            added = ResponseTextDeltaEvent.model_construct(
                type="response.output_text.delta", output_index=0, content_index=0,
                item_id="msg-1", delta="OK", sequence_number=1, logprobs=[],
            )

    class BrokenSDKStream(_FakeStream):
        def __iter__(self):
            state = ResponseStreamState(input_tools=omit, text_format=omit)
            yield from state.handle_event(created)
            yield from state.handle_event(added)

    with patch("openai.OpenAI") as sdk:
        client = sdk.return_value
        client.responses.stream.return_value = BrokenSDKStream([], None)
        raw = MagicMock()
        items = ([_function_call_item("call-1", "read_file", '{"path":"README.md"}')]
                 if tool_result else [_message_item("OK")])
        raw.__iter__.return_value = iter([_completed_event(_build_final(items))])
        client.responses.create.return_value = raw
        adapter = OpenAIAdapter(_cfg())
        result = adapter.create_message([], prompt_cache_key="shared-group")
    if tool_result:
        assert result.tool_calls[0].name == "read_file"
        assert result.tool_calls[0].arguments == {"path": "README.md"}
    else:
        assert result.text == "OK"
    client.responses.stream.assert_called_once()
    client.responses.create.assert_called_once()
    assert client.responses.create.call_args.kwargs["prompt_cache_key"] == "shared-group"
    raw.close.assert_called_once()
    # Once this endpoint/client has proved incompatible, later rounds skip the
    # SDK accumulator instead of repeatedly submitting a known-failing request.
    raw.__iter__.return_value = iter([_completed_event(_build_final([_message_item("NEXT")]))])
    next_result = adapter.create_message([])
    assert next_result.text == "NEXT"
    assert client.responses.stream.call_count == 1
    assert client.responses.create.call_count == 2


def test_callback_none_subscript_error_is_not_treated_as_sdk_failure():
    def broken_callback(text):
        value = None
        return value[0]

    with patch("openai.OpenAI") as sdk:
        client = sdk.return_value
        client.responses.stream.return_value = _FakeStream(
            [_delta_event("OK")], _build_final([_message_item("OK")]),
        )
        adapter = OpenAIAdapter(_cfg())
        with pytest.raises(TypeError, match="not subscriptable"):
            adapter.create_message([], on_text_delta=broken_callback)
    assert not adapter._raw_stream_required
    client.responses.create.assert_not_called()


def test_raw_stream_none_subscript_error_does_not_retry():
    def broken_raw_stream():
        value = None
        yield value[0]

    with patch("openai.OpenAI") as sdk:
        client = sdk.return_value
        client.responses.create.return_value = broken_raw_stream()
        with pytest.raises(TypeError, match="not subscriptable"):
            OpenAIAdapter(_cfg()).create_message([], _use_raw_stream=True)
    client.responses.create.assert_called_once()
    client.responses.stream.assert_not_called()


def test_callback_none_append_error_is_not_treated_as_sdk_failure():
    def broken_callback(text):
        value = None
        value.append(text)

    with patch("openai.OpenAI") as sdk:
        client = sdk.return_value
        client.responses.stream.return_value = _FakeStream(
            [_delta_event("OK")], _build_final([_message_item("OK")]),
        )
        with pytest.raises(AttributeError, match="append"):
            OpenAIAdapter(_cfg()).create_message([], on_text_delta=broken_callback)
    client.responses.create.assert_not_called()


def test_raw_stream_none_append_error_does_not_repeat_fallback():
    def broken_raw_stream():
        value = None
        value.append("bad")
        yield

    with patch("openai.OpenAI") as sdk:
        client = sdk.return_value
        client.responses.create.return_value = broken_raw_stream()
        with pytest.raises(AttributeError, match="append"):
            OpenAIAdapter(_cfg()).create_message([], _use_raw_stream=True)
    client.responses.create.assert_called_once()
    client.responses.stream.assert_not_called()


def _broken_state_stream(*, null_field: str = "content"):
    """构造会在 SDK typed 流里触发裸 assert 的事件序列。

    网关漏发 / 错序 content_part.added 时，handle_event 会取到不匹配的 content
    并命中 ``assert content.type == "output_text"``（无消息文本）。这里用
    「function_call item + output_text.delta」复现同一路径：output.type 不是
    message，走到 handle_event 的第二处裸 assert。
    """
    from openai import omit
    from openai.lib.streaming.responses._responses import ResponseStreamState
    from openai.types.responses import (
        Response, ResponseCreatedEvent, ResponseFunctionToolCall,
        ResponseOutputItemAddedEvent, ResponseTextDeltaEvent,
    )

    created = ResponseCreatedEvent.model_construct(
        type="response.created", sequence_number=0,
        response=Response.model_construct(id="resp-1", output=[]),
    )
    added = ResponseOutputItemAddedEvent.model_construct(
        type="response.output_item.added", output_index=0, sequence_number=1,
        item=ResponseFunctionToolCall.model_construct(
            id="fc-1", type="function_call", call_id="call-1",
            name="shell", arguments="",
        ),
    )
    delta = ResponseTextDeltaEvent.model_construct(
        type="response.output_text.delta", output_index=0, content_index=0,
        item_id="fc-1", delta="OK", sequence_number=2, logprobs=[],
    )

    class BrokenStateStream(_FakeStream):
        def __iter__(self):
            state = ResponseStreamState(input_tools=omit, text_format=omit)
            yield from state.handle_event(created)
            yield from state.handle_event(added)
            yield from state.handle_event(delta)

    return BrokenStateStream([], None)


def test_sdk_bare_assertion_error_falls_back_to_raw_stream():
    """SDK 累加器的裸 assert（消息为空）要与 IndexError 同等对待：改走原始流。"""
    with patch("openai.OpenAI") as sdk:
        client = sdk.return_value
        client.responses.stream.return_value = _broken_state_stream()
        raw = MagicMock()
        raw.__iter__.return_value = iter(
            [_completed_event(_build_final([_message_item("OK")]))]
        )
        client.responses.create.return_value = raw
        adapter = OpenAIAdapter(_cfg())
        result = adapter.create_message([])

    assert result.text == "OK"
    client.responses.stream.assert_called_once()
    client.responses.create.assert_called_once()
    assert adapter._raw_stream_required is True


def test_assertion_error_with_message_is_not_treated_as_sdk_failure():
    """带消息的 AssertionError 是业务断言，不能被流式兜底吞掉。"""
    def broken_callback(text):
        assert text == "expected", "callback invariant violated"

    with patch("openai.OpenAI") as sdk:
        client = sdk.return_value
        client.responses.stream.return_value = _FakeStream(
            [_delta_event("OK")], _build_final([_message_item("OK")]),
        )
        adapter = OpenAIAdapter(_cfg())
        with pytest.raises(AssertionError, match="callback invariant violated"):
            adapter.create_message([], on_text_delta=broken_callback)

    assert adapter._raw_stream_required is False
    client.responses.create.assert_not_called()


def test_raw_stream_bare_assertion_error_does_not_repeat_fallback():
    """已经在原始流上仍失败时不再回退，避免无限重跑。"""
    def broken_raw_stream():
        yield _delta_event("partial")
        assert False

    with patch("openai.OpenAI") as sdk:
        client = sdk.return_value
        client.responses.create.return_value = broken_raw_stream()
        with pytest.raises(AssertionError):
            OpenAIAdapter(_cfg()).create_message([], _use_raw_stream=True)

    assert client.responses.create.call_count == 1
    client.responses.stream.assert_not_called()


@pytest.mark.parametrize("retryable", [False, True])
def test_classified_stream_error_is_preserved_without_rewrapping(retryable):
    original = ProviderStreamError("rate_limit_exceeded", retryable=retryable)
    with patch("openai.OpenAI") as constructor:
        constructor.return_value.responses.create.side_effect = original
        adapter = OpenAIAdapter(_cfg())
        with pytest.raises(ProviderStreamError) as caught:
            adapter.create_message([{"role": "user", "content": "hello"}], _use_raw_stream=True)
    assert caught.value is original
    assert caught.value.retryable is retryable


def test_profile_switch_records_request_prefix_diagnostics():
    import hashlib
    import json
    from types import SimpleNamespace

    from app.models.request_audit import (
        ResponsesRequestPrefix, audited_request, observe_model_requests, request_group,
    )

    prefix = ResponsesRequestPrefix()
    adapter = SimpleNamespace(_cfg=_cfg(), model="gpt-5")
    fixed_input = [{"role": "developer", "content": "Fixed context"}]
    params = {"model": adapter.model, "input": [*fixed_input, {"role": "user", "content": "First"}]}
    key = "shared-group"
    events = []

    @audited_request
    def send(adapter, params, *, base_url):
        prefix.record(params, base_url=base_url)
        return SimpleNamespace(actual_model=adapter.model)

    with observe_model_requests(lambda kind, data: events.append((kind, data))):
        with request_group(None, enabled=True, profile_name="primary"):
            send(adapter, dict(params, prompt_cache_key=key), base_url="https://one.example:8443/v1")
        with request_group(None, enabled=True, profile_name="secondary"):
            send(adapter, dict(params, input=[*fixed_input, {"role": "user", "content": "Second"}]),
                 base_url="https://two.example/responses")

    assert [kind for kind, _ in events] == ["model.request.finished"] * 2
    first, second = [data for _, data in events]
    assert (first["profile_name"], first["gateway_id"]) == ("primary", "one.example:8443")
    assert (second["profile_name"], second["gateway_id"]) == ("secondary", "two.example")
    assert first["prompt_cache_key_sent"] is True
    assert first["prompt_cache_key_sha256"] == hashlib.sha256(key.encode()).hexdigest()
    assert second["prompt_cache_key_sent"] is False
    assert second["prompt_cache_key_sha256"] is None

    def part_hash(value):
        return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()

    fixed_hashes = {"model": part_hash(adapter.model), "input": part_hash(fixed_input)}
    assert first["fixed_prefix_parts_sha256"] == dict(fixed_hashes, prompt_cache_key=part_hash(key))
    assert second["fixed_prefix_parts_sha256"] == fixed_hashes
