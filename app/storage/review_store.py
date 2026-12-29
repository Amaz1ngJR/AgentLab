"""独立审查运行：快照、证据和恢复点共用一个 Storage 写事务。"""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from filelock import FileLock, Timeout

from app.storage import Storage


_LEASE_SECONDS = 900
_DDL = (
    """CREATE TABLE IF NOT EXISTS review_runs (
        review_id TEXT PRIMARY KEY NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        workspace TEXT NOT NULL, loop_id TEXT UNIQUE, mode TEXT,
        policy_json TEXT NOT NULL, base_json TEXT NOT NULL,
        phase TEXT, status TEXT, reason TEXT, state_json TEXT NOT NULL,
        version INTEGER NOT NULL, owner_epoch INTEGER NOT NULL, lease_until REAL,
        created_at REAL NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS review_runs_scope
        ON review_runs(session_id, workspace, created_at DESC)""",
    """CREATE TABLE IF NOT EXISTS review_rounds (
        review_id TEXT NOT NULL REFERENCES review_runs(review_id) ON DELETE CASCADE,
        round_no INTEGER NOT NULL, iteration_id TEXT, candidate_id TEXT, plan_digest TEXT,
        verification_ref TEXT, checks_json TEXT NOT NULL, manifest_json TEXT NOT NULL,
        coverage_json TEXT NOT NULL, decision TEXT, PRIMARY KEY(review_id, round_no))""",
    """CREATE TABLE IF NOT EXISTS review_findings (
        review_id TEXT NOT NULL REFERENCES review_runs(review_id) ON DELETE CASCADE,
        finding_id TEXT NOT NULL, fingerprint TEXT, max_severity TEXT, state TEXT,
        first_round INTEGER, last_round INTEGER, PRIMARY KEY(review_id, finding_id))""",
    """CREATE INDEX IF NOT EXISTS review_findings_state
        ON review_findings(review_id, state)""",
    """CREATE TABLE IF NOT EXISTS review_observations (
        review_id TEXT NOT NULL, round_no INTEGER NOT NULL, finding_id TEXT NOT NULL,
        seq INTEGER NOT NULL, kind TEXT NOT NULL, verdict TEXT, location_json TEXT NOT NULL,
        evidence_ref TEXT, observation_json TEXT NOT NULL,
        PRIMARY KEY(review_id, round_no, finding_id, seq),
        FOREIGN KEY(review_id, round_no) REFERENCES review_rounds(review_id, round_no)
            ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS repair_batches (
        batch_id TEXT PRIMARY KEY NOT NULL,
        review_id TEXT NOT NULL REFERENCES review_runs(review_id) ON DELETE CASCADE,
        round_no INTEGER NOT NULL, input_digest TEXT, plan_json TEXT NOT NULL,
        status TEXT, output_digest TEXT, receipt_ref TEXT, UNIQUE(review_id, round_no))""",
    """CREATE TABLE IF NOT EXISTS review_checkpoints (
        review_id TEXT PRIMARY KEY NOT NULL REFERENCES review_runs(review_id) ON DELETE CASCADE,
        version INTEGER NOT NULL, phase TEXT, round_no INTEGER NOT NULL, batch_id TEXT,
        expected_digest TEXT, budget_json TEXT NOT NULL, updated_at REAL NOT NULL)""",
)


