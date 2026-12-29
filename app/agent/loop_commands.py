"""Loop Engineering CLI 命令处理。

实现 /goal 和 /loop 命令族。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from app.agent.review_commands import ReviewPolicy, parse_options, render
from app.config.loader import review_enabled

if TYPE_CHECKING:
    from app.agent.goals import GoalSpec
    from app.agent.loop_runner import LoopRunner
    from app.storage import Storage


def _goal_to_dict(goal: GoalSpec) -> dict:
    """GoalSpec → 可序列化字典(供 storage 存储)。"""
    from dataclasses import asdict
    return asdict(goal)


def _dict_to_goal(d: dict) -> GoalSpec:
    """存储字典 → GoalSpec(重建 dataclass 对象)。"""
    from app.agent.goals import GoalSpec, VerificationCheck, GoalBudgets
    # verification_plan 和 budgets 需要重建内嵌对象
    checks = [
        VerificationCheck(**c) if isinstance(c, dict) else c
        for c in d.get("verification_plan", [])
    ]
    budgets_data = d.get("budgets", {})
    budgets = GoalBudgets(**budgets_data) if isinstance(budgets_data, dict) else budgets_data
    return GoalSpec(
        goal_id=d["goal_id"],
        objective=d["objective"],
        success_criteria=d["success_criteria"],
        verification_plan=checks,
        constraints=d.get("constraints", {}),
        budgets=budgets,
        stop_conditions=d.get("stop_conditions", []),
        workspace_mode=d.get("workspace_mode", "git_worktree"),
        learning_policy=d.get("learning_policy", {}),
        session_id=d.get("session_id"),
        created_at=d.get("created_at"),
        updated_at=d.get("updated_at"),
    )


class LoopCommandHandler:
    """处理 /goal 和 /loop 命令。"""

    def __init__(
        self,
        storage: Storage,
        get_session: Callable,
        run_loop_fn: Callable[[LoopRunner], str],
        workspace_root: Path,
    ):
        """
        Args:
            storage: SQLite 存储(用于保存/加载 GoalSpec)
            get_session: 获取当前 AgentSession 的回调(返回 session 或 None)
            run_loop_fn: 执行 loop.run() 的回调(CLI 提供,带 Ctrl-C 取消处理)
            workspace_root: 当前工作区根目录(用于 Verifier / WorktreeManager)
        """
        self.storage = storage
        self.get_session = get_session
        self.run_loop_fn = run_loop_fn
        self.workspace_root = workspace_root
        self.current_goal: GoalSpec | None = None
        self.current_loop: LoopRunner | None = None

    def handle_goal_command(self, line: str) -> str | None:
        """处理 /goal 命令。

        支持：
          /goal                           # 显示当前 GoalSpec
          /goal new <objective> [:: <cmd>] # 创建 goal,可选指定验证命令
          /goal show <goal_id>            # 显示指定 goal
        """
        parts = line.strip().split(maxsplit=2)
        if len(parts) == 1:
            # /goal - 显示当前
            return self._show_current_goal()

        subcommand = parts[1]

        if subcommand == "new":
            rest = parts[2] if len(parts) > 2 else ""
            return self._create_goal_simple(rest)
        elif subcommand == "show":
            goal_id = parts[2] if len(parts) > 2 else None
            if not goal_id:
                return "用法: /goal show <goal_id>"
            return self._show_goal(goal_id)
        else:
            return (
                "未知子命令。支持:\n"
                "  /goal                - 显示当前 goal\n"
                "  /goal new <目标> [:: <验证命令>] - 创建新 goal\n"
                "  /goal show <id>      - 显示指定 goal"
            )

    def _review_store(self):
        from app.storage.review_store import ReviewStore
        sid = self._current_session_id()
        if not sid:
            raise ValueError('当前无活跃 session。')
        return ReviewStore(self.storage, sid, self.workspace_root)

    def _run_review(self, mode, policy, goal=None, *, resume=None):
        from app.agent.review_runner import ReviewRunner, new_review
        if not review_enabled(write=mode != 'read'):
            return '审查功能未启用，请检查 review.enabled 和 review.allow_fix。'
        store = self._review_store()
        if resume is None:
            state = new_review(mode, policy, goal)
            store.create(state)
        else:
            state = resume
            if state['status'] not in ('running', 'cancelled'):
                return '该审查已终止，不能恢复。'
            state.update(status='running', reason='')
        return self.run_loop_fn(ReviewRunner(store, self.get_session(), self.workspace_root, state))

    def handle_review_command(self, line: str) -> str:
        from app.agent.goals import GoalSpec, VerificationCheck
        parts = line.strip().split(maxsplit=2)
        try:
            if parts == ['/review']:
                return self._run_review('read', ReviewPolicy())
            if parts[:2] == ['/review', 'show'] and len(parts) == 3:
                state = self._review_store().load_report(parts[2])
                return render(state) if state and state['review_id'] == parts[2] else '审查记录不存在。'
            if parts[:2] == ['/review', 'fix']:
                command, policy = parse_options(parts[2] if len(parts) > 2 else '')
                goal = GoalSpec('fix-' + uuid.uuid4().hex[:12], '修复当前改动中的阻断问题',
                                ['验证通过，复查无未解决阻断项'],
                                [VerificationCheck(type='command', command=command)],
                                session_id=self._current_session_id())
                return self._run_review('fix', policy, goal)
        except ValueError as exc:
            return f'审查未启动: {exc}'
        return '用法: /review | /review fix [选项] :: <验证命令> | /review show <review_id>'

    def _review_loop(self, command, loop_id):
        from app.storage.loop_store import list_loop_runs
        if not self._current_session_id() or (loop_id and not loop_id.startswith('loop_')):
            return None
        if command == 'resume' and not loop_id:
            return None  # Review runs require an explicit ID, especially after cancellation.
        state = self._review_store().load_report(loop_id)
        if not state or not state['loop_id']:
            return None
        if not loop_id:
            runs = list_loop_runs(self.storage.conn, session_id=self._current_session_id())
            # Legacy LoopRunner wrote local wall time, ReviewRunner wrote naive UTC.
            review_start = datetime.fromisoformat(state['started_at'])
            if review_start.tzinfo is None:
                review_start = review_start.replace(tzinfo=timezone.utc)
            if runs and datetime.fromisoformat(runs[0]['started_at']).timestamp() > review_start.timestamp():
                return None
        if command == 'resume':
            return self._run_review(state['mode'], ReviewPolicy(**state['policy']), resume=state)
        return render(state)

    def handle_loop_command(self, line: str) -> str | None:
        """处理 /loop 命令。

        支持：
          /loop start [goal_id]    # 启动 loop
          /loop status             # 显示状态
          /loop evidence [loop_id] # 查看持久化证据
          /loop diff [loop_id]     # 查看持久化 diff
          /loop resume [loop_id]   # 恢复未完成 Loop
          /loop stop               # 停止（Ctrl-C）
        """
        parts = line.strip().split(maxsplit=2)
        if len(parts) == 1:
            return (
                "用法: /loop start [goal_id] | /loop status | "
                "/loop evidence [loop_id] | /loop diff [loop_id] | "
                "/loop resume [loop_id] | /loop stop"
            )

        subcommand = parts[1]

        if subcommand in ('status', 'diff', 'evidence', 'resume'):
            try:
                report = self._review_loop(subcommand, parts[2] if len(parts) > 2 else None)
            except ValueError as exc:
                return f'审查不可用: {exc}'
            if report is not None:
                return report
        if subcommand == "start":
            goal_id = parts[2] if len(parts) > 2 else None
            if goal_id and any(token.startswith('-') for token in goal_id.split()):
                try:
                    goal_id, policy = parse_options(goal_id, goal=True)
                    return self._start_loop(goal_id, review_policy=policy)
                except ValueError as exc:
                    return f'审查未启动: {exc}'
            return self._start_loop(goal_id)
        elif subcommand == "status":
            return self._show_loop_status()
        elif subcommand == "evidence":
            loop_id = parts[2] if len(parts) > 2 else None
            return self._show_loop_evidence(loop_id)
        elif subcommand == "diff":
            loop_id = parts[2] if len(parts) > 2 else None
            return self._show_loop_diff(loop_id)
        elif subcommand == "resume":
            loop_id = parts[2] if len(parts) > 2 else None
            return self._resume_loop(loop_id)
        elif subcommand == "stop":
            return "Loop 停止功能:运行时按 Ctrl-C 或 Esc 中断。"
        else:
            return (
                "未知子命令: /loop start | /loop status | /loop evidence | "
                "/loop diff | /loop resume | /loop stop"
            )

    def _show_current_goal(self) -> str:
        """显示当前 goal。"""
        if not self.current_goal:
            return "当前无活跃 Goal。使用 /goal new <目标> 创建。"

        goal = self.current_goal
        lines = [
            f"当前 Goal: {goal.goal_id}",
            f"目标: {goal.objective}",
            f"成功标准({len(goal.success_criteria)} 条):",
        ]
        lines.extend(f"  - {c}" for c in goal.success_criteria)
        lines.append(f"验证器: {len(goal.verification_plan)} 个")
        for v in goal.verification_plan:
            lines.append(f"  - {v.type}: {v.description or v.command or ''}")
        lines.append(
            f"预算: {goal.budgets.max_iterations}轮 / "
            f"{goal.budgets.max_runtime_minutes}分钟 / "
            f"{goal.budgets.max_tool_calls}次工具"
        )
        lines.append(f"工作区模式: {goal.workspace_mode}")
        return "\n".join(lines)

    def _create_goal_simple(self, text: str) -> str:
        """简化版创建 GoalSpec:解析 <objective> [:: <verify_command>]。"""
        from app.agent.goals import GoalSpec, VerificationCheck, GoalBudgets

        if "::" in text:
            objective, verify_cmd = text.split("::", 1)
            objective = objective.strip()
            verify_cmd = verify_cmd.strip()
        else:
            objective = text.strip()
            verify_cmd = None

        if not objective:
            return (
                "用法: /goal new <目标描述> [:: <验证命令>]\n"
                "示例: /goal new 修复登录按钮 :: pytest tests/test_login.py"
            )

        goal_id = f"goal-{uuid.uuid4().hex[:8]}"
        checks = []
        if verify_cmd:
            checks.append(VerificationCheck(
                type="command",
                command=verify_cmd,
                description=f"验证: {verify_cmd[:60]}",
            ))

        goal = GoalSpec(
            goal_id=goal_id,
            session_id=self._current_session_id(),
            objective=objective,
            success_criteria=[objective],  # 简化:目标本身就是成功标准
            verification_plan=checks,
            budgets=GoalBudgets(max_iterations=6, max_runtime_minutes=30, max_tool_calls=80),
            workspace_mode="git_worktree",
        )

        errors = goal.validate()
        if errors:
            return f"GoalSpec 校验失败:\n" + "\n".join(f"  - {e}" for e in errors)

        # 保存到 storage
        from app.storage.loop_store import save_goal_spec
        save_goal_spec(self.storage.conn, _goal_to_dict(goal))

        self.current_goal = goal
        return f"已创建 Goal: {goal_id}\n{objective}\n验证器: {len(checks)} 个"

    def _show_goal(self, goal_id: str) -> str:
        """显示指定 goal。"""
        from app.storage.loop_store import load_goal_spec
        goal_dict = load_goal_spec(self.storage.conn, goal_id)
        if not goal_dict:
            return f"Goal 不存在: {goal_id}"

        return (
            f"Goal: {goal_dict['goal_id']}\n"
            f"目标: {goal_dict['objective']}\n"
            f"成功标准: {len(goal_dict['success_criteria'])} 条\n"
            f"验证器: {len(goal_dict['verification_plan'])} 个"
        )

    def _start_loop(self, goal_id: str | None, resume_run: dict | None = None,
                    review_policy: ReviewPolicy | None = None) -> str:
        """启动 loop。"""
        # 解析 goal
        if goal_id:
            from app.storage.loop_store import load_goal_spec
            goal_dict = load_goal_spec(self.storage.conn, goal_id)
            if not goal_dict:
                return f"Goal 不存在: {goal_id}"
            goal = _dict_to_goal(goal_dict)
        elif self.current_goal:
            goal = self.current_goal
        else:
            return "请指定 goal_id 或先创建 goal (使用 /goal new)"

        # 校验
        errors = goal.validate()
        if errors:
            return "GoalSpec 校验失败:\n" + "\n".join(f"  - {e}" for e in errors)

        # 获取当前 session 的 Orchestrator
        session = self.get_session()
        if session is None:
            return "当前无活跃 session。"
        if review_policy is not None:
            if not goal.session_id or goal.session_id != self._current_session_id():
                return 'Goal 不属于当前会话，请在本会话重新创建。'
            return self._run_review('goal', review_policy, goal)
        orchestrator = session.ensure_orchestrator()

        # Verifier:workspace_root 在 LoopRunner 准备 worktree 后会被覆盖
        from app.agent.verifier import Verifier
        verifier = Verifier(
            workspace_root=str(self.workspace_root),
            approval=session.approval,
            human_confirm=lambda prompt: session.approval.request(
                "verifier_human",
                {"prompt": prompt, "goal_id": goal.goal_id},
            ),
        )

        # WorktreeManager:只在 git_worktree 模式下创建
        worktree_manager = None
        if goal.workspace_mode == "git_worktree":
            try:
                from app.workspace.worktree import WorktreeManager
                worktree_manager = WorktreeManager(repo_root=self.workspace_root)
            except ValueError as e:
                return (
                    f"无法使用 git_worktree 模式: {e}\n"
                    "可修改 goal.workspace_mode 为 'direct' 或在 Git 仓库内运行。"
                )

        # 构建 LoopRunner
        from app.agent.loop_runner import LoopRunner
        loop = LoopRunner(
            goal=goal,
            orchestrator=orchestrator,
            verifier=verifier,
            worktree_manager=worktree_manager,
            approval=session.approval,
            on_event=session.emit_run_event,
            storage=self.storage,
            session_id=getattr(goal, "session_id", None) or self._current_session_id(),
            loop_id=resume_run["id"] if resume_run else None,
        )
        if resume_run:
            loop.current_iteration = int(resume_run.get("current_iteration", 0))
            used = resume_run.get("budget_used", {})
            loop.budget_used.iterations = int(used.get("iterations", loop.current_iteration))
            loop.budget_used.tool_calls = int(used.get("tool_calls", 0))
            loop.budget_used.runtime_seconds = float(used.get("runtime_seconds", 0.0))
            loop.budget_used.cost_usd = float(used.get("cost_usd", 0.0))
        self.current_loop = loop

        # 执行(通过 CLI 提供的 run_loop_fn,带取消处理)
        result = self.run_loop_fn(loop)
        return result

    def _current_session_id(self) -> str | None:
        """从当前 session 附加元数据获取 ID；CLI 装配时会写入该字段。"""
        session = self.get_session()
        return getattr(session, "session_id", None) if session else None

    def _resolve_loop_id(self, loop_id: str | None) -> str | None:
        if loop_id:
            return loop_id
        if not self._current_session_id():
            return None
        from app.storage.loop_store import list_loop_runs
        rows = list_loop_runs(
            self.storage.conn,
            session_id=self._current_session_id(),
        )
        return rows[0]["id"] if rows else None

    def _show_loop_evidence(self, loop_id: str | None) -> str:
        from app.storage.loop_store import load_loop_evidence
        resolved = self._resolve_loop_id(loop_id)
        if not resolved:
            return "没有可查看的 Loop 证据。"
        evidence = load_loop_evidence(self.storage.conn, resolved)
        if not evidence:
            return f"Loop 不存在: {resolved}"
        lines = [
            f"Loop 证据: {resolved}",
            f"状态: {evidence['status']}",
            f"Goal: {evidence['goal_id']}",
            f"迭代: {evidence['current_iteration']}",
            f"预算: {evidence['budget_used']}",
            f"终止原因: {evidence.get('termination_reason') or '-'}",
            f"验证记录: {len(evidence['verifications'])}",
        ]
        for result in evidence["verifications"]:
            passed = sum(1 for check in result["checks"] if check["status"] == "pass")
            lines.append(
                f"  - iteration={result['iteration_id']} status={result['status']} "
                f"checks={passed}/{len(result['checks'])}"
            )
        if evidence["worktree"]:
            lines.append(f"Worktree: {evidence['worktree']['path']}")
        for artifact in evidence["artifacts"]:
            preview = artifact["content"].replace("\n", " ")[:120]
            lines.append(f"制品[{artifact['kind']}]: {artifact['id']} {preview}")
        return "\n".join(lines)

    def _show_loop_diff(self, loop_id: str | None) -> str:
        from app.storage.loop_store import load_loop_diff
        resolved = self._resolve_loop_id(loop_id)
        if not resolved:
            return "没有可查看的 Loop diff。"
        artifact = load_loop_diff(self.storage.conn, resolved)
        if not artifact:
            return f"Loop {resolved} 尚无持久化 diff 证据。"
        return (
            f"Loop diff: {resolved}\n"
            f"artifact: {artifact['id']}\n"
            f"metadata: {artifact['metadata']}\n\n"
            f"{artifact['content']}"
        )

    def _resume_loop(self, loop_id: str | None) -> str:
        """从持久化 Goal 和预算状态创建新 Runner，沿用原 loop_id 继续执行。"""
        from app.storage.loop_store import load_goal_spec, load_loop_run, list_loop_runs
        resolved = loop_id
        if not resolved:
            rows = list_loop_runs(
                self.storage.conn,
                session_id=self._current_session_id(),
                unfinished_only=True,
            )
            resolved = rows[0]["id"] if rows else None
        if not resolved:
            return "没有可恢复的未完成 Loop。"
        run = load_loop_run(self.storage.conn, resolved)
        if not run:
            return f"Loop 不存在: {resolved}"
        if run["status"] in {"succeeded", "failed", "blocked", "budget_exhausted"}:
            return f"Loop {resolved} 已终止(status={run['status']}),不能恢复。"
        goal_dict = load_goal_spec(self.storage.conn, run["goal_id"])
        if not goal_dict:
            return f"Loop {resolved} 的 Goal 不存在: {run['goal_id']}"
        # cancelled 代表用户主动停止，显式 /loop resume 允许继续；累计预算不能清零。
        goal = _dict_to_goal(goal_dict)
        return self._start_loop(goal.goal_id, resume_run=run)

    def _show_loop_status(self) -> str:
        from app.storage.loop_store import load_loop_run
        loop_id = self._resolve_loop_id(None)
        run = load_loop_run(self.storage.conn, loop_id) if loop_id else None
        if not run:
            return '当前无运行中的 Loop。'
        return (f"Loop: {loop_id}\nGoal: {run['goal_id']}\n状态: {run['status']}\n"
                f"迭代: {run['current_iteration']}\n预算消耗: {run['budget_used']}")
