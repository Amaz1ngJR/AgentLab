import json
import multiprocessing
import os
import sqlite3
from threading import get_ident

import pytest

from app.agent.collaboration_recovery import CollaborationJournal, JournalError, recover_collaboration
from app.config.schemas import CollaborationConfig
from app.storage import Storage
from app.agent.runtime import AgentSession
from app.agent.session_router import SessionRouter
from app.config.loader import use_workspace_root
from tests.support.delegation import registry, response
from tests.integration.test_agent_collaboration import Parent, make_manager


def parent():
    llm = Parent()
    llm.collaboration_config = CollaborationConfig(enabled=True, event_wait=True, durable_messages=True)
    return llm


def test_require_storage(tmp_path):
    with pytest.raises(ValueError, match="durable_messages"):
        make_manager(tmp_path, parent())


@pytest.mark.parametrize("field", ["event_wait", "durable_messages"])
def test_flags_require_boolean(field):
    with pytest.raises(ValueError, match=field):
        CollaborationConfig(**{field: "false"})


def test_explicit_continuation_has_new_attempt_and_epoch(tmp_path):
    db = Storage(tmp_path / "attempts.db")
    db.create_session("s", "agent", "model")

    def make():
        return make_manager(tmp_path, parent(),
            checkpoint=lambda records, **kw: db.save_delegation_checkpoint(
                "s", messages=[], tasks=[], records=records, **kw),
            open_collaboration=lambda m, save: CollaborationJournal(m, db, "s", save))

    first = make()
    try:
        old = first.spawn("inspect", task_id="T")["child_run_id"]
        first.wait([old], 2)
        interrupted = db.load_child_runs("s")
        assert interrupted[0]["status"] == "interrupted"
    finally:
        first.finish()
    second = make()
    try:
        second.restore_results(interrupted)
        assert not second.llm.decision.calls and not second.llm.workers
        new = second.spawn("inspect again", task_id="T")["child_run_id"]
        assert old != new
        second.wait([new], 2)
        rows = db.load_collaboration_events("s", first.run_id)
        resumed, = [r for r in rows if r["kind"] == "attempt.resumed"]
        assert resumed["epoch"] == 2 and resumed["attempt_id"] == new
        assert resumed["payload"]["previous_attempt_id"] == old
        assert not second.llm.decision.calls
    finally:
        second.finish()
        db.close()


def test_router_reopen_is_display_only(tmp_path):
    from types import SimpleNamespace
    from app.cli import _collaboration_history, _open_history_details
    llm = parent()
    plan = {"version": 1, "tasks": [{"id": "a", "content": "调查", "executor": "subagent",
        "subagent": {"id": "c", "role": "research", "read_only": True, "instruction": "调查",
                     "tools": ["read_file"], "max_steps": 4, "max_tool_calls": 3}}]}
    llm.responses = [response(json.dumps(plan))]
    def factory(profile, sid):
        return AgentSession(llm, registry(), orchestrate=True, max_steps=16)

    with use_workspace_root(tmp_path):
        db = Storage(tmp_path / "test.db")
        router = SessionRouter(db, factory, {})
        try:
            sid = router.new()
            router.current.chat("多个 agent 调查")
            assert router.current.task_store.get("a").status == "completed"
            for _ in range(2):
                router.close_all()
                router = SessionRouter(db, factory, {})
                assert router.switch(sid)
                details = _open_history_details(router.current)
                assert sum("/collaboration history" in line for line in details) == 1
                assert "子任务已收到答复" not in str(details)
                history = _collaboration_history(SimpleNamespace(router=router, current_id=sid))
                assert history.count("子任务已收到答复") == 1 and "use task_id" in history
                assert "use task_id" not in str(router.current.messages)
                assert len(llm.decision.calls) == len(llm.workers) == 1
        finally:
            router.close_all()
            db.close()