def delete_session_reviews(con: sqlite3.Connection, session_id: str) -> None:
    """Review tables are lazy and SQLite foreign keys may be disabled."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_runs'").fetchone():
        return
    for table in ("review_observations", "review_findings", "review_rounds", "repair_batches",
                  "review_checkpoints"):
        con.execute(f"DELETE FROM {table} WHERE review_id IN "
                    "(SELECT review_id FROM review_runs WHERE session_id=?)", (session_id,))
    con.execute("DELETE FROM review_runs WHERE session_id=?", (session_id,))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _save_round(con, review_id, item):
    number = item["round_no"]
    con.execute("""INSERT INTO review_rounds
                (review_id, round_no, iteration_id, candidate_id, plan_digest, verification_ref,
                 checks_json, manifest_json, coverage_json, decision)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(review_id, round_no) DO UPDATE SET
                    iteration_id=excluded.iteration_id, candidate_id=excluded.candidate_id,
                    plan_digest=excluded.plan_digest, verification_ref=excluded.verification_ref,
                    checks_json=excluded.checks_json, manifest_json=excluded.manifest_json,
                    coverage_json=excluded.coverage_json, decision=excluded.decision""",
                (review_id, number, item.get("iteration_id"), item.get("candidate_id"),
                 item.get("plan_digest"), item.get("verification_ref"), _json(item.get("checks", [])),
                 _json(item.get("manifest", {})), _json(item.get("coverage", {})), item.get("decision")))

    # 检查点会重放整份历史。相同证据不重复写，新增或更正的证据只追加。
    seen = set()
    seq = {}
    for fid, index, kind, payload in con.execute("""SELECT finding_id, seq, kind, observation_json
            FROM review_observations WHERE review_id=? AND round_no=?""", (review_id, number)):
        seen.add((fid, kind, payload))
        seq[fid] = max(index, seq.get(fid, 0))
    for kind in ("findings", "rechecks"):
        for obs in item.get(kind, []):
            fid = obs.get("finding_id")
            payload = _json(obs)
            if not fid or (fid, kind, payload) in seen:
                continue
            seen.add((fid, kind, payload))
            seq[fid] = seq.get(fid, 0) + 1
            location = obs.get("location", {k: obs[k] for k in (
                "path", "side", "line_start", "line_end", "symbol") if k in obs})
            evidence = obs.get("evidence_ref", obs.get("evidence"))
            if isinstance(evidence, (dict, list)):
                evidence = _json(evidence)
            con.execute("""INSERT INTO review_observations
                        (review_id, round_no, finding_id, seq, kind, verdict, location_json,
                         evidence_ref, observation_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (review_id, number, fid, seq[fid], kind, obs.get("verdict"),
                         _json(location), evidence, payload))


def _save_evidence(con, state, version):
    review_id = state["review_id"]
    number = state.get("round_no", 0)
    digest = None
    for item in state.get("rounds", []):
        _save_round(con, review_id, item)
        if item["round_no"] == number:
            digest = item.get("candidate_id")
    for finding in state.get("history", []):
        con.execute("""INSERT INTO review_findings
                    (review_id, finding_id, fingerprint, max_severity, state, first_round, last_round)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(review_id, finding_id) DO UPDATE SET
                        fingerprint=excluded.fingerprint, state=excluded.state,
                        max_severity=CASE WHEN max_severity IS NULL OR excluded.max_severity < max_severity
                                          THEN excluded.max_severity ELSE max_severity END,
                        last_round=excluded.last_round""",
                    (review_id, finding["finding_id"], finding.get("fingerprint"),
                     finding.get("max_severity", finding.get("severity")), finding.get("state"),
                     finding.get("first_round", number), finding.get("last_round", number)))
    batch_id = None
    for batch in state.get("batches", []):
        saved = con.execute("""INSERT INTO repair_batches
                    (batch_id, review_id, round_no, input_digest, plan_json, status, output_digest, receipt_ref)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(batch_id) DO UPDATE SET
                        plan_json=excluded.plan_json, status=excluded.status,
                        output_digest=excluded.output_digest, receipt_ref=excluded.receipt_ref
                    WHERE review_id=excluded.review_id AND round_no=excluded.round_no
                        AND input_digest IS excluded.input_digest""",
                    (batch["batch_id"], review_id, batch["round_no"], batch.get("input_digest"),
                     _json(batch.get("plan", {})), batch.get("status"), batch.get("output_digest"),
                     batch.get("receipt_ref")))
        if saved.rowcount != 1:
            raise ValueError("conflicting repair batch")
        if batch["round_no"] == number:
            batch_id = batch["batch_id"]
            digest = batch.get("output_digest") or batch.get("input_digest") or digest
    con.execute("""INSERT INTO review_checkpoints
                (review_id, version, phase, round_no, batch_id, expected_digest, budget_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(review_id) DO UPDATE SET version=excluded.version, phase=excluded.phase,
                    round_no=excluded.round_no, batch_id=excluded.batch_id,
                    expected_digest=excluded.expected_digest, budget_json=excluded.budget_json,
                    updated_at=excluded.updated_at""",
                (review_id, version, state.get("phase"), number, batch_id,
                 state.get("expected_digest", digest), _json(state.get("budget", {})), time.time()))


