"""Observed command outcomes for a turn, independent of the user's wording.

The model's prose is not evidence that a command ran. The registry records what
tools actually did (exit status, live sessions, denials), and the turn uses
that state to decide whether it may report completion.
"""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from app.agent.acceptance import Acceptance, assess


# Tools that run one command and report a process exit status.
COMMAND_TOOLS = frozenset({"exec_command", "write_stdin", "shell"})
# Interactive PTY sessions: commands run inside a session with its own lifecycle.
SESSION_TOOLS = frozenset({"terminal_open", "terminal_send", "terminal_close"})
EXECUTING_TOOLS = COMMAND_TOOLS | SESSION_TOOLS
FILE_WRITE_TOOLS = frozenset({"apply_patch", "edit_file", "write_file"})
# exec_command hands a still-running process to write_stdin; only these two
# report status as JSON.
POLL_TOOL = "write_stdin"
PTY_POLL_TOOL = "terminal_send"
STATUS_TOOLS = frozenset({"exec_command", POLL_TOOL})
MAX_ERROR_CHARS = 160
_receipt = ContextVar("terminal_execution_receipt", default=None)


def may_run_command(name: str, args: dict) -> bool:
    """Whether this call can start a command or feed input to one.

    A bare poll (write_stdin without chars) and terminal_close only observe or
    end a process. An omitted `enter` on terminal_send still sends a newline,
    so it counts even with empty input.
    """
    if name == POLL_TOOL:
        return bool(args.get("chars"))
    if name == "terminal_send":
        return bool(args.get("input")) or args.get("enter") is not False
    if name == "terminal_close":
        return False
    return name in EXECUTING_TOOLS


def record_shell_exit(exit_code: int) -> None:
    evidence = _receipt.get()
    if evidence is not None:
        evidence.exit_codes.append(exit_code)


def record_session_state(session_id: str, alive: bool, exit_code: int | None = None, *,
                         wait_for_exit: bool = False, executed: bool = True) -> None:
    """PTY sessions report lifecycle instead of a single process exit."""
    evidence = _receipt.get()
    if evidence is not None:
        evidence.record_session(session_id, alive, exit_code, wait_for_exit=wait_for_exit,
                                executed=executed)


def record_missing_session(session_id: str) -> None:
    evidence = _receipt.get()
    if evidence is not None and (session_id in evidence.running or session_id in evidence.untracked):
        evidence.forget_process(session_id)
        evidence.last_error = f"会话 {session_id} 已失联，未取得退出状态"
        evidence.errors.append(evidence.last_error)


def _poll_guidance(sessions: dict[str, str]) -> str:
    hints = []
    if command_ids := sorted(sid for sid, tool in sessions.items() if tool == POLL_TOOL):
        hints.append("请用 write_stdin 轮询：" + ", ".join(command_ids) + "（空输入等待进程退出）")
    if pty_ids := sorted(sid for sid, tool in sessions.items() if tool == PTY_POLL_TOOL):
        hints.append("请用 terminal_send 空输入轮询（enter=false）：" + ", ".join(pty_ids))
    return "；".join(hints)


