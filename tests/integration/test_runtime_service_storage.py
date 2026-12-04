"""RuntimeService budget exhaustion through real sessions and SQLite."""
from functools import wraps

import pytest

from app.agent.profiles import AgentProfile
from app.agent.runtime import AgentSession
from app.agent.service import RuntimeService
from app.agent.session_router import SessionRouter
from app.agent.tasks import TaskStore
from app.storage import Storage
from app.tools.builtin.todo import make_todo_write_tool
from app.tools.registry import Tool
from tests.support.runtime import FakeRouter, _echo_tool, _registry_with, _resp_text, _resp_tool


def test_direct_budget_exhaustion_is_visible_persisted_and_resumable(tmp_path):
    final = _resp_text("done")
    final.actual_model = "served-model"
    final.usage.update(cache_read_input_tokens=0, reasoning_tokens=2)
    llm = FakeRouter([_resp_tool("c1", "echo", {"msg": "hello"}), final])
    storage = Storage(tmp_path / "db")
    router = SessionRouter(
        storage,
        lambda profile, sid: AgentSession(llm, _registry_with(_echo_tool()), max_steps=1),
        {"default": AgentProfile("default", "Default", "fake")},
    )
    sid = router.new("default")
    service = RuntimeService(router)
    events = []
    service.subscribe_protocol(events.append)
    try:
        answer = service.send_message("继续", run_id="limited")
        assert "最大步数 1" in answer
        row = storage.conn.execute(
            "SELECT status FROM runtime_turns WHERE turn_id='limited'",
        ).fetchone()
        assert row[0] == "suspended"
        assert events[-1].kind == "turn.suspended"
        assert events[-1].payload == {
            "result": answer, "reason": "budget_exhausted", "resumable": True,
        }
        assert not any(event.kind == "turn.completed" for event in events)
        assert any(answer in str(event.payload) for event in events if event.kind.startswith("item."))
        assert service.active_runs() == []
        assert service.send_message("继续", run_id="resumed") == "done"
        assert events[-1].kind == "turn.completed"
        assert storage.get_runtime_turn("resumed")["usage_details"] == {
            "provider": "fake", "requested_model": "fake-model", "actual_model": "served-model",
            "cache_read_input_tokens": 0, "reasoning_tokens": 2,
        }
    finally:
        service.close()
        storage.close()


def test_blocked_turn_keeps_answer_and_reason_without_reporting_completion(tmp_path):
    store = TaskStore()
    llm = FakeRouter([
        _resp_tool("plan", "todo_write", {"tasks": [
            {"id": "remaining", "content": "等待交付", "status": "pending"},
        ]}),
        _resp_text("找到日志证据"),
    ])
    storage = Storage(tmp_path / "db")
    router = SessionRouter(
        storage,
        lambda profile, sid: AgentSession(llm, _registry_with(make_todo_write_tool(store)), task_store=store),
        {"default": AgentProfile("default", "Default", "fake")},
    )
    router.new("default")
    service = RuntimeService(router)
    events = []
    service.subscribe_protocol(events.append)
    try:
        answer = service.send_message("继续交付", run_id="blocked")
        assert "找到日志证据" in answer
        turn = storage.get_runtime_turn("blocked")
        assert turn["status"] == "blocked"
        assert turn["input_tokens"] == 10
        assert events[-1].kind == "turn.blocked"
        assert events[-1].payload == {"result": answer, "reason": "任务清单尚未完成：等待交付"}
        assert not any(event.kind == "turn.completed" for event in events)
    finally:
        service.close()
        storage.close()


