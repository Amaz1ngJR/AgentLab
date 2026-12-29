"""SQLite 存储层 —— 会话、消息、记忆、工具执行审计的持久化。

设计原则（technical_architecture.md §10.3）：
- 标准库 sqlite3，无 ORM 依赖。
- 默认数据库路径 data/agentlab.db，不存在时自动创建。
- 所有写入都经 redact() 脱敏（密钥不进库）。
- 消息和工具输出体积可大，默认只存摘要；完整内容可选存。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.storage.loop_store import init_loop_tables
from app.storage.collaboration_store import CollaborationStore
from app.storage.run_tree_store import DDL as TREE_DDL, RunTreeStore
from app.protocol.envelopes import EventEnvelope
from app.protocol.items import TurnItem
from app.protocol.models import TurnRecord
from app.config.paths import PROJECT_ROOT
from app.util.redact import redact, redact_value

DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "agentlab.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_profiles (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    model_profile TEXT NOT NULL,
    memory_policy TEXT NOT NULL DEFAULT 'none',
    config_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    agent_id    TEXT NOT NULL DEFAULT 'default',
    title       TEXT NOT NULL DEFAULT '',
    model_profile TEXT NOT NULL,
    model_provider TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    archived    INTEGER NOT NULL DEFAULT 0,
    workspace   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS memories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope       TEXT NOT NULL,
    agent_id    TEXT,
    session_id  TEXT,
    workspace   TEXT,
    content     TEXT NOT NULL,
    confidence  REAL NOT NULL DEFAULT 1.0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_executions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    tool_name   TEXT NOT NULL,
    risk        TEXT NOT NULL DEFAULT '',
    target_type TEXT NOT NULL DEFAULT '',
    scope       TEXT NOT NULL DEFAULT '',
    origin      TEXT NOT NULL DEFAULT '',
    host        TEXT,
    approval_action TEXT NOT NULL DEFAULT '',
    outcome     TEXT NOT NULL DEFAULT 'completed',
    requires_observation INTEGER NOT NULL DEFAULT 0,
    args_summary TEXT NOT NULL DEFAULT '',
    result_summary TEXT NOT NULL DEFAULT '',
    is_error    INTEGER NOT NULL DEFAULT 0,
    elapsed_seconds REAL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    goal        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT '',
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    content      TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending',
    dependencies TEXT NOT NULL DEFAULT '[]',
    evidence     TEXT NOT NULL DEFAULT '',
    error        TEXT NOT NULL DEFAULT '',
    history      TEXT NOT NULL DEFAULT '[]',
    position     INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS context_summaries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL,
    summary_json  TEXT NOT NULL DEFAULT '{}',
    range_start   INTEGER NOT NULL DEFAULT 0,
    range_end     INTEGER NOT NULL DEFAULT 0,
    source_run_ids TEXT NOT NULL DEFAULT '[]',
    token_before  INTEGER NOT NULL DEFAULT 0,
    token_after   INTEGER NOT NULL DEFAULT 0,
    compression_model_profile TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_snapshots (
    session_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS turn_recoveries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL,
    scope         TEXT NOT NULL DEFAULT '',
    task_text     TEXT NOT NULL DEFAULT '',
    completed_steps TEXT NOT NULL DEFAULT '[]',
    remaining_steps TEXT NOT NULL DEFAULT '[]',
    task_plan TEXT,
    workspace_fingerprint TEXT NOT NULL DEFAULT '{}',
    pause_reason  TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'suspended',
    created_at    TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS turn_context_plans (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL,
    scope         TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    source_items  INTEGER NOT NULL DEFAULT 0,
    planned_items INTEGER NOT NULL DEFAULT 0,
    estimated_input_tokens INTEGER NOT NULL DEFAULT 0,
    projection    TEXT NOT NULL DEFAULT 'none',
    prefix_hash   TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS runtime_turns (
    turn_id       TEXT PRIMARY KEY,
    thread_id     TEXT NOT NULL,
    status        TEXT NOT NULL,
    input_text    TEXT NOT NULL DEFAULT '',
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    failure_code  TEXT,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    usage_details_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (thread_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS runtime_items (
    item_id       TEXT PRIMARY KEY,
    thread_id     TEXT NOT NULL,
    turn_id       TEXT NOT NULL,
    sequence      INTEGER NOT NULL,
    kind          TEXT NOT NULL,
    status        TEXT NOT NULL,
    payload_json  TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    FOREIGN KEY (thread_id) REFERENCES sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (turn_id) REFERENCES runtime_turns(turn_id) ON DELETE CASCADE,
    UNIQUE(thread_id, sequence)
);

CREATE TABLE IF NOT EXISTS runtime_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    schema_version INTEGER NOT NULL,
    sequence      INTEGER NOT NULL,
    thread_id     TEXT NOT NULL,
    turn_id       TEXT,
    item_id       TEXT,
    kind          TEXT NOT NULL,
    timestamp     TEXT NOT NULL,
    payload_json  TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (thread_id) REFERENCES sessions(id) ON DELETE CASCADE,
    UNIQUE(thread_id, sequence)
);

CREATE TABLE IF NOT EXISTS runtime_sequences (
    thread_id     TEXT PRIMARY KEY,
    next_sequence INTEGER NOT NULL,
    FOREIGN KEY (thread_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_runtime_turns_thread ON runtime_turns(thread_id, started_at);
CREATE INDEX IF NOT EXISTS idx_runtime_items_turn ON runtime_items(turn_id, sequence);
CREATE INDEX IF NOT EXISTS idx_runtime_events_thread_seq ON runtime_events(thread_id, sequence);
CREATE INDEX IF NOT EXISTS idx_model_requests_time ON runtime_events(timestamp,thread_id)
    WHERE kind='model.request.finished';
CREATE INDEX IF NOT EXISTS idx_turn_recoveries_session ON turn_recoveries(session_id, id);
CREATE INDEX IF NOT EXISTS idx_turn_context_plans_session ON turn_context_plans(session_id, id);
CREATE INDEX IF NOT EXISTS idx_memories_workspace_agent
    ON memories(workspace, agent_id, scope, updated_at);
"""

