import sqlite3

import pytest

from app.storage import Storage


def event(epoch, mid="q"):
    return dict(root_run_id="root", epoch=epoch, message_id=mid, event_id=mid + ":accepted",
                attempt_id="child", task_id="task", kind="question.accepted",
                payload={"schema_version": 1, "question": "Bearer secret-value " + "a" * 350})


def save(store, item, text="latest"):
    return store.save_delegation_checkpoint("s", messages=[{"role": "user", "content": text}],
        tasks=[], records=[dict(child_run_id="child", status="waiting_parent")], collaboration_event=item)


def test_upgrade_retry_isolation_and_delete(tmp_path):
    path = tmp_path / "test.db"
    db = Storage(path)
    db.create_session("s", "agent", "model")
    db.conn.executescript("DROP TABLE collaboration_events; DROP TABLE collaboration_runs;")
    db.close()
    db = Storage(path)
    db.close()
    db = Storage(path)
    try:
        first = event(db.start_collaboration_run("s", "root"))
        assert save(db, first) == save(db, first, "stale") == 1
        assert db.load_messages("s")[0]["content"] == "latest"
        assert db.load_child_runs("s")[0]["status"] == "interrupted"
        assert not db.load_collaboration_events("other", "root")
        with pytest.raises(ValueError, match="conflicting"):
            save(db, dict(first, attempt_id="other"))
        with pytest.raises(ValueError, match="unsupported"):
            save(db, dict(first, payload={"approval_token": "private"}))
        new = db.start_collaboration_run("s", "root")
        with pytest.raises(ValueError, match="stale"):
            save(db, first)
        assert save(db, event(new, "next")) == 2
        page = db.load_collaboration_events("s", "root", after_seq=1, limit=1)
        assert page[0]["seq"] == 2 and page[0]["payload"]["summary"]
        assert "secret-value" not in str(page)
        db.conn.execute("PRAGMA foreign_keys=OFF")
        db.delete_session("s")
        assert not db.list_collaboration_runs("s")
        assert not db.load_collaboration_events("s", "root")
        assert not db.load_child_runs("s")
    finally:
        db.close()


def test_checkpoint_rollback(tmp_path, monkeypatch):
    db = Storage(tmp_path / "test.db")
    try:
        db.create_session("s", "agent", "model")
        item = event(db.start_collaboration_run("s", "root"))
        def fail(*args):
            raise sqlite3.OperationalError("disk full")
        monkeypatch.setattr(db, "save_child_runs", fail)
        with pytest.raises(sqlite3.OperationalError):
            save(db, item)
        assert not db.load_messages("s")
        assert not db.load_collaboration_events("s", "root")
        assert db.collaboration_head("s", "root")["last_seq"] == 0
    finally:
        db.close()