@dataclass
class TerminalExecution:
    # Session ID -> polling tool, only for sessions whose exit is being awaited.
    running: dict[str, str] = field(default_factory=dict)
    interactive_ready: bool = False
    exit_codes: list[int] = field(default_factory=list)
    denied: set[str] = field(default_factory=set)
    attempted: bool = False
    # A guess from the user's wording (see runtime.TurnExpectation), not evidence.
    # It buys one reminder and a factual note; it never decides the run status.
    expected: bool = False
    remote_required: bool = False
    session_executed: bool = False
    last_error: str | None = None
    errors: list[str] = field(default_factory=list)
    # Sessions an earlier turn left running. They do not block unrelated turns
    # but may be adopted again by an explicit poll or close.
    untracked: dict[str, str] = field(default_factory=dict)
    file_write_tools: set[str] = field(default_factory=set)
    integrated_agents: set[str] = field(default_factory=set)
    acceptance: Acceptance = field(default_factory=Acceptance)

    def acceptance_error(self, answer=""):
        return assess(blocked=(self.completion_error(), self.acceptance.problem(answer)))

    def facts(self) -> dict:
        facts = {}
        if self.acceptance.test_status:
            facts["verification"] = {"status": self.acceptance.test_status,
                                     "revision": self.acceptance.revision,
                                     "exit_code": self.acceptance.test_exit}
        if self.file_write_tools:
            facts["file_write_tools"] = sorted(self.file_write_tools)
        if self.integrated_agents:
            facts["integrated_agents"] = sorted(self.integrated_agents)
        if self.exit_codes:
            facts["command_exit_codes"] = list(self.exit_codes)
        if self.running:
            facts["pending_processes"] = dict(self.running)
        return facts

    def adopt_process(self, name: str, args: dict) -> None:
        session_id = args.get("session_id")
        if isinstance(session_id, str) and name == self.untracked.get(session_id):
            self.running[session_id] = self.untracked.pop(session_id)

    def forget_process(self, session_id: str) -> None:
        self.running.pop(session_id, None)
        self.untracked.pop(session_id, None)

    @property
    def exit_code(self) -> int | None:
        return self.exit_codes[-1] if self.exit_codes else None

    @property
    def missing_expected_run(self) -> bool:
        return self.expected and not self.attempted and not self.denied

    def tracks_poll(self, args: dict) -> bool:
        session_id = args.get("session_id")
        return isinstance(session_id, str) and session_id in self.running

    @contextmanager
    def observe(self):
        token = _receipt.set(self)
        try:
            yield
        finally:
            _receipt.reset(token)

    def record_session(self, session_id: str, alive: bool, exit_code: int | None = None, *,
                       wait_for_exit: bool = False, executed: bool = True) -> None:
        if executed:
            self.attempted = True
            self.session_executed = True
            self.last_error = None
        if alive:
            if wait_for_exit:
                self.running[session_id] = PTY_POLL_TOOL
            else:
                self.interactive_ready = True
        else:
            self.forget_process(session_id)
            if exit_code is not None:
                self.exit_codes.append(exit_code)

    def record(self, name: str, args: dict, output: str, is_error: bool) -> None:
        if name != "shell" and name not in STATUS_TOOLS:
            return
        if name == POLL_TOOL and not self.tracks_poll(args):
            return  # An unrelated session is not evidence for this task.
        if is_error:
            # A failed poll means the session is gone; keeping it in running
            # would force retries against a dead session forever.
            if name == POLL_TOOL and isinstance(session_id := args.get("session_id"), str):
                self.running.pop(session_id, None)
            message = " ".join(str(output).split())
            if len(message) > MAX_ERROR_CHARS:
                message = message[:MAX_ERROR_CHARS - 1].rstrip() + "…"
            self.last_error = message or name
            self.errors.append(self.last_error)
            return
        self.last_error = None
        # shell records its real exit code through record_shell_exit, not stdout.
        if name == "shell":
            return
        try:
            result = json.loads(output)
        except ValueError:
            return
        if not isinstance(result, dict):
            return
        session_id = result.get("session_id")
        if result.get("status") == "running" and isinstance(session_id, str):
            self.running.setdefault(session_id, POLL_TOOL)
        elif result.get("status") == "exited" and type(result.get("exit_code")) is int:
            if name == POLL_TOOL and isinstance(session_id := args.get("session_id"), str):
                self.running.pop(session_id, None)
            self.exit_codes.append(result["exit_code"])

    def followup(self) -> str | None:
        """One more model round is worth the tokens in these states."""
        if self.running:
            return "进程尚未退出，" + _poll_guidance(self.running)
        if self.missing_expected_run:
            if self.remote_required:
                return ("本轮还没有终端执行记录。请核对当前可用工具，通过 terminal_open 打开终端，"
                        "或用 terminal_send 继续已有会话。若缺少必要信息或权限，请说明阻塞原因。")
            # The wording may have been misread, so leave the model a way out.
            return ("尚无命令退出记录。若用户要求实际执行，请通过 exec_command 或 shell 执行；"
                    "若无需执行，请直接回答并如实说明本轮未执行命令。")
        if self.attempted and self.exit_code is None and not self.last_error and not self.interactive_ready:
            return "尚未获得命令退出记录。请通过 write_stdin 轮询或重新执行。"
        return None

    def completion_error(self) -> str | None:
        """The turn must not report completion while this is set.

        Explicit remote actions need terminal evidence before completion.
        """
        if self.running:
            return ("进程尚未退出：" + ", ".join(sorted(self.running))
                    + "。" + _poll_guidance(self.running) + "。")
        if self.remote_required and not (self.session_executed or (self.attempted and self.exit_code == 0)):
            if self.denied:
                return "远程终端工具审批未通过：" + "、".join(sorted(self.denied))
            return "本轮未取得终端执行记录，无法确认远程操作已执行。"
        return None

    def completion_notice(self) -> str | None:
        """Facts appended to the answer; they never replace the model's text."""
        notes = []
        if self.missing_expected_run:
            notes.append("本轮未执行任何命令")
        if self.denied:
            notes.append("工具审批未通过：" + "、".join(sorted(self.denied)))
        notes.extend(f"命令退出码为 {code}" for code in dict.fromkeys(self.exit_codes) if code != 0)
        notes.extend("命令工具报错：" + error for error in dict.fromkeys(self.errors))
        if self.untracked:
            notes.append("本轮未等待的进程仍可续接：" + "、".join(sorted(self.untracked))
                         + "（" + _poll_guidance(self.untracked) + "）")
        return "；".join(notes) if notes else None
