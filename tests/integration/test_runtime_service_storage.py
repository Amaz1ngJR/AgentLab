"""RuntimeService budget exhaustion through real sessions and SQLite."""
import time
from dataclasses import asdict
from functools import wraps

import pytest

from app.agent.profiles import AgentProfile
from app.agent.runtime import AgentSession
from app.agent.service import RuntimeService
from app.agent.session_router import SessionRouter
from app.agent.subagent_runtime import SubagentSpec
from app.agent.tasks import Task, TaskStore
from app.config.loader import use_workspace_root
from app.storage import Storage
from app.tools.builtin.todo import make_todo_write_tool
from app.tools.registry import Tool
from tests.support.runtime import FakeRouter, _echo_tool, _registry_with, _resp_text, _resp_tool


@pytest.mark.parametrize("explicit_resume", [True, False])
@pytest.mark.parametrize("expired_by", ["deadline", "remaining_time"])
def test_expired_resume_blocks_before_execution_and_allows_a_fresh_turn(
    tmp_path, explicit_resume, expired_by,
):
    llm = FakeRouter([_resp_text("新一轮已开始")])
    session = AgentSession(llm, _registry_with(_echo_tool()), delegation_policy="explicit")
    session.enable_auto_execute()
    session.task_store.add(Task("remaining", "检查剩余工作", status="in_progress"))
    session.memory_context = "项目记忆"
    budget = {"timeout_seconds": 14_400, "seconds_left": 100}
    if expired_by == "deadline":
        budget["deadline_at"] = time.time() - 1
    else:
        budget["seconds_left"] = 0
    record = {
        "child_run_id": "old-child",
        "parent_run_id": "old-run",
        "parent_started_at": time.time() - 86_400,
        "parent_workspace": str(tmp_path),
        "delegation_allowed": True,
        "status": "succeeded",
        "delivery_status": "none",
        "spec": asdict(SubagentSpec("old-child", "读取文件", read_only=True)),
        "budget": budget,
    }
    session.child_records = [record]
    storage = Storage(tmp_path / "db")
    router = SessionRouter(
        storage, lambda profile, sid: session,
        {"default": AgentProfile("default", "Default", "fake")},
    )
    service = RuntimeService(router)
    events = []
    service.subscribe_protocol(events.append)
    try:
        with use_workspace_root(tmp_path):
            router.new("default")
            answer = service.send_message("继续", resume=explicit_resume, run_id="expired")
            assert "原运行的时间预算已过期" in answer
            assert session.task_store.get("remaining").status == "in_progress"
            assert session.child_records == [record]
            assert session.messages == []
            assert llm.calls == []
            assert storage.get_runtime_turn("expired")["status"] == "blocked"
            assert events[-1].kind == "turn.blocked"
            assert events[-1].payload["reason"] == answer
            assert service.send_message("检查剩余工作", run_id="fresh") == "新一轮已开始"
            assert len(llm.calls) == 1
    finally:
        service.close()
        storage.close()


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


