import json
import multiprocessing
import os
import sqlite3
import threading
import time

import pytest

from app.agent.agent_manager import DelegationRegistry
from app.agent.collaboration_recovery import CollaborationJournal, JournalError, recover_collaboration
from app.agent.group_tools import bounded_page
from app.agent.runtime import AgentSession
from app.agent.session_router import SessionRouter
from app.config.loader import use_workspace_root
from app.agent.tasks import TaskStore
from app.config.schemas import CollaborationConfig
from app.models.protocol import ToolCall
from app.storage import Storage
from app.tools.registry import Tool
from tests.integration.test_agent_collaboration import Parent, calls, make_manager
from tests.support.delegation import FakeRouter, registry, response
from tests.unit.test_plan_patch import OPS, graph


def enabled(**kw):
    return CollaborationConfig(enabled=True, event_wait=True, durable_messages=True, **kw)


def build(tmp_path, db, store, config, *, fail=False):
    parent = Parent()
    parent.collaboration_config = config
    owner_thread = threading.get_ident()

    def save(records, candidate=None, collaboration_event=None):
        assert threading.get_ident() == owner_thread
        if candidate and fail:
            raise sqlite3.OperationalError("disk full")
        return db.save_delegation_checkpoint("s", messages=[], tasks=(candidate or store or TaskStore()).snapshot(),
                                               records=records, collaboration_event=collaboration_event)

    return make_manager(tmp_path, parent, checkpoint=save, max_parallel=3, plan_store=store,
        open_collaboration=lambda m, callback: CollaborationJournal(m, db, "s", callback))


@pytest.fixture
def db(tmp_path):
    storage = Storage(tmp_path / "data.db")
    storage.create_session("s", "agent", "model", workspace=str(tmp_path))
    try:
        yield storage
    finally:
        storage.close()


def test_patch_reopen_conflict_and_preview(tmp_path, db):
    store = graph()
    config = enabled(dynamic_plan=True)
    m = build(tmp_path, db, store, config)
    patch = dict(patch_id="p_08", base_revision=0, reason="check migration", operations=OPS)
    try:
        tools = DelegationRegistry(m.tools, m)
        tool = tools.get("apply_plan_patch")
        assert not tool.validate_arguments(patch)
        name = tool.name
        preview, err = tools.execute(name, dict(patch, preview=True))
        assert not err and json.loads(preview)["status"] == "preview", preview
        assert not store.get("T5")
        text, err = tools.execute(name, patch)
        assert not err and json.loads(text)["status"] == "accepted", text
        assert store.get("T2").status == "pending"
        assert json.loads(tools.execute(name, dict(patch, patch_id="another"))[0])["reason"] == "stale_revision"
        assert json.loads(tools.execute(name, dict(patch, reason="different"))[0])["reason"] == "patch_id_conflict"
        assert tools.execute("todo_write", {})[1]
    finally:
        m.finish()
    recovered = TaskStore()
    recovered.restore(db.load_tasks("s"))
    new = build(tmp_path, db, recovered, config)
    try:
        anchor = next(t.execution["plan_checkpoint"] for t in recovered.all() if "plan_checkpoint" in t.execution)
        new.restore_results([], plan_checkpoint=anchor)
        assert new.run_id == m.run_id and new.tools_left == m.tools_left
        assert new.group.plan.execute(name, patch) == json.loads(text)
        assert new.group.revision == 1 and recovered.get("T2").dependencies == ["T1", "T5"]
        assert recovered.get("T2").execution["consumed"] == {"model_rounds": 2}
        assert sum(e["kind"] == "plan.patched" for e in db.load_collaboration_events("s", m.run_id)) == 1
    finally:
        new.finish()


def test_commit_failure_does_not_publish(tmp_path, db):
    store = graph()
    m = build(tmp_path, db, store, enabled(dynamic_plan=True), fail=True)
    try:
        m.start_collaboration()
        with pytest.raises(JournalError):
            m.group.plan.execute("apply_plan_patch", dict(patch_id="p", base_revision=0, reason="x", operations=OPS))
        assert m.cancel.cancelled and not store.get("T5")
        assert db.collaboration_head("s", m.run_id)["plan_revision"] == 0
    finally:
        m.finish()


