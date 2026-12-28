"""SQLite journal. All writes participate in Storage's outer transaction."""
import json
import re
from datetime import datetime, timezone
from hashlib import sha256

from filelock import FileLock

from app.util.redact import redact


_DDL = (
    """CREATE TABLE IF NOT EXISTS collaboration_runs (
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        root_run_id TEXT NOT NULL, epoch INTEGER NOT NULL CHECK(epoch > 0),
        last_seq INTEGER NOT NULL DEFAULT 0, plan_revision INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(session_id, root_run_id))""",
    """CREATE TABLE IF NOT EXISTS collaboration_events (
        session_id TEXT NOT NULL, root_run_id TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq > 0),
        epoch INTEGER NOT NULL, event_id TEXT NOT NULL, message_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL, task_id TEXT, kind TEXT NOT NULL, payload_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL, PRIMARY KEY(session_id, root_run_id, seq),
        UNIQUE(session_id, root_run_id, event_id), FOREIGN KEY(session_id, root_run_id)
        REFERENCES collaboration_runs(session_id, root_run_id) ON DELETE CASCADE)""",
    """CREATE INDEX IF NOT EXISTS idx_collaboration_message
       ON collaboration_events(session_id, root_run_id, message_id, seq)""",
    """CREATE TABLE IF NOT EXISTS collaboration_findings (
        session_id TEXT NOT NULL, root_run_id TEXT NOT NULL, finding_id TEXT NOT NULL,
        published_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL,
        PRIMARY KEY(session_id, root_run_id, finding_id), FOREIGN KEY(session_id, root_run_id)
        REFERENCES collaboration_runs(session_id, root_run_id) ON DELETE CASCADE)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_collaboration_patch
       ON collaboration_events(session_id,root_run_id,message_id) WHERE kind='plan.patched'""",
)

GROUP_KINDS = {"peer.accepted", "peer.consumed", "peer.undeliverable", "finding.published",
               "finding.invalidated", "finding.withdrawn", "plan.proposed", "plan.patched",
               "plan.rejected", "plan.revised", "plan.superseded"}


_SENSITIVE = re.compile(
    r"(?:approval[_ -]?token|access[_ -]?token|password|private[_ -]?key|authorization|"
    r"api[_ -]?key|secret|<think>|<reasoning>|tool_output|private_reasoning)", re.I)


def _encode(payload, group=False):
    clean = {"schema_version": 1}
    for key, value in payload.items():
        if group and key in {"affected", "evidence"} and isinstance(value, list) and len(value) <= 64:
            if key == "affected":
                if not all(isinstance(v, str) and len(v) <= 256 for v in value):
                    raise ValueError("invalid task reference")
            else:
                for ref in value:
                    if (not isinstance(ref, dict) or set(ref) - {"path", "lines", "symbol", "fingerprint"}
                            or any(not isinstance(v, str) or len(v) > 512 for k, v in ref.items() if k != "lines")
                            or not all(type(n) is int for n in ref.get("lines", []))):
                        raise ValueError("invalid evidence reference")
            clean[key] = value
        elif group and key in {"base_revision", "revision"} and type(value) is int and value >= 0:
            clean[key] = value
        elif isinstance(value, str) and (key in {"question", "answer", "reason", "status", "previous_attempt_id"}
                or group and key in {"text", "peer_ref", "recipient_id", "reply_to", "message_kind", "topic",
                                     "summary_text", "workspace_id", "proposal_id", "digest", "change", "source"}):
            text = "[敏感内容已省略]" if _SENSITIVE.search(value) else redact(value)
            clean[key] = text[:300]
            if len(text) > 300 or text != value:
                clean["summary"] = True
        elif key == "summary" and type(value) is bool:
            clean[key] = value or clean.get(key, False)
        elif key in {"parent_revision", "child_revision", "reserved_rounds", "input_tokens",
                     "output_tokens", "schema_version"} and type(value) is int and value >= 0:
            clean[key] = value
        else:
            raise ValueError("unsupported collaboration payload field")
    if clean["schema_version"] != 1:
        raise ValueError("unsupported collaboration schema")
    return json.dumps(clean, ensure_ascii=False, sort_keys=True)


