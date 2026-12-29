import json
import multiprocessing
from copy import deepcopy

import pytest

from app.storage import Storage
from app.storage.loop_store import load_loop_run, save_goal_spec, save_loop_run
from app.storage.review_store import ReviewStore


@pytest.fixture
def storage(tmp_path):
    db = Storage(tmp_path / "test.db")
    try:
        db._con.execute("PRAGMA foreign_keys=ON")
        db.create_session("session", "agent", "model")
        yield db
    finally:
        db.close()


def test_upgrade_is_repeatable_and_preserves_legacy_loop(storage, tmp_path):
    con = storage._con
    save_goal_spec(con, {"goal_id": "goal", "session_id": "session", "objective": "old",
                         "success_criteria": [], "verification_plan": []})
    save_loop_run(con, {"id": "legacy", "goal_id": "goal", "session_id": "session",
                        "status": "ready", "started_at": "2025-01-01"})
    before = load_loop_run(con, "legacy")
    first = ReviewStore(storage, "session", tmp_path)
    assert first.load_report("legacy") is None
    state = {"review_id": "r", "loop_id": "auto"}
    first.create(state)
    second = ReviewStore(storage, "session", tmp_path)
    assert second.load_report("auto") == state
    assert load_loop_run(con, "legacy") == before
    assert load_loop_run(con, "auto") is None
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_scoped_lookup_and_latest_automatic_run(storage, tmp_path):
    store = ReviewStore(storage, "session", tmp_path)
    store.create({"review_id": "read"})
    assert store.load_report() is None
    store.create({"review_id": "old", "loop_id": "first"})
    state = {"review_id": "r", "loop_id": "auto", "mode": "fix", "policy": {"threshold": "P1"}}
    store.create(state)
    store.create({"review_id": "read2", "loop_id": None})
    assert store.load_report() == store.load_report("r") == store.load_report("auto") == state
    assert store.load_report("read")["review_id"] == "read"
    with pytest.raises(ValueError):
        store.create({"review_id": "duplicate", "loop_id": "auto"})
    assert store.load_report("duplicate") is None
    with pytest.raises(ValueError), store.claim(dict(state, policy={})):
        pytest.fail("changed policy")
    for other in (ReviewStore(storage, "other", tmp_path), ReviewStore(storage, "session", tmp_path / "other")):
        assert other.load_report() is other.load_report("r") is other.load_report("auto") is None
        with pytest.raises(ValueError), other.claim(state):
            pytest.fail("foreign claim")
    with store.claim(state):
        with pytest.raises(ValueError):
            store.save_checkpoint(dict(state, policy={}))
        assert store.load_report() == state


def _check_process_lock(workspace):
    db = Storage(workspace / "test.db")
    try:
        store = ReviewStore(db, "session", workspace)
        with pytest.raises(ValueError, match="busy"), store.claim(store.load_report("other")):
            pytest.fail("acquired the same workspace in a second process")
    finally:
        db.close()


def test_workspace_process_lock_survives_expired_lease(storage, tmp_path):
    store = ReviewStore(storage, "session", tmp_path)
    state = {"review_id": "r"}
    store.create(state)
    store.create({"review_id": "other"})
    with store.claim(state):
        with storage._tx() as con:
            con.execute("UPDATE review_runs SET lease_until=0 WHERE review_id='r'")
        with pytest.raises(ValueError):
            store.save_checkpoint(state)
        process = multiprocessing.get_context("spawn").Process(target=_check_process_lock, args=(tmp_path,))
        process.start()
        try:
            process.join(timeout=15)
            assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.terminate()
                process.join()
    with store.claim(store.load_report("other")):
        pass


def test_claim_fences_stale_writers_and_releases_on_error(storage, tmp_path):
    store = ReviewStore(storage, "session", tmp_path)
    peer = ReviewStore(storage, "session", tmp_path)
    state = {"review_id": "r"}
    store.create(state)
    stale = state.copy()
    with pytest.raises(ValueError):
        store.save_checkpoint(state)
    with pytest.raises(RuntimeError), store.claim(state):
        assert state["owner_epoch"] > stale["owner_epoch"]
        with pytest.raises(ValueError), peer.claim(state):
            pytest.fail("double claim")
        with pytest.raises(ValueError):
            peer.save_checkpoint(state)
        raise RuntimeError("interrupted")
    with pytest.raises(ValueError), peer.claim(stale):
        pytest.fail("stale epoch")
    with pytest.raises(ValueError), peer.claim(dict(state, version=0)):
        pytest.fail("stale version")
    with peer.claim(state):
        previous = state.copy()
        peer.save_checkpoint(state)
        assert state["version"] == previous["version"] + 1
        with pytest.raises(ValueError):
            peer.save_checkpoint(previous)
        with storage._tx() as con:
            con.execute("UPDATE review_runs SET owner_epoch=owner_epoch+1, lease_until=9999999999")
        with pytest.raises(ValueError):
            peer.save_checkpoint(state)
    assert storage._con.execute("SELECT lease_until FROM review_runs").fetchone()[0] == 9999999999