def _die_after_patch_commit(path):
    storage = Storage(path / "data.db")
    store = graph()
    manager = build(path, storage, store, enabled(dynamic_plan=True))
    manager.start_collaboration()
    store.install_candidate = lambda _: os._exit(73)
    manager.group.plan.execute("apply_plan_patch", dict(patch_id="p_08", base_revision=0, reason="api", operations=OPS))


def test_crash_before_install(tmp_path, db):
    process = multiprocessing.get_context("spawn").Process(target=_die_after_patch_commit, args=(tmp_path,))
    process.start()
    process.join(15)
    if process.is_alive():
        process.kill()
        process.join()
    assert process.exitcode == 73
    store = TaskStore()
    store.restore(db.load_tasks("s"))
    anchor = store.get("T1").execution["plan_checkpoint"]
    manager = build(tmp_path, db, store, enabled(dynamic_plan=True))
    try:
        manager.restore_results([], plan_checkpoint=anchor)
        outcome = manager.group.plan.execute("apply_plan_patch", dict(patch_id="p_08", base_revision=0,
                                                                    reason="api", operations=OPS))
        assert outcome["revision"] == 1 and outcome["status"] == "accepted"
        assert len(db.load_collaboration_events("s", manager.run_id)) == 1
        assert store.get("T2").execution["consumed"]["model_rounds"] == 2
        assert not manager.children
    finally:
        manager.finish()


def test_inbox_dedup_clipping_and_attempt_isolation(tmp_path, db):
    m = build(tmp_path, db, graph(), enabled(peer_messages=True))
    barrier = threading.Event()
    sent = threading.Event()

    class Listener(FakeRouter):
        def create_message(self, messages, **kw):
            self.calls.append(list(messages))
            if len(self.calls) == 1:
                assert sent.wait(3)
                return calls(ToolCall("read", "read_file", {"path": "api.py"}))
            barrier.set()
            return response("received")

    class Sender(FakeRouter):
        def create_message(self, messages, **kw):
            self.calls.append(list(messages))
            if len(self.calls) == 1:
                return calls(ToolCall("peers", "list_peers", {}))
            if len(self.calls) <= 3:
                ref = _result(messages, "peers")["peers"][0]["peer_ref"]
                return calls(ToolCall("repeat", "send_peer_message", dict(peer_ref=ref, kind="note", text="api-v2")))
            sent.set()
            assert barrier.wait(3)
            return response("sent")

    listener = Listener([])
    m.llm.fork = iter([listener, Sender([]), FakeRouter([response("new")])]).__next__
    try:
        a = m.spawn("listen", task_id="T1", max_steps=4)["child_run_id"]
        b = m.spawn("send", task_id="T2", max_steps=5)["child_run_id"]
        for sid in [a, b]:
            m.wait([sid], 5)
            assert m.snapshot(sid)["status"] == "succeeded"
        other = m.spawn("replacement", task_id="T1", max_steps=2)["child_run_id"]
        m.wait([other], 3)
        rows = db.load_collaboration_events("s", m.run_id)
        assert [row["kind"] for row in rows] == ["peer.accepted", "peer.consumed"]
        assert rows[-1]["attempt_id"] == a and a != other
        assert str(listener.calls[-1]).count("api-v2") == 1
        large = dict(messages=[dict(message_id=str(i), text="汉" * 1500) for i in range(10)], next_cursor=10)
        page = bounded_page(large)
        assert 0 < len(page["messages"]) == page["next_cursor"] < 10
        assert page["unread_ref"] == str(page["next_cursor"])
    finally:
        barrier.set()
        sent.set()
        m.finish()


def test_direct_and_flags(tmp_path, db):
    for name in ("peer_messages", "shared_findings", "dynamic_plan"):
        with pytest.raises(ValueError):
            CollaborationConfig(enabled=True, **{name: True})
    m = build(tmp_path, db, None, enabled(dynamic_plan=True))
    try:
        assert not DelegationRegistry(m.tools, m).get("apply_plan_patch")
        m.llm.batch = (ToolCall("p", "propose_plan_change", dict(reason="missing", evidence="api", change="check")),)
        sid = m.spawn("inspect")["child_run_id"]
        m.wait([sid], 3)
        assert "plan_unavailable" in str(m.llm.workers[0].calls[-1]["messages"])
    finally:
        m.finish()


