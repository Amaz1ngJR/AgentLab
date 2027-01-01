import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
from unittest.mock import DEFAULT, MagicMock

import pytest

from app.auth.chatgpt import AuthError, PERMISSION, TokenManager, _atomic_json
from app.models.chatgpt_adapter import ChatGPTAdapter, ChatGPTError
from app.models.openai_adapter import ProviderStreamError
from app.models.protocol import ToolResult
from app.config.schemas import LLMConfig


def record(**overrides):
    return {"client_id": "oaiapp_test", "subject": "user1", "access_token": "old",
            "refresh_token": "refresh", "scopes": [PERMISSION],
            "expires_at": time.time() + 3600, **overrides}


def test_refresh_serializes_across_managers(tmp_path, monkeypatch):
    _atomic_json(tmp_path / "default.json", record(expires_at=0))
    exchanges = []
    def exchange(data):
        exchanges.append(data)
        time.sleep(.02)
        return {"access_token": "new", "refresh_token": "rotated", "token_type": "Bearer", "expires_in": 3600}
    monkeypatch.setattr(TokenManager, "_exchange", staticmethod(exchange))
    managers = [TokenManager(root=tmp_path) for _ in range(8)]
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(lambda m: m.access_token(), managers)) == ["new"] * 8
    assert len(exchanges) == 1
    assert managers[0].read()["refresh_token"] == "rotated"
    assert (tmp_path / "default.json").stat().st_mode & 0o777 == 0o600
    assert "scope" not in exchanges[0]


def test_refresh_serializes_across_processes(tmp_path):
    import subprocess
    import sys
    _atomic_json(tmp_path / "default.json", record(expires_at=0))
    program = '''
import sys, time
from pathlib import Path
from app.auth.chatgpt import TokenManager
root = Path(sys.argv[1])
def exchange(data):
    with (root / "refresh-count").open("a") as out:
        out.write("refresh\\n")
    time.sleep(.05)
    return {"access_token":"new", "refresh_token":"rotated", "token_type":"Bearer", "expires_in":3600}
TokenManager._exchange = staticmethod(exchange)
assert TokenManager(root=root).access_token() == "new"
'''
    children = [subprocess.Popen([sys.executable, "-c", program, str(tmp_path)]) for _ in range(4)]
    assert [child.wait(timeout=15) for child in children] == [0] * 4
    assert (tmp_path / "refresh-count").read_text().splitlines() == ["refresh"]


@pytest.mark.parametrize("terminal", [True, False])
def test_refresh_error_preserves_identity_and_handles_tokens(tmp_path, monkeypatch, terminal):
    manager = TokenManager(root=tmp_path)
    _atomic_json(manager.path, record(expires_at=0))
    def fail(data):
        error = AuthError("refresh failure")
        error.terminal = terminal
        raise error
    monkeypatch.setattr(manager, "_exchange", fail)
    with pytest.raises(AuthError):
        manager.access_token()
    saved = manager.read()
    assert saved["client_id"] == "oaiapp_test"
    assert ("refresh_token" not in saved) == terminal


def test_missing_scope_prevents_inference(tmp_path):
    manager = TokenManager(root=tmp_path)
    _atomic_json(manager.path, record(scopes=[]))
    with pytest.raises(AuthError, match="尚未授权"):
        manager.access_token()


def test_account_path_traversal_rejected(tmp_path):
    with pytest.raises(AuthError):
        TokenManager("../other", root=tmp_path)


def test_logout_clears_tokens_keeps_client_on_network_failure(tmp_path, monkeypatch):
    import httpx
    manager = TokenManager(root=tmp_path)
    _atomic_json(manager.path, record(id_token="secret"))
    def fail(*args, **kwargs):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(httpx, "get", fail)
    assert manager.logout() is False
    assert manager.read() == {"client_id": "oaiapp_test", "subject": "user1"}


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path))
    return ChatGPTAdapter(LLMConfig(
        provider="openai_chatgpt", model="gpt-6.1-sol", profile_name="codex",
        base_url=None, api_key=None, auth_token=None, temperature=0.7, top_p=None,
        context_size=None, timeout_seconds=60, stream=True, reasoning_effort="medium",
        capabilities=["chat", "tools", "vision"],
    ))


def item(**data):
    def dump(value):
        if isinstance(value, NS):
            return dump(vars(value))
        if isinstance(value, dict):
            return {key: dump(part) for key, part in value.items()}
        if isinstance(value, list):
            return [dump(part) for part in value]
        return value
    return NS(**data, model_dump=lambda **kwargs: dump(data))


def set_events(adapter, monkeypatch, events):
    client = MagicMock()
    client.responses.create.return_value.__enter__.return_value = iter(events)
    client.__enter__.return_value = client
    monkeypatch.setattr(adapter, "_client", lambda: client)
    return client


def complete(output):
    return NS(type="response.completed", response=NS(status="completed", output=output,
              usage=NS(input_tokens=10, output_tokens=3), model="gpt-6.1-sol"))


def test_oauth_http_client_reuses_transport_and_rotates_on_token_change(adapter, monkeypatch):
    tokens = iter(["first", "first", "renewed"])
    monkeypatch.setattr(adapter.tokens, "access_token", lambda: next(tokens))
    clients = []

    def make_client(**kwargs):
        client = MagicMock(api_key=kwargs["api_key"])
        clients.append(client)
        return client

    monkeypatch.setattr("openai.OpenAI", make_client)
    assert adapter._client() is adapter._client()
    assert adapter._client() is clients[1]
    clients[0].close.assert_called_once_with()
    adapter.close()
    clients[1].close.assert_called_once_with()


