"""SessionRouter —— 管理多个 AgentSession 实例的生命周期和切换。

CLI 命令族：
  /session              - 显示当前 session 信息
  /session list         - 列出所有活跃 session
  /session agents       - 列出可用 AgentProfile
  /session new [agent_id] [title]  - 创建新 session（并切换进去）
  /session open <session_id>       - 打开历史会话，不继续任务（switch 为别名）
  /session rename <title>          - 重命名当前 session
  /session archive                 - 归档当前 session（软删除,数据保留,从列表隐藏）
  /session delete [session_id]     - 彻底删除 session 及其消息（硬删除,不可恢复;留空删当前）
"""
from __future__ import annotations

import uuid
from typing import Callable, Optional

from app.agent.profiles import AgentProfile
from app.agent.runtime import AgentSession
from app.config.loader import workspace_root
from app.storage import Storage


def _model_route(session) -> tuple[str, str] | None:
    llm = getattr(session, "llm", None)
    profile = getattr(llm, "profile_name", None)
    provider = getattr(llm, "provider", None)
    if isinstance(profile, str) and profile and isinstance(provider, str) and provider:
        return profile, provider
    return None


def _portable_for(session, messages: list[dict], previous_route: tuple[str, str] | None = None) -> list[dict]:
    """与 /model switch 使用同一历史转换；旧库从历史识别 OAuth 格式。"""
    if not messages:
        return messages
    from app.models.append_prefix import INSTRUCTION
    from app.models.history import make_history_portable

    provider = getattr(getattr(session, "llm", None), "provider", None)
    route = _model_route(session)
    if previous_route is not None and route is not None and previous_route != route:
        return make_history_portable(messages)

    native_oauth = any(isinstance(m, dict) and (
        m.get(INSTRUCTION) or m.get("type") in {"additional_tools", "compaction"}
        or (m.get("type") == "function_call" and m.get("namespace") == "agentlab")
    ) for m in messages)
    if native_oauth:
        return messages if provider == "openai_chatgpt" else make_history_portable(messages)
    if route is not None and route == previous_route:
        return messages

    foreign = any(
        isinstance(m, dict) and (
            m.get("role") in {"developer", "tool"}
            or m.get("type") in {"function_call", "function_call_output", "reasoning"}
        )
        for m in messages
    )
    # 目标 provider 自己能安全吸收的结构化历史不必降级，避免无意义地丢失保真度。
    if not foreign or provider == "openai":
        return messages
    return make_history_portable(messages)