_TOOL_EXECUTION_MIGRATIONS = {
    "risk": "TEXT NOT NULL DEFAULT ''",
    "target_type": "TEXT NOT NULL DEFAULT ''",
    "scope": "TEXT NOT NULL DEFAULT ''",
    "origin": "TEXT NOT NULL DEFAULT ''",
    "host": "TEXT",
    "approval_action": "TEXT NOT NULL DEFAULT ''",
    "outcome": "TEXT NOT NULL DEFAULT 'completed'",
    "requires_observation": "INTEGER NOT NULL DEFAULT 0",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_workspace_id(workspace: Optional[str]) -> str:
    """把 workspace 路径规范化成稳定隔离键；缺失时拒绝访问记忆。"""
    if workspace is None or not str(workspace).strip():
        raise ValueError("workspace_id is required for memory access")
    return str(Path(workspace).expanduser().resolve())


def _truncate(text: str, max_len: int = 500) -> str:
    return text[:max_len] + "…" if len(text) > max_len else text


def _sanitize_message_for_storage(message: dict[str, Any]) -> dict[str, Any]:
    """禁止把内联 base64/data URL 写入 SQLite，避免数据库无限膨胀。"""
    def sanitize(value: Any) -> Any:
        if isinstance(value, dict):
            if value.get("type") == "base64" and "data" in value:
                return {
                    "type": "omitted",
                    "media_type": value.get("media_type", "image"),
                    "reason": "inline image data is not persisted",
                }
            return {key: sanitize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [sanitize(item) for item in value]
        if isinstance(value, str) and value.startswith("data:image/"):
            return "[inline image omitted from persistence]"
        return value
    return sanitize(message)


def _safe_message_for_storage(message: dict[str, Any]) -> dict[str, Any]:
    safe = _sanitize_message_for_storage(redact_value(message))
    if message.get("type") in {"reasoning", "compaction"} and isinstance(message.get("encrypted_content"), str):
        # Provider ciphertext must be replayed byte-for-byte; it is not display text.
        safe["encrypted_content"] = message["encrypted_content"]
    return safe


class Storage(CollaborationStore, RunTreeStore):
    """SQLite 存储接口。每次操作自动提交。"""

    def __init__(self, db_path: Optional[Path] = None):
        self._path = db_path or DEFAULT_DB_PATH
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(str(self._path), check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._runtime_lock = threading.RLock()
        self._tx_depth = 0
        self._con.executescript(_SCHEMA)
        self._migrate_tool_executions()
        self._migrate_sessions()
        columns = {row["name"] for row in self._con.execute("PRAGMA table_info(tasks)")}
        if "execution_metadata" not in columns:
            self._con.execute("ALTER TABLE tasks ADD COLUMN execution_metadata TEXT NOT NULL DEFAULT '{}'")
        columns = {row["name"] for row in self._con.execute("PRAGMA table_info(runtime_turns)")}
        if "usage_details_json" not in columns:
            self._con.execute("ALTER TABLE runtime_turns ADD COLUMN usage_details_json TEXT NOT NULL DEFAULT '{}'")
        columns = {row["name"] for row in self._con.execute("PRAGMA table_info(turn_recoveries)")}
        if "task_plan" not in columns:
            self._con.execute("ALTER TABLE turn_recoveries ADD COLUMN task_plan TEXT")
        self._con.execute("""CREATE TABLE IF NOT EXISTS child_runs (
            session_id TEXT NOT NULL, child_run_id TEXT NOT NULL, record TEXT NOT NULL,
            PRIMARY KEY(session_id, child_run_id),
            FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
        )""")
        self._con.execute("""CREATE TABLE IF NOT EXISTS rejected_reasoning (
            session_id TEXT NOT NULL, route TEXT NOT NULL, item_id TEXT NOT NULL,
            PRIMARY KEY(session_id, route, item_id),
            FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
        )""")
        self._con.execute("""CREATE TABLE IF NOT EXISTS context_compaction_sources (
            summary_id INTEGER PRIMARY KEY, messages_json TEXT NOT NULL,
            FOREIGN KEY(summary_id) REFERENCES context_summaries(id) ON DELETE CASCADE
        )""")
        self._con.commit()
        # Loop Engineering 相关表(goal_specs/loop_runs/loop_iterations/
        # verification_results/worktrees/subagent_runs)。与上面的核心表共用同一连接,
        # 放在单独模块里建,避免主 _SCHEMA 越来越长。无 loop 功能时这些表只是空着。
        init_loop_tables(self._con)
        self._init_collaboration()
        with self._tx() as con:
            con.execute("BEGIN")
            for statement in TREE_DDL:
                con.execute(statement)

    @property
    def conn(self) -> sqlite3.Connection:
        """暴露底层连接,供 loop_store 等模块复用同一个 SQLite 连接。"""
        return self._con

    def close(self) -> None:
        self._con.close()

    def _migrate_tool_executions(self) -> None:
        """为已有数据库补 ToolDescriptor 审计列。"""
        existing = {
            row["name"]
            for row in self._con.execute("PRAGMA table_info(tool_executions)").fetchall()
        }
        for name, declaration in _TOOL_EXECUTION_MIGRATIONS.items():
            if name not in existing:
                self._con.execute(
                    f"ALTER TABLE tool_executions ADD COLUMN {name} {declaration}"
                )

    def _migrate_sessions(self) -> None:
        """补充 workspace 和实际模型来源，旧会话的模型来源保留为空。"""
        existing = {
            row["name"]
            for row in self._con.execute("PRAGMA table_info(sessions)").fetchall()
        }
        for name in ("workspace", "model_provider"):
            if name not in existing:
                self._con.execute(f"ALTER TABLE sessions ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def _tx(self):
        with self._runtime_lock:
            outermost = self._tx_depth == 0
            self._tx_depth += 1
            try:
                yield self._con
                if outermost:
                    self._con.commit()
            except BaseException:
                if outermost:
                    self._con.rollback()
                raise
            finally:
                self._tx_depth -= 1

    # ── sessions ─────────────────────────────────────────────────────────────

    def create_session(self, session_id: str, agent_id: str,
                       model_profile: str, title: str = "",
                       workspace: str = "", *, model_provider: str = "") -> None:
        now = _now()
        # workspace 统一规范化,保证写入与 list_sessions 过滤用同一把钥匙。
        ws = str(Path(workspace).expanduser().resolve()) if workspace else ""
        with self._tx() as con:
            con.execute(
                "INSERT OR REPLACE INTO sessions"
                " (id,agent_id,title,model_profile,model_provider,created_at,updated_at,archived,workspace)"
                " VALUES (?,?,?,?,?,?,?,0,?)",
                (session_id, agent_id, title, model_profile, model_provider, now, now, ws),
            )

    def update_session_title(self, session_id: str, title: str) -> None:
        with self._tx() as con:
            con.execute(
                "UPDATE sessions SET title=?, updated_at=? WHERE id=?",
                (title, _now(), session_id),
            )

    def touch_session(self, session_id: str) -> None:
        """更新 session 的 updated_at 为当前时间(标记"最后活跃")。

        每次保存消息后调用,让 resume_or_new 的"最近"= 最后对话时间,而不是
        创建/重命名时间,避免每次启动恢复到一个从未对话过的空壳 session。
        """
        with self._tx() as con:
            con.execute(
                "UPDATE sessions SET updated_at=? WHERE id=?",
                (_now(), session_id),
            )

    def archive_session(self, session_id: str) -> None:
        with self._tx() as con:
            con.execute(
                "UPDATE sessions SET archived=1, updated_at=? WHERE id=?",
                (_now(), session_id),
            )

    def delete_session(self, session_id: str) -> None:
        """硬删除:把 session 及其消息、工具执行审计一并从库里抹掉,不可恢复。

        区别于 archive_session(只置 archived=1 软隐藏)。memories 不动 ——
        长期记忆按设计跨 session 留存,不随单个 session 删除。
        """
        from app.storage.review_store import delete_session_reviews
        with self._tx() as con:
            delete_session_reviews(con, session_id)
            con.execute("DELETE FROM runtime_events WHERE thread_id=?", (session_id,))
            con.execute("DELETE FROM collaboration_findings WHERE session_id=?", (session_id,))
            for table in ("run_tree_nodes", "budget_leases", "budget_entries", "run_tree_heads"):
                con.execute(f"DELETE FROM {table} WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM collaboration_events WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM collaboration_runs WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM child_runs WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM runtime_items WHERE thread_id=?", (session_id,))
            con.execute("DELETE FROM runtime_turns WHERE thread_id=?", (session_id,))
            con.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM tool_executions WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM tasks WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM runs WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM context_compaction_sources WHERE summary_id IN "
                        "(SELECT id FROM context_summaries WHERE session_id=?)", (session_id,))
            con.execute("DELETE FROM context_summaries WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM rejected_reasoning WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM task_snapshots WHERE session_id=?", (session_id,))
            con.execute("DELETE FROM sessions WHERE id=?", (session_id,))

    def save_task_snapshot(self, session_id: str, snapshot: dict) -> None:
        with self._tx() as con:
            if not snapshot:
                con.execute("DELETE FROM task_snapshots WHERE session_id=?", (session_id,))
                return
            con.execute("INSERT OR REPLACE INTO task_snapshots(session_id,payload) VALUES (?,?)",
                        (session_id, json.dumps(redact_value(snapshot), ensure_ascii=False)))

    def load_task_snapshot(self, session_id: str) -> dict:
        with self._runtime_lock:
            row = self._con.execute("SELECT payload FROM task_snapshots WHERE session_id=?", (session_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def load_rejected_reasoning(self, session_id: str, route: str) -> set[str]:
        with self._runtime_lock:
            return {row[0] for row in self._con.execute(
                "SELECT item_id FROM rejected_reasoning WHERE session_id=? AND route=?", (session_id, route),
            )}

    def save_rejected_reasoning(self, session_id: str, route: str, item_ids: set[str]) -> None:
        with self._tx() as con:
            con.executemany("INSERT OR IGNORE INTO rejected_reasoning VALUES (?, ?, ?)",
                            ((session_id, route, item_id) for item_id in item_ids))

    def list_sessions(self, include_archived: bool = False,
                      workspace: Optional[str] = None) -> list[dict]:
        q = "SELECT * FROM sessions"
        clauses = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("archived=0")
        if workspace is not None:
            clauses.append("workspace=?")
            params.append(str(Path(workspace).expanduser().resolve()))
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY updated_at DESC"
        rows = self._con.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def find_latest_session(self, workspace: str) -> Optional[dict]:
        """返回指定 workspace 下最近活跃的 session(用于启动时恢复)。"""
        rows = self.list_sessions(workspace=workspace)
        return rows[0] if rows else None

    def get_session(self, session_id: str) -> Optional[dict]:
        row = self._con.execute(
            "SELECT * FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    # ── messages ─────────────────────────────────────────────────────────────

    def save_messages(self, session_id: str,
                      messages: list[dict[str, Any]], *,
                      model_route: tuple[str, str] | None = None) -> None:
        """保存完整消息历史（覆盖）；图片只允许保存受控 file 引用。"""
        with self._tx() as con:
            if model_route is not None:
                con.execute(
                    "UPDATE sessions SET model_profile=?, model_provider=? WHERE id=?",
                    (*model_route, session_id),
                )
            con.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
            now = _now()
            for m in messages:
                # 先逐字段脱敏再序列化。对已经 JSON 转义的整串做正则替换会
                # 吞掉 \" 等转义边界，造成下次恢复时 json.loads 失败。
                safe_message = _safe_message_for_storage(m)
                content = json.dumps(safe_message, ensure_ascii=False)
                con.execute(
                    "INSERT INTO messages(session_id,role,content,created_at) VALUES(?,?,?,?)",
                    (session_id, m.get("role", ""), content, now),
                )

    def load_messages(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._con.execute(
            "SELECT content FROM messages WHERE session_id=? ORDER BY id",
            (session_id,),
        ).fetchall()
        result = []
        for r in rows:
            try:
                result.append(json.loads(r["content"]))
            except (json.JSONDecodeError, TypeError):
                # 旧版本可能在 json.dumps 后对整串做脱敏，导致个别工具输出的
                # JSON 转义被破坏。跳过坏行；provider adapter 会给由此悬空的
                # 工具调用补合成结果，让旧会话仍可继续。
                continue
        return result

    def count_messages(self, session_id: str) -> int:
        """返回某 session 的消息条数。供 resume_or_new 跳过空会话。"""
        row = self._con.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE session_id=?",
            (session_id,),
        ).fetchone()
        return int(row["c"]) if row else 0

    # ── turn recoveries ──────────────────────────────────────────────────────

    def save_turn_recovery(self, record: dict[str, Any]) -> int:
        """保存隔离轮暂停时的恢复记录；返回自增 id。"""
        with self._tx() as con:
            cur = con.execute(
                "INSERT INTO turn_recoveries"
                " (session_id,scope,task_text,completed_steps,remaining_steps,task_plan,"
                "  workspace_fingerprint,pause_reason,status,created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    record.get("session_id", ""),
                    record.get("scope", ""),
                    redact(str(record.get("task_text", ""))),
                    json.dumps(record.get("completed_steps", []), ensure_ascii=False),
                    json.dumps(record.get("remaining_steps", []), ensure_ascii=False),
                    (json.dumps(record["task_plan"], ensure_ascii=False)
                     if record.get("task_plan") is not None else None),
                    json.dumps(record.get("workspace_fingerprint", {})),
                    record.get("pause_reason", ""),
                    record.get("status", "suspended"),
                    _now(),
                ),
            )
            return int(cur.lastrowid)

    def load_turn_recoveries(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._con.execute(
            "SELECT * FROM turn_recoveries WHERE session_id=? ORDER BY id",
            (session_id,),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["recovery_id"] = item.pop("id")
            for key, empty in (("completed_steps", []), ("remaining_steps", []), ("task_plan", None),
                               ("workspace_fingerprint", {})):
                try:
                    raw = item.get(key)
                    item[key] = json.loads(raw) if raw is not None else empty
                    if empty is None and not isinstance(item[key], list):
                        item[key] = None
                except (json.JSONDecodeError, TypeError):
                    item[key] = empty
            result.append(item)
        return result

    def mark_turn_recovery(self, recovery_id: int, status: str) -> None:
        with self._tx() as con:
            con.execute("UPDATE turn_recoveries SET status=? WHERE id=?", (status, recovery_id))

    def checkpoint_turn_recovery(self, recovery_id: int, checkpoint: dict[str, Any]) -> None:
        with self._tx() as con:
            cur = con.execute(
                "UPDATE turn_recoveries SET completed_steps=?, workspace_fingerprint=?, "
                "remaining_steps=COALESCE(?, remaining_steps), task_plan=COALESCE(?, task_plan) "
                "WHERE id=? AND status='suspended'",
                (
                    json.dumps(checkpoint["completed_steps"], ensure_ascii=False),
                    json.dumps(checkpoint["workspace_fingerprint"]),
                    (json.dumps(checkpoint["remaining_steps"], ensure_ascii=False)
                     if "remaining_steps" in checkpoint else None),
                    (json.dumps(checkpoint["task_plan"], ensure_ascii=False)
                     if checkpoint.get("task_plan") is not None else None),
                    recovery_id,
                ),
            )
            if cur.rowcount != 1:
                raise RuntimeError("turn recovery is no longer suspended")

    # ── turn context plans(发送前的本地计划审计)──────────────────────────────

    def save_turn_context_plan(self, record: dict[str, Any]) -> int:
        """保存一次出站请求的本地 context_plan；返回自增 id。"""
        with self._tx() as con:
            cur = con.execute(
                "INSERT INTO turn_context_plans"
                " (session_id,scope,reason,source_items,planned_items,"
                "  estimated_input_tokens,projection,prefix_hash,created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    record.get("session_id", ""),
                    record.get("scope", ""),
                    record.get("reason", ""),
                    int(record.get("source_items", 0) or 0),
                    int(record.get("planned_items", 0) or 0),
                    int(record.get("estimated_input_tokens", 0) or 0),
                    record.get("projection", "none"),
                    record.get("prefix_hash", ""),
                    _now(),
                ),
            )
            return int(cur.lastrowid)

    def load_turn_context_plans(
        self, session_id: str, limit: int = 50,
    ) -> list[dict[str, Any]]:
        rows = self._con.execute(
            "SELECT * FROM turn_context_plans WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["plan_id"] = item.pop("id")
            result.append(item)
        result.reverse()
        return result

    # ── memories ─────────────────────────────────────────────────────────────

    def write_memory(self, content: str, scope: str = "session",
                     agent_id: Optional[str] = None,
                     session_id: Optional[str] = None,
                     workspace: Optional[str] = None,
                     confidence: float = 1.0) -> int:
        workspace_id = _normalize_workspace_id(workspace)
        now = _now()
        with self._tx() as con:
            cur = con.execute(
                """INSERT INTO memories(scope,agent_id,session_id,workspace,
                   content,confidence,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (scope, agent_id, session_id, workspace_id,
                 redact(content), confidence, now, now),
            )
            return cur.lastrowid

    def upsert_session_memory(self, content: str, agent_id: str,
                              session_id: str, workspace: str,
                              confidence: float = 1.0) -> int:
        """按 session + workspace 更新摘要，避免生命周期事件重复插入。"""
        workspace_id = _normalize_workspace_id(workspace)
        now = _now()
        safe_content = redact(content)
        with self._tx() as con:
            row = con.execute(
                """SELECT id FROM memories
                   WHERE scope='session' AND agent_id=? AND session_id=? AND workspace=?
                   ORDER BY id DESC LIMIT 1""",
                (agent_id, session_id, workspace_id),
            ).fetchone()
            if row:
                con.execute(
                    """UPDATE memories SET content=?, confidence=?, updated_at=?
                       WHERE id=? AND workspace=?""",
                    (safe_content, confidence, now, row["id"], workspace_id),
                )
                return int(row["id"])
            cur = con.execute(
                """INSERT INTO memories(scope,agent_id,session_id,workspace,
                   content,confidence,created_at,updated_at)
                   VALUES('session',?,?,?,?,?,?,?)""",
                (agent_id, session_id, workspace_id,
                 safe_content, confidence, now, now),
            )
            return cur.lastrowid

    def get_memory(self, memory_id: int, workspace: Optional[str] = None) -> Optional[dict]:
        """读取单条记忆；workspace 缺失或不匹配时视为不存在。"""
        if not workspace:
            return None
        workspace_id = _normalize_workspace_id(workspace)
        row = self._con.execute(
            "SELECT * FROM memories WHERE id=? AND workspace=?",
            (memory_id, workspace_id),
        ).fetchone()
        return dict(row) if row else None

    def update_memory(self, memory_id: int, content: str,
                      workspace: Optional[str] = None,
                      confidence: Optional[float] = None) -> bool:
        """更新当前 workspace 的记忆，禁止通过 ID 跨 workspace 修改。"""
        if not workspace:
            return False
        workspace_id = _normalize_workspace_id(workspace)
        with self._tx() as con:
            if confidence is None:
                cur = con.execute(
                    """UPDATE memories SET content=?, updated_at=?
                       WHERE id=? AND workspace=?""",
                    (redact(content), _now(), memory_id, workspace_id),
                )
            else:
                cur = con.execute(
                    """UPDATE memories SET content=?, confidence=?, updated_at=?
                       WHERE id=? AND workspace=?""",
                    (redact(content), confidence, _now(), memory_id, workspace_id),
                )
            return cur.rowcount == 1

    def delete_memory(self, memory_id: int, workspace: Optional[str] = None) -> bool:
        """删除当前 workspace 的记忆，禁止通过 ID 跨 workspace 删除。"""
        if not workspace:
            return False
        workspace_id = _normalize_workspace_id(workspace)
        with self._tx() as con:
            cur = con.execute(
                "DELETE FROM memories WHERE id=? AND workspace=?",
                (memory_id, workspace_id),
            )
            return cur.rowcount == 1

    def search_memories(self, query: str, agent_id: Optional[str] = None,
                        scope: Optional[str] = None,
                        limit: int = 10,
                        workspace: Optional[str] = None) -> list[dict]:
        """按内容、Agent、scope 和 workspace 检索记忆。

        workspace 必须由调用方显式传入；缺失时不返回任何记忆，避免跨项目泄漏。
        """
        if not workspace:
            return []
        workspace_id = _normalize_workspace_id(workspace)
        conds = ["content LIKE ?", "workspace=?"]
        params: list[Any] = [f"%{query}%", workspace_id]
        if agent_id:
            conds.append("agent_id=?")
            params.append(agent_id)
        if scope:
            conds.append("scope=?")
            params.append(scope)
        params.append(limit)
        rows = self._con.execute(
            f"SELECT * FROM memories WHERE {' AND '.join(conds)} "
            f"ORDER BY confidence DESC, updated_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_memories(self, agent_id: Optional[str] = None,
                            limit: int = 20,
                            workspace: Optional[str] = None) -> list[dict]:
        """返回当前 workspace 的最近记忆；缺失 workspace 时安全返回空。"""
        if not workspace:
            return []
        workspace_id = _normalize_workspace_id(workspace)
        conds = ["workspace=?"]
        params: list[Any] = [workspace_id]
        if agent_id:
            conds.append("agent_id=?")
            params.append(agent_id)
        params.append(limit)
        rows = self._con.execute(
            f"SELECT * FROM memories WHERE {' AND '.join(conds)} "
            f"ORDER BY updated_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    # ── tool_executions ───────────────────────────────────────────────────────

    def log_tool_execution(self, session_id: str, tool_name: str,
                           args_summary: str, result_summary: str,
                           is_error: bool = False,
                           elapsed_seconds: Optional[float] = None, *,
                           risk: str = "",
                           target_type: str = "",
                           scope: str = "",
                           origin: str = "",
                           host: Optional[str] = None,
                           approval_action: str = "",
                           outcome: Optional[str] = None,
                           requires_observation: bool = False) -> None:
        final_outcome = outcome or ("error" if is_error else "completed")
        with self._tx() as con:
            con.execute(
                """INSERT INTO tool_executions
                   (session_id,tool_name,risk,target_type,scope,origin,host,
                    approval_action,outcome,requires_observation,args_summary,
                    result_summary,is_error,elapsed_seconds,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (session_id, tool_name, risk, target_type, scope, origin, host,
                 approval_action, final_outcome, int(requires_observation),
                 redact(_truncate(args_summary)),
                 redact(_truncate(result_summary)),
                 int(is_error), elapsed_seconds, _now()),
            )

    def list_tool_executions(self, session_id: str) -> list[dict]:
        """按执行顺序返回某会话的工具审计记录。"""
        rows = self._con.execute(
            "SELECT * FROM tool_executions WHERE session_id=? ORDER BY id",
            (session_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    # ── tasks(TaskStore 持久化,支持退出重启恢复任务状态)──────────────────────

    def save_tasks(self, session_id: str, snapshot: list[dict]) -> None:
        """覆盖保存某 session 的任务快照(先删再批量插)。

        snapshot 是 TaskStore.snapshot() 的输出(id/content/status/dependencies/
        evidence/error/history)。dependencies / history 以 JSON 文本存。position
        保留任务顺序,读回时按它排序。evidence/error 经 redact 脱敏。
        """
        with self._tx() as con:
            con.execute("DELETE FROM tasks WHERE session_id=?", (session_id,))
            now = _now()
            for pos, t in enumerate(snapshot or []):
                con.execute(
                    """INSERT INTO tasks
                       (session_id,task_id,content,status,dependencies,
                        evidence,error,history,position,updated_at,execution_metadata)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (session_id, str(t.get("id", "")), str(t.get("content", "")),
                     str(t.get("status", "pending")),
                     json.dumps(t.get("dependencies", []), ensure_ascii=False),
                     redact(str(t.get("evidence", ""))),
                     redact(str(t.get("error", ""))),
                     json.dumps(t.get("history", []), ensure_ascii=False),
                     pos, now, json.dumps(redact_value({
                         key: t[key] for key in ("execution", "retry_of", "recovered_by") if key in t
                     }), ensure_ascii=False)),
                )

    def load_tasks(self, session_id: str) -> list[dict]:
        """读回某 session 的任务快照(按 position 排序),格式同 TaskStore.snapshot()。"""
        rows = self._con.execute(
            "SELECT * FROM tasks WHERE session_id=? ORDER BY position", (session_id,)
        ).fetchall()
        out: list[dict] = []
        for r in rows:
            try:
                deps = json.loads(r["dependencies"])
            except (json.JSONDecodeError, TypeError):
                deps = []
            try:
                hist = json.loads(r["history"])
            except (json.JSONDecodeError, TypeError):
                hist = []
            try:
                metadata = json.loads(r["execution_metadata"])
                metadata = {key: metadata[key] for key in ("execution", "retry_of", "recovered_by") if key in metadata}
            except (json.JSONDecodeError, TypeError):
                metadata = {}
            out.append({
                **metadata,
                "id": r["task_id"], "content": r["content"], "status": r["status"],
                "dependencies": deps, "evidence": r["evidence"],
                "error": r["error"], "history": hist,
            })
        return out

    def save_delegation_checkpoint(self, session_id: str, *, messages: list[dict],
                                   tasks: list[dict], records: list[dict],
                                   model_route: tuple[str, str] | None = None,
                                   collaboration_event: dict | None = None, tree_entry=None) -> int | None:
        """Commit parent evidence, DAG/child associations and reservations together."""
        with self._tx() as con:
            seq = None
            if collaboration_event is not None:
                seq, inserted = self._append_event(con, session_id, collaboration_event)
                if not inserted:
                    return seq
            if tree_entry is not None:
                self._save_tree(con, session_id, tree_entry)
            self.save_messages(session_id, messages, model_route=model_route)
            self.save_tasks(session_id, tasks)
            self.save_child_runs(session_id, records)
            return seq

    def save_child_runs(self, session_id: str, records: list[dict]) -> None:
        with self._runtime_lock, self._tx() as con:
            for record in records:
                con.execute("INSERT OR REPLACE INTO child_runs VALUES (?,?,?)", (
                    session_id, record["child_run_id"],
                    json.dumps(redact_value(record), ensure_ascii=False),
                ))

    def load_child_runs(self, session_id: str) -> list[dict]:
        with self._runtime_lock:
            records = [json.loads(row[0]) for row in self._con.execute(
                "SELECT record FROM child_runs WHERE session_id=?", (session_id,),
            )]
        for record in records:
            if record["status"] in {"running", "cancelling", "queued", "waiting_approval", "waiting_parent"}:
                record["status"] = "interrupted"
                record["execution_status"] = "interrupted"
                record["error"] = "process restarted; explicit recovery required"
        return records

    # ── runs(每次编排 run 的目标 / 状态 / token 审计)───────────────────────────

    def log_run(self, session_id: str, goal: str, status: str,
                input_tokens: int = 0, output_tokens: int = 0) -> int:
        with self._tx() as con:
            cur = con.execute(
                """INSERT INTO runs
                   (session_id,goal,status,input_tokens,output_tokens,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (session_id, redact(_truncate(goal, 200)), status,
                 int(input_tokens), int(output_tokens), _now()),
            )
            return cur.lastrowid

    def list_runs(self, session_id: str, limit: int = 50) -> list[dict]:
        rows = self._con.execute(
            "SELECT * FROM runs WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── context_summaries(上下文压缩摘要审计,§7.3.3)────────────────────────────

    def save_context_summary(self, session_id: str, record: dict) -> int:
        """写入一条压缩摘要审计记录。

        record 是 ContextSummary.to_record() 的输出:summary_json / source_message_range
        / source_run_ids / token_count_before/after / compression_model_profile。
        summary_json 已是 JSON 文本(其字符串值在压缩阶段已脱敏),这里再兜底脱敏一次。
        压缩前的消息单独归档，供恢复和审计。
        """
        rng = record.get("source_message_range") or [0, 0]
        start = int(rng[0]) if len(rng) > 0 else 0
        end = int(rng[1]) if len(rng) > 1 else 0
        with self._tx() as con:
            cur = con.execute(
                """INSERT INTO context_summaries
                   (session_id,summary_json,range_start,range_end,source_run_ids,
                    token_before,token_after,compression_model_profile,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (session_id,
                 redact(str(record.get("summary_json", "{}"))),
                 start, end,
                 json.dumps(record.get("source_run_ids", []), ensure_ascii=False),
                 int(record.get("token_count_before", 0)),
                 int(record.get("token_count_after", 0)),
                 str(record.get("compression_model_profile", "")),
                 _now()),
            )
            summary_id = cur.lastrowid
            if record.get("source_messages"):
                source = [_safe_message_for_storage(m) for m in record["source_messages"]]
                con.execute("INSERT INTO context_compaction_sources VALUES (?, ?)",
                            (summary_id, json.dumps(source, ensure_ascii=False)))
            return summary_id

    def load_context_compaction_source(self, summary_id: int) -> list[dict]:
        with self._runtime_lock:
            row = self._con.execute("SELECT messages_json FROM context_compaction_sources WHERE summary_id=?",
                                    (summary_id,)).fetchone()
        return json.loads(row[0]) if row else []

    def save_image_cleanup(self, session_id: str, cleaned_messages: list[dict]) -> int:
        """Commit the cleaned live history and its archived sources together."""
        from app.attachments import strip_image_blocks

        removed = 0
        with self._tx() as con:
            self.save_messages(session_id, cleaned_messages)
            rows = con.execute(
                "SELECT c.summary_id, c.messages_json FROM context_compaction_sources c "
                "JOIN context_summaries s ON s.id=c.summary_id WHERE s.session_id=?", (session_id,),
            )
            for row in rows:
                messages, count = strip_image_blocks(json.loads(row["messages_json"]))
                if not count:
                    continue
                removed += count
                con.execute("UPDATE context_compaction_sources SET messages_json=? WHERE summary_id=?",
                            (json.dumps(messages, ensure_ascii=False), row["summary_id"]))
        return removed

    def list_context_summaries(self, session_id: str, limit: int = 50) -> list[dict]:
        rows = self._con.execute(
            "SELECT * FROM context_summaries WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def latest_context_summary(self, session_id: str) -> Optional[dict]:
        row = self._con.execute(
            "SELECT * FROM context_summaries WHERE session_id=? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None

    # ── Runtime Protocol v1 append-only store ────────────────────────────────

    def save_runtime_turn(self, turn: TurnRecord) -> None:
        data = turn.to_dict()
        with self._tx() as con:
            con.execute(
                """INSERT OR REPLACE INTO runtime_turns
                   (turn_id,thread_id,status,input_text,started_at,finished_at,
                    failure_code,input_tokens,output_tokens,usage_details_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    data["turn_id"], data["thread_id"], data["status"],
                    redact(str(data["input_text"])), data["started_at"],
                    data["finished_at"], data["failure_code"],
                    int(data["input_tokens"]), int(data["output_tokens"]),
                    json.dumps(redact_value(data["usage_details"]), ensure_ascii=False),
                ),
            )

    def get_runtime_turn(self, turn_id: str) -> Optional[dict]:
        row = self._con.execute(
            "SELECT * FROM runtime_turns WHERE turn_id=?", (turn_id,),
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["usage_details"] = json.loads(data.pop("usage_details_json"))
        return data

    @staticmethod
    def _insert_runtime_item(con: sqlite3.Connection, item: TurnItem) -> None:
        data = item.to_dict()
        con.execute(
            """INSERT INTO runtime_items
               (item_id,thread_id,turn_id,sequence,kind,status,payload_json,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                data["item_id"], data["thread_id"], data["turn_id"],
                int(data["sequence"]), data["kind"], data["status"],
                json.dumps(redact_value(data["payload"]), ensure_ascii=False),
                data["created_at"],
            ),
        )

    @staticmethod
    def _insert_runtime_event(con: sqlite3.Connection, event: EventEnvelope) -> None:
        data = event.to_dict()
        con.execute(
            """INSERT INTO runtime_events
               (schema_version,sequence,thread_id,turn_id,item_id,kind,timestamp,payload_json)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                int(data["schema_version"]), int(data["sequence"]),
                data["thread_id"], data["turn_id"], data["item_id"],
                data["kind"], data["timestamp"],
                json.dumps(redact_value(data["payload"]), ensure_ascii=False),
            ),
        )

    def append_runtime_item(self, item: TurnItem) -> None:
        with self._runtime_lock:
            with self._tx() as con:
                self._insert_runtime_item(con, item)

    def has_runtime_item(self, thread_id: str, item_id: str) -> bool:
        with self._runtime_lock:
            return self._con.execute("SELECT 1 FROM runtime_items WHERE thread_id=? AND item_id=?",
                                     (thread_id, item_id)).fetchone() is not None

    def append_runtime_item_with_event(
        self, item: TurnItem, event: EventEnvelope,
    ) -> None:
        """把 Item 和描述它的 Event 写在同一个事务里。

        两者共享同一个 sequence，必须同时可见：否则订阅方会看到引用了不存在
        Item 的 Event(或反过来)，重放时还会在该 sequence 上留下空洞。
        """
        if item.thread_id != event.thread_id:
            raise ValueError("item and event must belong to the same thread")
        if item.sequence != event.sequence:
            raise ValueError("item and event must share the same sequence")
        with self._runtime_lock:
            with self._tx() as con:
                self._insert_runtime_item(con, item)
                self._insert_runtime_event(con, event)

    def list_runtime_items(self, turn_id: str, after_sequence: int = 0) -> list[dict]:
        rows = self._con.execute(
            """SELECT * FROM runtime_items
               WHERE turn_id=? AND sequence>? ORDER BY sequence""",
            (turn_id, after_sequence),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def append_runtime_event(self, event: EventEnvelope) -> None:
        with self._runtime_lock:
            with self._tx() as con:
                self._insert_runtime_event(con, event)

    def list_request_stats(self, thread_id: str, limit: int = 15) -> list[dict]:
        fields = (
            "provider", "actual_model", "status", "transport", "error_code", "purpose", "elapsed_ms",
            "profile_name", "gateway_id", "prompt_cache_key_sent", "prompt_cache_key_sha256",
            "input_tokens", "cached_tokens", "cache_creation_input_tokens", "output_tokens", "fixed_prefix_sha256",
            "fixed_prefix_parts_sha256",
            "common_input_prefix_items", "input_items", "sent_input_items", "full_context_reason",
        )
        rows = self._con.execute(
            """SELECT sequence,turn_id,timestamp,payload_json
               FROM runtime_events
               WHERE thread_id=? AND kind='model.request.finished'
               ORDER BY sequence DESC LIMIT ?""",
            (thread_id, max(1, min(limit, 30))),
        )
        result = []
        for row in rows:
            event = dict(row)
            payload = json.loads(event.pop("payload_json"))
            event.update({field: payload.get(field) for field in fields})
            result.append(event)
        return result

    def iter_usage_events(self, *, thread_id=None, workspace=None, since=None):
        """Stream only finished attempts, including those in archived sessions."""
        sql = """SELECT e.thread_id, e.timestamp, e.payload_json FROM runtime_events e
                 JOIN sessions s ON s.id=e.thread_id WHERE e.kind='model.request.finished'"""
        params = []
        if thread_id is not None:
            sql += " AND e.thread_id=?"
            params.append(thread_id)
        if workspace is not None:
            sql += " AND s.workspace=?"
            params.append(str(Path(workspace).expanduser().resolve()) if workspace else "")
        if since is not None:
            sql += " AND e.timestamp>=?"
            params.append(since)
        for row in self._con.execute(sql, params):
            yield row["thread_id"], row["timestamp"], json.loads(row["payload_json"])

    def list_runtime_events(
        self,
        thread_id: str,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> list[dict]:
        rows = self._con.execute(
            """SELECT schema_version,sequence,thread_id,turn_id,item_id,kind,
                      timestamp,payload_json
               FROM runtime_events
               WHERE thread_id=? AND sequence>?
               ORDER BY sequence LIMIT ?""",
            (thread_id, after_sequence, max(1, min(limit, 10_000))),
        ).fetchall()
        result = []
        for row in rows:
            event = dict(row)
            event["payload"] = json.loads(event.pop("payload_json"))
            result.append(event)
        return result

    def _max_runtime_sequence(self, con: sqlite3.Connection, thread_id: str) -> int:
        """Item 和 Event 共享一条 Thread 序号轴，取值必须同时看两张表。"""
        row = con.execute(
            """SELECT MAX(sequence) AS max_sequence FROM (
                   SELECT sequence FROM runtime_events WHERE thread_id=?
                   UNION ALL
                   SELECT sequence FROM runtime_items WHERE thread_id=?
               )""",
            (thread_id, thread_id),
        ).fetchone()
        return int(row["max_sequence"] or 0)

    def next_runtime_sequence(self, thread_id: str) -> int:
        """只读预看下一个序号，不消费它。"""
        with self._runtime_lock:
            row = self._con.execute(
                "SELECT next_sequence FROM runtime_sequences WHERE thread_id=?",
                (thread_id,),
            ).fetchone()
            reserved = int(row["next_sequence"]) if row else 0
            return max(reserved, self._max_runtime_sequence(self._con, thread_id) + 1)

    def allocate_runtime_sequence(self, thread_id: str) -> int:
        """消费并返回该 Thread 的下一个序号。

        计数器持久化在 runtime_sequences 里，因此重启和多个 Storage 实例之间
        都不会把同一个序号发两次。已写入的行仍参与取值，兼容直接调用
        append_runtime_* 手动指定 sequence 的路径。
        """
        with self._runtime_lock:
            with self._tx() as con:
                row = con.execute(
                    "SELECT next_sequence FROM runtime_sequences WHERE thread_id=?",
                    (thread_id,),
                ).fetchone()
                reserved = int(row["next_sequence"]) if row else 0
                value = max(reserved, self._max_runtime_sequence(con, thread_id) + 1)
                con.execute(
                    """INSERT INTO runtime_sequences(thread_id,next_sequence)
                       VALUES(?,?)
                       ON CONFLICT(thread_id) DO UPDATE SET next_sequence=excluded.next_sequence""",
                    (thread_id, value + 1),
                )
                return value

    # ── agent_profiles ───────────────────────────────────────────────────────
    def upsert_agent_profile(self, agent_id: str, name: str,
                             model_profile: str,
                             memory_policy: str = "none",
                             config: Optional[dict] = None) -> None:
        with self._tx() as con:
            con.execute(
                "INSERT OR REPLACE INTO agent_profiles VALUES(?,?,?,?,?)",
                (agent_id, name, model_profile, memory_policy,
                 json.dumps(config or {})),
            )

    def list_agent_profiles(self) -> list[dict]:
        rows = self._con.execute("SELECT * FROM agent_profiles").fetchall()
        return [dict(r) for r in rows]