def test_parent_publish_permission_and_rebuild(tmp_path, db):
    manager = build(tmp_path, db, graph(), enabled(shared_findings=True))
    (tmp_path / "api.py").write_text("one\n")
    data = dict(topic="api", summary="line one", evidence=[dict(path="api.py")])
    try:
        tools = DelegationRegistry(manager.tools, manager)
        call = ToolCall("publish_once", "publish_finding", data)
        a = json.loads(tools.publish_once(call)[0])
        b = json.loads(tools.publish_once(call)[0])
        assert a == b and a["status"] == "current"
        manager.tools.register(Tool("read_file", "restricted", {}, lambda args: "", requires_approval=True))
        assert not json.loads(tools.execute("list_findings", {})[0])["findings"]
        assert json.loads(tools.execute("publish_finding", data)[0])["status"] == "invalid_evidence"
    finally:
        manager.finish()
    assert len(db.load_collaboration_events("s", manager.run_id)) == 1
    db.conn.execute("DELETE FROM collaboration_findings")
    db.rebuild_findings("s", manager.run_id)
    row, = db.conn.execute("SELECT finding_id,last_seq FROM collaboration_findings")
    assert tuple(row) == (a["finding_id"], 1)
    db.delete_session("s")
    assert not db.conn.execute("SELECT * FROM collaboration_findings").fetchall()


def _result(messages, key):
    for msg in reversed(messages):
        if isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if block.get("tool_use_id") == key:
                    return json.loads(block["content"])
    raise AssertionError(key)


def test_orchestrator_reviews_proposal_and_dispatches_once(tmp_path, db):
    class Reviewer(Parent):
        collaboration_config = enabled(dynamic_plan=True)

        def create_message(self, messages, **kwargs):
            self.calls.append(list(messages))
            n = len(self.calls)
            if n == 1:
                return response(json.dumps({"version": 1, "tasks": [dict(id="api", content="检查接口",
                    executor="subagent", subagent=dict(id="A", role="research", read_only=True,
                    instruction="检查接口", tools=["read_file"], max_steps=4, max_tool_calls=4))]}))
            if n == 2:
                return response("接口调查摘要")
            if n == 3:
                return calls(ToolCall("list", "list_plan_proposals", {}), ToolCall("review", "read_file", {"path": "api.py"}))
            if n == 4:
                listing = _result(messages, "list")
                proposal, = listing["proposals"]
                return calls(ToolCall("patch", "apply_plan_patch", dict(patch_id="add_migration",
                    base_revision=listing["revision"], reason="确认字段", proposal_id=proposal,
                    operations=[dict(op="add_task", id="migration", content="核对字段", executor="main_agent")])))
            return response("reviewed")

    model = Reviewer(batch=(ToolCall("propose", "propose_plan_change",
        dict(reason="检查迁移", evidence="api.py", change="核对字段")),))
    with use_workspace_root(tmp_path):
        router = SessionRouter(db, lambda profile, sid: AgentSession(model, registry(), orchestrate=True, max_steps=20), {})
        try:
            sid = router.new()
            session = router.current
            session.chat("用多个 agent 调查")
            tasks = session.task_store.all()
            assert [t.status for t in tasks if t.id == "migration"] == ["completed"], tasks
            head, = db.list_collaboration_runs(sid)
            rows = db.load_collaboration_events(sid, head["root_run_id"])
            assert [e["kind"] for e in rows if e["kind"].startswith("plan.")] == [
                "plan.proposed", "plan.revised", "plan.patched"]
            assert head["plan_revision"] == 2
            assert len(model.workers) == 1
        finally:
            router.close_all()