def test_codex_profile_prefers_websocket_unless_disabled(monkeypatch):
    from app.config.loader import load_config

    monkeypatch.setattr("app.config.loader.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.delenv("LLM_CHATGPT_WEBSOCKET", raising=False)
    assert load_config("codex").chatgpt_websocket is True
    assert load_config("llm_gpt").chatgpt_websocket is False

    monkeypatch.setenv("LLM_CHATGPT_WEBSOCKET", "0")
    assert load_config("codex").chatgpt_websocket is False


@pytest.mark.parametrize("websocket", [True, False])
def test_codex_requests_fast_and_records_actual_tier(monkeypatch, tmp_path, websocket):
    from app.config.loader import load_config
    from app.models.request_audit import observe_model_requests

    monkeypatch.setattr("app.config.loader.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path))
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
    cfg = load_config("codex")
    cfg.chatgpt_websocket = websocket
    adapter = ChatGPTAdapter(cfg)
    adapter.bind_conversation()
    reply = complete([item(type="message", role="assistant", content=[{"type": "output_text", "text": "ok"}])])
    reply.response.service_tier = "default"
    client = set_events(adapter, monkeypatch, [reply])
    socket = client.responses.connect.return_value.__enter__.return_value
    socket.recv.return_value = reply
    events = []
    with observe_model_requests(lambda kind, payload: events.append(payload)):
        assert adapter.create_message([{"role": "user", "content": "hi"}]).text == "ok"
    sent = json.loads(socket.send_raw.call_args.args[0]) if websocket else client.responses.create.call_args.kwargs
    assert sent["service_tier"] == "fast"
    assert sent["reasoning"] == {"effort": "medium"}
    assert events[0]["service_tier"] == "fast"
    assert events[0]["actual_service_tier"] == "default"
    adapter.close()


def test_service_tier_config_is_optional_and_validated(monkeypatch):
    from app.config.loader import load_config

    monkeypatch.setattr("app.config.loader.load_dotenv", lambda *args, **kwargs: None)
    params = {}
    monkeypatch.setattr("app.config.loader.load_yaml", lambda path: {"models": {
        "test": {"provider": "openai_chatgpt", "params": params},
        "other": {"provider": "openai", "params": params},
    }})
    assert load_config("test").service_tier is None
    params["service_tier"] = "default"
    assert load_config("test").service_tier == "default"
    assert load_config("other").service_tier is None
    params["service_tier"] = "typo"
    with pytest.raises(ValueError, match="service_tier"):
        load_config("test")


def test_auto_compaction_threshold_applies_only_to_oauth_profiles(monkeypatch, tmp_path):
    from app.agent.context_budget import ContextBudget
    from app.config.loader import load_config
    from app.models.router import build_model_router

    monkeypatch.setattr("app.config.loader.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path))
    monkeypatch.delenv("LLM_AUTO_COMPACT_TOKEN_LIMIT", raising=False)
    cfg = load_config("codex")
    assert cfg.auto_compact_token_limit is None
    cfg.context_size = 500_000
    assert ContextBudget.from_llm(build_model_router(cfg)).compact_threshold == 450_000
    monkeypatch.setenv("LLM_AUTO_COMPACT_TOKEN_LIMIT", "50000")
    assert load_config("codex").auto_compact_token_limit == 50_000
    assert load_config("llm_gpt").auto_compact_token_limit is None
    monkeypatch.setenv("LLM_AUTO_COMPACT_TOKEN_LIMIT", "0")
    assert load_config("codex").auto_compact_token_limit == 0


def test_compaction_uses_reported_prefix_and_only_estimates_new_items(adapter, monkeypatch):
    from app.agent.context import ContextManager
    from app.agent.context_budget import ContextBudget, estimate_active_messages_tokens, estimate_messages_tokens
    from app.models.router import ModelRouter

    assistant = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    event = complete([assistant])
    event.response.usage = NS(input_tokens=12_000, output_tokens=90)
    set_events(adapter, monkeypatch, [event])
    router = ModelRouter(adapter)
    budget = ContextBudget.from_context_size(100_000, auto_compact_token_limit=20_000)
    compressor = MagicMock()
    context = ContextManager(budget, compressor)
    context.bind_context_model(router)
    historical = {"type": "reasoning", "id": "rs_big", "summary": [], "encrypted_content": "x" * 90_000}
    history = [historical, {"role": "user", "content": "continue"}]

    assert context.estimate(history) < 20_000  # No server sample yet.
    result = router.create_message(history, system="policy")
    tail = {"role": "user", "content": "follow-up"}
    history.extend([*result.provider_payload, tail])
    expected = 12_090 + estimate_active_messages_tokens([tail])
    assert estimate_messages_tokens(history) > 20_000
    assert context.estimate(history, system="policy") == expected
    assert context.report(history, system="policy")["estimated_input_tokens"] == expected
    assert not context.compact_before_model_call(history, system="policy")
    compressor.compact.assert_not_called()
    assert router.active_context_tokens(history, system="changed", tools=None) is None
    assert router.active_context_tokens(history[1:], system="policy", tools=None) is None

    sizes = [context.estimate([{**historical, "encrypted_content": "a" * n}])
             for n in (182306, 182307)]
    assert 33_000 < sizes[0] <= sizes[1] <= sizes[0] + 1
    huge = {**historical, "encrypted_content": "a" * 600_000}
    assert context.estimate([huge], system="changed") > budget.safe_input_limit


def test_prewarm_reuses_handshake_without_submitting_input(adapter, monkeypatch):
    client = MagicMock()
    socket = client.responses.connect.return_value.__enter__.return_value
    monkeypatch.setattr(adapter, "_client", lambda: client)
    adapter.bind_conversation(cache_key="warm")
    adapter.prewarm()
    adapter._warmup.join(timeout=2)
    socket.send_raw.assert_not_called()
    socket.recv.return_value = complete([item(type="message", role="assistant",
        content=[{"type": "output_text", "text": "ok"}])])
    assert adapter.create_message([{"role": "user", "content": "hello"}]).text == "ok"
    client.responses.connect.assert_called_once()
    assert json.loads(socket.send_raw.call_args.args[0])["include"] == ["reasoning.encrypted_content"]
    adapter.close()


def test_explicit_include_rejection_retries_without_optional_field(adapter, monkeypatch):
    from app.models.router import ModelRouter
    client = MagicMock()
    socket = client.responses.connect.return_value.__enter__.return_value
    monkeypatch.setattr(adapter, "_client", lambda: client)
    socket.recv.side_effect = [
        NS(type="error", status=400, error={"code": "unsupported_parameter", "param": "include[0]"}),
        complete([item(type="message", role="assistant", content=[{"type": "output_text", "text": "ok"}])]),
    ]
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("test")
    assert router.create_message([{"role": "user", "content": "hello"}]).text == "ok"
    first, second = [json.loads(call.args[0]) for call in socket.send_raw.call_args_list]
    assert first.pop("include") == ["reasoning.encrypted_content"]
    assert first == second


def test_bound_oauth_session_uses_http_when_websocket_is_disabled(adapter, monkeypatch):
    adapter._cfg.chatgpt_websocket = False
    adapter.bind_conversation()
    adapter.prewarm()
    assert adapter._warmup is None
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    client = set_events(adapter, monkeypatch, [complete([message])])

    assert adapter.create_message([]).text == "done"

    client.responses.connect.assert_not_called()
    client.responses.create.assert_called_once()


def test_delegated_oauth_websockets_are_isolated_and_reused_on_resume(adapter, monkeypatch, tmp_path):
    from app.models.router import ModelRouter
    from tests.support.delegation import manager

    adapter._cfg.context_size = 64000
    monkeypatch.setattr(TokenManager, "access_token", lambda self: "fake")
    clients = [MagicMock(api_key="fake"), MagicMock(api_key="fake")]
    client_iter = iter(clients)
    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: next(client_iter))
    first_ws, second_ws = [client.responses.connect.return_value.__enter__.return_value for client in clients]
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "finding"}])
    first = complete([message])
    first.response.id = "resp_child"
    first_ws.recv.side_effect = [first, complete([message])]
    second_ws.recv.return_value = NS(type="error", code="admission_denied")

    m = manager(tmp_path)
    m.llm = ModelRouter(adapter)
    try:
        initial = m.spawn("first evidence", role="reviewer", max_steps=3, max_tool_calls=3)["child_run_id"]
        assert m.wait([initial], 2)["agents"][0]["status"] == "succeeded"
        sibling = m.spawn("other evidence", role="reviewer", max_steps=3, max_tool_calls=3)["child_run_id"]
        assert m.wait([sibling], 2)["agents"][0]["status"] == "failed"
        second_ws.close.assert_called_once()
        continued = m.resume(initial, "follow up", max_steps=3, max_tool_calls=3)["child_run_id"]
        assert m.wait([continued], 2)["agents"][0]["status"] == "succeeded"

        initial_payload, resume_payload = [json.loads(call.args[0]) for call in first_ws.send_raw.call_args_list]
        sibling_payload = json.loads(second_ws.send_raw.call_args.args[0])
        assert "previous_response_id" not in initial_payload and "previous_response_id" not in sibling_payload
        assert resume_payload["previous_response_id"] == "resp_child"
        assert [entry["role"] for entry in resume_payload["input"]] == ["user", "user"]
        assert "follow up" in resume_payload["input"][-1]["content"][0]["text"]
        for client in clients:
            client.responses.connect.assert_called_once()
            client.responses.create.assert_not_called()
        first_ws.close.assert_not_called()
        m.close(initial)
        first_ws.close.assert_called_once()
    finally:
        m.finish()


def test_default_websocket_continues_exact_prefix_and_resets_on_changed_history(adapter, monkeypatch):
    from app.models.request_audit import observe_model_requests
    from app.models.router import ModelRouter

    client = MagicMock()
    connection = client.responses.connect.return_value.__enter__.return_value
    call = item(type="function_call", id="fc1", name="echo", namespace="agentlab", call_id="c1", arguments="{}")
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    replies = [complete([call]), complete([message]), complete([message])]
    for index, event in enumerate(replies):
        event.response.id = f"resp_{index}"
    connection.recv.side_effect = replies
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter)
    router.bind_cache_scope("session")
    history = [{"role": "user", "content": "echo"}]
    events = []
    with observe_model_requests(lambda kind, payload: events.append(payload)):
        first = router.create_message(history, system="stable", tools=TOOLS)
        history.extend(first.provider_payload)
        history.extend(router.format_tool_results([ToolResult("c1", "evidence")]))
        assert router.create_message(history, system="stable", tools=TOOLS).text == "done"
        history = [{"role": "user", "content": "different history"}]
        router.create_message(history, system="stable", tools=TOOLS)
    first_sent, second, third = [json.loads(call.args[0]) for call in connection.send_raw.call_args_list]
    assert len(first_sent["input"]) == 3 and "previous_response_id" not in first_sent
    assert second["previous_response_id"] == "resp_0"
    assert second["input"] == [{"type": "function_call_output", "call_id": "c1", "output": "evidence"}]
    assert "previous_response_id" not in third
    assert all(body["store"] is False and "stream" not in body for body in (first_sent, second, third))
    assert events[1]["sent_input_items"] == 1 and events[1]["input_items"] == 5
    assert [event["full_context_reason"] for event in events] == ["no_connection_anchor", None, "input_not_appended"]
    client.responses.connect.assert_called_once()
    client.responses.create.assert_not_called()
    router.close()
    connection.close.assert_called_once()


def test_turn_state_survives_ws_reconnect_and_http_fallback_but_not_next_turn(adapter, monkeypatch):
    from app.models.codex_turn import TURN_STATE_HEADER, codex_turn
    from app.models.request_audit import observe_model_requests, ResponsesRequestPrefix

    adapter._cfg.profile_name = "codex"
    adapter.bind_conversation(cache_key="session")
    client = MagicMock()
    monkeypatch.setattr(adapter, "_client", lambda: client)
    first, second = MagicMock(), MagicMock()
    first._connection.response.headers = {}
    second._connection.response.headers = {TURN_STATE_HEADER: "do-not-replace-first-route"}
    first.recv.side_effect = [NS(type="response.metadata", headers={"X-Codex-Turn-State": "private-route"}),
                             ConnectionResetError("WS broke")]
    second.recv.side_effect = ConnectionResetError("WS broke again")
    client.responses.connect.return_value.__enter__.side_effect = [first, second]
    reply = complete([item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])])
    client.responses.create.return_value.__enter__.side_effect = [iter([reply]), iter([reply])]
    history = [{"role": "user", "content": "hello"}]

    @codex_turn
    def first_turn():
        for _ in range(2):
            with pytest.raises(ProviderStreamError) as error:
                adapter.create_message(history)
        assert adapter.fallback_after_stream_retries(error.value)
        assert adapter.create_message(history).text == "done"

    @codex_turn
    def next_turn():
        assert adapter.create_message(history).text == "done"

    events = []
    with observe_model_requests(lambda kind, payload: events.append(payload)):
        first_turn()
        next_turn()
    ws_headers = [call.kwargs["extra_headers"] for call in client.responses.connect.call_args_list]
    http_requests = [call.kwargs for call in client.responses.create.call_args_list]
    assert TURN_STATE_HEADER not in ws_headers[0]
    assert ws_headers[1][TURN_STATE_HEADER] == http_requests[0]["extra_headers"][TURN_STATE_HEADER] == "private-route"
    assert TURN_STATE_HEADER not in http_requests[1]["extra_headers"]
    assert [event["turn_state_sent"] for event in events] == [False, True, True, False]
    assert [event["turn_state_received"] for event in events] == [True, True, False, False]
    assert all(event["request_submitted"] for event in events)
    assert events[2]["full_context_reason"] == "http_full_context"
    assert events[2]["send_fixed_prefix_sha256"] == ResponsesRequestPrefix.fixed_prefix(http_requests[0])[1]
    assert events[2]["send_fixed_prefix_sha256"] != events[2]["fixed_prefix_sha256"]
    assert "private-route" not in json.dumps(events)


