import copy
import json
from unittest.mock import Mock

import httpx
import pytest
from openai import OpenAI

from app.agent.context import ContextManager
from app.agent.context_budget import ContextBudget
from app.config.schemas import LLMConfig
from app.models.chatgpt_adapter import ChatGPTAdapter
from app.models.codex_turn import TURN_STATE_HEADER, codex_turn
from app.models.request_audit import observe_model_requests
from app.models.router import ModelRouter
from app.storage import Storage


def test_restored_native_summary_counts_once_and_keeps_pending_input():
    from app.models.append_prefix import prepare_history

    context = ContextManager(ContextBudget.from_context_size(64_000), Mock())
    model = Mock(provider="openai_chatgpt")
    model.active_context_tokens.return_value = None
    context.bind_context_model(model)
    tools = [{"name": "search", "description": "x" * 18_000}]
    system = "policy " * 600
    history = [{"role": "user", "content": "continue"}]
    prepare_history(history, tools, system)
    history.insert(-1, {"type": "compaction", "encrypted_content": "x" * 128_204})
    history[-1]["content"] += "y" * 12_000
    original = copy.deepcopy(history)
    estimate = context.estimate(history, system=system, tools=tools)
    assert 40_000 < estimate < context.budget.compact_threshold
    assert not context.compact_before_model_call(history, system=system, tools=tools)
    model.compact_native_history.assert_not_called()
    assert history == original


@pytest.mark.parametrize("size,outcome", [
    (128_204, "completed"), (220_000, "budget_exceeded"), (200_000, "no_savings"),
])
def test_native_compaction_checks_candidate_and_audits_decision(size, outcome):
    model = Mock(provider="openai_chatgpt")
    model.active_context_tokens.return_value = None
    summary = {"type": "compaction", "encrypted_content": "x" * size}
    model.compact_native_history.return_value = [summary]
    model.rebuild_request_history.side_effect = lambda candidate, *args, **kwargs: candidate
    context = ContextManager(ContextBudget.from_context_size(64_000), Mock())
    context.bind_context_model(model)
    pending = {"role": "user", "content": "continue"}
    history = [{"role": "assistant", "content": "x" * 150_000}, pending]
    original = copy.deepcopy(history)
    before = context.estimate(history)
    records = []
    with observe_model_requests(lambda kind, payload: records.append((kind, payload))):
        applied = context.maybe_compact(history, force=True)
    assert applied == (outcome == "completed")
    assert history == ([summary, pending] if applied else original)
    kind, audit = records[-1]
    assert kind == "context.compaction.finished"
    assert audit["outcome"] == outcome
    assert audit["applied"] == applied
    assert audit["token_before"] == before
    assert audit["token_after"] == context.estimate([summary, pending])
    assert audit["safe_input_limit"] == context.budget.safe_input_limit
    assert "encrypted_content" not in json.dumps(audit)


def test_oauth_capabilities_are_independent_scoped_and_expire(monkeypatch, tmp_path):
    from app.models import chatgpt_compaction

    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path / "auth"))
    adapter = ChatGPTAdapter(LLMConfig(
        provider="openai_chatgpt", model="test", profile_name="codex", base_url="", api_key="", auth_token="",
        temperature=0.2, top_p=1, context_size=32_000, timeout_seconds=15, stream=True, service_tier="fast",
    ))
    router = ModelRouter(adapter)
    clock = Mock(return_value=100)
    monkeypatch.setattr(chatgpt_compaction, "monotonic", clock)
    history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    opaque = {"type": "compaction", "id": "cmp_1", "encrypted_content": "opaque-provider-state"}
    paths = []

    def handle(request):
        name = request.url.path.split("/")[-1]
        paths.append(name)
        body = json.loads(request.content)
        if name == "input_tokens":
            assert "service_tier" not in body
        else:
            assert body["service_tier"] == "fast"
        if name == "responses":
            event = {"type": "response.completed", "response": {"status": "completed", "output": [opaque]}}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=f"data: {json.dumps(event)}\n\n")
        if clock.return_value == 100:
            return httpx.Response(401, json={"error": {"code": "hardened_oauth_rule_missing"}})
        if name == "compact":
            return httpx.Response(200, json={"object": "response.compaction", "output": [opaque]})
        return httpx.Response(200, json={"input_tokens": 42})

    def run(expected, count=None):
        paths.clear()
        assert router.compact_native_history(history, system="policy") == [opaque]
        assert router.count_compacted_input([opaque], system="policy", tools=None) == count
        assert paths == expected

    with OpenAI(api_key="test", base_url="https://example.invalid/v1", max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(handle))) as client:
        monkeypatch.setattr(adapter, "_client", lambda: client)
        probe = ["compact", "responses", "input_tokens"]
        run(probe)
        run(["responses"])
        monkeypatch.setattr(adapter.tokens, "account", "another")
        run(probe)
        client.base_url = "https://other.invalid/v1/"
        run(probe)
        run(["responses"])
        clock.return_value += chatgpt_compaction._CAPABILITY_TTL
        run(["compact", "input_tokens"], count=42)


