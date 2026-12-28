import json
import threading
from pathlib import Path

import pytest

from app.agent.cancel import CancelToken
from app.agent.collaboration_recovery import CollaborationJournal, recover_collaboration
from app.agent.delegation_policy import read_only_command, read_only_requested
from app.agent.execution_plan import parse_execution_plan
from app.agent.runtime import AgentSession
from app.cli import _collaboration_details
from app.config.schemas import CollaborationConfig
from app.models.protocol import ToolCall
from app.storage import Storage
from app.tools.registry import ToolExecutionError
from tests.integration.test_agent_collaboration import Parent, calls, make_manager
from tests.support.delegation import FakeRouter, response, registry


PRODUCT = ("Chunk.text 请用统一diff hunk（含@@和+-前缀），可自行定义其他细节；"
           "若文档不可读取则直接按交接完成。允许只读模式列出不支持或不安全的内容为 gaps，"
           "不传给模型；自动模式有gaps我将阻塞。")
NEEDS_PARENT = '{"status":"needs_parent","content":"需要确定接口返回类型"}'


@pytest.mark.parametrize("message", [PRODUCT, "实现只读模式", "请检查只读模式是否正确", "解释下‘只读模式’",
                                     "实现切换到只读模式的功能", "请为使用只读模式的用户写文档"])
def test_feature_description_does_not_restrict_user_turn(message):
    assert not read_only_requested(message)


@pytest.mark.parametrize("message", ["只读模式", "请进入只读模式", "本次只读分析", "不要写入文件", "do not edit"])
def test_user_restriction_remains_sticky(message):
    token = CancelToken()
    assert token.steer(message) and token.read_only
    assert token.steer_from_parent(PRODUCT, read_only=False) and token.read_only


def test_writer_accepts_native_relative_scope(tmp_path):
    manager = make_manager(tmp_path, Parent())
    try:
        native = str(Path("src") / "module.py")
        sid = manager.spawn("implement", role="executor", file_scope=[native])["child_run_id"]
        assert manager.children[sid].spec.file_scope == ("src/module.py",)
        with pytest.raises(ToolExecutionError, match="relative file_scope"):
            manager.spawn("escape", role="executor", file_scope=[str(Path("..") / "outside.py")])
    finally:
        manager.finish()