@pytest.mark.parametrize("turn_headers,expected", [
    (["opaque"], "opaque"),
    (["opaque", "opaque"], "opaque"),
    (["opaque", "different"], None),
])
def test_websocket_upgrade_handles_repeated_response_headers(adapter, monkeypatch, turn_headers, expected):
    from websockets.datastructures import Headers

    from app.models.codex_turn import TURN_STATE_HEADER, codex_turn

    adapter.bind_conversation(cache_key="session")
    client = MagicMock()
    monkeypatch.setattr(adapter, "_client", lambda: client)
    socket = client.responses.connect.return_value.__enter__.return_value
    socket._connection.response.headers = Headers([
        ("Set-Cookie", "first=1"),
        ("Set-Cookie", "second=2"),
        *((TURN_STATE_HEADER, value) for value in turn_headers),
    ])
    socket.recv.return_value = complete([
        item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}]),
    ])

    @codex_turn
    def turn():
        assert adapter.create_message([{"role": "user", "content": "hello"}]).text == "done"
        assert adapter._turn_routing_headers().get(TURN_STATE_HEADER) == expected

    turn()
    socket.send_raw.assert_called_once()
    client.responses.create.assert_not_called()


def test_http_turn_state_is_retained_only_by_the_same_adapter_and_turn(adapter, monkeypatch):
    from app.models.codex_turn import TURN_STATE_HEADER, codex_turn

    adapter._cfg.chatgpt_websocket = False
    other = ChatGPTAdapter(adapter._cfg)
    client = MagicMock()
    for current in (adapter, other):
        current.bind_conversation(cache_key="session")
        monkeypatch.setattr(current, "_client", lambda: client)
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])

    class HttpStream:
        def __init__(self, headers):
            self.response = NS(headers=headers, status_code=200)

        def __iter__(self):
            return iter([complete([message])])

    client.responses.create.return_value.__enter__.side_effect = [
        HttpStream({TURN_STATE_HEADER: "opaque"}), HttpStream({}), HttpStream({}), HttpStream({}),
    ]

    @codex_turn
    def turn():
        adapter.create_message([])
        other.create_message([])
        adapter.create_message([])

    turn()
    codex_turn(lambda: adapter.create_message([]))()
    calls = client.responses.create.call_args_list
    assert [(call.kwargs.get("extra_headers") or {}).get(TURN_STATE_HEADER) for call in calls] == [
        None, None, "opaque", None,
    ]


def test_websocket_connect_rejection_falls_back_before_sending_inference(adapter, monkeypatch):
    adapter.bind_conversation()
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    client = set_events(adapter, monkeypatch, [complete([message])])
    client.responses.connect.side_effect = ImportError("websockets is missing")
    assert adapter.create_message([]).text == "done"
    client.responses.create.return_value.__enter__.return_value = iter([complete([message])])
    assert adapter.create_message([]).text == "done"
    client.responses.connect.assert_called_once()
    assert client.responses.create.call_count == 2


@pytest.mark.parametrize("profile", ["codex", "another_oauth_profile"])
def test_https_cache_identity_is_stable_and_limited_to_codex_profile(adapter, monkeypatch, profile):
    from app.models.request_audit import observe_model_requests
    from app.models.router import ModelRouter

    adapter._cfg.profile_name = profile
    adapter._cfg.chatgpt_websocket = False
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    result = complete([message])
    result.response.usage.input_tokens_details = NS(cached_tokens=4)
    client = set_events(adapter, monkeypatch, [result])
    router = ModelRouter(adapter)
    scopes = ["session-a", "session-a", "session-b"]
    with observe_model_requests(lambda *_: None):
        for scope in scopes:
            router.bind_cache_scope(scope)
            client.responses.create.return_value.__enter__.return_value = iter([result])
            assert router.create_message([]).usage["cache_read_input_tokens"] == 4

    sent = [call.kwargs for call in client.responses.create.call_args_list]
    keys = [params.get("prompt_cache_key") for params in sent]
    for params, key in zip(sent, keys):
        headers = params["extra_headers"]
        assert headers["X-Client-Request-Id"].startswith("agentlab-")
        assert headers.get("session-id") == headers.get("thread-id") == key
    if profile == "codex":
        assert keys[0] and keys[0] == keys[1] != keys[2]
        assert all(key not in scopes for key in keys)
    else:
        assert keys == [None, None, None]


def test_websocket_expired_previous_response_retries_with_full_history(adapter, monkeypatch):
    from app.models.router import ModelRouter

    client = MagicMock()
    connection = client.responses.connect.return_value.__enter__.return_value
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    first = complete([message])
    first.response.id = "resp_expired"
    connection.recv.side_effect = [first, NS(type="error", code="previous_response_not_found"), complete([message])]
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter, retry_sleep=lambda delay: None)
    router.bind_cache_scope("session")
    history = [{"role": "user", "content": "first"}]
    history.extend(router.create_message(history).provider_payload)
    history.append({"role": "user", "content": "second"})

    assert router.create_message(history).text == "done"

    original, continuation, retry = [json.loads(call.args[0]) for call in connection.send_raw.call_args_list]
    assert continuation["previous_response_id"] == "resp_expired"
    assert "previous_response_id" not in retry
    assert retry["input"][:len(original["input"])] == original["input"]
    assert retry["input"][-1:] == continuation["input"]
    client.responses.create.assert_not_called()


@pytest.mark.parametrize("with_compaction", [False, True])
def test_websocket_replays_tool_definitions_after_compaction(adapter, monkeypatch, with_compaction):
    from app.models.request_audit import observe_model_requests
    from app.models.router import ModelRouter

    client = MagicMock()
    socket = client.responses.connect.return_value.__enter__.return_value
    call = item(type="function_call", id="fc_1", call_id="call_1", name="echo", arguments="{}")
    reply = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    first = complete([call])
    first.response.id = "resp_with_tools"

    def receive():
        payload = json.loads(socket.send_raw.call_args.args[0])
        if with_compaction:
            assert [tool["name"] for tool in payload.get("tools", [])] == ["echo"]
            assert payload["tool_choice"] == {
                "type": "allowed_tools", "mode": "auto",
                "tools": [{"type": "function", "name": "echo"}],
            }
            assert all(tool["name"] != "echo" for entry in payload["input"]
                       if entry.get("type") == "additional_tools" for tool in entry["tools"])
        else:
            assert "tools" not in payload
        if socket.send_raw.call_count == 1:
            return first
        return complete([reply])

    socket.recv.side_effect = receive
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter)
    router.bind_cache_scope("session")
    history = [{"role": "user", "content": "first"}]
    router.prepare_request_history(history, TOOLS, "policy")
    if with_compaction:
        history.insert(-1, {"type": "compaction", "id": "cmp_1", "encrypted_content": "opaque"})
    requests = []
    with observe_model_requests(lambda kind, payload: requests.append(payload)):
        history.extend(router.create_message(history, tools=TOOLS, system="policy").provider_payload)
        history.extend(router.format_tool_results([ToolResult("call_1", "result")]))
        assert router.create_message(history, tools=TOOLS, system="policy").text == "done"

    initial, followup = [json.loads(call.args[0]) for call in socket.send_raw.call_args_list]
    assert followup["tool_choice"] == initial["tool_choice"]
    assert followup["previous_response_id"] == "resp_with_tools"
    assert len(followup["input"]) == 1
    assert requests[-1]["full_context_reason"] is None
    assert any(entry.get("type") == "additional_tools" for entry in history)
    assert followup["input"][-1]["type"] == "function_call_output"
    client.responses.create.assert_not_called()


def test_direct_terminal_hint_keeps_automatic_tool_choice_on_wire(adapter, monkeypatch):
    from app.agent.runtime import AgentSession
    from app.models.router import ModelRouter
    from app.tools.registry import Tool, ToolRegistry

    client = MagicMock()
    socket = client.responses.connect.return_value.__enter__.return_value
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter)
    router.bind_cache_scope("session")
    registry = ToolRegistry()
    executed = []

    def execute(args):
        executed.append(args)
        return '{"status":"exited","exit_code":0}'

    for name in ("exec_command", "write_stdin", "read_request_stats"):
        registry.register(Tool(name, name, {"type": "object"}, execute))
    refusal = item(type="message", role="assistant",
                   content=[{"type": "output_text", "text": "没有终端"}])
    call = item(type="function_call", id="fc_start", call_id="call_start",
                name="exec_command", arguments='{"command":"true"}')
    reply = item(type="message", role="assistant",
                 content=[{"type": "output_text", "text": "已执行"}])
    responses = iter([complete([refusal]), complete([call]), complete([reply])])

    socket.recv.side_effect = responses
    session = AgentSession(router, registry, orchestrate=False)
    session.messages = [{"role": "user", "content": "你来操作试一下"}]

    assert session.chat("继续") == "已执行"
    assert executed == [{"command": "true"}]
    first, retry, last = [json.loads(entry.args[0]) for entry in socket.send_raw.call_args_list]
    assert [payload["tool_choice"]["mode"] for payload in (first, retry, last)] == ["auto"] * 3
    assert first["tool_choice"] == retry["tool_choice"] == last["tool_choice"]
    assert "尚无命令退出记录" in json.dumps(retry["input"], ensure_ascii=False)
    assert {tool["name"] for entry in session.messages if entry.get("type") == "additional_tools"
            for tool in entry["tools"]} == {"read_request_stats", "exec_command", "write_stdin", "report_progress"}


def test_websocket_nested_error_keeps_code_and_redacted_diagnostics(adapter, monkeypatch):
    from openai.resources.responses.responses import ResponsesConnection
    from app.models.request_audit import observe_model_requests
    from app.models.router import ModelRouter

    client = MagicMock()
    connection = client.responses.connect.return_value.__enter__.return_value
    frame = {"type": "error", "status": 400, "request_id": "req_ws",
             "error": {"code": "invalid_request", "param": "input[0]",
                       "message": "Rejected WebSocket input. Bearer sensitive.test.token"}}
    connection.recv.return_value = ResponsesConnection.parse_event(None, json.dumps(frame))
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter)
    router.bind_cache_scope("session")
    events = []
    with observe_model_requests(lambda kind, payload: events.append(payload)):
        with pytest.raises(ChatGPTError, match="Rejected WebSocket input") as failure:
            router.create_message([{"role": "user", "content": "hello"}])
    assert failure.value.param == "input[0]"
    assert "sensitive.test.token" not in str(failure.value)
    assert events[0]["error_code"] == "invalid_request"
    assert events[0]["http_status"] == 400 and events[0]["request_id"] == "req_ws"
    connection.send_raw.assert_called_once()
    client.responses.create.assert_not_called()