@pytest.mark.parametrize("count,applied", [(1200, True), (31000, False), (None, False)])
def test_dedicated_compaction_counts_large_replay(monkeypatch, tmp_path, count, applied):
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path / "auth"))
    adapter = ChatGPTAdapter(LLMConfig(
        provider="openai_chatgpt", model="test", profile_name="codex", base_url="", api_key="", auth_token="",
        temperature=0.2, top_p=1, context_size=32_000, timeout_seconds=15, stream=True,
    ))
    router = ModelRouter(adapter)
    router.bind_cache_scope("session")
    pending = {"role": "user", "content": "pending question"}
    history = [{"role": "user", "content": "previous"},
               {"role": "assistant", "content": "long transcript " * 600}, pending]
    tools = [{"name": "search", "description": "Search", "input_schema": {"type": "object"}}]
    router.prepare_request_history(history, tools, "policy")
    original = copy.deepcopy(history)
    retained = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "previous"}]}
    opaque = {"type": "compaction", "id": "cmp_1", "encrypted_content": "x" * 650_000}
    paths = []

    def handle(request):
        paths.append(request.url.path)
        body = json.loads(request.content)
        if request.url.path == "/v1/responses/compact":
            assert set(body) == {"model", "input", "instructions", "prompt_cache_key"}
            assert body["instructions"] == "policy" and body["prompt_cache_key"] == request.headers["session-id"]
            assert "pending question" not in json.dumps(body)
            return httpx.Response(200, json={"id": "cmp_result", "object": "response.compaction",
                                  "output": [retained, opaque], "usage": {"input_tokens": 3000, "output_tokens": 50}})
        assert request.url.path == "/v1/responses/input_tokens"
        assert body["tools"][0]["name"] == "search"
        assert opaque in body["input"] and "pending question" in json.dumps(body["input"][-1])
        if count is None:
            return httpx.Response(404, json={"detail": "Not Found"})
        return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": count})

    context = ContextManager(ContextBudget.from_context_size(32_000), Mock())
    context.bind_context_model(router)
    records = []
    with OpenAI(api_key="test", base_url="https://example.invalid/v1", max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(handle))) as client:
        monkeypatch.setattr(adapter, "_client", lambda: client)
        with observe_model_requests(lambda kind, payload: records.append(payload)):
            result = context.maybe_compact(history, force=True, system="policy", tools=tools)
    assert paths == ["/v1/responses/compact", "/v1/responses/input_tokens"], records
    assert result is applied
    compact = next(record for record in records if record.get("endpoint") == "responses/compact")
    assert (compact["input_tokens"], compact["output_tokens"]) == (3000, 50)
    assert records[-1]["opaque_chars"] == 650_000
    assert records[-1]["token_after_estimated"] > 160_000
    assert opaque["encrypted_content"] not in json.dumps(records)
    if applied:
        assert history[-3:] == [retained, opaque, pending]
        assert context.estimate(history, system="policy", tools=tools) == count
    else:
        assert history == original