def test_failed_result_is_persisted_and_published_as_failure(tmp_path):
    class FailedSession(AgentSession):
        def chat(self, *args, **kwargs):
            self.last_run_status = "failed"
            self.last_run_error = "1 个任务失败"
            return "部分任务未完成。"

    storage = Storage(tmp_path / "db")
    router = SessionRouter(
        storage,
        lambda profile, sid: FailedSession(FakeRouter([]), _registry_with()),
        {"default": AgentProfile("default", "Default", "fake")},
    )
    router.new("default")
    service = RuntimeService(router)
    events = []
    service.subscribe_protocol(events.append)
    try:
        assert service.send_message("执行任务", run_id="failed") == "部分任务未完成。"
        turn = storage.get_runtime_turn("failed")
        assert turn["status"] == "failed"
        assert turn["failure_code"] == "task_failed"
        assert events[-1].kind == "turn.failed"
        assert events[-1].payload == {"result": "部分任务未完成。", "reason": "1 个任务失败"}
        assert not any(event.kind == "turn.completed" for event in events)
    finally:
        service.close()
        storage.close()


def test_terminal_event_keeps_write_evidence_separate_from_command_exit(tmp_path):
    llm = FakeRouter([
        _resp_tool("write", "edit_file", {}),
        _resp_tool("check", "exec_command", {"command": "true"}),
        _resp_text("已编辑文件，未运行测试。"),
    ])
    tools = _registry_with(
        Tool("edit_file", "Edit", {}, lambda _: "written"),
        Tool("exec_command", "Run command", {}, lambda _: '{"status":"exited","exit_code":0}'),
    )
    storage = Storage(tmp_path / "db")
    router = SessionRouter(
        storage,
        lambda profile, sid: AgentSession(llm, tools),
        {"default": AgentProfile("default", "Default", "fake")},
    )
    sid = router.new("default")
    service = RuntimeService(router)
    try:
        service.send_message("请修复代码", run_id="evidence")
        event = service.replay_events(sid)[-1]
        assert event.kind == "turn.completed"
        assert event.payload["execution_evidence"] == [
            {"file_write_tools": ["edit_file"], "command_exit_codes": [0]},
        ]
    finally:
        service.close()
        storage.close()


@pytest.mark.parametrize(("exception", "status"), [(RuntimeError, "failed"), (KeyboardInterrupt, "cancelled")])
def test_exceptional_turn_keeps_write_evidence(tmp_path, exception, status):
    class FailingRouter(FakeRouter):
        @wraps(FakeRouter.create_message)
        def create_message(self, *args, **kwargs):
            if self.calls:
                raise exception("interrupted after write")
            return super().create_message(*args, **kwargs)

    llm = FailingRouter([_resp_tool("write", "edit_file", {})])
    tools = _registry_with(Tool("edit_file", "Edit", {}, lambda _: "written"))
    storage = Storage(tmp_path / "db")
    router = SessionRouter(
        storage,
        lambda profile, sid: AgentSession(llm, tools),
        {"default": AgentProfile("default", "Default", "fake")},
    )
    sid = router.new("default")
    service = RuntimeService(router)
    try:
        with pytest.raises(exception, match="interrupted after write"):
            service.send_message("请修复代码", run_id="interrupted")
        event = service.replay_events(sid)[-1]
        assert event.kind == f"turn.{status}"
        assert event.payload["execution_evidence"] == [{"file_write_tools": ["edit_file"]}]
    finally:
        service.close()
        storage.close()