@pytest.mark.parametrize("fault", [None, "steer", "disk", "retry"])
def test_commit_before_publish(tmp_path, fault):
    db = Storage(tmp_path / "test.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    owner = get_ident()
    attempts = []

    def save(records, collaboration_event=None):
        assert get_ident() == owner
        preparing = collaboration_event and collaboration_event["kind"] == "reply.prepared"
        if preparing:
            attempts.append(collaboration_event["event_id"])
            if fault == "disk" or (fault == "retry" and len(attempts) == 1):
                raise sqlite3.OperationalError("disk full")
        seq = db.save_delegation_checkpoint("s", messages=[], tasks=[], records=records,
                                            collaboration_event=collaboration_event)
        if preparing and fault == "steer":
            manager.cancel.steer("stop")
        return seq

    llm = parent()
    manager = make_manager(tmp_path, llm, checkpoint=save,
        open_collaboration=lambda m, callback: CollaborationJournal(m, db, "s", callback))
    try:
        sid = manager.spawn("inspect", task_id="T")["child_run_id"]
        assert manager.wait([sid], 2)["wake_reason"] == "subagent_question"
        with pytest.raises(TimeoutError):
            db.start_collaboration_run("s", manager.run_id)
        if fault == "disk":
            with pytest.raises(JournalError, match="seq=2"):
                manager.process_question()
            assert manager.cancel.cancelled and len(attempts) == 3
        else:
            manager.process_question()
        assert manager.children[sid].done.wait(3)
    finally:
        manager.finish()
        db.close()
    db = Storage(tmp_path / "test.db")
    try:
        rows = db.load_collaboration_events("s", manager.run_id)
        assert [r["kind"] for r in rows[:2]] == ["question.accepted", "decision.started"]
        assert "private child data" not in str(rows)
        assert len(set(attempts)) == 1 and len(llm.decision.calls) == 1
        if fault in ("steer", "disk"):
            assert not manager.collaboration.decisions
            assert len(llm.workers[0].calls) == 1
            assert rows[-1]["kind"] == ("reply.invalidated" if fault == "steer" else "decision.started")
        else:
            assert [r["kind"] for r in rows[2:]] == ["reply.prepared", "reply.consumed"]
            assert len(llm.workers[0].calls) == 2
        for _ in range(2):
            history, unsafe = recover_collaboration(db, "s", db.load_child_runs("s"), tmp_path)
            assert not unsafe and history[0]["kind"] == rows[-1]["kind"]
        assert db.load_collaboration_events("s", manager.run_id) == rows
        db.conn.execute("DELETE FROM collaboration_events WHERE seq=2")
        history, unsafe = recover_collaboration(db, "s", db.load_child_runs("s"), tmp_path)
        assert unsafe and history[-1]["kind"] == "question.accepted"
    finally:
        db.close()


STEPS = ("question.accepted", "decision.started", "reply.prepared", "reply.consumed")


def _crash_writer(path, boundary, after):
    db = Storage(path / "crash.db")
    db.create_session("s", "agent", "model", workspace=str(path))
    root = "run"
    lease = db.collaboration_lock("s")
    lease.acquire(timeout=0)
    epoch = db.start_collaboration_run("s", root, lease=lease)
    child = dict(child_run_id="child", parent_run_id=root, parent_workspace=str(path),
                 status="waiting_parent", spec={"read_only": False, "file_scope": ["artifact"]})
    db.save_child_runs("s", [child])
    (path / "artifact").write_text("one write")
    for index, kind in enumerate(STEPS):
        event = dict(root_run_id=root, epoch=epoch, attempt_id="child", message_id="q", kind=kind,
                     event_id="q:" + kind, payload={"schema_version": 1})
        with db._tx():
            db.save_delegation_checkpoint("s", messages=[], tasks=[], records=[child], collaboration_event=event)
            if index == boundary and not after:
                os._exit(71)  # Transaction not committed, no Python cleanup.
        if index == boundary:
            os._exit(72)


@pytest.mark.parametrize("boundary", range(len(STEPS)))
@pytest.mark.parametrize("after", [False, True])
def test_process_exit_at_checkpoint(tmp_path, boundary, after):
    proc = multiprocessing.get_context("spawn").Process(target=_crash_writer, args=(tmp_path, boundary, after))
    proc.start()
    proc.join(timeout=15)
    if proc.is_alive():
        proc.kill()
        proc.join()
    assert proc.exitcode == (72 if after else 71)
    count = boundary + int(after)
    for epoch in (2, 3):
        db = Storage(tmp_path / "crash.db")
        try:
            records = db.load_child_runs("s")
            assert records[0]["status"] == "interrupted"
            history, unsafe = recover_collaboration(db, "s", records, tmp_path)
            assert not unsafe
            assert db.start_collaboration_run("s", "run") == epoch
            assert len(db.load_collaboration_events("s", "run")) == count
            if count:
                assert history[0]["kind"] == STEPS[count - 1]
                assert history[0]["review"] == ["artifact"]
            assert (tmp_path / "artifact").read_text() == "one write"
        finally:
            db.close()
