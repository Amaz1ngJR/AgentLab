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


@pytest.mark.parametrize("status,output_kind", [
    (200, "valid"), (200, "partial"), (200, "invalid"), (401, "invalid"),
    (400, "invalid"), (400, "valid"), (200, "stale_stream"),
    (200, "transient_stream"), (200, "overflow"),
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