def test_progress_precedes_tools_and_is_replayable_without_becoming_the_answer(tmp_path):
    progress = {"next_step": "检查超时处理", "reason": "确认异常是否释放审批槽位"}
    first = _resp_tool("read", "read_file", {"path": "approval.py"})
    second = _resp_tool("write", "edit_file", {})
    revised = {"next_step": "修复异常分支", "reason": "读取代码后发现超时路径未释放槽位"}
    for response, call_id, note in [(first, "p1", progress), (second, "p2", progress), (second, "p3", revised)]:
        update = _resp_tool(call_id, "report_progress", note)
        response.tool_calls.extend(update.tool_calls)
        response.provider_payload.extend(update.provider_payload)
    llm = FakeRouter([first, second, _resp_text("已修复。")])
    tools = _registry_with(
        Tool("read_file", "Read", {}, lambda _: "source"),
        Tool("edit_file", "Edit", {}, lambda _: "written"),
    )
    storage = Storage(tmp_path / "db")
    router = SessionRouter(
        storage,
        lambda profile, sid: AgentSession(llm, tools),
        {"default": AgentProfile("default", "Default", "fake")},
    )
    sid = router.new("default")
    service = RuntimeService(router)
    try:
        assert service.send_message("请修复代码", run_id="progress") == "已修复。"
        items = [event.payload["item"] for event in service.replay_events(sid) if event.kind.startswith("item.")]
        updates = [item for item in items if item["kind"] == "agent.progress"]
        assert len(updates) == 2  # The repeated update was suppressed, but the new finding was not.
        assert updates[0]["payload"]["text"] == "检查超时处理 — 确认异常是否释放审批槽位"
        assert updates[1]["payload"]["text"] == "修复异常分支 — 读取代码后发现超时路径未释放槽位"
        calls = [item for item in items if item["kind"] == "tool.call"]
        assert len(calls) == 2
        assert items.index(updates[0]) < items.index(calls[0]) < items.index(updates[1]) < items.index(calls[1])
        assert {block["tool_use_id"] for block in llm.calls[1][-1]["content"]} == {"p1", "read"}
    finally:
        service.close()
        storage.close()


def test_direct_exploration_can_split_and_revise_a_plan_in_the_same_turn(tmp_path):
    store = TaskStore()
    first = {"id": "cli", "content": "核对 CLI 路径", "status": "in_progress"}
    second = {"id": "api", "content": "核对 API 路径", "status": "pending"}
    revised = {**second, "content": "验证共享审批槽位"}
    llm = FakeRouter([
        _resp_tool("r1", "read_file", {"path": "cli.py"}),
        _resp_tool("r2", "read_file", {"path": "cli.py", "limit": 30}),  # Same result, different args.
        _resp_tool("r3", "read_file", {"path": "api.py"}),
        _resp_tool("p1", "todo_write", {"tasks": [first, second], "reason": "两个入口都调用审批服务"}),
        _resp_tool("p2", "todo_write", {"tasks": [first, revised], "reason": "两个入口共享槽位"}),
        _resp_tool("p3", "todo_write", {"tasks": [{**t, "status": "completed"} for t in (first, revised)]}),
        _resp_text("已核对两个入口。"),
    ])
    tools = _registry_with(Tool("read_file", "Read", {}, lambda args: f"source: {args['path']}"),
                           make_todo_write_tool(store))
    storage = Storage(tmp_path / "db")
    router = SessionRouter(
        storage,
        lambda profile, sid: AgentSession(llm, tools, task_store=store, mode="auto", orchestrate=True),
        {"default": AgentProfile("default", "Default", "fake")},
    )
    sid = router.new("default")
    service = RuntimeService(router)
    try:
        assert service.send_message("看看审批偶尔卡住的原因", run_id="adaptive") == "已核对两个入口。"
        assert router.current.execution_mode.value == "direct"
        assert len(llm.calls) == 7  # No extra planning request.
        assert not any("已有两批新的调查结果" in str(request) for request in llm.calls[:3])
        assert "已有两批新的调查结果" in llm.calls[3][-1]["content"]
        items = [event.payload["item"] for event in service.replay_events(sid) if event.kind.startswith("item.")]
        updates = [item["payload"]["text"] for item in items if item["kind"] == "plan.update"]
        assert updates == [
            "拆分任务：核对 CLI 路径；核对 API 路径 — 两个入口都调用审批服务",
            "调整计划：验证共享审批槽位 — 两个入口共享槽位",
        ]  # Only structure changes are surfaced, not the last check-off.
    finally:
        service.close()
        storage.close()