class CollaborationStore:
    def _init_collaboration(self):
        with self._tx() as con:
            con.execute("BEGIN")
            for statement in _DDL:
                con.execute(statement)

    def collaboration_lock(self, session_id):
        key = sha256(session_id.encode()).hexdigest()
        return FileLock(f"{self._path.resolve()}.{key}.lock", thread_local=False)

    def start_collaboration_run(self, session_id, root_run_id, *, lease=None):
        if lease is None:
            lock = self.collaboration_lock(session_id)
            with lock.acquire(timeout=0):
                return self.start_collaboration_run(session_id, root_run_id, lease=lock)
        if not lease.is_locked or lease.lock_file != self.collaboration_lock(session_id).lock_file:
            raise ValueError("inactive collaboration lease")
        with self._tx() as con:
            con.execute("""INSERT INTO collaboration_runs(session_id, root_run_id, epoch)
                        SELECT ?, ?, 1 WHERE EXISTS(SELECT 1 FROM sessions WHERE id=?)
                        ON CONFLICT(session_id, root_run_id) DO UPDATE SET epoch=epoch+1""",
                        (session_id, root_run_id, session_id))
            return self.collaboration_head(session_id, root_run_id)["epoch"]

    def collaboration_head(self, session_id, root_run_id):
        with self._runtime_lock:
            row = self._con.execute("SELECT * FROM collaboration_runs WHERE session_id=? AND root_run_id=?",
                                    (session_id, root_run_id)).fetchone()
            if row is None:
                raise ValueError("missing collaboration run")
            return dict(row)

    def list_collaboration_runs(self, session_id):
        with self._runtime_lock:
            return [dict(row) for row in self._con.execute(
                "SELECT * FROM collaboration_runs WHERE session_id=? ORDER BY rowid", (session_id,))]

    def rebuild_findings(self, session_id, root):
        with self._tx() as con:
            con.execute("DELETE FROM collaboration_findings WHERE session_id=? AND root_run_id=?", (session_id, root))
            con.execute("""INSERT INTO collaboration_findings
                SELECT session_id,root_run_id,message_id,min(seq),max(seq) FROM collaboration_events
                WHERE session_id=? AND root_run_id=? AND kind LIKE 'finding.%'
                GROUP BY session_id,root_run_id,message_id HAVING sum(kind='finding.published')=1""", (session_id, root))

    def _append_event(self, con, session_id, event):
        root, epoch = event["root_run_id"], event["epoch"]
        if event["kind"] not in GROUP_KINDS | {"question.accepted", "decision.started", "decision.escalated", "reply.prepared", "blocked",
                                "reply.consumed", "reply.invalidated", "attempt.resumed"}:
            raise ValueError("unsupported collaboration transition")
        identity = (session_id, root, event["event_id"])
        body = (epoch, event["message_id"], event["attempt_id"], event.get("task_id"),
                event["kind"], _encode(event["payload"], event["kind"] in GROUP_KINDS))
        existing = con.execute("""SELECT seq, epoch, message_id, attempt_id, task_id, kind, payload_json
            FROM collaboration_events WHERE session_id=? AND root_run_id=? AND event_id=?""", identity).fetchone()
        head = self.collaboration_head(session_id, root)
        if head["epoch"] != epoch:
            raise ValueError("stale collaboration epoch")
        if existing:
            if existing[1:] != body:
                raise ValueError("conflicting collaboration event")
            return existing[0], False
        seq = head["last_seq"] + 1
        revision = head["plan_revision"]
        changed = event["kind"] in {"plan.patched", "plan.revised"}
        if changed and (event["payload"]["base_revision"] != revision or event["payload"]["revision"] != revision + 1):
            raise ValueError("stale plan revision")
        updated = con.execute("""UPDATE collaboration_runs SET last_seq=?, plan_revision=?
            WHERE session_id=? AND root_run_id=? AND epoch=? AND last_seq=? AND plan_revision=?""",
            (seq, revision + int(changed), session_id, root, epoch, seq - 1, revision))
        if updated.rowcount != 1:
            raise ValueError("concurrent collaboration writer")
        con.execute("""INSERT INTO collaboration_events(session_id, root_run_id, event_id, epoch,
            message_id, attempt_id, task_id, kind, payload_json, seq, created_at_utc)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (*identity, *body, seq, datetime.now(timezone.utc).isoformat()))
        if event["kind"].startswith("finding."):
            con.execute("""INSERT INTO collaboration_findings VALUES(?,?,?,?,?)
                ON CONFLICT(session_id,root_run_id,finding_id) DO UPDATE SET last_seq=excluded.last_seq""",
                (session_id, root, event["message_id"], seq, seq))
        return seq, True

    def load_collaboration_events(self, session_id, root_run_id, after_seq=0, limit=100):
        if after_seq < 0 or not 1 <= limit <= 1000:
            raise ValueError("invalid collaboration page")
        with self._runtime_lock:
            rows = self._con.execute("""SELECT * FROM collaboration_events WHERE session_id=?
                AND root_run_id=? AND seq>? ORDER BY seq LIMIT ?""", (session_id, root_run_id, after_seq, limit))
            page = []
            for row in rows:
                event = dict(row)
                event["payload"] = json.loads(event.pop("payload_json"))
                page.append(event)
            return page