def test_terminal_event_keeps_write_evidence_separate_from_command_exit(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    llm = FakeRouter([
        _resp_tool("write", "edit_file", {"path": "x"}),
        _resp_tool("check", "exec_command", {"command": "true"}),
        _resp_text("已编辑文件，未运行测试。"),
    ])
    tools = _registry_with(
        Tool("edit_file", "Edit", {}, lambda _: str((tmp_path / "x").write_text("fixed"))),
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


def test_progress_precedes_tools_and_is_replayable_without_becoming_the_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    source = tmp_path / "approval.py"
    source.write_text("before")

    def edit(_):
        source.write_text("after")
        return "written"

    progress = {"next_step": "检查超时处理", "reason": "确认异常是否释放审批槽位"}
    first = _resp_tool("read", "read_file", {"path": "approval.py"})
    second = _resp_tool("write", "edit_file", {"path": "approval.py"})
    revised = {"next_step": "修复异常分支", "reason": "读取代码后发现超时路径未释放槽位"}
    for response, call_id, note in [(first, "p1", progress), (second, "p2", progress), (second, "p3", revised)]:
        update = _resp_tool(call_id, "report_progress", note)
        response.tool_calls.extend(update.tool_calls)
        response.provider_payload.extend(update.provider_payload)
    llm = FakeRouter([first, second, _resp_text("已修复。")])
    tools = _registry_with(
        Tool("read_file", "Read", {}, lambda _: "source"),
        Tool("edit_file", "Edit", {}, edit),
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


@pytest.mark.parametrize("planning", [False, True])
def test_policy_refusal_stops_auto_execution_and_persists_block(tmp_path, planning):
    from app.models.chatgpt_adapter import ChatGPTError
    from app.models.provider_retry import call_with_retry

    class RefusedRouter(FakeRouter):
        def create_message(self, messages, **kwargs):
            if self.calls:
                return super().create_message(messages)

            def refuse():
                self.calls.append(messages)
                raise ChatGPTError("cyber_policy", status=503, retryable=True)

            return call_with_retry(refuse, max_retries=None, sleep=lambda _: pytest.fail("retry"))

    llm = RefusedRouter([_resp_text("[]"), _resp_text("收到")])
    session = AgentSession(llm, _registry_with(_echo_tool()), orchestrate=True)
    session.enable_auto_execute()
    storage = Storage(tmp_path / "db")
    router = SessionRouter(storage, lambda profile, sid: session,
                           {"default": AgentProfile("default", "Default", "fake")})
    sid = router.new("default")
    session.task_store.add(Task("a", "读日志", status="completed", evidence="已读取"))
    if not planning:
        session.task_store.add(Task("b", "核对", status="in_progress", evidence="已定位",
                                    history=["已开始"]))
        session.task_store.add(Task("c", "验证", dependencies=["b"]))
    service = RuntimeService(router)
    events = []
    service.subscribe_protocol(events.append)
    try:
        answer = service.send_message("检查日志", resume=not planning, run_id="policy")
        assert len(llm.calls) == 1
        assert "网络安全策略" in answer and "cyber_policy" in answer
        turn = storage.get_runtime_turn("policy")
        assert (turn["status"], turn["failure_code"]) == ("blocked", "cyber_policy")
        assert events[-1].kind == "turn.blocked"
        assert events[-1].payload["reason"] == answer
        error = events[-1].payload["error"]
        assert error["category"] == "policy" and error["retryable"] is False
        done, *rest = storage.load_tasks(sid)
        assert (done["status"], done["evidence"]) == ("completed", "已读取")
        if not planning:
            from app.cli import _format_task_lines

            active, pending = rest
            assert "cyber_policy" in "\n".join(_format_task_lines(rest))
            assert (active["status"], active["evidence"]) == ("blocked", "已定位")
            assert active["error"] == answer and "已开始" in active["history"]
            assert pending["status"] == "pending" and pending["dependencies"] == ["b"]
        service.send_message("你好", run_id="after-policy")
        assert storage.get_runtime_turn("after-policy")["status"] == "completed"
        assert session.last_run_failure is None
    finally:
        service.close()
        storage.close()


def test_direct_policy_refusal_keeps_tool_evidence_and_unrelated_tasks():
    from app.models.chatgpt_adapter import ChatGPTError

    store = TaskStore()
    store.add(Task("old", "其他任务", status="in_progress"))

    class DirectRouter(FakeRouter):
        def create_message(self, messages, **kwargs):
            if self.calls:
                raise ChatGPTError("cyber_policy")
            return super().create_message(messages)

    llm = DirectRouter([_resp_tool("c1", "echo", {"msg": "已读取日志"})])
    session = AgentSession(llm, _registry_with(_echo_tool()), task_store=store)
    answer = session.chat("读取日志")
    assert "cyber_policy" in answer and session.last_run_status == "blocked"
    assert store.get("old").status == "in_progress"
    assert any("已读取日志" in str(m) and "tool_result" in str(m) for m in session.messages)