class ReviewStore:
    def __init__(self, storage: Storage, session_id: str, workspace: Path):
        self._storage = storage
        self._session_id = session_id
        self._workspace = str(workspace.expanduser().resolve())
        self._owner = None
        with storage._tx() as con:
            if not con.in_transaction:
                con.execute("BEGIN")
            for statement in _DDL:
                con.execute(statement)

    @contextmanager
    def _write(self):
        try:
            with self._storage._tx() as con:
                yield con
        except sqlite3.IntegrityError as exc:
            raise ValueError("conflicting review record") from exc

    def create(self, state: dict) -> None:
        snapshot = dict(state, version=1, owner_epoch=0)
        with self._write() as con:
            con.execute("""INSERT INTO review_runs
                        (review_id, session_id, workspace, loop_id, mode, policy_json, base_json,
                         phase, status, reason, state_json, version, owner_epoch, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?)""",
                        (state["review_id"], self._session_id, self._workspace, state.get("loop_id"),
                         state.get("mode"), _json(state.get("policy", {})), _json(state.get("base", {})),
                         state.get("phase"), state.get("status"), state.get("reason"),
                         _json(snapshot), time.time()))
            _save_evidence(con, state, 1)
        state.update(version=1, owner_epoch=0)

    def load_report(self, id: str | None = None) -> dict | None:
        query = """SELECT state_json, version, owner_epoch FROM review_runs
                   WHERE session_id=? AND workspace=?"""
        args = (self._session_id, self._workspace)
        if id is None:
            query += " AND loop_id IS NOT NULL ORDER BY created_at DESC, rowid DESC LIMIT 1"
        else:
            query += " AND (review_id=? OR loop_id=?) ORDER BY review_id=? DESC LIMIT 1"
            args += (id, id, id)
        with self._storage._tx() as con:
            row = con.execute(query, args).fetchone()
        if row is None:
            return None
        return dict(json.loads(row["state_json"]), version=row["version"], owner_epoch=row["owner_epoch"])

    @contextmanager
    def claim(self, state: dict):
        # 锁文件放在数据库旁，不污染候选树。租约过期也不能接管仍在写文件的进程。
        if not isinstance(state.get("owner_epoch"), int) or not isinstance(state.get("version"), int):
            raise ValueError("missing review version or epoch")
        key = sha256(self._workspace.encode()).hexdigest()
        lock = FileLock(f"{self._storage._path.resolve()}.review.{key}.lock", thread_local=False)
        try:
            lock.acquire(timeout=0)
        except Timeout as exc:
            raise ValueError("review workspace is busy") from exc
        try:
            review_id = state["review_id"]
            with self._write() as con:
                now = time.time()
                claimed = con.execute("""UPDATE review_runs SET owner_epoch=owner_epoch+1, lease_until=?
                            WHERE review_id=? AND session_id=? AND workspace=? AND version=? AND owner_epoch=?
                                AND loop_id IS ? AND mode IS ? AND policy_json=?
                                AND (lease_until IS NULL OR lease_until<=?)""",
                            (now + _LEASE_SECONDS, review_id, self._session_id, self._workspace,
                             state["version"], state["owner_epoch"], state.get("loop_id"),
                             state.get("mode"), _json(state.get("policy", {})), now))
                if claimed.rowcount != 1:
                    raise ValueError("stale or unavailable review lease")
            state["owner_epoch"] += 1
            owner = (review_id, state["owner_epoch"], os.getpid())
            self._owner = owner
            try:
                yield state
            finally:
                self._owner = None
                if os.getpid() == owner[2]:
                    with self._write() as con:
                        con.execute("""UPDATE review_runs SET lease_until=NULL
                                    WHERE review_id=? AND owner_epoch=?""", owner[:2])
        finally:
            lock.release()

    def save_checkpoint(self, state: dict) -> None:
        owner = (state.get("review_id"), state.get("owner_epoch"), os.getpid())
        if self._owner != owner or not isinstance(state.get("version"), int):
            raise ValueError("inactive review lease")
        version = state["version"] + 1
        with self._write() as con:
            now = time.time()
            saved = con.execute("""UPDATE review_runs SET
                        phase=?, status=?, reason=?, base_json=?, state_json=?, version=?, lease_until=?
                        WHERE review_id=? AND session_id=? AND workspace=? AND version=? AND owner_epoch=?
                            AND lease_until>? AND loop_id IS ? AND mode IS ? AND policy_json=?""",
                        (state.get("phase"), state.get("status"), state.get("reason"),
                         _json(state.get("base", {})), _json(dict(state, version=version)), version,
                         now + _LEASE_SECONDS, state["review_id"], self._session_id, self._workspace,
                         state["version"], state["owner_epoch"], now, state.get("loop_id"),
                         state.get("mode"), _json(state.get("policy", {}))))
            if saved.rowcount != 1:
                raise ValueError("stale review checkpoint or lost lease")
            _save_evidence(con, state, version)
        state["version"] = version
