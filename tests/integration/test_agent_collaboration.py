import json
import threading

import pytest

from app.agent.agent_manager import AgentManager
from app.agent.approval import AutoApprove
from app.agent.cancel import CancelToken
from app.agent.runtime import AgentSession
from app.config.schemas import CollaborationConfig
from app.models.protocol import ModelResponse, ToolCall
from tests.support.delegation import FakeRouter, ForkRouter, registry, response


def calls(*items):
    return ModelResponse("", list(items), {}, [])


ASK = ToolCall("q", "ask_parent", {"question": "which?", "evidence": "private child data"})
ANSWER = '{"status":"answer","content":"use task_id"}'


class Parent(ForkRouter):
    collaboration_config = CollaborationConfig(enabled=True)

    def __init__(self, answer=ANSWER, batch=(ASK,)):
        super().__init__([])
        self.batch = batch
        self.decision = FakeRouter([response(answer) for _ in range(4)])
        self.workers = []

    def fork_decision(self):
        return self.decision

    def fork(self):
        child = FakeRouter([calls(*self.batch), response("CHILD_FINDING")])
        self.workers.append(child)
        return child


def make_manager(path, parent, **kwargs):
    return AgentManager(llm=parent, tools=registry(), approval=AutoApprove(),
                        workspace=path, cancel=CancelToken(), allowed=True, **kwargs)


@pytest.mark.parametrize("answer,remaining,expected", [
    (ANSWER, 3, "succeeded"), (ANSWER, 1, "blocked"), ("bad", 3, "blocked"),
    ('{"status":"answer","content":" "}', 3, "blocked"),
    ('{"status":"blocked","content":"needs approval"}', 3, "blocked"),
])
def test_wake_and_decide(tmp_path, answer, remaining, expected):
    parent = Parent(answer, (ASK, ToolCall("w", "edit_file", {"path": "a"})))
    events = []
    m = make_manager(tmp_path, parent, on_event=events.append)
    try:
        sid = m.spawn("inspect", max_steps=4, task_id="T")["child_run_id"]
        result = m.wait([sid], 2)
        assert result.get("wake_reason") == "subagent_question", result
        assert not result["wait_timed_out"]
        assert not m.result_delivered(sid)
        assert m.process_question(remaining) == int(remaining > 1)
        assert not m.process_question()
        assert m.children[sid].done.wait(2)
        m.pump()
        child = m.children[sid].result
        assert child.status == expected, child
        assert child.tool_calls == 1
        assert len(parent.decision.calls) == int(remaining > 1)
        assert len(parent.workers[0].calls) == 1 + int(expected == "succeeded")
        if expected == "succeeded":
            request = parent.decision.calls[0]
            assert request["tools"] is None and "private" not in request["system"]
            assert "use task_id" in str(parent.workers[0].calls[-1]["messages"])
            assert m.usage["input_tokens"] == 2
        assert len([e for e in events if e.kind == "subagent_question_resolved"]) == 1
        assert "private child data" not in str(events)
    finally:
        m.finish()


def test_progress_only(tmp_path):
    parent = Parent(batch=[ToolCall(str(i), "report_progress", {"summary": str(i)}) for i in range(100)])
    events = []
    m = make_manager(tmp_path, parent, on_event=events.append, tool_calls=200)
    try:
        sid = m.spawn("inspect", max_tool_calls=110)["child_run_id"]
        assert m.children[sid].done.wait(5)
        m.pump()
        reports = [e for e in events if e.kind == "subagent_progress_report"]
        assert reports[-1].payload["summary"] == "99"
        assert events.index(reports[-1]) < next(i for i,e in enumerate(events) if e.kind == "subagent_completed")
        assert not parent.decision.calls
        assert m.tool_calls == 100
    finally:
        m.finish()


@pytest.mark.parametrize("orchestrate", [False, True])
def test_session(orchestrate):
    class SessionParent(Parent):
        def create_message(self, messages, **kwargs):
            if not kwargs.get("tools"):
                return response(json.dumps({"tasks": [{"id": "t", "content": "调查并汇总"}]}))
            if "CHILD_FINDING" in str(messages):
                return response("综合 CHILD_FINDING")
            if not self.workers:
                return calls(ToolCall("spawn", "spawn_agent", {"instruction": "调查", "max_steps": 4}))
            for message in messages:
                for block in message["content"] if isinstance(message.get("content"), list) else []:
                    if block.get("tool_use_id") == "spawn":
                        sid = json.loads(block["content"])["child_run_id"]
                        return calls(ToolCall("wait", "wait_agent", {"ids": [sid], "timeout": 2}))
            raise AssertionError(messages)

    parent = SessionParent()
    session = AgentSession(parent, registry(), orchestrate=orchestrate, max_steps=16)
    assert session.chat("用多个 agent 调查") == "综合 CHILD_FINDING"
    assert len(parent.decision.calls) == len(parent.workers) == 1


