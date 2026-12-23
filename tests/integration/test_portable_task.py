"""Offline v0.6.2 acceptance cases; no real accounts or network required."""
import copy
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.agent import task_snapshot
from app.agent.context import ContextManager
from app.agent.context_compaction import ContextCompressor
from app.agent.context_budget import ContextBudget
from app.agent.profiles import AgentProfile
from app.agent.runtime import AgentSession
from app.agent.session_router import SessionRouter
from app.config.schemas import LLMConfig
from app.memory import NoMemory, ReadMemory, build_memory_policy
from app.models.protocol import ModelResponse
from app.models.router import ModelRouter
from app.storage import Storage
from app.tools.registry import ToolRegistry
from tests.support.context import _VALID_SUMMARY, _long_messages


class RecordingAdapter:
    model = "fixture"

    def __init__(self, provider, window=64000):
        self.provider = provider
        self._cfg = LLMConfig(provider, self.model, "https://example.invalid", None, None,
                              0.1, None, window, 10, False, profile_name=provider)
        self.calls = []

    def create_message(self, messages, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        return ModelResponse(text="已确认：检查配置", tool_calls=[], usage={}, provider_payload=[])


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    db = Storage(tmp_path / "tasks.db")
    yield db
    db.close()


def test_memory_is_retrieved_for_current_turn(storage, tmp_path):
    def remember(text, workspace=str(tmp_path), agent="coder"):
        storage.write_memory(text, agent_id=agent, workspace=workspace)

    remember("Codex 压缩遇到 401")
    remember("Codex 压缩遇到 401")
    for i in range(50):
        remember(f"无关记录 {i}")
    remember("Codex 401 wrong workspace", str(tmp_path / "other"))
    remember("Codex 401 wrong agent", agent="other")
    memory = ReadMemory(storage)
    assert memory.retrieve("Codex 401", "coder", workspace=str(tmp_path)) == ["Codex 压缩遇到 401"]
    assert not memory.retrieve("missing_symbol", "coder", workspace=str(tmp_path))
    adapter = RecordingAdapter("anthropic")
    session = AgentSession(ModelRouter(adapter), ToolRegistry(), orchestrate=False)
    session.mem_policy = memory
    session.agent_profile = AgentProfile("coder", "coder", "test")
    session.chat("Codex 401")
    assert "Codex 压缩遇到 401" in str(adapter.calls[-1])
    session.mem_policy = NoMemory()
    session.chat("unrelated")
    assert "Codex 压缩遇到 401" not in str(adapter.calls[-1])


def test_existing_database_gains_snapshot_table(tmp_path):
    path = tmp_path / "legacy.db"
    db = Storage(path)
    db.create_session("s", "coder", "local", workspace=str(tmp_path))
    db.save_messages("s", [{"role": "user", "content": "old history"}])
    db.close()
    connection = sqlite3.connect(path)
    connection.execute("DROP TABLE task_snapshots")
    connection.close()
    db = Storage(path)
    try:
        assert not db.load_task_snapshot("s")
        assert db.load_messages("s")[0]["content"] == "old history"
        db.save_task_snapshot("s", {"goal": "continue"})
        db.delete_session("s")
        assert not db.load_task_snapshot("s")
    finally:
        db.close()


def test_memory_path_symbol_and_injection_budget(storage, tmp_path):
    for i in range(9):
        storage.write_memory(f"{i}: app/agent/context.py _compact_oauth " + "详情" * 500,
                             agent_id="coder", workspace=str(tmp_path))
    results = ReadMemory(storage).retrieve("请检查 app/agent/context.py _compact_oauth", "coder",
                                           workspace=str(tmp_path))
    assert results and all("_compact_oauth" in result for result in results)
    assert len("\n".join(results)) <= 2000


def test_memory_prefers_reusable_facts(storage, tmp_path):
    memory = build_memory_policy("read_write", storage)
    memory.save("coder", "s", [{"role": "user", "content": "跑一次测试"}], str(tmp_path))
    assert not memory.retrieve("", "coder", workspace=str(tmp_path))
    memory.save("coder", "s", [{"role": "user", "content": "项目约定：优先 pytest"},
                               {"role": "user", "content": "继续"},
                               {"role": "assistant", "content": "下一步跑测试"}], str(tmp_path))
    assert memory.retrieve("pytest", "coder", workspace=str(tmp_path)) == ["user: 项目约定：优先 pytest"]


@pytest.mark.parametrize("source,target", [("openai_chatgpt", "anthropic"), ("anthropic", "openai_chatgpt"),
                                             ("openai", "anthropic"), ("anthropic", "openai"),
                                             ("openai_compatible", "anthropic"), ("anthropic", "openai_compatible"),
                                             ("ollama", "openai"), ("openai", "ollama")])
def test_switch_rebuilds_history_and_preserves_goal(storage, source, target):
    old = ModelRouter(RecordingAdapter(source))
    context = ContextManager(ContextBudget.from_context_size(64000), Mock())
    session = AgentSession(old, ToolRegistry(), orchestrate=False, context_manager=context)
    session.chat("检查超时，不要提交")
    session.messages[:] = [{"type": "compaction", "encrypted_content": "private-cipher"},
                           {"role": "assistant", "content": [{"type": "thinking", "signature": "private-sign"}]},
                           {"role": "user", "content": [{"type": "tool_result", "content": [
                               {"type": "thinking", "signature": "nested-private-sign"}]}]}]
    adapter = RecordingAdapter(target, 32000)
    session.switch_model(ModelRouter(adapter))
    assert context.budget.model_context_limit == 32000
    session.chat("继续验证")
    payload = json.dumps(adapter.calls[-1], ensure_ascii=False)
    assert "不要提交" in payload and "检查配置" in payload
    assert "private-" not in payload and "encrypted_content" not in payload


def test_checkpoint_reopen_file_change_and_missing_process(storage, tmp_path):
    adapter = RecordingAdapter("anthropic")
    def factory(profile, sid):
        return AgentSession(ModelRouter(adapter), ToolRegistry(), orchestrate=False,
                            context_manager=ContextManager(ContextBudget.from_context_size(64000), Mock()))

    router = SessionRouter(storage, factory, {})
    sid = router.new()
    session = router.current
    session.chat("修复登录，不要提交")
    (tmp_path / "login.py").write_text("before")
    task_snapshot.observe(session.task_snapshot, SimpleNamespace(tool_name="edit_file", tool_error=False,
                          tool_input={"path": "login.py"}))
    event = SimpleNamespace(tool_name="shell", tool_error=False,
                            tool_input={"command": "pytest"}, tool_output="[exit code: 0]")
    session._observe_tool(event)
    assert session.task_snapshot["checks"][0]["exit"] is None
    session.last_turn_execution.exit_codes.append(0)
    session._observe_tool(event)
    session.context_manager.before_compaction(session.messages)
    assert storage.load_task_snapshot(sid)["checks"][-1]["exit"] == 0
    session.messages[:] = [{"type": "compaction", "encrypted_content": "opaque"}]
    router.persist_current()
    (tmp_path / "login.py").write_text("after")
    reopened = SessionRouter(storage, factory, {})
    assert reopened.switch(sid)
    reopened.current.chat("继续")
    assert "不要提交" in str(adapter.calls[-1])
    assert reopened.current.task_snapshot["checks"][0]["stale"]
    reopened.current._pending_terminal_sessions["term-7"] = "write_stdin"
    reopened.current._checkpoint_task()
    restarted = SessionRouter(storage, factory, {})
    assert restarted.switch(sid)
    before = len(adapter.calls)
    assert "退出状态未知" in restarted.current.chat("继续")
    assert len(adapter.calls) == before
    restarted.current.reset()
    assert not storage.load_task_snapshot(sid)


def test_destination_denied_before_switch(monkeypatch):
    source = ModelRouter(RecordingAdapter("ollama"))
    cloud = RecordingAdapter("anthropic")
    target = ModelRouter(cloud)
    session = AgentSession(source, ToolRegistry(), orchestrate=False)
    session.messages.append({"role": "user", "content": "local only"})
    monkeypatch.setenv("AGENTLAB_LOCAL_ONLY", "1")
    with pytest.raises(PermissionError):
        session.switch_model(target)
    assert not cloud.calls and session.llm is source
    assert session.messages[0]["content"] == "local only"


def test_capability_evidence_does_not_move_between_routes():
    adapter = RecordingAdapter("openai_compatible")
    router = ModelRouter(adapter)
    assert router.capability("tools").supported is None
    adapter.create_message = Mock(return_value=ModelResponse("", [Mock(), Mock()], {}, []))
    router.create_message([], tools=[{"name": "read_file"}])
    assert router.capability("tools").source == "response"
    assert router.capability("parallel_tools").expires_at is not None
    adapter._cfg.chatgpt_account = "other"
    assert router.capability("tools").supported is None
    adapter._cfg.chatgpt_account = "default"
    adapter._cfg.base_url = "https://other.invalid"
    assert router.capability("tools").supported is None
    adapter._cfg.capabilities = ["tools"]
    assert router.capability("tools").source == "profile"
    adapter._cfg.disabled_capabilities = ["tools"]
    assert router.capability("parallel_tools").supported is False
    router.create_message([{"type": "additional_tools", "tools": []}], tools=[{"name": "read_file"}])
    assert not adapter.create_message.call_args.kwargs["tools"]
    assert not adapter.create_message.call_args.args[0]


def test_disabled_native_compaction_preserves_pending_and_snapshot(storage):
    adapter = RecordingAdapter("openai_chatgpt")
    adapter._cfg.disabled_capabilities = ["native_compaction", "input_tokens"]
    adapter.create_message = Mock(return_value=ModelResponse(json.dumps(_VALID_SUMMARY), [], {}, []))
    router = ModelRouter(adapter)
    assert router.capability("context_window").source == "config"
    assert router.count_compacted_input([], system="", tools=[]) is None
    context = ContextManager(ContextBudget.from_context_size(64000), ContextCompressor(router), keep_recent=2)
    session = AgentSession(router, ToolRegistry(), orchestrate=False, context_manager=context)
    session.task_snapshot = task_snapshot.begin({}, "修复登录，禁止提交", False)
    session.snapshot_sink = Mock()
    pending = {"role": "user", "content": "继续测试"}
    session.messages[:] = [*_long_messages(50), pending]
    assert context.maybe_compact(session.messages, force=True)
    assert "禁止提交" in session.snapshot_sink.call_args.args[0]["constraints"][0]
    assert session.messages[-1] == pending
    assert any(m.get("_agentlab_summary") for m in session.messages)
