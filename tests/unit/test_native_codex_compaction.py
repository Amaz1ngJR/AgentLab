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


@pytest.mark.parametrize("status,output_kind", [
    (200, "valid"), (200, "partial"), (200, "invalid"), (401, "invalid"),
    (400, "invalid"), (400, "valid"),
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
    if status == 400 and output_kind == "valid":
        history.insert(1, {"type": "reasoning", "id": "rs_stale", "summary": [],
                           "encrypted_content": "stale-provider-state"})
    router.prepare_request_history(history, None, "policy")
    opaque = {"type": "compaction", "id": "cmp_1", "encrypted_content": "opaque-provider-state"}
    seen = []

    def handle(request):
        seen.append((request, json.loads(request.content)))
        headers = {TURN_STATE_HEADER: "route", "x-request-id": "compact-req"}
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

        with observe_model_requests(lambda kind, payload: requests.append(payload)):
            assert turn() is (output_kind == "valid"), events[-1].text

    request, body = seen[-1]
    if status == 400 and output_kind == "valid":
        assert len(seen) == 2
        assert requests[0]["error_code"] == "invalid_encrypted_content"
        assert requests[0]["quarantined_reasoning_items"] == 1
        assert body["input"] == [item for item in seen[0][1]["input"] if item["type"] != "reasoning"]
    else:
        assert len(seen) == 1
    assert request.method == "POST" and request.url.path == "/v1/responses"
    assert body["store"] is False and body["stream"] is True and "tools" not in body
    assert body["context_management"] == [{"type": "compaction", "compact_threshold": 1024}]
    assert body["instructions"] == "policy" and body["prompt_cache_key"] == request.headers["session-id"]
    assert "pending question" not in json.dumps(body)
    assert requests[0]["request_id"] == "compact-req"
    assert "opaque-provider-state" not in json.dumps(requests)
    compressor.compact.assert_not_called()
    if output_kind == "valid":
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