def test_websocket_connection_limit_reconnects_with_full_input(adapter, monkeypatch):
    from app.models.router import ModelRouter

    client, old, new = MagicMock(), MagicMock(), MagicMock()
    client.responses.connect.return_value.__enter__.side_effect = [old, new]
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    old.recv.return_value = NS(type="error", error={"code": "websocket_connection_limit_reached"})
    new.recv.return_value = complete([message])
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("session")

    assert router.create_message([{"role": "user", "content": "hello"}]).text == "done"
    old.close.assert_called_once()
    assert json.loads(old.send_raw.call_args.args[0]) == json.loads(new.send_raw.call_args.args[0])
    client.responses.create.assert_not_called()


def test_idle_websocket_is_replaced_before_submission(monkeypatch):
    from app.models.responses_websocket import ResponsesWebSocket

    client, stale, fresh = MagicMock(), MagicMock(), MagicMock()
    stale._connection.close_code = None
    stale._connection.ping.return_value.wait.return_value = False
    client.responses.connect.return_value.__enter__.side_effect = [stale, fresh]
    times = iter([0, 21, 22])
    monkeypatch.setattr("app.models.responses_websocket.time.monotonic", lambda: next(times))
    websocket = ResponsesWebSocket()
    websocket.open(client, 10)
    websocket.anchor = ("resp_old", {}, [])
    websocket.open(client, 10)

    assert websocket.connection is fresh and websocket.anchor is None
    stale.close.assert_called_once()
    stale.send_raw.assert_not_called()
    assert client.responses.connect.call_args.kwargs["websocket_connection_options"]["ping_interval"] is None


@pytest.mark.parametrize(("bypass", "env", "uses_proxy"), [
    (";localhost;;*.example.com", {}, True),
    (";api.openai.com;", {}, False),
    (";192.0.2.*;", {}, False),
    ("localhost", {}, False),
    (";localhost;", {"no": "api.openai.com"}, False),
])
def test_websocket_ignores_blank_windows_proxy_exclusions(monkeypatch, bypass, env, uses_proxy):
    from app.models import responses_websocket as ws

    proxy = "http://127.0.0.1:7890"
    registry = MagicMock()
    registry.QueryValueEx.return_value = (bypass, 1)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(ws.platform, "system", lambda: "Windows")
    monkeypatch.setattr(ws.request, "getproxies_environment", lambda: env)
    monkeypatch.setattr(ws.request, "getproxies_registry", lambda: {"https": proxy}, raising=False)
    monkeypatch.setattr(ws.socket, "gethostbyname", lambda _: "192.0.2.10")
    client = MagicMock()
    client.base_url.host = "api.openai.com"

    ws.ResponsesWebSocket().open(client, 10)

    options = client.responses.connect.call_args.kwargs["websocket_connection_options"]
    assert options.get("proxy") == (proxy if uses_proxy else None)


def test_rejected_reasoning_survives_reload_and_stays_session_scoped(adapter, tmp_path):
    from app.agent.profiles import AgentProfile
    from app.agent.runtime import AgentSession
    from app.agent.session_router import SessionRouter
    from app.models.router import ModelRouter
    from app.storage import Storage
    from app.tools.registry import ToolRegistry

    path = tmp_path / "reasoning.db"
    old_item = {"type": "reasoning", "id": "rs_stale", "summary": [], "encrypted_content": "opaque"}
    message = {"role": "user", "content": "visible history"}

    def make_router(storage):
        def factory(profile, sid):
            return AgentSession(ModelRouter(ChatGPTAdapter(adapter._cfg)), ToolRegistry())
        return SessionRouter(storage, factory, {"default": AgentProfile("default", "Default", "codex")})

    storage = Storage(path)
    try:
        router = make_router(storage)
        sid = router.new("default")
        current = router.current.llm._adapter
        assert current._recover_encrypted_history("invalid_encrypted_content", 400, {"input": [old_item]}, None)
        storage.save_messages(sid, [old_item, message])
    finally:
        storage.close()

    storage = Storage(path)
    try:
        router = make_router(storage)
        assert router.switch(sid)
        loaded = router.current.llm._adapter
        assert storage.load_messages(sid) == [old_item, message]
        assert all(entry.get("id") != "rs_stale" for entry in loaded._input_items([old_item, message]))
        router.new("default")
        assert router.current.llm._adapter._input_items([old_item]) == [old_item]
    finally:
        storage.close()


def test_websocket_disconnect_retries_with_full_input_and_discards_partial(adapter, monkeypatch):
    from app.models.request_audit import observe_model_requests
    from app.models.router import ModelRouter

    client, connection, fresh = MagicMock(), MagicMock(), MagicMock()
    client.responses.connect.return_value.__enter__.side_effect = [connection, fresh]
    disconnect = OSError("connection lost")
    disconnect.rcvd = NS(code=1011)
    connection.recv.side_effect = [NS(type="response.output_text.delta", output_index=0, delta="partial"), disconnect]
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    fresh.recv.return_value = complete([message])
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter, retry_sleep=lambda delay: None)
    router.bind_cache_scope("session")

    events = []
    discard = MagicMock()
    with observe_model_requests(lambda kind, payload: events.append(payload)):
        response = router.create_message([{"role": "user", "content": "first"}], discard_partial=discard)
    assert response.text == "done"
    assert events[0]["websocket_failure_phase"] == "receive"
    assert events[0]["websocket_exception_type"] == "OSError"
    assert events[0]["websocket_close_codes"] == {"rcvd": 1011}

    connection.send_raw.assert_called_once()
    connection.close.assert_called_once()
    discard.assert_called_once()
    first_payload = json.loads(connection.send_raw.call_args.args[0])
    retry_payload = json.loads(fresh.send_raw.call_args.args[0])
    assert retry_payload["input"] == first_payload["input"]
    assert "previous_response_id" not in retry_payload
    client.responses.create.assert_not_called()


@pytest.mark.parametrize("phase", ["handshake", "receive"])
def test_websocket_exhaustion_switches_to_http_for_the_session(adapter, monkeypatch, phase):
    from app.models.router import ModelRouter

    adapter._cfg.profile_name = "codex"
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    client = set_events(adapter, monkeypatch, [complete([message])])
    connects = client.responses.connect
    if phase == "handshake":
        connects.side_effect = ConnectionResetError("connection lost")
    else:
        connects.return_value.__enter__.return_value.recv.side_effect = ConnectionResetError("connection lost")
    creates = client.responses.create
    creates.side_effect = [ConnectionResetError("HTTP connection lost") for _ in range(5)] + [DEFAULT, DEFAULT]
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("session")

    assert router.create_message([]).text == "done"
    client.responses.create.return_value.__enter__.return_value = iter([complete([message])])
    assert router.create_message([]).text == "done"
    assert connects.call_count == 6  # Initial attempt plus five Codex retries.
    assert creates.call_count == 7  # HTTP has a fresh retry budget, then the next turn stays on HTTP.
    keys = {call.kwargs["prompt_cache_key"] for call in creates.call_args_list}
    assert len(keys) == 1
    key = next(iter(keys))
    headers = {"session-id": key, "thread-id": key}
    assert all(call.kwargs["extra_headers"] == headers for call in connects.call_args_list)
    assert all(call.kwargs["extra_headers"] == headers for call in creates.call_args_list)
    if phase == "receive":
        connection = connects.return_value.__enter__.return_value
        assert connection.send_raw.call_count == 6
        assert all(json.loads(call.args[0])["prompt_cache_key"] == key for call in connection.send_raw.call_args_list)


def test_codex_websocket_reopens_when_cache_scope_changes(adapter, monkeypatch):
    from app.models.router import ModelRouter

    adapter._cfg.profile_name = "codex"
    client, old, fresh = MagicMock(), MagicMock(), MagicMock()
    client.responses.connect.return_value.__enter__.side_effect = [old, fresh]
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    old.recv.return_value = fresh.recv.return_value = complete([message])
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter)

    for scope in ("first", "first", "second"):
        router.bind_cache_scope(scope)
        assert router.create_message([]).text == "done"

    first, second = client.responses.connect.call_args_list
    assert first.kwargs["extra_headers"]["session-id"] != second.kwargs["extra_headers"]["session-id"]
    assert old.send_raw.call_count == 2
    old.close.assert_called_once()
    assert "previous_response_id" not in json.loads(fresh.send_raw.call_args.args[0])


@pytest.mark.parametrize("status", [None, 401, 403, 426])
def test_websocket_handshake_terminal_statuses(adapter, monkeypatch, status):
    from app.models.router import ModelRouter
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidMessage, InvalidStatus
    from websockets.http11 import Response

    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    client = set_events(adapter, monkeypatch, [complete([message])])
    client.responses.connect.side_effect = (
        InvalidMessage("did not receive a valid HTTP response") if status is None
        else InvalidStatus(Response(status, "handshake rejected", Headers()))
    )
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("session")

    if status in {None, 426}:
        assert router.create_message([]).text == "done"
        client.responses.create.assert_called_once()
    else:
        with pytest.raises(ChatGPTError, match="admission_denied"):
            router.create_message([])
        client.responses.create.assert_not_called()
    client.responses.connect.assert_called_once()