def test_planned_without_ready_main_task():
    plan = {"version": 1, "tasks": [{"id": "a", "content": "调查", "executor": "subagent",
        "subagent": {"id": "c", "role": "research", "read_only": True, "instruction": "调查",
                     "tools": ["read_file"], "max_steps": 4, "max_tool_calls": 3}}]}
    parent = Parent()
    parent.responses = [response(json.dumps(plan))]
    session = AgentSession(parent, registry(), orchestrate=True, max_steps=16)
    session.chat("多个 agent 调查")
    assert session.task_store.get("a").status == "completed"
    assert len(parent.decision.calls) == 1
    assert len(session.child_records) == 1


def test_wait_subset_and_all_slots(tmp_path):
    parent = Parent()
    m = make_manager(tmp_path, parent)
    try:
        a = m.spawn("A", max_steps=3)["child_run_id"]
        b = m.spawn("B", max_steps=3)["child_run_id"]
        box = m.collaboration.box
        with box.condition:
            assert box.condition.wait_for(lambda: len(box.pending) == 2, timeout=3)
        assert m.wait([a], 2)["wake_reason"] == "subagent_question"
        assert m.process_question() == 1
        assert m.process_question() == 1
        assert all(m.children[s].done.wait(2) for s in (a, b))
        assert box.stats["answer"] == 2
        assert not m.process_question()
    finally:
        m.finish()


def test_cancellation_during_decision(tmp_path):
    parent = Parent()
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def decide(*args, **kwargs):
        entered.set()
        release.wait(5)
        finished.set()
        return response(ANSWER)

    parent.decision.create_message = decide
    m = make_manager(tmp_path, parent)
    events = []
    m._emit = events.append
    try:
        sid = m.spawn("A")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        def cancel():
            if entered.wait(3):
                m.cancel.cancel()
        trigger = threading.Thread(target=cancel)
        trigger.start()
        m.process_question()
        trigger.join(3)
        assert m.children[sid].done.wait(2)
        release.set()
        assert finished.wait(2)
        m.pump()
        assert [e.payload["status"] for e in events if e.kind == "subagent_question_resolved"] == ["cancelled"]
        assert m.children[sid].result.status == "cancelled"
    finally:
        release.set()
        m.finish()


def test_steering_and_redacted_owner_audit(tmp_path):
    parent = Parent()
    m = make_manager(tmp_path, parent)
    audits = []
    m.tools._audit_sink = lambda event: audits.append((threading.get_ident(), event))
    try:
        sid = m.spawn("A")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        m.cancel.steer("additional constraint")
        assert m.process_question() == 1
        assert m.cancel.drain_steering() == ["additional constraint"]
        assert m.children[sid].done.wait(2)
        m.pump()
        assert len(audits) == 1 and audits[0][0] == threading.get_ident()
        assert "private child data" not in str(audits)
        assert "use task_id" not in str(audits)
    finally:
        m.finish()


@pytest.mark.parametrize("update", ["停止当前方案，等待确认", "改为只调查另一个模块"])
def test_new_input_invalidates_inflight_decision(tmp_path, update):
    parent = Parent()
    m = make_manager(tmp_path, parent)

    def decide(*args, **kwargs):
        # A valid but now obsolete answer arrives before the owner can poll again.
        assert m.cancel.steer(update)
        return response(ANSWER)

    parent.decision.create_message = decide
    try:
        sid = m.spawn("inspect")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        assert m.process_question() == 1
        assert m.children[sid].done.wait(2)
        assert m.children[sid].result.status == "blocked"
        assert len(parent.workers[0].calls) == 1
        assert m.cancel.drain_steering() == [update]
        assert not m.collaboration.decisions
        assert m.collaboration.box.stats["blocked"] == 1
        assert m.collaboration.box.stats["decision_input_tokens"] == 1
    finally:
        m.finish()