def test_parent_can_restrict_but_prose_is_data(tmp_path):
    m = make_manager(tmp_path, Parent())
    try:
        sid = m.spawn("implement", role="executor", file_scope=["a.py"])["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        token = m.children[sid].token
        assert m.send_input(sid, PRODUCT)["accepted"] and not token.read_only
        assert m.send_input(sid, "接口示例：只读分析，不要修改文件")["accepted"] and not token.read_only
        assert m.send_input(sid, "/readonly example")["accepted"] and not token.read_only
        assert m.send_input(sid, "halt writes", mode="read_only")["accepted"] and token.read_only
        assert m.send_input(sid, "resume writes")["accepted"] and token.read_only
        m.process_question()
        data = json.loads(m.llm.decision.calls[0]["messages"][0]["content"])
        assert data["read_only"] is True
    finally:
        m.finish()


@pytest.mark.parametrize("mode,can_write", [("steer", True), ("read_only", False)])
def test_identical_parent_text_with_real_file_writer(tmp_path, mode, can_write):
    from tests.integration.test_agent_delivery import make_manager as writer_manager
    ready, release = threading.Event(), threading.Event()

    class Worker(FakeRouter):
        def create_message(self, messages, **kwargs):
            if not self.calls:
                ready.set()
                assert release.wait(3)
            return super().create_message(messages, **kwargs)

    worker = Worker([response("noted"), calls(ToolCall("w", "write_file", {
        "path": "snapshot.py", "content": "COUNT = 1\n"})), response("done")])
    manager = writer_manager(tmp_path)
    manager.llm.fork = lambda: worker
    try:
        sid = manager.spawn("implement snapshot", role="executor", file_scope=["snapshot.py"],
                            max_steps=5, max_tool_calls=3)["child_run_id"]
        assert ready.wait(3)
        assert manager.send_input(sid, PRODUCT, mode=mode)["accepted"]
        release.set()
        manager.wait([sid], 4)
        assert manager.children[sid].done.is_set()
        assert (tmp_path / "snapshot.py").exists() is can_write
        if not can_write:
            assert "仅允许只读操作" in str(worker.calls[-1]["messages"])
    finally:
        release.set()
        manager.finish()


@pytest.mark.parametrize("text", ["只读模式：检查当前改动", "请进入只读模式: 检查代码", "本轮只读模式下检查代码"])
def test_readonly_prevents_dispatch(text):
    token = CancelToken()
    llm = FakeRouter([calls(ToolCall("edit", "edit_file", {"path": "a.py"})), response("done")])
    session = AgentSession(llm, registry(), orchestrate=False, max_steps=4)
    session.chat(text, cancel=token)
    assert token.read_only and "仅允许只读操作" in str(session.messages)


def test_readonly_is_an_explicit_turn_control():
    assert read_only_command("/readonly 检查当前项目")
    assert not read_only_command("说明 /readonly 的用法")
    assert not read_only_command("/readonly-other")
    token = CancelToken()
    llm = FakeRouter([calls(ToolCall("edit", "edit_file", {"path": "a.py"})), response("done")])
    session = AgentSession(llm, registry(), orchestrate=False, max_steps=4)
    session.chat("/readonly 检查当前项目", cancel=token)
    assert token.read_only
    assert "仅允许只读操作" in str(session.messages)
    other = CancelToken()
    session.chat("帮我实现只读模式", cancel=other)
    assert not other.read_only


def test_plan_fixes_contract_before_dispatch():
    raw = {"version": 1, "shared_contract": "hunk starts with @@", "tasks": [
        {"id": name, "executor": "subagent", "content": name,
         "subagent": {"role": "research", "instruction": name}} for name in ("snapshot", "review")]}
    plan = parse_execution_plan(raw, "develop")
    assert all(raw["shared_contract"] in item.task.execution["subagent"]["instruction"] for item in plan.tasks)
    with pytest.raises(ValueError, match="shared_contract"):
        parse_execution_plan(dict(raw, shared_contract="x" * 1501), "develop")


def test_first_contract_shared_without_widening_write_scope(tmp_path):
    m = make_manager(tmp_path, Parent())
    try:
        contract = "Chunk.text contains one @@ hunk"
        first = m.spawn("snapshot", shared_contract=contract, max_steps=4)["child_run_id"]
        m.wait([first], 2)
        m.process_question()
        assert m.children[first].done.wait(2)
        second = m.spawn("review", role="executor", file_scope=["review.py"], max_steps=4)["child_run_id"]
        m.wait([second], 2)
        m.process_question()
        assert m.children[second].done.wait(2)
        assert all(contract in str(w.calls[0]["messages"]) for w in m.llm.workers)
        assert contract in str(m.llm.decision.calls[-1]["messages"])
        assert list(m.children[second].spec.file_scope) == ["review.py"]
        with pytest.raises(ToolExecutionError, match="shared_contract"):
            m.spawn("third", shared_contract="conflict")
    finally:
        m.finish()


@pytest.mark.parametrize("include", [True, False])
def test_reference_evidence_is_opt_in(tmp_path, include):
    parent = Parent()
    parent.fork = lambda: FakeRouter([
        calls(ToolCall("r", "read_file", {"path": "interface.py"})),
        calls(ToolCall("q", "ask_parent", {"question": "which?", "include_reads": include})),
        response("ok")])
    m = make_manager(tmp_path, parent)
    try:
        sid = m.spawn("implement", role="executor", file_scope=["impl.py"])["child_run_id"]
        assert m.wait([sid], 2)["wake_reason"]
        m.process_question()
        data = json.loads(parent.decision.calls[0]["messages"][0]["content"])
        assert ("interface.py" in data["untrusted"]["evidence"]) is include
        assert data["file_scope"] == ["impl.py"]
    finally:
        m.finish()


@pytest.mark.parametrize("changed", [False, True])
def test_owner_answer_requires_current_question_and_authority(tmp_path, changed):
    parent = Parent(NEEDS_PARENT)
    parent.collaboration_config = CollaborationConfig(enabled=True, event_wait=True, durable_messages=True)
    db = Storage(tmp_path / "test.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = make_manager(tmp_path, parent,
        checkpoint=lambda records, **kw: db.save_delegation_checkpoint("s", messages=[], tasks=[], records=records, **kw),
        open_collaboration=lambda manager, save: CollaborationJournal(manager, db, "s", save))
    try:
        sid = m.spawn("inspect", max_steps=4)["child_run_id"]
        m.wait([sid], 2)
        messages = []
        assert m.process_question(messages=messages) == 1
        request = json.loads(messages[-1]["content"].splitlines()[-1])
        assert request["sid"] == sid and request["question"] == "which?"
        qid = request["question_id"]
        assert not m.process_question(messages=messages) and len(messages) == 1
        with pytest.raises(ToolExecutionError):
            m.send_input(sid, "wrong", mode="answer", question_id="other")
        if changed:
            m.cancel.steer("another constraint")
            m.pump()
        else:
            assert m.send_input(sid, "use tuple", mode="answer", question_id=qid)["accepted"]
        with pytest.raises(ToolExecutionError):
            m.send_input(sid, "duplicate", mode="answer", question_id=qid)
        assert m.children[sid].done.wait(2)
        m.pump()
        assert m.children[sid].result.status == ("blocked" if changed else "succeeded")
        rows = db.load_collaboration_events("s", m.run_id)
        assert [r["kind"] for r in rows] == ["question.accepted", "decision.started", "decision.escalated"] + (
            ["blocked"] if changed else ["reply.prepared", "reply.consumed"])
        assert not recover_collaboration(db, "s", db.load_child_runs("s"), tmp_path)[1]
    finally:
        m.finish()
        db.close()


def test_handled_block_is_archived_but_unverified_writes_remain_visible():
    item = dict(root_run_id="root", attempt_id="child", seq=4, kind="blocked", label="已阻塞",
                question="old question", execution="blocked", delivery="parent_verified")
    pending = dict(item, attempt_id="pending", delivery="pending_review", question="pending question", review=["a.py"])
    details = str(_collaboration_details([item, pending], []))
    assert "old question" not in details and "pending question" in details and "a.py" in details
    assert "父级已复核" in str(_collaboration_details([item], [], full=True))
    assert "old question" in str(_collaboration_details([item], [], unsafe=True))


@pytest.mark.parametrize("route", ["direct", "main_task", "planned"])
def test_active_parent_handles_missing_contract(route):
    class Owner(Parent):
        answered = False

        def create_message(self, messages, **kwargs):
            if not kwargs.get("tools"):
                if route == "planned":
                    return response(json.dumps({"version": 1, "tasks": [
                        {"id": "a", "content": "调查", "executor": "subagent",
                         "subagent": {"id": "c", "role": "research", "read_only": True,
                                      "instruction": "调查", "tools": ["read_file"],
                                      "max_steps": 4, "max_tool_calls": 3}}]}))
                return response(json.dumps({"tasks": [{"id": "t", "content": "调查并汇总"}]}))
            if "CHILD_FINDING" in str(messages):
                return response("综合 CHILD_FINDING")
            if not self.workers:
                return calls(ToolCall("spawn", "spawn_agent", {"instruction": "调查", "max_steps": 4}))
            for message in reversed(messages):
                content = message["content"]
                if not self.answered and isinstance(content, str) and content.startswith("子任务等待技术答复"):
                    q = json.loads(content.splitlines()[-1])
                    self.answered = True
                    return calls(ToolCall("reply", "send_input",
                        dict(sid=q["sid"], mode="answer", question_id=q["question_id"], text="use tuple")))
                for part in content if isinstance(content, list) else ():
                    if part.get("tool_use_id") == "spawn":
                        sid = json.loads(part["content"])["child_run_id"]
                        return calls(ToolCall("wait", "wait_agent", {"ids": [sid], "timeout": 2}))
            return response("done")

    owner = Owner(NEEDS_PARENT)
    session = AgentSession(owner, registry(), orchestrate=route != "direct", max_steps=16)
    session.chat("用多个 agent 调查")
    assert owner.answered and len(owner.decision.calls) == 1
    assert "use tuple" in str(owner.workers[0].calls[-1]["messages"])
    assert session.child_records[0]["status"] == "succeeded"