def test_resume_preserves_reasoning_ciphertext_and_skips_legacy_redaction(adapter, tmp_path):
    from app.storage import Storage

    valid = {"type": "reasoning", "id": "rs_valid", "summary": [],
             "encrypted_content": "prefix-sk-" + "x" * 24}
    corrupted = {**valid, "id": "rs_old", "encrypted_content": "prefix-sk-***"}
    user = {"role": "user", "content": "resume"}
    storage = Storage(tmp_path / "reasoning.db")
    try:
        storage.create_session("session", "agent", "codex")
        storage.save_messages("session", [valid, corrupted, user])
        restored = storage.load_messages("session")
        assert restored == [valid, corrupted, user]
        assert adapter._input_items(restored) == [valid, *adapter._input_items([user])]
    finally:
        storage.close()


def test_oauth_retries_rejected_reasoning_without_removing_visible_history(adapter, monkeypatch):
    from app.models.request_audit import observe_model_requests
    from app.models.router import ModelRouter

    client, old, fresh = MagicMock(), MagicMock(), MagicMock()
    client.responses.connect.return_value.__enter__.side_effect = [old, fresh]
    old.recv.return_value = NS(type="error", status=400, error={"code": "invalid_encrypted_content"})
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    fresh.recv.side_effect = [complete([message]), complete([message])]
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("session")
    history = [{"role": "user", "content": "first"},
               {"type": "reasoning", "id": "rs_stale", "summary": [], "encrypted_content": "opaque"},
               {"type": "function_call", "call_id": "c1", "name": "echo", "arguments": "{}"},
               {"type": "function_call_output", "call_id": "c1", "output": "evidence"},
               {"role": "user", "content": "continue"}]
    events = []
    with observe_model_requests(lambda kind, payload: events.append((kind, payload))):
        assert router.create_message(history).text == "done"
    old_payload = json.loads(old.send_raw.call_args.args[0])
    retry_payload = json.loads(fresh.send_raw.call_args.args[0])
    assert retry_payload["input"] == [entry for entry in old_payload["input"] if entry.get("id") != "rs_stale"]
    assert "previous_response_id" not in retry_payload
    assert events[0][1]["quarantined_reasoning_items"] == 1
    assert history[1]["encrypted_content"] == "opaque"
    old.close.assert_called_once()

    history.append({"type": "reasoning", "id": "rs_fresh", "summary": [], "encrypted_content": "new"})
    router.create_message(history)
    later = json.loads(fresh.send_raw.call_args.args[0])
    assert [entry["id"] for entry in later["input"] if entry["type"] == "reasoning"] == ["rs_fresh"]
    router.close()


def test_http_200_stream_error_retries_without_rejected_reasoning(adapter, monkeypatch):
    from app.models.router import ModelRouter

    client = MagicMock()
    response = NS(status_code=200, headers={})
    failed, recovered = MagicMock(response=response), MagicMock(response=response)
    failed.__iter__.return_value = [NS(type="response.failed", response=NS(
        error=NS(code="invalid_encrypted_content"),
    ))]
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    recovered.__iter__.return_value = [complete([message])]
    client.responses.create.return_value.__enter__.side_effect = [failed, recovered]
    monkeypatch.setattr(adapter, "_client", lambda: client)
    adapter._cfg.chatgpt_websocket = False
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("session")
    reasoning = {"type": "reasoning", "id": "rs_stale", "summary": [], "encrypted_content": "opaque"}
    history = [reasoning, {"role": "user", "content": "continue"}]

    assert router.create_message(history).text == "done"
    first, second = [call.kwargs["input"] for call in client.responses.create.call_args_list]
    assert reasoning in first and second == [entry for entry in first if entry.get("id") != "rs_stale"]
    assert history[0] == reasoning


def test_websocket_timeout_measures_idle_time(adapter, monkeypatch):
    adapter._cfg.timeout_seconds = 0.25
    adapter.bind_conversation()
    client = MagicMock()
    connection = client.responses.connect.return_value.__enter__.return_value
    message = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    events = iter([NS(type="response.created")] * 4 + [complete([message])])
    closed = threading.Event()
    connection.close.side_effect = closed.set

    def receive():
        assert not closed.wait(0.075)
        return next(events)

    connection.recv.side_effect = receive
    monkeypatch.setattr(adapter, "_client", lambda: client)
    assert adapter.create_message([]).text == "done"
    connection.close.assert_not_called()

    def stalled_receive():
        assert closed.wait(2)
        raise OSError("closed by watchdog")

    connection.recv.side_effect = stalled_receive
    with pytest.raises(ProviderStreamError, match="timed out waiting for a stream event"):
        adapter.create_message([])
    client.responses.create.assert_not_called()


TOOLS = [{"name": "echo", "input_schema": {"type": "object", "properties": {}}}]


def test_request_constraints_and_history_namespace(adapter):
    messages = [{"role": "system", "content": "policy"},
                {"type": "function_call", "call_id": "c1", "name": "echo", "arguments": "{}", "namespace": "agentlab"},
                {"type": "function_call_output", "call_id": "c1", "output": "approved result"}]
    params = adapter._params(messages, TOOLS, "instructions", "high")
    assert "service_tier" not in params
    assert params["store"] is False and params["stream"] is True
    assert not {"temperature", "top_p", "max_output_tokens", "previous_response_id"} & params.keys()
    assert params["input"][0]["role"] == "developer"
    assert params["input"][1]["namespace"] == "agentlab"
    assert params["tools"][0]["type"] == "namespace"
    assert params["input"][2]["output"] == "approved result"
    assert "access_token" not in vars(adapter._cfg)


def test_completed_tool_then_result_replay(adapter, monkeypatch):
    call = item(type="function_call", name="echo", namespace="agentlab", call_id="c1", arguments='{"value": 1}')
    completed = complete([call])
    completed.response.usage.input_tokens_details = NS(cached_tokens=0)
    completed.response.usage.output_tokens_details = NS(reasoning_tokens=2)
    set_events(adapter, monkeypatch, [completed])
    first = adapter.create_message([], tools=TOOLS)
    assert first.usage == {"input_tokens": 10, "output_tokens": 3,
                           "cache_read_input_tokens": 0, "reasoning_tokens": 2}
    assert first.tool_calls[0].arguments == {"value": 1}
    results = adapter.format_tool_results([ToolResult("c1", "denied", True)])
    assert results[0]["output"] == "ERROR: denied"
    params = adapter._params(first.provider_payload + results, TOOLS, None, None)
    assert params["input"][0]["namespace"] == "agentlab"
    assert params["input"][1]["call_id"] == "c1"


def test_request_events_and_partial_usage_survive_a_failed_runtime_turn(adapter, monkeypatch, tmp_path):
    from app.agent.profiles import AgentProfile
    from app.agent.runtime import AgentSession
    from app.agent.service import RuntimeService
    from app.agent.session_router import SessionRouter
    from app.models.router import ModelRouter
    from app.storage import Storage
    from app.tools.registry import Tool, ToolRegistry

    adapter._cfg.chatgpt_websocket = False
    adapter._cfg.context_size = 64000
    completed = complete([item(type="function_call", name="echo", call_id="c1", arguments="{}")])
    completed.response.id = "resp_accepted"
    completed.response.usage.input_tokens_details = NS(cached_tokens=4)
    attempts = iter([
        NS(type="response.failed", code="server_error"),
        completed,
        NS(type="response.failed", code="admission_denied"),
    ])
    sent = []

    def client_factory():
        event = next(attempts)
        stream = MagicMock()
        stream.response = NS(headers={"x-request-id": f"req_{len(sent) + 1}"}, status_code=200)
        stream.__iter__.return_value = iter([event])
        client = MagicMock()
        client.__enter__.return_value = client

        def create(**params):
            sent.append(params)
            return stream

        client.responses.create.side_effect = create
        stream.__enter__.return_value = stream
        return client

    monkeypatch.setattr(adapter, "_client", client_factory)
    registry = ToolRegistry()
    registry.register(Tool("echo", "return evidence", TOOLS[0]["input_schema"], lambda _: "evidence"))
    llm = ModelRouter(adapter, retry_sleep=lambda _: None)
    with_storage = Storage(tmp_path / "audit.db")
    router = SessionRouter(
        with_storage, lambda profile, sid: AgentSession(llm, registry, system_prompt="stable policy"),
        {"default": AgentProfile("default", "Default", "codex")},
    )
    sid = router.new("default")
    service = RuntimeService(router)
    try:
        with pytest.raises(ChatGPTError, match="admission_denied"):
            service.send_message("查看结果", run_id="audited")
        rows = [row for row in with_storage.list_runtime_events(sid) if row["kind"].startswith("model.request.")]
        assert [row["kind"] for row in rows] == [
            "model.request.finished", "model.request.retry", "model.request.finished", "model.request.finished",
        ]
        first, retry, success, last = [row["payload"] for row in rows]
        assert first["call_id"] == retry["call_id"] == success["call_id"] != last["call_id"]
        assert [first["attempt"], success["attempt"], last["attempt"]] == [1, 2, 1]
        assert [first["status"], success["status"], last["status"]] == ["failed", "completed", "failed"]
        assert first["input_tokens"] is None and last["cached_tokens"] is None
        assert success["input_tokens"] == 10 and success["cached_tokens"] == 4 and success["output_tokens"] == 3
        assert success["request_id"] == "req_2" and success["response_id"] == "resp_accepted"
        assert "evidence" not in json.dumps(rows)
        assert [item.get("role") for item in sent[0]["input"]] == ["developer", "developer", "user"]
        assert [body["extra_headers"]["X-Client-Request-Id"] for body in sent] == [
            first["client_request_id"], success["client_request_id"], last["client_request_id"],
        ]
        assert len({first["client_request_id"], success["client_request_id"], last["client_request_id"]}) == 3
        assert first["fixed_prefix_sha256"] == success["fixed_prefix_sha256"] == last["fixed_prefix_sha256"]
        assert first["input_items"] == success["input_items"] < last["input_items"]
        assert first["input_bytes"] == success["input_bytes"] < last["input_bytes"]
        assert first["common_input_prefix_items"] is None
        assert success["common_input_prefix_items"] == last["common_input_prefix_items"] == first["input_items"]
        assert ({key: value for key, value in sent[0].items() if key != "extra_headers"}
                == {key: value for key, value in sent[1].items() if key != "extra_headers"})
        assert sent[2]["input"][:len(sent[0]["input"])] == sent[0]["input"]
        turn = with_storage.get_runtime_turn("audited")
        assert (turn["status"], turn["input_tokens"], turn["output_tokens"]) == ("failed", 10, 3)
        assert turn["usage_details"]["cache_read_input_tokens"] == 4
    finally:
        service.close()
        with_storage.close()


