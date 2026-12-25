import multiprocessing
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.agent.budget_ledger import BudgetLedger
from app.agent.collaboration_recovery import CollaborationJournal, recover_collaboration
from app.agent.tasks import TaskStore
from app.storage import Storage
from tests.integration.test_agent_collaboration import make_manager
from tests.integration.test_run_tree import TreeModel, config


def manager(path, db, *, settings=None):
    model = TreeModel(settings or config())
    tasks = TaskStore()
    tasks.restore(db.load_tasks("s"))

    def save(records, candidate=None, **kw):
        return db.save_delegation_checkpoint("s", tasks=(candidate or tasks).snapshot(), messages=[], records=records, **kw)

    owner = make_manager(path, model, plan_store=tasks, checkpoint=save,
        open_collaboration=lambda m, callback: CollaborationJournal(m, db, "s", callback))
    owner.run_id = owner.collaboration.box.run_id = "run"
    return owner


def crash(path, boundary):
    db = Storage(path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(path))
    m = manager(path, db)
    m.start_collaboration()
    tree = m.tree
    allocation = dict(rounds=3, tools=4, tokens=1000)
    tree.ledger.reserve_batch("root", {"child": allocation}, "batch")
    tree.nodes["child"] = tree._node("child", "root", "T", "research", tree.route("research", "test", []),
                                     [], allocation, 30)
    tree.save("batch.reserved")
    if boundary == "reserve":
        os._exit(71)
    tree.ledger.begin_request("child", "request", dict(rounds=1, tokens=300))
    tree.inflight["request"] = "child"
    tree.save("request.started", "request")
    if boundary == "send":
        os._exit(72)
    tree.complete("child", "request", dict(input_tokens=70, output_tokens=30), None)
    os._exit(73)


@pytest.mark.parametrize("boundary,exit_code,used,frozen", [
    ("reserve", 71, 0, 0), ("send", 72, 0, 300), ("settle", 73, 100, 0)])
def test_crash_and_recover_twice(tmp_path, boundary, exit_code, used, frozen):
    proc = multiprocessing.get_context("spawn").Process(target=crash, args=(tmp_path, boundary))
    proc.start()
    proc.join(15)
    if proc.is_alive():
        proc.kill()
        proc.join()
    assert proc.exitcode == exit_code
    for epoch in (2, 3):
        db = Storage(tmp_path / "tree.db")
        m = manager(tmp_path, db)
        try:
            summary, unsafe = recover_collaboration(db, "s", [], tmp_path)
            assert summary and not unsafe
            m.start_collaboration()
            tree = m.tree
            assert tree.journal.epoch == epoch and not m.llm.calls and not m.llm.workers
            assert tree.ledger.used["tokens"] == used
            assert tree.ledger.frozen["tokens"] == frozen
            assert tree.ledger.available("root", final=True)["tokens"] == 120000 - used - frozen
            assert tree.nodes["child"]["state"] == "interrupted"
            if frozen and epoch == 3:
                for _ in range(2):
                    tree.complete("child", "request", dict(input_tokens=70, output_tokens=30), None)
                assert tree.ledger.used["tokens"] == 100 and not tree.ledger.frozen["tokens"]
            tree.ledger.assert_conserved()
        finally:
            m.finish()
            db.close()


def test_bad_projection_is_read_only(tmp_path):
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db)
    m.start_collaboration()
    m.finish()
    db.conn.execute("UPDATE budget_leases SET revision=0")
    db.conn.commit()
    assert recover_collaboration(db, "s", [], tmp_path)[1]
    other = manager(tmp_path, db)
    try:
        with pytest.raises(ValueError, match="projection"):
            other.start_collaboration()
        assert other.cancel.cancelled
    finally:
        other.finish()
        db.delete_session("s")
        for table in ("run_tree_nodes", "run_tree_heads", "budget_entries", "budget_leases"):
            assert not db.conn.execute(f"SELECT * FROM {table}").fetchall()
        db.close()


def test_request_crash_rolls_back_entire_checkpoint(tmp_path, monkeypatch):
    from app.agent.collaboration_recovery import JournalError
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db)
    try:
        m.start_collaboration()
        before = db.load_run_tree("s", "run")
        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("disk full")
        monkeypatch.setattr(db, "save_tasks", fail)
        with pytest.raises(JournalError):
            m.tree.begin("root", 100, False, m.cancel)
        assert db.load_run_tree("s", "run") == before
        assert not m.llm.calls and m.cancel.cancelled
    finally:
        m.finish()
        db.close()