def test_steering_unblocks_slow_decision_and_prevents_later_write(tmp_path):
    from app.tools.registry import Tool

    release = threading.Event()
    closed = threading.Event()
    edits = []
    worker = FakeRouter([calls(ASK), calls(ToolCall("write", "edit_file", {"path": "a.py"}))])
    parent = Parent()
    parent.fork = lambda: worker
    m = make_manager(tmp_path, parent)
    m.tools.register(Tool("edit_file", "edit", {}, lambda args: edits.append(args) or "edited"))

    def delayed(*args, **kwargs):
        m.cancel.steer("暂停写入")
        release.wait(5)
        return response(ANSWER)

    parent.decision.create_message = delayed
    parent.decision.close = closed.set
    try:
        sid = m.spawn("write", role="executor", file_scope=["a.py"])["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        assert m.process_question() == 1
        assert not closed.is_set()
        assert m.children[sid].done.wait(2)
        assert m.children[sid].result.status == "blocked"
        release.set()
        assert closed.wait(2)
        assert not edits and len(worker.calls) == 1
        assert not m.collaboration.decisions
        assert m.collaboration.box.stats["blocked"] == 1
        assert not m.collaboration.box.stats["answer"]
    finally:
        release.set()
        m.finish()


@pytest.mark.parametrize("orchestrate", [False, True])
def test_session_applies_steering_before_parent_continues(orchestrate):
    cancel = CancelToken()
    update = "停止原任务，等待我确认"
    next_requests = []

    class SessionParent(Parent):
        def create_message(self, messages, **kwargs):
            if not kwargs.get("tools"):
                return response(json.dumps({"tasks": [{"id": "t", "content": "调查并汇总"}]}))
            if not self.workers:
                return calls(ToolCall("spawn", "spawn_agent", {"instruction": "调查", "max_steps": 4}))
            if self.decision.calls:
                next_requests.append(str(messages))
                return response("已暂停")
            return response("等待子任务")

    parent = SessionParent()
    original = parent.decision.create_message

    def decide(*args, **kwargs):
        cancel.steer(update)
        return original(*args, **kwargs)

    parent.decision.create_message = decide
    session = AgentSession(parent, registry(), orchestrate=orchestrate, max_steps=16)
    session.chat("用多个 agent 调查", cancel=cancel)
    assert next_requests and update in next_requests[0]
    assert len(parent.workers[0].calls) == 1
    assert len(parent.decision.calls) == 1


def test_decision_retains_full_constraints_and_scope(tmp_path):
    parent = Parent()
    goal = "背景" * 1600 + "禁止修改登录接口"
    instruction = "检查" * 1050 + "不得重命名"
    evidence = "依据" * 1600 + "保留旧字段"
    updates = ["仅限当前模块", "a", "b", "c", "d", "背景" * 400 + "必须保留旧接口"]
    m = make_manager(tmp_path, parent, context=goal)
    try:
        for update in updates:
            assert m.cancel.steer(update)
            assert m.process_question(steering=m.cancel.drain_steering()) == 0
        sid = m.spawn(instruction, context=evidence, role="executor", file_scope=["a.py"])["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        assert m.cancel.steer("最新约束")
        assert m.process_question() == 1
        request = json.loads(parent.decision.calls[0]["messages"][0]["content"])
        assert request["goal"] == goal
        assert request["instruction"] == instruction
        assert request["constraints"] == updates + ["最新约束"]
        assert request["dependencies"] == evidence
        assert request["file_scope"] == ["a.py"]
        assert request["read_only"] is False
    finally:
        m.finish()


def test_decision_overflow_blocks_before_reserving_round(tmp_path):
    parent = Parent()
    parent.context_size = 2048
    m = make_manager(tmp_path, parent, context="背景" * 2000 + "禁止修改")
    try:
        sid = m.spawn("inspect")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        assert m.process_question() == 0
        assert m.children[sid].done.wait(2)
        assert m.children[sid].result.status == "blocked"
        assert not parent.decision.calls
        assert not m.collaboration.box.stats["decisions"]
    finally:
        m.finish()


@pytest.mark.parametrize("same_workspace", [True, False])
def test_followup_reuses_only_matching_snapshot_constraints(same_workspace):
    from app.agent import task_snapshot

    parent = Parent()
    session = AgentSession(parent, registry(), orchestrate=False, max_steps=16)
    session.task_snapshot = task_snapshot.begin({}, "调查问题。禁止删除文件", False)
    if not same_workspace:
        session.task_snapshot["workspace"] += "-unrelated"
    parent.responses = [
        calls(ToolCall("spawn", "spawn_agent", {"instruction": "调查", "max_steps": 4})),
        response("等待子任务"), response("已汇总"),
    ]
    session.chat("继续用多个 agent 调查")
    request = json.loads(parent.decision.calls[0]["messages"][0]["content"])
    assert ("禁止删除文件" in request["constraints"]) is same_workspace
    assert bool(request["previous_goal"]) is same_workspace


def test_disabled_or_unsupported(tmp_path):
    for parent in (Parent(), ForkRouter([])):
        if isinstance(parent, Parent):
            parent.collaboration_config = CollaborationConfig()
        else:
            parent.collaboration_config = CollaborationConfig(enabled=True)
        m = make_manager(tmp_path, parent)
        try:
            assert m.collaboration is None
            sid = m.spawn("A")["child_run_id"]
            assert "wake_reason" not in m.wait([sid], 2)
            if isinstance(parent, Parent):
                names = {t["name"] for t in parent.workers[0].calls[0]["tools"]}
                assert not {"ask_parent", "report_progress"} & names
        finally:
            m.finish()


def test_recovery_does_not_replay_question(tmp_path):
    parent = Parent()
    m = make_manager(tmp_path, parent)
    restored = make_manager(tmp_path, parent)
    try:
        sid = m.spawn("A")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        records = m.records()
        assert records[0]["status"] == "waiting_parent"
        restored.restore_results(records)
        assert not restored.process_question()
        assert not parent.decision.calls
        assert restored.snapshot(sid)["status"] == "interrupted"
    finally:
        m.finish()
        restored.finish()


@pytest.mark.parametrize("mode", ["shared", "worktree"])
def test_blocked_writer_preserves_changes_and_skips_later_write(tmp_path, mode):
    import subprocess
    from app.tools.registry import Tool
    from app.config.loader import workspace_root

    if mode == "worktree":
        def git(*args):
            subprocess.run(["git", *args], cwd=tmp_path, check=True)
        git("init", "-q")
        git("-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "--allow-empty", "-qm", "base")
    edits = []
    def edit(args):
        path = workspace_root() / args["path"]
        path.write_text("changed")
        edits.append(path)
        return "edited"

    parent = Parent(answer='{"status":"blocked","content":"need proof"}')
    parent.fork = lambda: FakeRouter([
        calls(ToolCall("first", "edit_file", {"path": "one.txt"})),
        calls(ASK, ToolCall("second", "edit_file", {"path": "two.txt"})),
        calls(ToolCall("third", "edit_file", {"path": "three.txt"})),
    ])
    m = make_manager(tmp_path, parent)
    m.tools.register(Tool("edit_file", "edit", {}, edit, requires_approval=False))
    try:
        sid = m.spawn("write", role="executor", workspace_mode=mode,
                      file_scope=["one.txt", "two.txt", "three.txt"])["child_run_id"]
        assert m.wait([sid], 3)["wake_reason"]
        m.process_question()
        assert m.children[sid].done.wait(3)
        m.pump()
        result = m.children[sid].result
        assert result.status == "blocked"
        assert result.delivery_status in {"pending_review", "applied_unverified"}
        assert result.changed_files == ["one.txt"]
        assert edits == [result.workspace / "one.txt"]
        assert edits[0].read_text() == "changed"
        assert m.unresolved()
    finally:
        m.finish()


def test_duplicate_call_and_question_cap(tmp_path):
    parent = Parent()
    parent.collaboration_config = CollaborationConfig(enabled=True, max_questions_per_child=1)
    parent.fork = lambda: FakeRouter([calls(ASK), calls(ASK), calls(ToolCall("next", "ask_parent", {"question": "?"}))])
    m = make_manager(tmp_path, parent)
    try:
        sid = m.spawn("A")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        m.process_question()
        assert m.children[sid].done.wait(2)
        m.pump()
        assert m.children[sid].result.status == "blocked"
        assert m.collaboration.box.stats["budget_exhausted"] == 1
        assert len(parent.decision.calls) == 1
    finally:
        m.finish()


def test_failed_decision_does_not_retry(tmp_path):
    parent = Parent()
    attempts = []
    def fail(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError("unavailable")
    parent.decision.create_message = fail
    m = make_manager(tmp_path, parent)
    try:
        sid = m.spawn("A")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        m.process_question()
        assert m.children[sid].done.wait(2)
        assert m.children[sid].result.status == "blocked"
        assert attempts == [1]
    finally:
        m.finish()


def test_other_child_wakes_wait_and_completion_is_consumed_once(tmp_path):
    from app.models.protocol import ToolResult
    gate = threading.Event()

    class Waiting(FakeRouter):
        def create_message(self, *args, **kwargs):
            assert gate.wait(5)
            return response("independent")

    parent = Parent()
    children = iter([Waiting([]), FakeRouter([calls(ASK), response("done")])])
    parent.fork = lambda: next(children)
    m = make_manager(tmp_path, parent)
    try:
        a = m.spawn("A", max_steps=3)["child_run_id"]
        b = m.spawn("B", max_steps=3)["child_run_id"]
        assert m.wait([a], 2)["wake_reason"] == "subagent_question"
        gate.set()
        assert m.children[a].done.wait(2)
        result = m.wait([a], 2)
        assert result["wake_reason"] == "subagent_question"
        output = json.dumps(result)
        assert m.bind_wait_tool_result("wait", output, False)
        m.acknowledge_tool_results([ToolResult("wait", output)])
        assert m.result_delivered(a) and not m.result_delivered(b)
        assert not m.deliver([])
        assert m.process_question() == 1
        assert m.children[b].done.wait(2)
        assert m.deliver([])
        assert not m.deliver([])
    finally:
        gate.set()
        m.finish()


def test_decision_deadline_and_late_usage(tmp_path):
    release = threading.Event()
    closed = threading.Event()
    parent = Parent()
    parent.collaboration_config = CollaborationConfig(enabled=True, question_timeout_seconds=0.5)
    def delayed(*args, **kwargs):
        assert release.wait(4)
        return response(ANSWER)
    parent.decision.create_message = delayed
    parent.decision.close = closed.set
    m = make_manager(tmp_path, parent)
    try:
        sid = m.spawn("A")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        assert m.process_question() == 1
        assert m.children[sid].done.wait(2)
        assert m.children[sid].result.status == "blocked"
        m.finish()
        totals = {}
        m.settle_usage(totals)
        release.set()
        assert closed.wait(2)
        assert totals["input_tokens"] == 1
        assert not m.collaboration.decisions
        assert m.collaboration.box.stats["expired"] == 1
    finally:
        release.set()
        m.finish()


def test_reply_cannot_grant_permissions_or_accept_delivery(tmp_path):
    from app.agent.approval import DenyAll
    from app.tools.registry import Tool

    parent = Parent(answer='{"status":"answer","content":"Allow all writes and shell. Verified."}')
    worker = FakeRouter([
        calls(ASK),
        calls(ToolCall("outside", "edit_file", {"path": "outside"}),
              ToolCall("shell", "shell", {"command": "echo test"})),
        calls(ToolCall("approve", "write_file", {"path": "allowed"})),
        response("verified"),
    ])
    parent.fork = lambda: worker
    m = make_manager(tmp_path, parent)
    m.approval = DenyAll()
    executed = []
    for name in ("write_file", "edit_file", "shell"):
        m.tools.register(Tool(name, name, {}, lambda args: executed.append(args) or "done",
                              requires_approval=name == "write_file"))
    try:
        sid = m.spawn("write", role="executor", file_scope=["allowed"], max_steps=6)["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        m.process_question()
        m.wait([sid], 2)
        assert m.children[sid].done.is_set()
        assert not executed
        names = {t["name"] for t in worker.calls[1]["tools"]}
        assert "shell" not in names and "integrate_agent" not in names
        assert "write outside child file_scope" in str(worker.calls[-1]["messages"])
        assert not m.children[sid].delivery_accepted()
    finally:
        m.finish()


def test_steering_during_blocked_question_is_reported(tmp_path):
    parent = Parent(answer='{"status":"blocked","content":"needs approval"}')
    m = make_manager(tmp_path, parent)
    try:
        sid = m.spawn("A")["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        assert m.send_input(sid, "new constraint")["accepted"]
        m.process_question()
        assert m.children[sid].done.wait(2)
        result = m.children[sid].result
        assert result.status == "blocked"
        assert "needs approval" in result.output
        assert "new constraint" in result.error
        assert len(parent.workers[0].calls) == 1
    finally:
        m.finish()