def test_no_completed_event_never_returns_tool_calls(adapter, monkeypatch):
    call = item(type="function_call", name="echo", call_id="c1", arguments="{}")
    set_events(adapter, monkeypatch, [NS(type="response.output_item.done", output_index=0, item=call)])
    with pytest.raises(ProviderStreamError, match="未完成"):
        adapter.create_message([], tools=TOOLS)


def test_completed_recovers_streamed_text_and_replay(adapter, monkeypatch):
    seen = []
    set_events(adapter, monkeypatch, [
        NS(type="response.output_text.delta", output_index=0, delta="Hello "),
        NS(type="response.output_text.delta", output_index=0, delta="world"),
        complete([])])
    result = adapter.create_message([], on_text_delta=seen.append)
    assert seen == ["Hello ", "world"]
    assert result.text == "Hello world"
    assert adapter._params(result.provider_payload, None, None, None)["input"][0]["content"][0]["text"] == result.text


def test_completed_recovers_done_items_in_order(adapter, monkeypatch):
    msg = item(type="message", role="assistant", phase="commentary",
               content=[NS(type="output_text", text="Checking")])
    call = item(type="function_call", name="echo", namespace="agentlab", call_id="c1", arguments="{}")
    set_events(adapter, monkeypatch, [
        NS(type="response.output_item.done", output_index=1, item=call),
        NS(type="response.output_item.done", output_index=0, item=msg), complete([])])
    result = adapter.create_message([], tools=TOOLS)
    assert result.text == "Checking"
    assert result.tool_calls[0].id == "c1"
    assert [v["type"] for v in result.provider_payload] == ["message", "function_call"]
    assert result.provider_payload[0]["phase"] == "commentary"


def test_terminal_text_wins_without_duplicate_deltas(adapter, monkeypatch):
    msg = item(type="message", role="assistant", content=[NS(type="output_text", text="Final")])
    set_events(adapter, monkeypatch, [
        NS(type="response.output_text.delta", output_index=0, delta="Draft"),
        NS(type="response.output_item.done", output_index=0, item=msg), complete([msg])])
    result = adapter.create_message([])
    assert result.text == "Final"
    assert len(result.provider_payload) == 1


@pytest.mark.parametrize("terminal", [None, "response.incomplete", "response.failed"])
def test_streamed_text_does_not_mask_incomplete_response(adapter, monkeypatch, terminal):
    events = [NS(type="response.output_text.delta", output_index=0, delta="Partial")]
    if terminal:
        events.append(NS(type=terminal))
    set_events(adapter, monkeypatch, events)
    with pytest.raises(ProviderStreamError):
        adapter.create_message([])


def test_argument_deltas_are_not_recovered_as_tool_calls(adapter, monkeypatch):
    set_events(adapter, monkeypatch, [
        NS(type="response.function_call_arguments.delta", delta="{}"), complete([])])
    with pytest.raises(ProviderStreamError, match="没有返回文本或工具调用"):
        adapter.create_message([], tools=TOOLS)


@pytest.mark.parametrize("args", ["{broken", "[]", "null"])
def test_malformed_tool_arguments_are_not_executed(adapter, monkeypatch, args):
    call = item(type="function_call", name="echo", call_id="c1", arguments=args)
    set_events(adapter, monkeypatch, [complete([call])])
    with pytest.raises(ProviderStreamError, match="无效的工具参数"):
        adapter.create_message([], tools=TOOLS)


@pytest.mark.parametrize("code,retry", [("subscription_sharing_usage_limit_exceeded", False),
    ("subscription_sharing_user_not_eligible", False), ("subscription_sharing_usage_unavailable", True)])
def test_stream_errors_follow_oauth_policy(adapter, monkeypatch, code, retry):
    set_events(adapter, monkeypatch, [NS(type="response.failed", response=NS(error=NS(code=code)))])
    with pytest.raises(ChatGPTError) as error:
        adapter.create_message([])
    assert error.value.retryable == retry


def test_chat_also_uses_stream(adapter, monkeypatch):
    msg = item(type="message", role="assistant", content=[NS(type="output_text", text="OK")])
    client = set_events(adapter, monkeypatch, [complete([msg])])
    assert adapter.chat([{"role": "user", "content": "hello"}]) == "OK"
    assert client.responses.create.call_args.kwargs["stream"] is True


def test_identity_signature_nonce_and_audience(monkeypatch):
    import jwt
    import httpx
    from cryptography.hazmat.primitives.asymmetric import rsa
    from app.auth.chatgpt import validate_identity, ISSUER
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    claims = {"iss": ISSUER, "aud": "oaiapp_test", "sub": "user1", "exp": int(time.time())+300, "nonce": "test-nonce"}
    token = jwt.encode(claims, key, algorithm="RS256")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200,
        request=httpx.Request("GET", ISSUER), json={"jwks_uri": ISSUER+"/jwks"}))
    monkeypatch.setattr(jwt.PyJWKClient, "get_signing_key_from_jwt", lambda *a: NS(key=key.public_key()))
    assert validate_identity(token, "oaiapp_test", "test-nonce")["sub"] == "user1"
    for client_id, nonce in [("wrong", "test-nonce"), ("oaiapp_test", "wrong")]:
        with pytest.raises(AuthError):
            validate_identity(token, client_id, nonce)


def test_auth_cli_dispatch_precedes_session(monkeypatch, capsys, tmp_path):
    from app.cli import main
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path))
    monkeypatch.setenv("ACTIVE_PROFILE", "nonexistent")
    assert main(["auth", "status", "chatgpt"]) == 0
    assert '"signed_in": false' in capsys.readouterr().out


@pytest.mark.parametrize("returning", [False, True])
def test_login_pkce_callback_and_issued_client(tmp_path, monkeypatch, returning):
    import io
    from urllib.parse import urlparse, parse_qs, urlencode
    import app.auth.chatgpt as auth
    manager = TokenManager(root=tmp_path)
    if returning:
        _atomic_json(manager.path, record())
    pending = {}
    def open_browser(url):
        pending.update({k: v[0] for k, v in parse_qs(urlparse(url).query).items()})
        return True
    class Server:
        server_port = 12345
        def __init__(self, address, handler):
            assert address == ("127.0.0.1", 0)
            self.handler = handler
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def handle_request(self):
            handler = self.handler.__new__(self.handler)
            handler.send_response = lambda code: None
            handler.send_header = lambda *a: None
            handler.end_headers = lambda: None
            handler.wfile = io.BytesIO()
            # Exercise invalid state, then a valid callback on the same listener.
            for state in ["forged", pending["state"]]:
                handler.path = "/auth/callback?" + urlencode(dict(code="test-code", state=state, client_id="oaiapp_test"))
                handler.do_GET()
    monkeypatch.setattr(auth, "HTTPServer", Server)
    monkeypatch.setattr(auth.webbrowser, "open", open_browser)
    monkeypatch.setattr(auth, "validate_identity", lambda token, client, nonce: {"sub": "user1", "email": "test@example.com"})
    def exchange(data):
        import base64, hashlib
        assert data["client_id"] == "oaiapp_test"
        assert data["redirect_uri"] == pending["redirect_uri"]
        assert base64.urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest()).decode().rstrip("=") == pending["code_challenge"]
        return {"access_token": "access", "refresh_token": "refresh", "id_token": "id",
                "expires_in": 3600, "token_type": "Bearer", "scope": auth.SCOPES}
    monkeypatch.setattr(manager, "_exchange", exchange)
    manager.login()
    assert manager.read()["client_id"] == "oaiapp_test"
    assert pending["client_id"] == ("oaiapp_test" if returning else "dynamic_agent_client")
    assert ("agent_name_hint" in pending) != returning


def test_cancel_before_request_does_not_connect(adapter, monkeypatch):
    from app.agent.cancel import CancelToken
    cancel = CancelToken()
    cancel.cancel()
    connect = MagicMock()
    monkeypatch.setattr(adapter, "_client", connect)
    with pytest.raises(Exception):
        adapter.create_message([], cancel=cancel)
    connect.assert_not_called()


def test_real_sdk_serializes_namespace_and_reads_sse(adapter, monkeypatch):
    import openai
    import openai._base_client as base
    transport_api = getattr(base, "httpx", None) or base.httpx2
    requests = []
    def handle(request):
        requests.append(request)
        response = {"id": "resp_test", "object": "response", "status": "completed",
            "model": "gpt-6.1-sol", "output": [{"type": "function_call", "id": "fc1",
            "call_id": "call1", "namespace": "agentlab", "name": "echo", "arguments": "{}"}],
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}}
        event = json.dumps({"type": "response.completed", "sequence_number": 1, "response": response})
        return transport_api.Response(200, headers={"content-type": "text/event-stream"},
                                      content=f"event: response.completed\ndata: {event}\n\ndata: [DONE]\n\n")
    client = openai.OpenAI(api_key="test-token", base_url="https://api.openai.com/v1",
        http_client=transport_api.Client(transport=transport_api.MockTransport(handle)), max_retries=0)
    monkeypatch.setattr(adapter, "_client", lambda: client)
    from app.models.request_audit import observe_model_requests
    audit = []
    with observe_model_requests(lambda kind, payload: audit.append(payload)):
        result = adapter.create_message([{"role": "user", "content": "call echo"}], tools=TOOLS)
    assert result.tool_calls[0].name == "echo"
    assert result.provider_payload[0]["namespace"] == "agentlab"
    body = json.loads(requests[0].content)
    assert body["tools"][0]["tools"][0]["name"] == "echo"
    assert body["store"] is False and body["stream"] is True
    assert requests[0].headers["authorization"] == "Bearer test-token"
    assert requests[0].headers["x-client-request-id"] == audit[0]["client_request_id"]
    assert audit[0]["request_id"] is None and audit[0]["response_id"] == "resp_test"