@pytest.mark.parametrize("timing", ["before", "during", "after"])
def test_usage_across_shutdown(tmp_path, monkeypatch, timing):
    path = tmp_path / "tree.db"
    db = Storage(path)
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db)
    m.start_collaboration()
    tree = m.tree
    rid = tree.begin("root", 300, False, m.cancel)
    usage = dict(input_tokens=70, output_tokens=30)
    args = ("root", rid, usage, None)
    with ThreadPoolExecutor(max_workers=2) as callbacks:
        if timing == "before":
            callbacks.submit(tree.complete, *args).result(timeout=3)
            callbacks.submit(tree.complete, *args).result(timeout=3)
        elif timing == "during":
            save = tree.save

            def racing_save(kind, *a, **kw):
                if kind == "tree.closed":
                    assert tree.ledger.frozen["tokens"] == 300
                    callbacks.submit(tree.complete, *args).result(timeout=3)
                    callbacks.submit(tree.complete, *args).result(timeout=3)
                return save(kind, *a, **kw)

            monkeypatch.setattr(tree, "save", racing_save)
        m.finish()
        if timing == "after":
            assert tree.ledger.frozen["tokens"] == 300
        else:
            assert tree.ledger.used["tokens"] == 100
        results = [callbacks.submit(tree.complete, *args) for _ in range(2)]
        assert [f.result(timeout=3) for f in results] == [tree.receipts[rid]] * 2
    revision = tree.revision
    assert tree.complete(*args) == tree.receipts[rid]
    assert tree.revision == revision and tree.closed and not tree.unknown
    assert tree.ledger.used == dict(rounds=1, tokens=100, tools=0)
    assert not tree.ledger.frozen["tokens"] and not m.llm.calls and not m.llm.workers
    db.close()
    for _ in range(2):
        db = Storage(path)
        try:
            seq, state = db.load_run_tree("s", "run")
            ledger = BudgetLedger.restore(state["ledger"])
            assert seq == revision and state["receipts"] == tree.receipts
            assert state["usage"] == usage and not state["unknown"] and not state["inflight"]
            assert ledger.used == tree.ledger.used and not ledger.frozen["tokens"]
            assert ledger.available("root", final=True)["tokens"] == 119900
            assert state["leases"]["root"]["remaining"] == ledger.available("root")
            assert db.conn.execute("SELECT count(*) FROM budget_entries WHERE operation='request.settled' "
                                   "AND request_id=?", (rid,)).fetchone()[0] == 1
        finally:
            db.close()


def test_closed_usage_failure_retry_and_conflict(tmp_path, monkeypatch, caplog):
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db)
    m.start_collaboration()
    tree = m.tree
    rid = tree.begin("root", 300, False, m.cancel)
    m.finish()
    try:
        before = db.load_run_tree("s", "run")
        usage = dict(input_tokens=70, output_tokens=30, cache_read_input_tokens=10)
        args = ("root", rid, usage, "anthropic")
        tree.complete("root", rid, None, None)
        tree.complete("other", rid, usage, None)
        tree.complete("root", "missing", usage, None)
        tree.complete("root", rid, dict(usage, cache_read_input_tokens=-1), "anthropic")
        assert db.load_run_tree("s", "run") == before
        save = db._save_tree
        writers = []

        def fail_after_write(*a, **kw):
            writers.append(threading.get_ident())
            save(*a, **kw)
            raise sqlite3.OperationalError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(db, "_save_tree", fail_after_write)
            tree.complete(*args)
        assert writers and writers[0] != threading.get_ident()
        assert db.load_run_tree("s", "run") == before
        assert tree.ledger.frozen["tokens"] == 300 and rid in tree.pending_reconciliation
        receipt = tree.complete(*args)
        assert receipt and not tree.pending_reconciliation and not tree.ledger.frozen["tokens"]
        assert tree.ledger.used["tokens"] == 110
        conflict = dict(usage, input_tokens=60, output_tokens=40)
        for _ in range(2):
            assert tree.complete("root", rid, conflict, "anthropic") is None
        assert "conflicting usage" in caplog.text
        seq, state = db.load_run_tree("s", "run")
        assert seq == before[0] + 2 and state["receipts"][rid] == receipt
        expected = dict(conflict, cache_creation_input_tokens=0)
        assert state["usage_conflicts"][rid] == [dict(node_id="root", counts=expected)]
        assert state["usage"] == dict(input_tokens=70, output_tokens=30)
        assert BudgetLedger.restore(state["ledger"]).used == tree.ledger.used
    finally:
        db.close()


def test_closed_usage_rejects_stale_writer(tmp_path):
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db)
    m.start_collaboration()
    tree = m.tree
    rid = tree.begin("root", 300, False, m.cancel)
    m.finish()
    usage = dict(input_tokens=70, output_tokens=30)
    try:
        with pytest.raises(ValueError, match="revision"):
            db.reconcile_tree_usage("s", "run", 1, tree.revision - 1, "root", rid, usage, None)
        with pytest.raises(ValueError, match="owner"):
            db.reconcile_tree_usage("s", "run", 1, tree.revision, "other", rid, usage, None)
        db.start_collaboration_run("s", "run")
        before = db.load_run_tree("s", "run")
        tree.complete("root", rid, usage, None)
        assert db.load_run_tree("s", "run") == before
        assert tree.ledger.frozen["tokens"] == 300 and rid in tree.pending_reconciliation
    finally:
        db.close()