@pytest.mark.parametrize("collaborate", [False, True])
def test_api_round_trip(tmp_path, db, collaborate):
    (tmp_path / "api.py").write_text("return str(user_id)\n")
    store = graph()
    m = build(tmp_path, db, store, enabled(peer_messages=collaborate, shared_findings=collaborate,
                                         dynamic_plan=collaborate))
    reads = []

    def read(args):
        reads.append(args["path"])
        return (tmp_path / args["path"]).read_text()

    m.tools.register(Tool("read_file", "read", {}, read))
    published, asked = threading.Event(), threading.Event()
    observed = {}

    class Worker(FakeRouter):
        def __init__(self, role):
            super().__init__([])
            self.role = role

        def create_message(self, messages, **kw):
            self.calls.append(list(messages))
            step = len(self.calls)
            if not collaborate or self.role == "A":
                if step == 1:
                    return calls(ToolCall("source", "read_file", {"path": "api.py"}))
                if step == 2:
                    assert "str(user_id)" in str(messages)
                if not collaborate:
                    return response("user_id is string")
                step -= 1
            if self.role == "A":
                if step == 1:
                    return calls(ToolCall("f", "publish_finding", dict(topic="api", summary="user_id is string",
                        evidence=[dict(path="api.py", lines=[1, 1])])))
                if step == 2:
                    observed["finding"] = _result(messages, "f")["finding_id"]
                    published.set()
                    assert asked.wait(3)
                    return calls(ToolCall("in", "read_peer_messages", {}))
                if step == 3:
                    question = _result(messages, "in")["messages"][0]
                    return calls(ToolCall("answer", "send_peer_message", dict(kind="answer", text="string",
                        peer_ref=question["peer_ref"], reply_to=question["message_id"])))
            elif self.role == "B":
                if step == 1:
                    assert published.wait(3)
                    return calls(ToolCall("peers", "list_peers", {}))
                if step == 2:
                    ref = next(p["peer_ref"] for p in _result(messages, "peers")["peers"] if p["task_id"] == "T1")
                    return calls(ToolCall("q", "send_peer_message", dict(kind="question", text="user_id?", peer_ref=ref)))
                if step == 3:
                    observed["q"] = _result(messages, "q")["message_id"]
                    asked.set()
                    return calls(ToolCall("wait", "wait_peer_reply", dict(message_id=observed["q"], timeout_seconds=2)))
                if step == 4:
                    observed["answer"] = _result(messages, "wait")["messages"][0]["text"]
                    return calls(ToolCall("proposal", "propose_plan_change", dict(reason="missing migration",
                        evidence="api.py", change="check migration")))
                if step == 5:
                    observed["proposal"] = _result(messages, "proposal")["proposal_id"]
            else:
                if step == 1:
                    assert published.wait(3)
                    return calls(ToolCall("list", "list_findings", {"path": "api.py"}))
                observed["reuse"] = _result(messages, "list")["findings"][0]["finding_id"]
            return response("done")

    workers = [Worker(role) for role in "ABC"]
    m.llm.fork = iter(workers).__next__
    start = time.monotonic()
    try:
        ids = [m.spawn(t, task_id=t, max_steps=6, max_tool_calls=8)["child_run_id"] for t in ("T1", "T2", "T4")]
        for sid in ids:
            m.wait([sid], 5)
            assert m.snapshot(sid)["status"] == "succeeded", m.snapshot(sid)
        elapsed = time.monotonic() - start
        print("collaboration", collaborate, "reads", len(reads), "calls", sum(len(w.calls) for w in workers),
              "seconds", elapsed)
        if not collaborate:
            assert reads == ["api.py"] * 3
            assert all("string" in m.snapshot(sid)["summary"] for sid in ids)
            return
        assert reads == ["api.py"]
        assert observed["finding"] == observed["reuse"] and observed["answer"] == "string"
        patch = dict(patch_id="p_08", base_revision=0, proposal_id=observed["proposal"],
                     reason="check migration", operations=OPS)
        result = m.group.plan.execute("apply_plan_patch", patch)
        assert result["status"] == "accepted", result
        rows = db.load_collaboration_events("s", m.run_id)
        assert sum(e["kind"] == "peer.consumed" for e in rows) == 2
        assert not recover_collaboration(db, "s", db.load_child_runs("s"), tmp_path)[1]
        print(observed, result)
    finally:
        m.finish()