class SessionRouter:
    """维护 session_id -> AgentSession 的映射，并负责创建/切换/归档。"""

    def __init__(
        self,
        storage: Storage,
        session_factory: Callable[[AgentProfile, str], AgentSession],
        profiles: dict[str, AgentProfile],
        default_profile_id: str = "default",
    ):
        self._storage = storage
        self._factory = session_factory
        self._profiles = profiles
        self._default_profile_id = default_profile_id
        self._sessions: dict[str, AgentSession] = {}
        self.current_id: Optional[str] = None
        # 由 CLI 注入的全局共享资源(如 MCPManager),在 close_all 时统一关闭。
        # 不放进单个 session 的 closeables,避免切换/归档某个 session 时误关全局连接。
        self.mcp_manager = None
        self.loop_handler = None

    # ── 属性 ──────────────────────────────────────────────────────────────────

    @property
    def current(self) -> Optional[AgentSession]:
        return self._sessions.get(self.current_id) if self.current_id else None

    @property
    def current_session_id(self) -> Optional[str]:
        """当前 Thread ID 的显式只读访问，供 RuntimeService 使用。"""
        return self.current_id

    @property
    def storage(self) -> Storage:
        """持久化端口；前端不应直接使用，RuntimeService 可用它完成审计。"""
        return self._storage

    def session_record(self, session_id: str | None = None) -> dict | None:
        """返回 Thread 的持久化元数据，不暴露内部 SQLite 连接。"""
        target = session_id or self.current_id
        return self._storage.get_session(target) if target else None

    # ── 公开操作 ──────────────────────────────────────────────────────────────

    def new(self, agent_id: Optional[str] = None, title: str = "") -> str:
        """创建并切换到新 session，返回 session_id。"""
        if self.current_id:
            self._save_session_state_quietly(self.current_id)
        aid = agent_id or self._default_profile_id
        profile = self._profiles.get(aid)
        if profile is None:
            # 没有 agents.yaml 时 fallback 到占位 profile
            profile = AgentProfile(agent_id=aid, name=aid,
                                   model_profile=self._default_profile_id,
                                   mode="auto")
        session_id = str(uuid.uuid4())[:8]
        session = self._factory(profile, session_id)
        model_profile, model_provider = _model_route(session) or (profile.model_profile, "")
        self._sessions[session_id] = session
        self._storage.create_session(
            session_id=session_id,
            agent_id=aid,
            model_profile=model_profile,
            model_provider=model_provider,
            title=title or f"{profile.name} #{session_id}",
            workspace=str(workspace_root()),
        )
        self.current_id = session_id
        self._bind_checkpoint(session, session_id)
        return session_id

    def _bind_checkpoint(self, session, session_id: str) -> None:
        bind_scope = getattr(getattr(session, "llm", None), "bind_cache_scope", None)
        if callable(bind_scope):
            bind_scope(session_id)

        def bind_reasoning_recovery(llm):
            bind = getattr(llm, "bind_reasoning_recovery", None)
            if callable(bind):
                bind(lambda route: self._storage.load_rejected_reasoning(session_id, route),
                     lambda route, ids: self._storage.save_rejected_reasoning(session_id, route, ids))

        session.bind_reasoning_recovery = bind_reasoning_recovery
        bind_reasoning_recovery(getattr(session, "llm", None))
        def checkpoint(records, **options):
            self._persist_compaction_sources(session, session_id)
            candidate = options.pop("candidate", None)
            return self._storage.save_delegation_checkpoint(
                session_id, messages=session.messages, tasks=(candidate or session.task_store).snapshot(),
                records=records, model_route=_model_route(session), **options,
            )

        if hasattr(self._storage, "collaboration_lock"):
            from app.agent.collaboration_recovery import CollaborationJournal
            session.open_collaboration = lambda manager, save: CollaborationJournal(
                manager, self._storage, session_id, save)
        session.child_checkpoint = checkpoint
        session.snapshot_sink = lambda state: self._storage.save_task_snapshot(session_id, state)

    def _persist_compaction_sources(self, session, session_id):
        ctx = getattr(session, "context_manager", None)
        if ctx is not None:
            ctx.persist_records(lambda record: self._storage.save_context_summary(session_id, record))

    def switch(self, session_id: str) -> bool:
        """打开当前工作区的历史会话，不执行任务。"""
        if session_id == self.current_id:
            return True
        row = self._storage.get_session(session_id)
        if not row or row.get("workspace") != str(workspace_root()):
            return False
        if self.current_id:
            self._save_session_state_quietly(self.current_id)
        if session_id not in self._sessions:
            profile = self._profiles.get(row["agent_id"])
            if profile is None:
                profile = AgentProfile(
                    agent_id=row["agent_id"],
                    name=row["agent_id"],
                    model_profile=row["model_profile"],
                    mode="auto",
                )
            session = self._factory(profile, session_id)
            try:
                messages = self._storage.load_messages(session_id)
                route = _model_route(session)
                stored_route = (row["model_profile"], row.get("model_provider", ""))
                session.messages = _portable_for(session, messages, stored_route if stored_route[1] else None)
                session.task_snapshot = self._storage.load_task_snapshot(session_id)
                session._restore_snapshot = bool(session.task_snapshot and session.messages is not messages)
                session.lost_processes = set(session.task_snapshot.get("processes", {}))
                if session.messages is not messages and any(m.get("type") == "compaction" for m in messages):
                    session.opaque_history_lost = True
                session.child_records = self._storage.load_child_runs(session_id)
                if hasattr(self._storage, "list_collaboration_runs"):
                    from app.agent.collaboration_recovery import recover_collaboration
                    session.collaboration_history, session.collaboration_unsafe = recover_collaboration(
                        self._storage, session_id, session.child_records, workspace_root().resolve())
                tasks_snapshot = self._storage.load_tasks(session_id)
                if tasks_snapshot and getattr(session, "task_store", None) is not None:
                    session.task_store.restore(tasks_snapshot)
                if session.messages is not messages or (route is not None and route != stored_route):
                    self._storage.save_messages(session_id, session.messages, model_route=route)
            except Exception:
                session.close()
                raise
            self._bind_checkpoint(session, session_id)
            self._sessions[session_id] = session
        self.current_id = session_id
        return True

    def resume_or_new(self, agent_id: Optional[str] = None) -> tuple[str, bool]:
        """启动时调用:当前 workspace 下有未归档且非空的历史 session 就恢复最近一个,否则新建。

        返回 (session_id, resumed):resumed=True 表示恢复了历史会话。
        "最近"按 list_sessions 的 updated_at DESC 顺序;跳过 0 消息的空会话,
        避免恢复到一个从未对话过的空壳(否则用户会以为"历史丢了")。
        只恢复与当前 workspace 匹配的 session,不同目录的历史互相隔离。
        """
        rows = self._storage.list_sessions(workspace=str(workspace_root()))
        for row in rows:
            has_history = self._storage.count_messages(row["id"]) > 0 or self._storage.load_task_snapshot(row["id"])
            if has_history and self.switch(row["id"]):
                return row["id"], True
        return self.new(agent_id=agent_id), False

    def rename(self, title: str) -> None:
        if self.current_id:
            self._storage.update_session_title(self.current_id, title)

    def archive(self) -> None:
        if self.current_id:
            sid = self.current_id
            self._save_session_state_quietly(sid)
            self._storage.archive_session(sid)
            session = self._sessions.pop(sid, None)
            if session:
                session.close()
            self.current_id = None

    def delete(self, session_id: str) -> bool:
        """硬删除指定 session(连消息一起抹掉,不可恢复)。返回是否成功。

        允许删非当前 session;删的是当前 session 时,清空 current_id。
        """
        if self._storage.get_session(session_id) is None:
            return False
        session = self._sessions.get(session_id)
        if session:
            self._save_session_state_quietly(session_id)
            self._sessions.pop(session_id, None)
            session.close()
        self._storage.delete_session(session_id)
        try:
            from app.attachments import AttachmentStore
            AttachmentStore().delete_session(session_id)
        except Exception:
            # 数据库硬删除不能因附件清理失败而回滚；遗留文件仍位于受控目录。
            pass
        if self.current_id == session_id:
            self.current_id = None
        return True

    def clear_session_images(self, session_id: str | None = None) -> dict[str, int]:
        """清除 Session 历史中的图片引用和磁盘文件，但保留文本对话。"""
        target = session_id or self.current_id
        if not target:
            raise ValueError("当前无活跃 session")
        if target not in self._sessions and not self.switch(target):
            raise KeyError(f"找不到 session: {target}")
        session = self._sessions[target]
        from app.attachments import AttachmentStore, strip_image_blocks

        cleaned, reference_count = strip_image_blocks(session.messages)
        # Flush pending sources too, so a later save cannot restore cleared references.
        self._persist_compaction_sources(session, target)
        reference_count += self._storage.save_image_cleanup(target, cleaned)
        session.messages[:] = cleaned
        file_count = AttachmentStore().delete_session(target)
        return {"references": reference_count, "files": file_count}

    def list_sessions(self, include_archived: bool = False) -> list[dict]:
        """列出当前 workspace 下的 session,不同目录的历史互相隔离。"""
        return self._storage.list_sessions(
            include_archived=include_archived, workspace=str(workspace_root()),
        )

    def list_profiles(self) -> dict[str, AgentProfile]:
        return self._profiles

    def persist_current(self) -> None:
        """把当前 session 的消息历史 + 任务快照存盘。"""
        if self.current_id:
            self.persist(self.current_id)

    def persist(self, session_id: str) -> None:
        """持久化指定 session，避免并发 run 因 current 切换而写错会话。"""
        sess = self._sessions.get(session_id)
        if sess is None:
            return
        self._persist_compaction_sources(sess, session_id)
        self._storage.save_messages(session_id, sess.messages, model_route=_model_route(sess))
        self._storage.save_task_snapshot(session_id, getattr(sess, "task_snapshot", {}))
        # 标记最后活跃时间:让 resume_or_new 的"最近"= 最后对话时间,而非创建/
        # 重命名时间,避免每次启动恢复到从未对话过的空壳 session。只在确有消息时
        # touch,空会话不抢占"最近"位置。
        if sess.messages:
            self._storage.touch_session(session_id)
        store = getattr(sess, "task_store", None)
        if store is not None:
            self._storage.save_tasks(session_id, store.snapshot())
        # 编排 run 审计:有 goal 才记(单轮 legacy chat 不写 runs)
        goal = getattr(sess, "last_goal", "") or ""
        status = getattr(sess, "last_run_status", "") or ""
        if goal and status:
            usage = getattr(sess, "last_turn_usage", {}) or {}
            self._storage.log_run(
                session_id, goal, status,
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
            )
            # 写完清空,避免下一轮无 goal 时重复记账
            sess.last_goal = ""
            sess.last_run_status = ""

    def _save_session_state(self, session_id: str) -> None:
        """保存消息、任务、上下文及 read_write 记忆，供所有离开路径复用。"""
        sess = self._sessions.get(session_id)
        if sess is None:
            return
        self.persist(session_id)
        self._save_memory_summary(session_id, sess)

    def _save_session_state_quietly(self, session_id: str) -> None:
        """离开路径上的保存：失败不阻断用户正在做的事。

        new/switch/archive/delete/close_all 的共同前提是"用户的操作必须完成"——
        保存失败最坏只是丢掉最后一次持久化，而中断操作会让用户更困惑。这段
        try/except 原先复制了 5 份，收敛成有名字的动作后，异常语义（吞掉）不变，
        但只在一处需要解释。
        """
        try:
            self._save_session_state(session_id)
        except Exception:
            pass

    def _save_memory_summary(self, session_id: str, session: AgentSession) -> None:
        """保存 session 摘要；workspace 缺失时不允许访问记忆。"""
        workspace_id = str(workspace_root())
        mem_policy = getattr(session, "mem_policy", None)
        agent_profile = getattr(session, "agent_profile", None)
        if not (mem_policy and agent_profile and hasattr(mem_policy, "save")):
            return
        mem_policy.save(
            agent_id=agent_profile.agent_id,
            session_id=session_id,
            messages=session.messages,
            workspace=workspace_id,
        )

    def close_all(self) -> None:
        """关闭所有 session + 共享资源(MCP server),退出前调用。"""
        for sid in list(self._sessions):
            # 单个 session 的持久化/摘要失败不应阻断其余 session 的退出收尾。
            self._save_session_state_quietly(sid)
            sess = self._sessions[sid]
            try:
                sess.close()
            except Exception:
                pass
        self._sessions.clear()
        # 关闭全局共享资源(MCP server 进程等)
        if self.mcp_manager is not None:
            try:
                self.mcp_manager.stop()
            except Exception:
                pass
            self.mcp_manager = None

    # ── CLI 命令解析 ──────────────────────────────────────────────────────────

    def handle_command(self, line: str) -> Optional[str]:
        """
        解析 /session ... 命令并执行，返回给用户的文本；
        不是 /session 命令则返回 None。
        """
        if not line.startswith("/session"):
            return None
        parts = line.split(maxsplit=2)
        sub = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""

        if sub == "" or sub == "info":
            return self._cmd_info()
        if sub == "list":
            return self._cmd_list()
        if sub == "agents":
            return self._cmd_agents()
        if sub == "new":
            # /session new [agent_id] [title]
            words = arg.split(maxsplit=1)
            aid = words[0] if words else None
            title = words[1] if len(words) > 1 else ""
            sid = self.new(agent_id=aid, title=title)
            row = self._storage.get_session(sid)
            return f"已创建并切换到新 session: {sid}  ({row['title'] if row else ''})"
        if sub in {"open", "switch"}:
            if not arg:
                return f"用法: /session {sub} <session_id>"
            if self.switch(arg):
                row = self._storage.get_session(arg)
                return f"已打开会话: {arg}  ({row['title'] if row else ''})，未执行任务。"
            return f"当前工作区找不到 session: {arg}"
        if sub == "rename":
            if not arg:
                return "用法: /session rename <新标题>"
            self.rename(arg)
            return f"已重命名为: {arg}"
        if sub == "archive":
            old = self.current_id
            self.archive()
            return f"已归档 session {old}。当前无活跃 session，用 /session new 创建。"
        if sub == "delete":
            target = arg or self.current_id
            if not target:
                return "用法: /session delete <session_id>(留空则删当前 session)"
            if self.delete(target):
                return f"已彻底删除 session {target}(消息已一并抹除,不可恢复)。"
            return f"找不到 session: {target}"
        return ("未知子命令: {0}。可用: list / agents / new / open / "
                "rename / archive / delete").format(sub)

    def _cmd_info(self) -> str:
        if not self.current_id:
            return "当前无活跃 session。用 /session new 创建。"
        row = self._storage.get_session(self.current_id)
        title = row["title"] if row else ""
        msgs = len(self.current.messages) if self.current else 0
        return f"session: {self.current_id}  {title}  消息数: {msgs}"

    def _cmd_list(self) -> str:
        rows = self.list_sessions()
        if not rows:
            return "暂无活跃 session。"
        lines = ["ID       Agent     消息数  标题"]
        for r in rows:
            marker = "▸" if r["id"] == self.current_id else " "
            msg_count = self._storage.count_messages(r["id"])
            lines.append(f"{marker} {r['id']:<8} {r['agent_id']:<9} {msg_count:<7} {r['title']}")
        return "\n".join(lines)

    def _cmd_agents(self) -> str:
        profiles = self.list_profiles()
        if not profiles:
            return "无可用 AgentProfile（未配置 config/agents.yaml）。"
        lines = ["agent_id    name              model_profile"]
        for p in profiles.values():
            lines.append(f"  {p.agent_id:<12}{p.name:<18}{p.model_profile}")
        return "\n".join(lines)