def test_long_run_oauth_retries_remain_bounded(adapter, monkeypatch):
    import app.models.router as routing
    seen = {}
    def retry(fn, **kwargs):
        seen.update(kwargs)
        return "completed"
    monkeypatch.setattr(routing, "call_with_retry", retry)
    assert routing.ModelRouter(adapter).create_message([], retry_until_cancelled=True) == "completed"
    assert seen["max_retries"] == 5


def test_context_window_uses_account_metadata_and_caches(adapter, monkeypatch):
    import httpx
    from app.models.router import ModelRouter
    from app.agent.context_budget import ContextBudget
    get = MagicMock(return_value=httpx.Response(200,
        request=httpx.Request("GET", "https://api.openai.com/v1/models"),
        json={"models": [{"slug": "another-model", "context_window": 1000},
                          {"slug": adapter.model, "context_window": 500000}]}))
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(adapter.tokens, "access_token", lambda: "test-token")
    router = ModelRouter(adapter)
    budget = ContextBudget.from_llm(router)
    assert router.context_window.tokens == 500000
    assert router.context_window.source == "provider"
    assert budget.compact_threshold == 450_000
    assert budget.status_for(60000) == "ok"
    assert get.call_count == 1
    assert get.call_args.kwargs["timeout"] == 3
    assert get.call_args.kwargs["follow_redirects"] is False


@pytest.mark.parametrize("value", [None, 0, -1, True, "500000"])
def test_invalid_account_window_falls_back(adapter, monkeypatch, value):
    import httpx
    from app.models.router import ModelRouter
    monkeypatch.setattr(adapter.tokens, "access_token", lambda: "test-token")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200,
        request=httpx.Request("GET", "https://api.openai.com/v1/models"),
        json={"models": [{"slug": "gpt-6.1-sol", "context_window": value}]}))
    router = ModelRouter(adapter)
    assert router.context_window.tokens == 64000
    assert router.context_window.source == "default"


def test_configured_window_skips_catalog(adapter, monkeypatch):
    from app.models.router import ModelRouter
    adapter._cfg.context_size = 100000
    fetch = MagicMock(side_effect=AssertionError("must not fetch"))
    monkeypatch.setattr(adapter, "fetch_context_size", fetch)
    assert ModelRouter(adapter).context_window.tokens == 100000
    fetch.assert_not_called()


def test_stream_progress_counts_arguments_and_marks_final_usage(adapter, monkeypatch):
    call = item(type="function_call", name="echo", call_id="c1", arguments="{}")
    events = [NS(type="response.reasoning_summary_text.delta", delta="Planning"),
              NS(type="response.function_call_arguments.delta", delta='{"value":"hello"}'), complete([call])]
    set_events(adapter, monkeypatch, events)
    metrics = []
    result = adapter.create_message([], tools=TOOLS, on_progress=metrics.append)
    assert result.reasoning == "Planning"
    assert metrics[0] == {"input_tokens": 0, "output_tokens": 0}
    assert metrics[2]["output_tokens"] > metrics[1]["output_tokens"]
    assert metrics[-1] == {"input_tokens": 10, "output_tokens": 3, "final": True}


def test_stream_failure_keeps_request_diagnostics(adapter, monkeypatch):
    class Events(list):
        response = NS(status_code=200, headers={"x-request-id": "req_stream"})
    events = Events([NS(type="response.failed", response=NS(error=NS(
        code="subscription_sharing_unsupported_capability", param="tools")))])
    set_events(adapter, monkeypatch, [])
    client = MagicMock()
    client.__enter__.return_value = client
    client.responses.create.return_value.__enter__.return_value = events
    monkeypatch.setattr(adapter, "_client", lambda: client)
    with pytest.raises(ChatGPTError) as exc:
        adapter.create_message([])
    assert exc.value.request_id == "req_stream"
    assert exc.value.param == "tools"
    assert exc.value.status_code == 200
    assert not exc.value.retryable


def test_codex_usage_events_are_audited_without_changing_output(adapter, monkeypatch):
    from app.models.request_audit import observe_model_requests

    set_events(adapter, monkeypatch, [
        NS(type="codex.rate_limits", rate_limits={"primary": {"used_percent": 95, "window_minutes": 300}},
           credits=NS(balance="1.50", unlimited=False)),
        NS(type="response.output_text.delta", output_index=0, delta="Hello"),
        complete([]),
    ])
    events = []
    with observe_model_requests(lambda kind, data: events.append(data)):
        assert adapter.create_message([]).text == "Hello"
    assert events[-1]["profile_name"] == "codex"
    assert events[-1]["rate_limits"]["primary"]["used_percent"] == 95
    assert events[-1]["rate_limits"]["credits"]["remaining"] == 1.5


def test_http_rate_limit_preserves_retry_after(adapter, monkeypatch):
    import openai
    import openai._base_client as base
    from app.models.provider_retry import classify_provider_error
    transport_api = getattr(base, "httpx", None) or base.httpx2
    response = transport_api.Response(429, request=transport_api.Request("POST", "https://api.openai.com/v1/responses"),
        headers={"retry-after": "7", "x-request-id": "req_limit"})
    client = MagicMock()
    client.__enter__.return_value = client
    client.responses.create.side_effect = openai.RateLimitError("rate limited", response=response, body={"detail": "busy"})
    monkeypatch.setattr(adapter, "_client", lambda: client)
    with pytest.raises(ChatGPTError) as exc:
        adapter.create_message([])
    decision = classify_provider_error(exc.value)
    assert decision.retryable
    assert decision.retry_after_seconds == 7
    assert exc.value.request_id == "req_limit"


def test_duplicate_call_ids_cannot_be_executed_twice(adapter, monkeypatch):
    call = item(type="function_call", name="echo", call_id="same", arguments="{}")
    set_events(adapter, monkeypatch, [complete([call, call])])
    with pytest.raises(ProviderStreamError, match="重复"):
        adapter.create_message([], tools=TOOLS)


def test_oauth_prefix_fork_requires_same_account_and_provider(adapter):
    from app.agent.prefix_fork import prepare_prefix
    from app.models.router import ModelRouter
    adapter._cfg.context_size = 64000
    llm = ModelRouter(adapter)
    snapshot = {"provider": "openai_chatgpt", "model": llm.model,
                "chatgpt_account": adapter._cfg.chatgpt_account,
                "messages": [{"role": "user", "content": "review this task"}], "system": "policy", "tools": []}
    messages, system, diagnostics = prepare_prefix(snapshot, llm, "check")
    assert diagnostics["mode"] == "full_prefix"
    assert system == "policy" and messages == snapshot["messages"]
    assert messages is not snapshot["messages"]
    snapshot["chatgpt_account"] = "other"
    assert prepare_prefix(snapshot, llm, "check")[2]["fallback_reason"] == "account_mismatch"
    snapshot["provider"] = "openai"
    assert prepare_prefix(snapshot, llm, "check")[2]["fallback_reason"] == "unsupported_provider_or_missing_request"


def test_auth_smoke_profile_never_uses_api_key_billing(tmp_path, monkeypatch, capsys):
    from app.auth.cli import main
    import app.config.loader as loader
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path))
    requested = []
    def load(name):
        requested.append(name)
        return NS(provider="openai")
    monkeypatch.setattr(loader, "load_config", load)
    assert main(["test", "chatgpt", "--profile", "other"]) == 1
    assert requested == ["other"]
    assert "不会切换到 API Key" in capsys.readouterr().out


def test_cancel_during_transport_is_not_reported_as_network_failure(adapter, monkeypatch):
    from app.agent.cancel import CancelToken, Cancelled
    cancel = CancelToken()
    def connect():
        cancel.cancel()
        raise RuntimeError("stream closed")
    monkeypatch.setattr(adapter, "_client", connect)
    with pytest.raises(Cancelled):
        adapter.create_message([], cancel=cancel)


def test_main_shows_oauth_repair_action_without_traceback(monkeypatch, capsys):
    from app import cli
    def build(**kwargs):
        raise AuthError("请先运行 agentlab auth login chatgpt")
    monkeypatch.setattr(cli, "_build_session", build)
    assert cli.main([]) == 1
    error = capsys.readouterr().err
    assert "agentlab auth login chatgpt" in error
    assert "Traceback" not in error