def test_round_history_and_observations_are_not_replaced(storage, tmp_path):
    store = ReviewStore(storage, "session", tmp_path)
    finding = {"finding_id": "f", "severity": "P1", "path": "a.py", "evidence": "initial"}
    state = {"review_id": "r", "round_no": 1, "phase": "repairing",
             "rounds": [{"round_no": 1, "candidate_id": "c1", "findings": [finding]}],
             "history": [dict(finding, state="open", fingerprint="key")],
             "batches": [{"batch_id": "b", "round_no": 1, "input_digest": "c1", "status": "running"}]}
    store.create(state)
    con = storage._con
    with store.claim(state):
        state["batches"][0].update(status="done", output_digest="c2", receipt_ref="receipt")
        store.save_checkpoint(state)
        point = con.execute("SELECT * FROM review_checkpoints").fetchone()
        assert (point["batch_id"], point["expected_digest"]) == ("b", "c2")
        state.update(round_no=2, phase="reviewing", budget={"requests": 2})
        state["history"][0].update(state="resolved", severity="P3")
        state["rounds"].append({"round_no": 2, "candidate_id": "c2", "checks": [{"ok": True}],
                                "rechecks": [{"finding_id": "f", "verdict": "resolved", "evidence": "fixed"}]})
        store.save_checkpoint(state)
        state["rounds"][1]["rechecks"][0].update(verdict="persists", evidence="reopened")
        state["history"][0]["state"] = "reopened"
        store.save_checkpoint(state)
        store.save_checkpoint(state)
    assert store.load_report("r") == state
    assert [tuple(row) for row in con.execute("""SELECT round_no, seq, evidence_ref
            FROM review_observations ORDER BY round_no, seq""")] == [
        (1, 1, "initial"), (2, 1, "fixed"), (2, 2, "reopened")]
    assert tuple(con.execute("""SELECT first_round, last_round, max_severity, state
            FROM review_findings""").fetchone()) == (1, 2, "P1", "reopened")
    point = con.execute("SELECT * FROM review_checkpoints").fetchone()
    assert point["version"] == state["version"]
    assert json.loads(point["budget_json"]) == state["budget"]
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("foreign_keys", [0, 1])
def test_delete_session_purges_only_its_review_data(storage, tmp_path, foreign_keys):
    con = storage.conn
    con.execute(f"PRAGMA foreign_keys={foreign_keys}")
    storage.create_session("other", "agent", "model")
    for sid in ("session", "other"):
        store = ReviewStore(storage, sid, tmp_path)
        finding = {"finding_id": "f", "severity": "P1", "evidence": "initial"}
        store.create({"review_id": sid, "round_no": 1,
                      "rounds": [{"round_no": 1, "findings": [finding]}],
                      "history": [finding], "batches": [{"batch_id": sid, "round_no": 1}]})
    storage.delete_session("session")
    for table in ("review_runs", "review_checkpoints", "review_rounds", "review_observations",
                  "review_findings", "repair_batches"):
        assert [r[0] for r in con.execute(f"SELECT review_id FROM {table}")] == ["other"]


def test_batch_conflict_rolls_back_snapshot_evidence_and_budget(storage, tmp_path):
    store = ReviewStore(storage, "session", tmp_path)
    state = {"review_id": "r", "phase": "reviewing", "round_no": 1, "budget": {"used": 1}}
    store.create(state)
    with store.claim(state):
        before = deepcopy(state)
        state.update(phase="repairing", budget={"used": 2}, rounds=[{"round_no": 1}],
                     history=[{"finding_id": "f"}],
                     batches=[{"batch_id": "a", "round_no": 1}, {"batch_id": "b", "round_no": 1}])
        with pytest.raises(ValueError):
            store.save_checkpoint(state)
        assert state["version"] == before["version"]
        assert store.load_report("r") == before
        for table in ("review_rounds", "review_findings", "repair_batches"):
            assert storage._con.execute(f"SELECT * FROM {table}").fetchall() == []
        point = storage._con.execute("SELECT * FROM review_checkpoints").fetchone()
        assert point["phase"] == before["phase"]
        assert json.loads(point["budget_json"]) == before["budget"]
        state["batches"].pop()
        store.save_checkpoint(state)
        assert store.load_report("r") == state