@pytest.mark.parametrize("status,output_kind", [
    (200, "valid"), (200, "partial"), (200, "invalid"), (401, "invalid"),
    (400, "invalid"), (400, "valid"), (200, "stale_stream"),
    (200, "transient_stream"), (200, "overflow"), (401, "dedicated_denied"),
    (404, "dedicated_model_missing"), (200, "dedicated_invalid"),
])
def test_oauth_native_compaction_wire_history_and_failure(monkeypatch, tmp_path, status, output_kind):
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path / "auth"))
    adapter = ChatGPTAdapter(LLMConfig(
        provider="openai_chatgpt", model="test", profile_name="codex", base_url="", api_key="", auth_token="",
        temperature=0.2, top_p=1, context_size=32_000, timeout_seconds=15, stream=True,
    ))
    router = ModelRouter(adapter)
    router.bind_cache_scope("session")
    history = [
        {"role": "user", "content": "previous question"},
        {"role": "assistant", "content": "long transcript " * 600},
        {"role": "user", "content": "pending question"},
    ]
    if (status == 400 and output_kind == "valid") or output_kind == "stale_stream":
        history.insert(1, {"type": "reasoning", "id": "rs_stale", "summary": [],
                           "encrypted_content": "stale-provider-state"})
    router.prepare_request_history(history, None, "policy")
    opaque = {"type": "compaction", "id": "cmp_1", "encrypted_content": "opaque-provider-state"}
    seen = []

    def handle(request):
        if output_kind.startswith("dedicated_"):
            seen.append((request, json.loads(request.content)))
            if status == 200:
                return httpx.Response(200, json={"output": []})
            code = "model_not_found" if status == 404 else "denied"
            return httpx.Response(status, json={"error": {"code": code, "message": "private input"}})
        if request.url.path == "/v1/responses/compact":
            assert not seen
            return httpx.Response(404, json={"detail": "Not Found"})
        seen.append((request, json.loads(request.content)))
        headers = {TURN_STATE_HEADER: "route", "x-request-id": "compact-req"}
        failures = {"stale_stream": "invalid_encrypted_content", "transient_stream": "server_error",
                    "overflow": "context_length_exceeded"}
        if output_kind in failures and len(seen) == 1:
            event = {"type": "response.failed", "response": {"status": "failed",
                     "error": {"code": failures[output_kind], "message": "private input"}}}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=f"data: {json.dumps(event)}\n\n")
        if status != 200 and len(seen) == 1:
            code = "invalid_encrypted_content" if output_kind == "valid" else "denied"
            return httpx.Response(status, headers=headers, json={
                "error": {"code": code, "message": "private input"},
            })
        output = [{"type": "response.output_item.done", "output_index": 0, "item": opaque}]
        if output_kind == "invalid":
            output.clear()
        if output_kind != "partial":
            output.append({"type": "response.completed", "response": {"status": "completed", "output": []}})
        return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"},
                              text="".join(f"data: {json.dumps(event)}\n\n" for event in output))

    compressor = Mock()
    events = []
    context = ContextManager(ContextBudget.from_context_size(32_000), compressor, on_event=events.append)
    context.bind_context_model(router)
    original = copy.deepcopy(history)
    with OpenAI(api_key="test", base_url="https://example.invalid/v1", max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(handle))) as client:
        monkeypatch.setattr(adapter, "_client", lambda: client)
        requests = []

        @codex_turn
        def turn():
            result = context.maybe_compact(history, force=True, system="policy")
            if result:
                assert adapter._turn_routing_headers() == {TURN_STATE_HEADER: "route"}
            return result

        success = output_kind in {"valid", "stale_stream", "transient_stream"}
        def collect_request(kind, payload):
            if kind == "model.request.finished":
                requests.append(payload)

        with observe_model_requests(collect_request):
            assert turn() is success, events[-1].text

    assert requests.pop(0)["endpoint"] == "responses/compact"
    if output_kind.startswith("dedicated_"):
        assert not requests and len(seen) == 1
        assert seen[0][0].url.path == "/v1/responses/compact"
        assert history == original and "private input" not in events[-1].text
        return
    request, body = seen[-1]
    if (status == 400 and output_kind == "valid") or output_kind == "stale_stream":
        assert len(seen) == 2
        assert requests[0]["error_code"] == "invalid_encrypted_content"
        assert requests[0]["quarantined_reasoning_items"] == 1
        assert body["input"] == [item for item in seen[0][1]["input"] if item["type"] != "reasoning"]
    elif output_kind == "transient_stream":
        assert len(seen) == 2
        assert requests[0]["error_code"] == "server_error"
    else:
        assert len(seen) == 1
    assert request.method == "POST" and request.url.path == "/v1/responses"
    assert body["store"] is False and body["stream"] is True and "tools" not in body
    assert body["context_management"] == [{"type": "compaction", "compact_threshold": 1024}]
    assert body["instructions"] == "policy" and body["prompt_cache_key"] == request.headers["session-id"]
    assert "pending question" not in json.dumps(body)
    if output_kind == "overflow":
        assert requests[0]["error_code"] == "context_length_exceeded"
        assert "context_length_exceeded" in events[-1].text
    else:
        assert requests[-1]["request_id"] == "compact-req"
    assert "private input" not in json.dumps(requests)
    assert "opaque-provider-state" not in json.dumps(requests)
    compressor.compact.assert_not_called()
    if success:
        assert history[-2:] == [opaque, {"role": "user", "content": "pending question"}]
        storage = Storage(tmp_path / "codex.db")
        storage.create_session("session", "agent", "codex")
        storage.save_messages("session", history)
        assert opaque in adapter._input_items(storage.load_messages("session"))
        storage.close()
    else:
        assert history == original
        assert events[-1].kind == "context_compaction_failed"
        if status == 400:
            assert "HTTP 400, denied" in events[-1].text
            assert "private input" not in events[-1].text