def test_reasoning_replay_survives_storage_and_keeps_original_order(adapter):
    import copy
    state = {"type": "reasoning", "id": "rs_1", "summary": [],
             "encrypted_content": "opaque_ciphertext", "status": "completed", "content": None}
    messages = [{"role": "user", "content": "inspect"}, state,
                {"type": "message", "role": "assistant", "phase": "commentary", "content": "Checking"},
                {"type": "function_call", "call_id": "c1", "namespace": "agentlab", "name": "echo", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "done"},
                {"type": "message", "role": "assistant", "phase": "final_answer", "content": "Finished"}]
    original = copy.deepcopy(messages)
    restored = json.loads(json.dumps(messages))
    inputs = adapter._params(restored, TOOLS, None, "medium")["input"]
    assert [m["type"] for m in inputs] == ["message", "reasoning", "message", "function_call", "function_call_output", "message"]
    assert inputs[1] == {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque_ciphertext"}
    assert inputs[2]["phase"] == "commentary"
    assert inputs[3]["namespace"] == "agentlab"
    assert inputs[5]["phase"] == "final_answer"
    inputs[1]["summary"].append({"type": "summary_text", "text": "changed"})
    assert messages == original and restored == original


def test_missing_encrypted_reasoning_is_not_replayed_as_plain_text(adapter):
    history = [{"type": "reasoning", "id": "rs_empty", "summary": [{"type": "summary_text", "text": "summary only"}]},
               {"role": "user", "content": "continue"}]
    assert [m["type"] for m in adapter._params(history, None, None, None)["input"]] == ["message"]


def test_compaction_does_not_send_opaque_reasoning_to_summary_model():
    from app.agent.context_compaction import ContextCompressor
    history = [{"type": "reasoning", "id": "rs1", "encrypted_content": "opaque_ciphertext"},
               {"role": "user", "content": "preserve this request"}]
    rendered = ContextCompressor._render_transcript(history)
    assert "opaque_ciphertext" not in rendered and "encrypted_content" not in rendered
    assert "preserve this request" in rendered


def test_oauth_child_prefix_preserves_encrypted_reasoning(adapter):
    from app.models.router import ModelRouter
    from app.agent.prefix_fork import prepare_prefix
    adapter._cfg.context_size = 64000
    snapshot = {"provider": "openai_chatgpt", "model": adapter.model,
        "chatgpt_account": adapter._cfg.chatgpt_account, "system": "policy", "tools": [],
        "messages": [{"role": "user", "content": "inspect"},
                     {"type": "reasoning", "id": "rs1", "summary": [], "encrypted_content": "opaque_ciphertext"}]}
    messages, _, diagnostic = prepare_prefix(snapshot, ModelRouter(adapter), "continue")
    assert diagnostic["mode"] == "full_prefix"
    assert messages[-1]["encrypted_content"] == "opaque_ciphertext"


def test_real_sdk_sends_reasoning_back_after_tool_call(adapter, monkeypatch):
    import openai
    import openai._base_client as base
    transport_api = getattr(base, "httpx", None) or base.httpx2
    bodies = []
    def handle(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            output = [
                {"type": "reasoning", "id": "rs1", "summary": [], "encrypted_content": "opaque_ciphertext"},
                {"type": "message", "id": "m1", "role": "assistant", "phase": "commentary",
                 "content": [{"type": "output_text", "text": "Checking", "annotations": []}], "status": "completed"},
                {"type": "function_call", "id": "fc1", "call_id": "call1", "namespace": "agentlab", "name": "echo", "arguments": "{}"}]
        else:
            output = [{"type": "message", "id": "m2", "role": "assistant", "phase": "final_answer",
                "content": [{"type": "output_text", "text": "Done", "annotations": []}], "status": "completed"}]
        response = {"id": "resp_test", "object": "response", "status": "completed", "model": adapter.model,
                    "output": output, "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}}
        event = json.dumps({"type": "response.completed", "sequence_number": 1, "response": response})
        return transport_api.Response(200, headers={"content-type": "text/event-stream"},
                                      content=f"data: {event}\n\ndata: [DONE]\n\n")
    def client():
        return openai.OpenAI(api_key="test-token", base_url="https://api.openai.com/v1", max_retries=0,
            http_client=transport_api.Client(transport=transport_api.MockTransport(handle)))
    monkeypatch.setattr(adapter, "_client", client)
    history = [{"role": "user", "content": "inspect"}]
    first = adapter.create_message(history, tools=TOOLS)
    history.extend(json.loads(json.dumps(first.provider_payload)))
    history.extend(adapter.format_tool_results([ToolResult("call1", "local result")]))
    second = adapter.create_message(history, tools=TOOLS)
    assert second.text == "Done"
    sent = bodies[1]["input"]
    assert [m["type"] for m in sent] == ["message", "reasoning", "message", "function_call", "function_call_output"]
    assert sent[1]["encrypted_content"] == "opaque_ciphertext"
    assert sent[2]["phase"] == "commentary"
    assert sent[3]["namespace"] == "agentlab"


def _stable_history(router):
    history = [{"role": "user", "content": "run it"}]
    router.prepare_request_history(history, TOOLS, "policy")
    return history


def test_required_tool_choice_declares_active_tools_at_top_level(adapter, monkeypatch):
    from app.models.router import ModelRouter

    client = MagicMock()
    socket = client.responses.connect.return_value.__enter__.return_value
    call = item(type="function_call", id="fc_1", call_id="call_1", name="echo", arguments="{}")
    socket.recv.return_value = complete([call])
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("session")
    history = _stable_history(router)

    router.create_message(history, tools=TOOLS, system="policy", require_tool=True)

    payload = json.loads(socket.send_raw.call_args.args[0])
    assert payload["tool_choice"]["mode"] == "required"
    assert [tool["name"] for tool in payload["tools"]] == ["echo"]
    assert not any(entry.get("type") == "additional_tools" for entry in payload["input"])
    assert any(entry.get("type") == "additional_tools" for entry in history)  # Local history is untouched.
    router.close()


@pytest.mark.parametrize("param", ["tools", "tools[0].name", "tool_choice"])
def test_required_tool_choice_falls_back_to_auto_after_tools_validation_error(adapter, monkeypatch, param):
    from app.models.request_audit import observe_model_requests
    from app.models.router import ModelRouter

    client, old, fresh = MagicMock(), MagicMock(), MagicMock()
    client.responses.connect.return_value.__enter__.side_effect = [old, fresh]
    old.recv.return_value = NS(type="error", status=400, error={
        "code": "invalid_request_error", "param": param, "message": "Duplicate tool definition.",
    })
    reply = item(type="message", role="assistant", content=[{"type": "output_text", "text": "done"}])
    fresh.recv.side_effect = [complete([reply]), complete([reply])]
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("session")
    history = _stable_history(router)
    events = []

    with observe_model_requests(lambda kind, payload: events.append(payload)):
        assert router.create_message(history, tools=TOOLS, system="policy", require_tool=True).text == "done"

    rejected = json.loads(old.send_raw.call_args.args[0])
    retry = json.loads(fresh.send_raw.call_args.args[0])
    assert rejected["tool_choice"]["mode"] == "required"
    assert retry["tool_choice"]["mode"] == "auto" and "tools" not in retry
    assert any(entry.get("type") == "additional_tools" for entry in retry["input"])
    assert any(event.get("required_tool_choice_rejected") for event in events)

    # The gateway already refused this shape once; do not probe it again.
    router.create_message(history, tools=TOOLS, system="policy", require_tool=True)
    later = json.loads(fresh.send_raw.call_args.args[0])
    assert later["tool_choice"]["mode"] == "auto" and "tools" not in later
    router.close()


def test_unrelated_validation_error_does_not_drop_required_tool_choice(adapter, monkeypatch):
    from app.models.router import ModelRouter

    client = MagicMock()
    socket = client.responses.connect.return_value.__enter__.return_value
    socket.recv.return_value = NS(type="error", status=400, error={
        "code": "invalid_request_error", "param": "input", "message": "Invalid input.",
    })
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter, retry_sleep=lambda _: None)
    router.bind_cache_scope("session")
    history = _stable_history(router)

    with pytest.raises(ChatGPTError):
        router.create_message(history, tools=TOOLS, system="policy", require_tool=True)
    assert adapter._required_mode_rejected is False
    assert socket.send_raw.call_count == 1
    router.close()


def test_turn_spends_one_required_retry_then_corrects_with_plain_messages(adapter, monkeypatch):
    from app.agent.runtime import MAX_FORCED_TOOL_RETRIES, AgentSession
    from app.models.router import ModelRouter
    from app.tools.registry import Tool, ToolRegistry

    assert MAX_FORCED_TOOL_RETRIES == 1
    client = MagicMock()
    socket = client.responses.connect.return_value.__enter__.return_value
    monkeypatch.setattr(adapter, "_client", lambda: client)
    router = ModelRouter(adapter)
    router.bind_cache_scope("session")
    outputs = iter(["started", '{"status":"running","session_id":"p1"}'])
    registry = ToolRegistry()
    registry.register(Tool("exec_command", "exec_command", {"type": "object"}, lambda args: next(outputs)))
    registry.register(Tool("write_stdin", "write_stdin", {"type": "object"},
                           lambda args: '{"status":"exited","exit_code":0}'))
    registry.register(Tool("read_request_stats", "read_request_stats", {"type": "object"}, lambda args: "{}"))

    def call(index, name, arguments):
        return item(type="function_call", id=f"fc_{index}", call_id=f"call_{index}",
                    name=name, arguments=arguments)

    def say(text):
        return item(type="message", role="assistant", content=[{"type": "output_text", "text": text}])

    socket.recv.side_effect = iter([
        complete([call(1, "exec_command", '{"command":"make"}')]),   # No exit status in the output.
        complete([say("完成了")]),                                    # Claims completion without evidence.
        complete([call(2, "exec_command", '{"command":"make"}')]),   # Forced retry: now a live session.
        complete([say("在跑")]),                                      # Stops again without polling.
        complete([call(3, "write_stdin", '{"session_id":"p1"}')]),   # Plain correction is enough.
        complete([say("已执行")]),
    ])
    session = AgentSession(router, registry, orchestrate=False)

    assert session.chat("请运行测试") == "已执行"
    payloads = [json.loads(entry.args[0]) for entry in socket.send_raw.call_args_list]
    modes = [payload["tool_choice"]["mode"] for payload in payloads]
    assert modes == ["auto", "auto", "required", "auto", "auto", "auto"]
    forced, second_correction = payloads[2], payloads[4]
    assert {tool["name"] for tool in forced["tools"]} == {"exec_command", "write_stdin"}
    assert "尚未获得命令退出记录" in json.dumps(forced["input"], ensure_ascii=False)
    # The second correction keeps every tool available and lets the model answer in text.
    assert "tools" not in second_correction
    assert "请用 write_stdin 轮询：p1" in json.dumps(second_correction["input"], ensure_ascii=False)
    assert len(second_correction["tool_choice"]["tools"]) == 4
