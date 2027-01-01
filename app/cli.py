"""AgentLab CLI —— 程序入口和用户界面。

用法:
    agentlab --workspace .                     # 安装后从任意目录启动
    python -m app                              # 交互式对话
    python -m app -p "帮我看 README.md"        # 单次 prompt 后退出
    python -m app -y                           # 自动放行所有工具调用
    python -m app --profile cloud_claude       # 使用指定 profile

退出: exit / quit / Ctrl-D
中断执行: Esc 或 Ctrl-C(停下后可直接输入新指令调整方向)
重置会话: /reset
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.application.current import get_app
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.styles import Style

from app.agent.approval import AutoApprove, InteractivePolicy
from app.attachments import (
    AttachmentError,
    AttachmentStore,
    ImageAttachment,
    capture_system_clipboard,
)
from app.agent.approval_broker import ApprovalBroker, BrokerApprovalPolicy
from app.agent.cancel import CancelToken, Cancelled
from app.util.live_turn import LiveTurnInput
from app.util.composer import configure_composer, composer_output
from app.util.progress_format import SPINNER_FRAMES as _SPINNER_FRAMES, format_duration as _fmt_duration
from app.agent.context import ContextManager
from app.agent.context_budget import ContextBudget
from app.agent.context_compaction import ContextCompressor
from app.agent.events import RunEvent
from app.agent import events as run_events
from app.agent.planner import Planner
from app.agent.profiles import load_agent_profiles
from app.agent.runtime import AgentSession, TurnEvent, build_system_prompt, format_record_time
from app.agent.session_router import SessionRouter
from app.agent.service import RuntimeService
from app.agent.usage import input_counts, token_count
from app.util.usage_display import PERIODS, format_report, usage_alerts
from app.agent.tasks import TaskStore
from app.config.loader import load_config, workspace_root
from app.mcp.adapter import build_mcp_tools
from app.mcp.config import enabled_servers
from app.mcp.manager import MCPManager
from app.memory import build_memory_policy
from app.skills import SkillCatalog, make_load_skill_tool
from app.models.router import build_model_router
from app.storage import Storage
from app.tools.builtin import default_tools
from app.tools.builtin.interactive import PtySessionManager, make_terminal_tools
from app.tools.builtin.todo import make_todo_write_tool
from app.tools.rtk_builtin import BuiltinRTK, format_status as format_rtk_status
from app.tools.registry import ToolRegistry
from app.util import markdown as md
from app.util.redact import format_exception, format_traceback
from app.util.terminal import terminal_columns as _term_width
from app.util.text import strip_ansi as _strip_ansi, wrap_styled
from app.version import __version__, version_text


def _wrapped_line_rows(line: str, term_width: int) -> int:
    """一行文本软换行后占用的屏幕行数；即使是空行也占一行。"""
    return len(wrap_styled(line, term_width))


def _fmt_tokens(n: int) -> str:
    """紧凑显示 token；保留足够精度，避免大数刷屏。"""
    if n < 1_000:
        return f"{n}"
    if n < 1_000_000:
        value = n / 1_000
        return f"{value:.1f}k" if value < 100 else f"{value:.0f}k"
    value = n / 1_000_000
    return f"{value:.2f}m" if value < 100 else f"{value:.1f}m"


def _format_request_usage(number: int, payload: dict) -> str:
    def tokens(key):
        return token_count(payload, key)

    def display(value):
        return "未知" if value is None else _fmt_tokens(value)

    input_tokens, cached, uncached = input_counts(payload)
    output_tokens = tokens("output_tokens")
    cache_write = tokens("cache_creation_input_tokens")
    rate = f"{cached / input_tokens:.1%}" if input_tokens and uncached is not None else "未知"
    parts = [f"#{number}  in={display(input_tokens)} out={display(output_tokens)}",
             f"缓存命中={display(cached)} ({rate})", f"未命中={display(uncached)}"]
    if cache_write:
        parts.append(f"写入缓存={display(cache_write)}")
    sent_items = tokens("sent_input_items")
    if payload.get("transport") == "websocket" and sent_items is not None:
        mode = "新增" if payload.get("continued_response_id") else "全量"
        parts.append(f"WS {mode} {sent_items} 项")
    elif payload.get("websocket_fallback"):
        parts.append("WS 连接失败，回退 HTTP")
    quarantined = tokens("quarantined_reasoning_items")
    if quarantined:
        parts.append(f"重试时跳过 {quarantined} 项历史推理状态")
    attempt = tokens("attempt")
    if attempt and attempt > 1:
        parts.append(f"第 {attempt} 次尝试")
    status = {"failed": "失败", "cancelled": "已取消", "stream_fallback": "流兼容回退",
              "empty_fallback": "空响应回退"}.get(payload.get("status"))
    if status:
        parts.append(status)
    return " · ".join(parts)


# 任务列表渲染用的 ANSI 颜色 / 字符
# 不用 prompt_toolkit Style 是为了让任务列表跟 spinner / 文本走同一条 stdout 流,
# 避免分别用 prompt_toolkit Application 与 ANSI 写入的协调问题
_ANSI_RESET = "\033[0m"
_ANSI_WHITE = "\033[97m"         # 白色 (模型正式输出)
_ANSI_GREEN = "\033[32m"         # 绿色 (启动初始化)
_ANSI_DIM = "\033[2;90m"        # 灰色 dim (思考 / completed)
_ANSI_BLUE_BOLD = "\033[1;34m"  # 蓝色加粗 (in_progress 高亮)
_ANSI_BOLD = "\033[1m"           # 加粗 (汇总行)
_ANSI_YELLOW = "\033[33m"        # 黄色 (blocked)
_ANSI_RED = "\033[31m"           # 红色 (failed)
_ANSI_YELLOW_BOLD = "\033[1;33m" # 黄色加粗 (执行审批)

# 当前存活的 spinner。spinner 直接往 stdout 写、靠相对上移擦 footer（见 _Spinner
# 文档），外部"随手 print"会插进 footer 中间：提示和 footer 粘在同一行，spinner
# 退出重画正文时还会把同一段文本再打一遍。所以 spinner 存活期间的事件提示统一交给
# 它协调（见 _emit_progress_notice）。只登记 _Spinner：_PlainProgress 没有 footer，
# 直接打印不会打架。
_ACTIVE_SPINNER_LOCK = threading.RLock()
_ACTIVE_SPINNER: Optional["_Spinner"] = None
_LIVE_INPUT: LiveTurnInput | None = None


def _get_active_spinner() -> Optional["_Spinner"]:
    with _ACTIVE_SPINNER_LOCK:
        return _ACTIVE_SPINNER


def _set_active_spinner(spinner: Optional["_Spinner"]) -> None:
    global _ACTIVE_SPINNER
    with _ACTIVE_SPINNER_LOCK:
        _ACTIVE_SPINNER = spinner


def _emit_progress_notice(text: str, marker: str = "⟳") -> None:
    """在 spinner 存活期间安全地插一行提示，否则直接打印。

    很多 RunEvent（provider 重试、上下文压缩）恰好发生在 spinner 内部 —— 它们由
    "正在调用模型"的代码路径发出。直接 print 会和 footer 粘行并触发正文重画，所以
    这里优先交给 spinner 的 notice() 走同一条渲染通道。
    """
    spinner = _get_active_spinner()
    if spinner is not None:
        spinner.notice(text, marker=marker)
        return
    print(
        _colorize(f"\n  {marker} {text}\n", _ANSI_YELLOW, stream=sys.stdout),
        flush=True,
    )


def _supports_color(stream=None) -> bool:
    """仅在交互式终端启用颜色，并遵守 NO_COLOR / dumb 终端约定。"""
    stream = stream or sys.stdout
    if os.getenv("NO_COLOR") is not None or os.getenv("TERM", "").lower() == "dumb":
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError):
        return False


def _colorize(text: str, ansi: str, *, stream=None) -> str:
    return f"{ansi}{text}{_ANSI_RESET}" if _supports_color(stream) else text


def _remember_diagram(source, layout):
    if _LIVE_INPUT is not None:
        _LIVE_INPUT.composer.remember_diagram(source, layout)


def _model_text(text: str, *, stream=None) -> str:
    """把模型输出按 markdown 渲染成终端文本（正文白色，代码块 VS Code Dark+）。

    非流式路径用；流式路径由 _Spinner 持有的 MarkdownRenderer 增量渲染，两者
    共用 app.util.markdown 的同一套实现。
    """
    if not _supports_color(stream):
        return text
    return md.render(text, width_fn=_term_width, on_diagram=_remember_diagram)


def _thinking_text(text: str, *, stream=None) -> str:
    return _colorize(text, _ANSI_DIM, stream=stream)


def _approval_text(text: str, *, stream=None) -> str:
    """待审批工具调用使用黄色，审批菜单选项仍由 prompt_toolkit 保持蓝色。"""
    return _colorize(text, _ANSI_YELLOW_BOLD, stream=stream)


def _print_init(text: str = "", *, flush: bool = False) -> None:
    """渲染启动初始化信息；每行单独 reset，避免颜色泄漏到交互提示。"""
    rendered = _colorize(text, _ANSI_GREEN)
    print(rendered, flush=flush)


def _task_field(t, name: str):
    """从任务项读字段,兼容 Task dataclass(属性)和 snapshot dict(键)。"""
    if isinstance(t, dict):
        return t.get(name, "")
    return getattr(t, name, "")


def _truncate_task_content(content: str, max_chars: int = 60) -> str:
    """任务面板每行只占一行:超长 content(如退化单任务把整段 prompt 当任务)截断。

    取首行(模型偶尔把多行塞进 content),再按字符数截断加省略号,避免面板被
    整段用户问题撑成多行刷屏。
    """
    if not content:
        return content
    first_line = content.splitlines()[0].strip()
    if len(first_line) > max_chars:
        return first_line[:max_chars].rstrip() + "…"
    return first_line


def _truncate_task_reason(reason: str, max_chars: int = 160) -> str:
    """把失败/阻塞原因压成单行并限长，避免异常堆栈撑爆任务面板。"""
    if not reason:
        return "未记录失败原因"
    compact = " ".join(str(reason).split())
    if len(compact) > max_chars:
        return compact[:max_chars].rstrip() + "…"
    return compact


def _format_progress_bar(completed: int, total: int, width: int = 20) -> str:
    """生成进度条字符串。

    Args:
        completed: 已完成任务数
        total: 总任务数
        width: 进度条宽度（字符数）

    Returns:
        进度条字符串，例如：██████░░░░ 60% (3/5)
    """
    if total == 0:
        return "░" * width + " 0% (0/0)"

    percentage = completed / total
    filled = int(percentage * width)
    bar = "█" * filled + "░" * (width - filled)
    pct_text = f"{int(percentage * 100)}%"
    count_text = f"({completed}/{total})"

    return f"{bar} {pct_text} {count_text}"


def _generate_task_signature(tasks: list) -> str:
    """生成任务列表的签名，只基于稳定字段（ID、状态、内容），排除时间等变化字段。

    用于去重判断：只有任务真正变化（新增/删除/状态改变）时才重新打印面板。
    """
    if not tasks:
        return ""

    sig_parts = []
    for t in tasks:
        task_id = _task_field(t, "id") or ""
        status = _task_field(t, "status") or "pending"
        content = _task_field(t, "content") or ""
        # 只用 id + status + content 前100字符
        sig_parts.append(f"{task_id}:{status}:{content[:100]}")

    return "|".join(sig_parts)


def _format_task_lines(tasks) -> list[str]:
    """把任务列表渲染成多行字符串(已包含 ANSI 颜色)。

    既接受 TaskStore.all() 的 Task 对象(spinner 面板用),也接受
    TaskStore.snapshot() 的 dict 列表(RunEvent 收尾面板用)。

    格式参考 Claude Code 的任务面板:
        4 tasks (1 done, 1 in progress, 2 open)
          ✓ workspace 路径限制         (2.1s)   (灰色,已完成)
          ❯ 错误脱敏                    (running) (蓝色加粗,进行中)
          ○ 工具能力声明                (pending) (普通色,待办)
          ⊘ 被阻塞的任务                (黄色,blocked)
          ✗ 失败的任务                  (红色,failed)

        Progress: ██████░░░░ 60% (3/5)

        失败/阻塞任务下一行显示有界的 error 原因；未记录时明确提示。

    返回的每一行 *不* 含末尾换行,调用方决定怎么拼。
    任务为空时返回空列表(让调用方决定是否显示标题区)。
    """
    if not tasks:
        return []

    counts = {"completed": 0, "in_progress": 0, "pending": 0, "blocked": 0, "failed": 0}
    for t in tasks:
        st = _task_field(t, "status")
        if st in counts:
            counts[st] += 1

    parts = [
        f"{counts['completed']} done",
        f"{counts['in_progress']} in progress",
        f"{counts['pending']} open",
    ]
    if counts["blocked"]:
        parts.append(f"{counts['blocked']} blocked")
    if counts["failed"]:
        parts.append(f"{counts['failed']} failed")
    header = (
        f"{_ANSI_BOLD}{len(tasks)} tasks{_ANSI_RESET} ({', '.join(parts)})"
    )
    lines = [header]

    for t in tasks:
        st = _task_field(t, "status")
        content = _task_field(t, "content")
        content = _truncate_task_content(content)

        # 获取任务耗时（如果有）
        elapsed = _task_field(t, "elapsed_seconds")
        time_str = ""
        if elapsed and isinstance(elapsed, (int, float)) and elapsed > 0:
            time_str = f" ({_fmt_duration(elapsed)})"
        elif st == "in_progress":
            time_str = " (running)"
        elif st == "pending":
            time_str = " (pending)"

        if st == "completed":
            lines.append(f"  {_ANSI_DIM}✓ {content}{time_str}{_ANSI_RESET}")
        elif st == "in_progress":
            lines.append(f"  {_ANSI_BLUE_BOLD}❯ {content}{time_str}{_ANSI_RESET}")
        elif st == "blocked":
            reason = _truncate_task_reason(_task_field(t, "error"))
            lines.append(f"  {_ANSI_YELLOW}⊘ {content}{_ANSI_RESET}")
            lines.append(f"    {_ANSI_YELLOW}原因: {reason}{_ANSI_RESET}")
        elif st == "failed":
            reason = _truncate_task_reason(_task_field(t, "error"))
            lines.append(f"  {_ANSI_RED}✗ {content}{_ANSI_RESET}")
            lines.append(f"    {_ANSI_RED}原因: {reason}{_ANSI_RESET}")
        else:
            lines.append(f"  ○ {content}{time_str}")

    # 添加进度条（仅当有多个任务时）
    if len(tasks) > 1:
        completed = counts["completed"]
        total = len(tasks)
        progress_bar = _format_progress_bar(completed, total, width=20)
        lines.append(f"\n  {_ANSI_BOLD}Progress:{_ANSI_RESET} {progress_bar}")

    return lines


class _Spinner:
    """常驻底部状态行(footer) + 实时 token 计数 + 流式文本输出 + 任务列表面板。

    渲染策略(关键:footer 贯穿整个 turn 常驻屏幕最底部,正文在其上方滚动):
      1. 任务面板:每步内固定不变(模型用 todo_write 的更新发生在 create_message
         返回之后),首次绘制时一次性提交到滚动历史,之后不再重绘。
      2. footer:始终钉在屏幕最底部,持续闪动 + 实时刷新 token 计数(thinking
         阶段显示 ↑input,生成阶段显示 ↓output),直到 turn 结束才撤掉。
      3. 正文和推理先合并，在刷新周期或缓冲上限到达时统一输出；
         进度回调只更新指标，最终 usage 和退出收尾强制刷新。

    擦除的 *有界性* —— 这是不重影的关键:每次擦除只回收 footer 自己 + 当前那条
    还没换行的正文行(_line_buf),两者都至多几行,相对光标上移绝不越屏。已经
    换行滚走的正文永远不碰,所以不会出现旧实现"重打整段缓冲"导致的滚屏叠影。
    """

    def __init__(self, label: str, task_store=None, panel_state=None, *, render_interval: float = 0.05):
        self.label = label
        self._task_store = task_store  # None = 不显示任务面板
        # 跨 spinner 共享的面板去重状态({"last": <上次提交的面板签名>});
        # None 时退化为本 spinner 内自己去重(_tasks_committed)
        self._panel_state = panel_state
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._t0 = 0.0
        self._lock = threading.RLock()
        self._usage_source = object()
        self._metrics_final = False
        self._metrics: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
        self._any_text = False         # 整个 turn 是否出现过正文(决定退出收尾)
        self._any_thinking = False     # 是否出现过思考流(用于在思考→正文/摘要间分隔)
        self._line_buf = ""            # 当前还没换行的正文尾行(擦除/重画 footer 时要复原)
        self._tasks_committed = False  # 任务面板每步只提交一次
        self._frame_idx = 0
        self._footer_rows = 0          # 当前 footer 占用的屏幕行数(0 = 未绘制)
        self._render_interval = max(0.01, render_interval)
        self._last_render = float("-inf")
        self._running = False
        self._pending_stream: list[tuple[str, str]] = []
        self._pending_chars = 0
        # 流式 markdown 渲染器：跨 delta 保留代码块/表格/半截行的状态
        self._md = md.MarkdownRenderer(
            color=_supports_color(), width_fn=_term_width, on_diagram=_remember_diagram,
        )

    def __enter__(self) -> "_Spinner":
        self._t0 = time.monotonic()
        self._running = True
        _set_active_spinner(self)
        if _LIVE_INPUT is not None:
            _LIVE_INPUT.composer.activity = ""
        self._thread.start()
        return self

    def __exit__(self, *_) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        with self._lock:
            _set_active_spinner(None)
            self._running = False
            self._erase_footer()
            self._drain_stream()
            # 模型末尾常常不带换行，按行缓冲的最后一行要在这里补出来。
            trailing = self.flush_pending()
            if trailing:
                sys.stdout.write(trailing)
                self._line_buf += trailing
            self._commit_tasks()
            if self._any_text:
                # 正文已逐段 append 到历史:补足结尾换行 + 一个空行,不再打摘要
                if self._line_buf:
                    sys.stdout.write("\n")
                sys.stdout.write("\n")
            else:
                # 纯 tool_use / 无文本:保留任务面板 + 一行摘要。
                # 若只流过思考(没有正文),先换行收掉暗色尾行再打摘要。
                if self._any_thinking and self._line_buf:
                    sys.stdout.write("\n")
                if _LIVE_INPUT is None:
                    sys.stdout.write(f"  ✻ {self.label} ({self._fmt_status()})\n")
            sys.stdout.flush()

    def update(self, metrics: dict[str, int]) -> None:
        with self._lock:
            # 单个模型调用内 progress 应单调；若 Provider 在 final usage 给出更精确
            # 的较小值，仍允许 final 覆盖。是否 final 由显式字段标记。
            final = bool(metrics.get("final", False))
            incoming_in = int(metrics.get("input_tokens", 0) or 0)
            incoming_out = int(metrics.get("output_tokens", 0) or 0)
            self._metrics = {
                "input_tokens": incoming_in if final else max(
                    self._metrics["input_tokens"], incoming_in,
                ),
                "output_tokens": incoming_out if final else max(
                    self._metrics["output_tokens"], incoming_out,
                ),
            }
            self._metrics_final = final
            if _LIVE_INPUT is not None:
                _LIVE_INPUT.composer.record_usage(self._usage_source, self._metrics, final=final)
            if final or not self._running:
                self._render()

    def on_text(self, delta: str) -> None:
        self._queue_stream("text", delta)

    def _queue_stream(self, kind: str, delta: str) -> None:
        if not delta:
            return
        with self._lock:
            self._pending_stream.append((kind, delta))
            self._pending_chars += len(delta)
            if (not self._running or self._pending_chars >= 8192
                    or time.monotonic() - self._last_render >= self._render_interval):
                self._render()

    def _drain_stream(self) -> None:
        pending, self._pending_stream = self._pending_stream, []
        self._pending_chars = 0
        # 连续的同类片段一次交给渲染器；保留正文/推理的交错顺序。
        from itertools import groupby
        for kind, group in groupby(pending, key=lambda item: item[0]):
            delta = "".join(item[1] for item in group)
            if kind == "text":
                self._write_text(delta)
            else:
                self._write_thinking(delta)

    def _write_text(self, delta: str) -> None:
        if not delta:
            return
        with self._lock:
            # 思考流→正文的过渡:思考是暗色,正文是常色。换行收掉思考尾行 +
            # 空一行分隔,避免正文紧贴在灰字后面。只在首次出现正文时做一次。
            if self._any_thinking and not self._any_text:
                if self._line_buf:
                    sys.stdout.write("\n")
                sys.stdout.write("\n")
                self._line_buf = ""
            self._any_text = True

            # 流式语法高亮：可能缓冲整行后才吐出，写出去的长度与 delta 不等
            styled = self._process_streaming_highlight(delta)
            if styled:
                sys.stdout.write(styled)
                # _line_buf 必须与"屏幕上当前这条未换行的正文"逐字一致 —— footer
                # 擦除后要靠它原样复原。所以只能按实际写出的 styled 记账；按原始
                # delta 记会和缓冲错位，重画时把内容重复打一遍。
                if "\n" in styled:
                    self._line_buf = styled.rsplit("\n", 1)[1]
                else:
                    self._line_buf += styled

    def _process_streaming_highlight(self, delta: str) -> str:
        """把流式增量交给共享的 markdown 渲染器。"""
        return self._md.feed(delta)

    def notice(self, text: str, *, marker: str = "⟳") -> None:
        """在 footer 上方插一行提示（spinner 存活期间的安全打印通道）。

        外部直接 print 会插进 footer 中间：提示与 footer 粘在同一行，spinner 下一帧
        擦除 footer 时又按 ``_line_buf`` 复原正文，把同一段文本再打一遍（实测正文在
        屏幕上出现两次）。这里走和流式文本完全相同的通道 —— 先擦 footer、收掉未换行
        的正文尾行、打提示、再在新位置重画 footer。

        收尾行必须清空 ``_line_buf``：残留的尾行会在下次擦除时被重新打出来。
        """
        with self._lock:
            self._erase_footer()
            self._drain_stream()
            self._commit_tasks()
            self._close_partial_line()
            sys.stdout.write(
                _colorize(f"  {marker} {text}", _ANSI_YELLOW, stream=sys.stdout) + "\n"
            )
            self._draw_footer()
            sys.stdout.flush()

    def discard_text(self) -> None:
        """作废当前这条未换行的流式尾行（重试前调用）。

        重试会从头再流一遍：``_line_buf`` 若还留着残文，footer 擦除/重画时会把残文和
        新内容拼在同一行重复输出。已经写进终端的字符无法回滚，只能换行收尾，让重试
        内容从新一行开始（同时由 notice() 告知用户这段输出已作废）。
        """
        with self._lock:
            self._pending_stream.clear()
            self._pending_chars = 0
            self._md = md.MarkdownRenderer(color=_supports_color(), width_fn=_term_width, on_diagram=_remember_diagram)
            self._erase_footer()
            self._close_partial_line()
            self._draw_footer()
            sys.stdout.flush()

    def _close_partial_line(self) -> None:
        """把未换行的正文尾行收掉并清空缓冲。调用方必须已持有 ``self._lock``。"""
        if self._line_buf:
            sys.stdout.write("\n")
            self._line_buf = ""

    def flush_pending(self) -> str:
        """吐出渲染器里缓冲的残留（未闭合的表格/代码块、最后一行）。"""
        return self._md.flush()

    def on_thinking(self, delta: str) -> None:
        self._queue_stream("thinking", delta)

    def _write_thinking(self, delta: str) -> None:
        """流式打印思考(推理)过程,用暗色与正式答案区分。

        复用 on_text 的"擦 footer → append → 重画 footer"机制,但把每段增量包进
        dim 颜色码。_line_buf 里存的是带色码的字符串；计算软换行时色码不占列。
        """
        if not delta:
            return


        with self._lock:
            if not self._any_thinking:
                # 思考段起一个灰色标题,提示这是推理而非最终答案
                sys.stdout.write(_thinking_text("💭 思考\n"))
                self._any_thinking = True
            styled = _thinking_text(delta)
            sys.stdout.write(styled)
            if "\n" in delta:
                tail = delta.rsplit("\n", 1)[1]
                self._line_buf = _thinking_text(tail) if tail else ""
            else:
                self._line_buf += styled

    def _fmt_status(self) -> str:
        elapsed = time.monotonic() - self._t0
        out_t = self._metrics["output_tokens"]
        in_t = self._metrics["input_tokens"]
        if out_t > 0 and in_t > 0:
            return (
                f"{_fmt_duration(elapsed)} · in {_fmt_tokens(in_t)} tokens"
                f" · out {_fmt_tokens(out_t)} tokens"
            )
        if out_t > 0:
            return f"{_fmt_duration(elapsed)} · out ~{_fmt_tokens(out_t)} tokens"
        if in_t > 0:
            return f"{_fmt_duration(elapsed)} · in {_fmt_tokens(in_t)} tokens · out 等待中"
        return f"{_fmt_duration(elapsed)} · token 等待中"

    def _task_lines(self) -> list[str]:
        """从 task_store 取最新快照,渲染成行列表。store=None 或空时返回 []。"""
        if self._task_store is None:
            return []
        return _format_task_lines(self._task_store.turn_tasks())

    def _commit_tasks(self) -> None:
        """一次性把任务面板打印到滚动历史(每步只调一次)。空任务则什么都不打。

        面板在一个步骤内不会变(todo_write 的更新发生在 create_message 之后),
        所以提交一次即可,无需像旧实现那样每帧重绘。调用前必须已 _erase_footer,
        否则会把面板打在 footer 中间。

        去重:一次 chat 会起多个 spinner(planning / thinking / compacting),
        若每个都提交一次面板就会重复刷屏。用跨 spinner 共享的 _panel_state 记住
        上次已提交的面板签名,内容没变就跳过,只在任务状态真正变化时才重新打印。
        """
        if self._tasks_committed:
            return
        self._tasks_committed = True
        task_lines = self._task_lines()
        if not task_lines:
            if self._panel_state is not None:
                self._panel_state["last"] = None
            return
        # 跨 spinner 去重:面板签名与上次相同则不重复提交
        # 签名只基于任务状态和内容，排除会变化的时间字段
        if self._panel_state is not None:
            tasks = self._task_store.turn_tasks() if self._task_store else []
            signature = _generate_task_signature(tasks)
            if signature == self._panel_state.get("last"):
                return
            self._panel_state["last"] = signature
        for line in task_lines:
            sys.stdout.write(line + "\n")
        sys.stdout.write("\n")  # 面板与下方内容留一行间隔
        sys.stdout.flush()

    def _render(self) -> None:
        """擦旧 footer → (首次)提交任务面板 → 重画 footer。供动画 / token 刷新调用。"""
        self._erase_footer()
        self._commit_tasks()
        self._drain_stream()
        self._draw_footer()
        sys.stdout.flush()
        self._last_render = time.monotonic()

    def _draw_footer(self) -> None:
        """在正文下方画 footer,记录其占用行数,供 _erase_footer 复原。

        若当前有未换行尾行(_line_buf),先写一个 \\n 把 footer 推到下一行,避免
        footer 跟正文挤在同一行;否则光标已在行首,直接画。这个 \\n 只是 _line_buf
        与 footer 之间的边界,不额外占一整屏行 —— 擦除时不计入上移行数。
        """
        if _LIVE_INPUT is not None:
            _LIVE_INPUT.composer.phase = self.label
            _LIVE_INPUT.composer.record_usage(
                self._usage_source, self._metrics, final=self._metrics_final,
            )
            _LIVE_INPUT.invalidate()
            return
        term_width = _term_width()
        if self._line_buf:
            sys.stdout.write("\n")
        frame = _SPINNER_FRAMES[self._frame_idx % len(_SPINNER_FRAMES)]
        spinner_line = f"  {frame} {self.label}… ({self._fmt_status()})"
        sys.stdout.write(spinner_line)
        self._footer_rows = _wrapped_line_rows(spinner_line, term_width)

    def _erase_footer(self) -> None:
        """擦掉 footer,并把光标复原到正文尾行末尾,准备继续 append。

        光标此刻在 footer 末行末尾。从正文尾行(_line_buf)起点到 footer 末行,
        共占 lb_rows + footer_rows 个屏幕行(_draw_footer 里那个 \\n 只是边界,
        不额外占一整屏行),光标在最后一行,故上移 lb_rows + footer_rows - 1
        行即到正文尾行行首,清屏到末,再重打 _line_buf 把光标送回正文末尾。

        所有相对上移都 *有界*(footer 1~2 行 + 一条正文行),即使屏幕滚动也不越界
        —— 已换行滚走的正文从不触碰,这正是它稳、而旧实现重打整段文本会失效的原因。
        """
        if self._footer_rows <= 0:
            return
        term_width = _term_width()
        lb_rows = _wrapped_line_rows(self._line_buf, term_width) if self._line_buf else 0
        up = lb_rows + self._footer_rows - 1
        sys.stdout.write("\r")
        if up > 0:
            sys.stdout.write(f"\033[{up}A")
        sys.stdout.write("\033[J")
        if self._line_buf:
            sys.stdout.write(self._line_buf)
        self._footer_rows = 0

    def _run(self) -> None:
        while not self._stop.wait(self._render_interval):
            with self._lock:
                self._frame_idx += 1
                self._render()


class _PlainProgress:
    """非 TTY 时的退化实现 —— 不打动画，但仍支持流式文本和最终 token 摘要。"""

    def __init__(self, label: str):
        self.label = label
        self._t0 = 0.0
        self._metrics: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
        self._text_started = False
        self._thinking_started = False
        self._partial_line = False  # 是否有未换行的流式输出

    def __enter__(self) -> "_PlainProgress":
        self._t0 = time.monotonic()
        print(f"  ✻ {self.label}…", flush=True)
        return self

    def notice(self, text: str, *, marker: str = "⟳") -> None:
        """非 TTY 下的提示：没有 footer 要协调，收掉半行后直接打印即可。"""
        if self._partial_line:
            sys.stdout.write("\n")
            self._partial_line = False
        print(
            _colorize(f"  {marker} {text}", _ANSI_YELLOW, stream=sys.stdout),
            flush=True,
        )

    def discard_text(self) -> None:
        """作废未换行的半截输出（重试会重流一遍，接着打会粘成一行）。"""
        if self._partial_line:
            sys.stdout.write("\n")
            self._partial_line = False
            sys.stdout.flush()

    def __exit__(self, *_) -> None:
        elapsed = time.monotonic() - self._t0
        out_t = self._metrics["output_tokens"]
        suffix = f" · out {_fmt_tokens(out_t)} tokens" if out_t else ""
        if self._text_started or self._thinking_started:
            sys.stdout.write("\n\n")
            sys.stdout.flush()
        print(f"  ✻ {self.label} ({_fmt_duration(elapsed)}{suffix})", flush=True)

    def update(self, metrics: dict[str, int]) -> None:
        self._metrics = {
            "input_tokens": int(metrics.get("input_tokens", 0) or 0),
            "output_tokens": int(metrics.get("output_tokens", 0) or 0),
        }

    def on_thinking(self, delta: str) -> None:
        if not delta:
            return
        if not self._thinking_started:
            self._thinking_started = True
            sys.stdout.write("\n" + _thinking_text("💭 思考\n"))
        sys.stdout.write(_thinking_text(delta))
        sys.stdout.flush()

    def on_text(self, delta: str) -> None:
        if not delta:
            return
        if not self._text_started:
            self._text_started = True
            # 思考流后接正文:先空一行把灰字推开
            sys.stdout.write("\n\n" if self._thinking_started else "\n")
        sys.stdout.write(_model_text(delta))
        self._partial_line = not delta.endswith("\n")
        sys.stdout.flush()


def _make_progress(task_store=None):
    """构造 progress 工厂(传给 AgentSession.progress)。

    把 task_store 通过闭包注入到 _Spinner,让它在重绘时能拿到最新任务列表。
    分成工厂是因为 AgentSession 需要的 progress 签名是 Callable[[label], CM],
    不能直接接受 task_store 参数。

    一次 chat 内会创建多个 spinner(planning / 每个 task 的 thinking /
    compacting),若每个 spinner 都提交一次任务面板,面板就被重复打印 5~6 次。
    用一个跨 spinner 共享的 `panel_state` 记住"上次提交的面板签名",只有面板
    内容真正变化时才重新提交,消除重复噪音。

    返回 (progress_fn, panel_state):progress_fn 供 AgentSession 用,panel_state
    供 _print_run_event 等外部路径复用同一去重状态。
    """
    panel_state = {"last": None}  # 跨 spinner 共享:上次已提交的面板签名

    @contextmanager
    def _progress(label: str):
        if sys.stdout.isatty():
            with _Spinner(label, task_store=task_store, panel_state=panel_state) as s:
                yield s
        else:
            with _PlainProgress(label) as p:
                yield p
    return _progress, panel_state


# 兼容旧调用:模块顶层仍提供一个无 task_store 的默认 _progress
_progress = _make_progress(None)


def _resolve_ws_path(path_str: str):
    """审批前只解析 workspace 内路径，禁止预览阶段读取外部文件。"""
    try:
        from app.tools.builtin.files import _resolve_within_workspace
        return _resolve_within_workspace(path_str)
    except Exception:
        return None


def _render_pre_approval_diff(path_str: str, old_content: str, new_content: str,
                              is_new: bool) -> None:
    """审批前渲染彩色 diff + 拉 VS Code diff。old/new 已知,不需执行工具。"""
    from app.util import diff as _diff

    if old_content == new_content:
        return
    is_delete = bool(old_content) and not new_content
    added, removed = _diff.diff_stats(old_content, new_content)
    width = min(_term_width(), 120)
    print(flush=True)
    print(_diff.render_header(path_str, is_new, added, removed, is_delete=is_delete),
          flush=True)
    body = _diff.render_color_diff(old_content, new_content, width=width)
    if body:
        print(body, flush=True)
    print(flush=True)
    # 记住句柄:用户允许/拒绝后关掉这个 diff tab(见 _close_active_vscode_diff)
    _register_vscode_diff(_diff.launch_vscode_diff(old_content, new_content, path_str))


# 当前打开着的 VS Code diff 句柄(edit_file/write_file 审批期间)。
# 用户做出选择后由 _close_active_vscode_diff() terminate 掉,关闭 diff tab。
_ACTIVE_VSCODE_DIFFS: list = []


def _register_vscode_diff(handle) -> None:
    if handle is not None:
        _ACTIVE_VSCODE_DIFFS.append(handle)


def _close_active_vscode_diff() -> None:
    """关闭审批期间打开的所有 VS Code diff tab(允许/拒绝后调用)。"""
    from app.util import diff as _diff
    while _ACTIVE_VSCODE_DIFFS:
        _diff.close_vscode_diff(_ACTIVE_VSCODE_DIFFS.pop())


def _render_write_file(tool_input: dict) -> None:
    """把 write_file 的改动渲染成彩色 diff 打到终端(在审批菜单之前调用)。

    读旧内容(文件不存在则视为新建),和 tool_input.content 做行级 diff。
    此刻磁盘上还是旧内容,新内容在 tool_input 里,所以同时具备旧/新两份。
    任何异常都吞掉,退化为不打 diff —— diff 是锦上添花,不该打断工具流程。
    """
    try:
        path_str = tool_input.get("path", "")
        new_content = tool_input.get("content", "") or ""
        if not path_str:
            return
        path = _resolve_ws_path(path_str)
        if path is None:
            return
        is_new = not path.exists()
        old_content = "" if is_new else path.read_text(encoding="utf-8", errors="replace")
        _render_pre_approval_diff(path_str, old_content, new_content, is_new)
    except Exception:
        return


def _render_edit_file(tool_input: dict) -> None:
    """把 edit_file 的局部替换渲染成彩色 diff(审批前调用)。

    在内存里模拟 _edit_file 的替换逻辑(old_str→new_str,空 old_str=末尾追加),
    算出替换后的完整内容,与旧内容做 diff。不真正写盘。old_str 不唯一 / 找不到
    时不显示 diff(交给工具执行时报错给模型)。

    读取必须与工具本身一致:保留原始换行符。否则 CRLF 文件的 diff 会被整片
    显示成"每行都改了",用户批准的依据就是假的。
    """
    try:
        path_str = tool_input.get("path", "")
        if not path_str:
            return
        path = _resolve_ws_path(path_str)
        if path is None:
            return
        if not path.exists() or not path.is_file():
            return
        from app.tools.builtin.files import read_text_preserving
        old_content = read_text_preserving(path)
        old_str = tool_input.get("old_str", "")
        new_str = tool_input.get("new_str", "")
        if old_str == "":
            new_content = old_content + new_str
        else:
            if old_content.count(old_str) == 0 and "\r\n" in old_content and "\r\n" not in old_str:
                # 与 _edit_file 相同的 CRLF 归一:模型给 LF 版本时按文件风格匹配。
                old_str = old_str.replace("\r\n", "\n").replace("\n", "\r\n")
                new_str = new_str.replace("\r\n", "\n").replace("\n", "\r\n")
            if old_content.count(old_str) != 1:
                return  # 不唯一 / 未命中:执行时会报错,这里不猜
            new_content = old_content.replace(old_str, new_str, 1)
        _render_pre_approval_diff(path_str, old_content, new_content, is_new=False)
    except Exception:
        return


# shell 命令改文件的"执行前快照"。
# _SHELL_TREE_BEFORE:执行前整棵 workspace 的文件内容快照(不依赖解析命令,
#   任何写文件方式 —— 重定向 / sed / python -c / heredoc —— 落盘后都能比对出来)。
#   仓库过大时为 None,退化到窄路径 _SHELL_TARGETS(靠命令解析)。
_SHELL_TREE_BEFORE: dict[str, str] | None = None
_SHELL_TARGETS: dict[str, str] = {}


def _snapshot_shell_targets(tool_input: dict) -> None:
    """shell 执行前:抓拍 workspace 快照;仓库过大时退化为解析命令目标。"""
    global _SHELL_TREE_BEFORE
    from app.util import diff as _diff

    _SHELL_TREE_BEFORE = None
    _SHELL_TARGETS.clear()
    try:
        from app.config.loader import workspace_root
        root = workspace_root()
        # 首选:整棵树快照(与命令写法无关)
        _SHELL_TREE_BEFORE = _diff.snapshot_tree(root)
        if _SHELL_TREE_BEFORE is not None:
            return
        # 退化:仓库太大,只快照命令里能解析出的写入目标
        command = tool_input.get("command", "") or ""
        from pathlib import Path
        for t in _diff.shell_write_targets(command):
            p = Path(t)
            if not p.is_absolute():
                p = root / p  # shell 的 cwd 是 workspace_root
            _SHELL_TARGETS[str(p)] = _diff.read_text_safe(p)
    except Exception:
        _SHELL_TREE_BEFORE = None
        _SHELL_TARGETS.clear()


def _emit_file_diff(path_str, old, new, is_new, width) -> None:
    """打印单个文件的头 + 彩色 diff,并(可选)拉 VS Code diff。"""
    from app.util import diff as _diff

    is_delete = bool(old) and not new
    added, removed = _diff.diff_stats(old, new)
    print(flush=True)
    print(_diff.render_header(path_str, is_new, added, removed, is_delete=is_delete),
          flush=True)
    body = _diff.render_color_diff(old, new, width=width)
    if body:
        print(body, flush=True)
    print(flush=True)
    _diff.launch_vscode_diff(old, new, path_str)


def _render_shell_diff() -> None:
    """shell 执行后:比对执行前快照,把真正落盘的改动打成彩色 diff。"""
    import os as _os

    from app.util import diff as _diff

    _MAX_FILES_SHOWN = 10  # 一条命令改动过多文件时,只详列前 N 个
    try:
        width = min(_term_width(), 120)
        change_count = 0
        if _SHELL_TREE_BEFORE is not None:
            # 全量快照路径:再拍一次,diff 出所有变化的文件
            from app.config.loader import workspace_root
            after = _diff.snapshot_tree(workspace_root())
            changes = _diff.diff_snapshots(_SHELL_TREE_BEFORE, after)
            change_count = len(changes)
            for path_str, old, new, is_new in changes[:_MAX_FILES_SHOWN]:
                _emit_file_diff(path_str, old, new, is_new, width)
            extra = len(changes) - _MAX_FILES_SHOWN
            if extra > 0:
                print(f"  … 另有 {extra} 个文件改动(未详列)", flush=True)
        elif _SHELL_TARGETS:
            # 窄路径:只比对解析出的目标
            for path_str, old in _SHELL_TARGETS.items():
                new = _diff.read_text_safe(path_str)
                if new == old:
                    continue
                is_new = (old == "") and _os.path.exists(path_str)
                _emit_file_diff(path_str, old, new, is_new, width)
                change_count += 1
    except Exception:
        pass
    finally:
        _reset_shell_snapshot()


def _reset_shell_snapshot() -> None:
    global _SHELL_TREE_BEFORE
    _SHELL_TREE_BEFORE = None
    _SHELL_TARGETS.clear()


def _print_tool_result(ev) -> None:
    from app.util.tool_display import ToolOutputView, render_tool_result
    composer = getattr(_LIVE_INPUT, "composer", None)
    record = getattr(composer, "record_tool_output", None)
    number = record(ToolOutputView.from_event(ev), workspace_root()) if record else None
    block = render_tool_result(ev.tool_name, ev.tool_input, ev.tool_output,
          error=ev.tool_error, elapsed=ev.elapsed_seconds, width=min(_term_width(), 120),
          colorize_marker=lambda marker, failed: _colorize(marker, _ANSI_RED if failed else _ANSI_GREEN),
          output_number=number)
    print(block, flush=True)


def _finish_tool_preview(ev: TurnEvent | RunEvent) -> None:
    if ev.tool_name in {"write_file", "edit_file", "edit_file_outside_workspace"} and ev.kind in {
        "tool_result", "tool_denied", "tool_cancelled", run_events.TOOL_COMPLETED, run_events.TOOL_DENIED,
    }:
        _close_active_vscode_diff()


def _print_cancelled_tool(ev: TurnEvent | RunEvent) -> None:
    phase = {
        "verification_approval_cancelled": "（验证命令审批取消）",
        "integration_approval_cancelled": "（应用补丁审批取消）",
    }.get(ev.reason, "")
    _emit_progress_notice(f"工具已中断：{ev.tool_name}{phase}")


def _print_event(ev: TurnEvent) -> None:
    _finish_tool_preview(ev)
    if ev.kind == "tool_call":
        if _LIVE_INPUT is not None:
            from app.util.tool_display import activity_label
            _LIVE_INPUT.composer.activity = f"执行 {activity_label(ev.tool_name, ev.tool_input)}"
            _LIVE_INPUT.invalidate()
        if ev.tool_name == "write_file":
            _render_write_file(ev.tool_input or {})
        elif ev.tool_name == "edit_file":
            _render_edit_file(ev.tool_input or {})
        elif ev.tool_name == "shell":
            _snapshot_shell_targets(ev.tool_input or {})
        # 不在这里打印 tool_use，审批对话框会显示详细信息
    elif ev.kind == "tool_result":
        _print_tool_result(ev)
        if ev.tool_name == "shell" and not ev.tool_error:
            _render_shell_diff()
    elif ev.kind == "tool_denied":
        print(_approval_text(f"    [denied] 已拒绝 {ev.tool_name}"), flush=True)
    elif ev.kind == "tool_cancelled":
        _print_cancelled_tool(ev)
    elif ev.kind == "progress":
        _emit_progress_notice(ev.text, marker="→")
    elif ev.kind == "text":
        print(f"\n{_model_text(ev.text)}\n", flush=True)


def _print_run_event(ev: RunEvent, panel_state: dict | None = None) -> None:
    """把编排路径的 RunEvent 渲染到终端。

    分工(与 spinner 配合,见 6.1):
      - message_delta:模型文本若没被 spinner 流式打印过(text_streamed=False),
        在这里补打;已流式过的不会再发 message_delta,避免重复。
      - tool_requested / tool_completed / tool_denied:工具调用在 spinner 退出后
        发生,直接打到 stdout。
      - plan_created / task_started:轻量进度提示。
      - plan_updated / task_updated:保留计划变更和失败/阻塞，普通状态留在面板。
      - run_completed / run_failed:打最终任务面板(snapshot)+ 失败原因。

    panel_state 供去重:与 spinner 内部的 _commit_tasks 共享同一签名字典,
    避免 RUN_COMPLETED/RUN_FAILED 又重复打印面板。
    """
    kind = ev.kind
    if kind == "tree_update":
        p = ev.payload
        print(f"  ↳ {p['transition']} · {p.get('role') or 'root'} / {p.get('profile') or '默认模型'}"
              f" · 已用 {p['used']['rounds']} 轮、{p['used']['tools']} 次工具、{p['used']['tokens']} tokens"
              f" · 冻结 {p['frozen']['tokens']} tokens", flush=True)
        return
    if kind == "collaboration_update":
        from app.agent.collaboration import display
        p = ev.payload
        label = {"peer.accepted": "同级消息已接收", "peer.consumed": "同级消息已读",
                 "peer.waiting": "等待同级回复", "peer.wait_ended": "结束同级等待",
                 "plan.rejected": "计划变更已拒绝", "plan.superseded": "计划提案已失效",
                 "peer.undeliverable": "同级消息未送达", "plan.proposed": "计划提案待审核",
                 "plan.revised": "计划调整", "plan.patched": "计划补丁已提交"}.get(p["transition"], p["transition"])
        detail = (f"v{p['revision']} · {p['reason']} · 影响任务 {p['affected']} · 原交付仍须按回执核验"
                  if "revision" in p else f"{p.get('task_id') or '-'} · {p['message_id']}")
        print(f"  ↳ {label} · {display(detail)}", flush=True)
        return
    child_event = ev.payload.get("child_event")
    if _LIVE_INPUT is not None and child_event:
        activity = {
            run_events.SUBAGENT_PROGRESS: "生成中",
            run_events.APPROVAL_REQUIRED: "等待审批",
            run_events.TOOL_COMPLETED: "整理工具结果",
            run_events.TOOL_DENIED: "工具请求未获批准",
        }.get(kind)
        if kind == run_events.TOOL_REQUESTED:
            from app.util.tool_display import activity_label
            activity = f"执行 {activity_label(ev.tool_name, ev.tool_input)}"
        if activity is not None:
            _LIVE_INPUT.composer.update_subagent(ev.payload, activity=activity)
            _LIVE_INPUT.invalidate()
    if kind in {run_events.SUBAGENT_PROGRESS_REPORT, run_events.SUBAGENT_QUESTION,
                run_events.SUBAGENT_QUESTION_RESOLVED}:
        from app.agent.collaboration import display
        p = ev.payload
        label = display(f"{p.get('task_id') or '-'} / {p['child_run_id'][-12:]}")
        if kind == run_events.SUBAGENT_PROGRESS_REPORT:
            activity = display(p["summary"])
        elif kind == run_events.SUBAGENT_QUESTION:
            activity = f"等待主 Agent 答复 · {p['question_id']}"
        else:
            status = {"answer": "已答复，待确认" if p.get("seq") else "已答复",
                      "consumed": "子任务已收到答复", "blocked": "阻塞", "cancelled": "取消",
                      "expired": "超时", "budget_exhausted": "预算不足"}[p["status"]]
            activity = f"{status} · {p['elapsed_seconds']:.1f}s"
        if _LIVE_INPUT is not None:
            _LIVE_INPUT.composer.update_subagent(p, activity=activity)
            _LIVE_INPUT.invalidate()
        print(f"  ↳ [{label}] {activity}", flush=True)
        return
    if kind == run_events.SUBAGENT_PROGRESS:
        return
    if child_event and kind in {
        run_events.RUN_STARTED, run_events.RUN_COMPLETED, run_events.RUN_FAILED,
        run_events.PLAN_CREATED, run_events.PLAN_UPDATED, run_events.TASK_UPDATED,
    }:
        return  # 子 run 不渲染为父任务完成面板。
    if kind == run_events.CONTEXT_PLAN:
        return  # 请求计划按需通过 /context 查看。
    _finish_tool_preview(ev)
    if _LIVE_INPUT is not None and kind in {run_events.SUBAGENT_STARTED, run_events.SUBAGENT_COMPLETED}:
        _LIVE_INPUT.composer.update_subagent(ev.payload)
        _LIVE_INPUT.invalidate()
    if kind == run_events.SUBAGENT_STARTED:
        p = ev.payload
        print(f"  ↳ 子 Agent {p.get('subagent_id')} [{p.get('role')}] 开始", flush=True)
    elif kind == run_events.SUBAGENT_COMPLETED:
        p = ev.payload
        print(f"  ↳ 子 Agent {p.get('subagent_id')}: {p.get('execution_status', p.get('status'))}"
              f" · 交付: {p.get('delivery_status', 'none')}", flush=True)
    elif kind == run_events.PLAN_FALLBACK:
        print(f"  ⚠ 规划降级: {ev.text}", flush=True)
    elif kind == run_events.MESSAGE_DELTA:
        if ev.text:
            print(f"\n{_model_text(ev.text)}\n", flush=True)
    elif kind == run_events.TOOL_REQUESTED:
        if _LIVE_INPUT is not None and not child_event:
            from app.util.tool_display import activity_label
            _LIVE_INPUT.composer.activity = f"执行 {activity_label(ev.tool_name, ev.tool_input)}"
            _LIVE_INPUT.invalidate()
        # 这里只做审批前 diff / shell 快照；黄色 tool_use 由紧随其后的
        # APPROVAL_REQUIRED 统一输出，免审批工具不冒充审批内容。
        if ev.tool_name == "write_file":
            _render_write_file(ev.tool_input or {})
        elif ev.tool_name in ("edit_file", "edit_file_outside_workspace"):
            _render_edit_file(ev.tool_input or {})
        elif ev.tool_name == "shell":
            _snapshot_shell_targets(ev.tool_input or {})
    elif kind == run_events.APPROVAL_REQUIRED:
        action = ev.payload.get("approval_action") or ev.tool_name
        # 审批对话框会显示详细信息，这里不再重复打印
        pass
    elif kind == run_events.TOOL_COMPLETED:
        _print_tool_result(ev)
        if ev.tool_name == "shell" and not ev.tool_error:
            _render_shell_diff()
    elif kind == run_events.TOOL_DENIED:
        print(_approval_text(f"    [denied] 已拒绝 {ev.tool_name}"), flush=True)
    elif kind == "tool_cancelled":
        _print_cancelled_tool(ev)
    elif kind == run_events.MODE_SELECTED:
        mode = (ev.payload or {}).get("mode", "")
        print(f"  · 执行模式: {mode}", flush=True)
    elif kind == run_events.PLAN_CREATED:
        tasks = ev.payload.get("tasks", [])
        if len(tasks) > 1:  # 单任务计划不值得打面板,省噪音
            # 只打印计划摘要，不打整个任务面板，让第一个 spinner 负责打印
            # 这样避免了 PLAN_CREATED 后紧接着第一个任务开始时重复打印
            print(f"\n  ✻ 计划:{len(tasks)} 个子任务", flush=True)
            # 不更新 panel_state，让 spinner 的第一次 _commit_tasks 正常打印
    elif kind == run_events.PLAN_UPDATED:
        _emit_progress_notice(ev.text, marker="✻")
    elif kind == run_events.TASK_UPDATED and ev.task_status in {"blocked", "failed"} and not ev.payload.get("added"):
        from app.agent.progress import progress_line

        task = next((task for task in ev.payload.get("tasks", []) if task["id"] == ev.task_id), {})
        title = progress_line(task.get("content") or ev.task_id, 72)
        reason = progress_line(task.get("error") or ev.text)
        label = "任务受阻" if ev.task_status == "blocked" else "任务失败"
        _emit_progress_notice(f"{label}：{title}" + (f" — {reason}" if reason else ""), marker="⚠")
    elif kind == run_events.RUN_COMPLETED:
        tasks = ev.payload.get("tasks", [])
        if len(tasks) > 1:
            task_lines = _format_task_lines(tasks)
            # 去重:与 spinner 内 _commit_tasks 共享 panel_state,签名相同则跳过
            if panel_state is not None:
                signature = "\n".join(task_lines)
                if signature == panel_state.get("last"):
                    return  # 已在 spinner 内打印过,不重复
                panel_state["last"] = signature
            print("  ✻ 完成:", flush=True)
            for line in task_lines:
                print(line, flush=True)
            print(flush=True)
    elif kind == run_events.PROVIDER_RETRY:
        # 重试提示恰好发生在 spinner 内部（模型调用还没返回），不能直接 print：
        # 会和 footer 粘在同一行，并让 spinner 把同一段正文重画一遍。
        _emit_progress_notice(ev.text)
    elif kind == run_events.RUN_FAILED:
        print(f"\n  ⚠ {ev.text}", flush=True)
        tasks = ev.payload.get("tasks", [])
        if len(tasks) > 1:
            task_lines = _format_task_lines(tasks)
            # 去重:与 spinner 内 _commit_tasks 共享 panel_state
            if panel_state is not None:
                signature = "\n".join(task_lines)
                if signature == panel_state.get("last"):
                    return  # 已打印过,不重复
                panel_state["last"] = signature
            for line in task_lines:
                print(line, flush=True)
        print(flush=True)
    elif kind == run_events.CONTEXT_BUDGET_WARNING:
        rep = ev.payload or {}
        pct = int(rep.get("usage_ratio", 0) * 100)
        _emit_progress_notice(
            f"上下文已用 ~{pct}%(下个稳定点将压缩旧历史)", marker="ⓘ",
        )
    elif kind == run_events.CONTEXT_COMPACTION_STARTED:
        if _LIVE_INPUT is not None:
            _LIVE_INPUT.composer.activity = "压缩上下文"
            _LIVE_INPUT.invalidate()
        _emit_progress_notice("压缩上下文 …", marker="✻")
    elif kind == run_events.CONTEXT_COMPACTION_PROGRESS:
        p = dict(ev.payload)
        received_at = time.monotonic()

        def detail():
            # 网络进度事件只每 5 秒发送一次；显示计时由每帧本地时钟推进。
            delta = max(0, time.monotonic() - received_at)
            elapsed = p['elapsed_seconds'] + delta
            remaining = max(0, p['remaining_seconds'] - delta)
            text = (f"压缩上下文 · 第 {p['round']} 轮 · 分片 {p['chunk']}/{p['chunks']}"
                    f" · 已用 {_fmt_duration(elapsed)}"
                    f" · 剩余 {_fmt_duration(remaining)}")
            if p.get("parallel", 1) > 1:
                text = text.replace(f"分片 {p['chunk']}/{p['chunks']}",
                                    f"分片完成 {p.get('completed', 0)}/{p['chunks']} · 并发 {p['parallel']}")
            if p.get("phase") == "retry":
                text += f" · 网络重试 {p.get('retry', 1)}"
            elif p.get("attempt", 1) > 1:
                text += " · 重试摘要格式"
            return text

        if _LIVE_INPUT is not None:
            _LIVE_INPUT.composer.activity = detail
            _LIVE_INPUT.invalidate()
        else:
            _emit_progress_notice(detail(), marker="✻")
    elif kind == run_events.CONTEXT_COMPACTION_COMPLETED:
        p = ev.payload or {}
        before, after = p.get("token_before"), p.get("token_after")
        if _LIVE_INPUT is not None:
            _LIVE_INPUT.composer.activity = ""
            _LIVE_INPUT.invalidate()
        detail = (f"约 {before:,} → {after:,} tokens"
                  if isinstance(before, (int, float)) and isinstance(after, (int, float))
                  else "token 用量未返回")
        parts = [("摘要", "summary_tokens"), ("受保护内容", "protected_tokens"),
                 ("近期原文", "recent_tokens"), ("system/工具", "fixed_tokens")]
        if all(isinstance(p.get(key), int) for _, key in parts):
            detail += "；" + " · ".join(f"{label} {p[key]:,}" for label, key in parts)
        _emit_progress_notice(
            f"上下文压缩完成（{detail}）", marker="✓",
        )
    elif kind == run_events.CONTEXT_COMPACTION_FAILED:
        if _LIVE_INPUT is not None:
            _LIVE_INPUT.composer.activity = ""
            _LIVE_INPUT.invalidate()
        _emit_progress_notice(f"上下文压缩跳过:{ev.text}", marker="⚠")
    # ── Loop Engineering 事件 ──
    elif kind in run_events.REVIEW_EVENTS:
        _emit_progress_notice(ev.text, marker="→")
    elif kind == run_events.LOOP_STARTED:
        p = ev.payload or {}
        print(f"  ✻ Loop 开始: {ev.text}", flush=True)
        budgets = p.get("budgets", {})
        print(f"    预算: {budgets.get('max_iterations')}轮 / "
              f"{budgets.get('max_tool_calls')}次工具 / "
              f"{budgets.get('max_runtime_minutes')}分钟", flush=True)
    elif kind == run_events.LOOP_ITERATION_STARTED:
        print(f"  → Iteration {ev.payload.get('iteration')}", flush=True)
    elif kind == run_events.WORKTREE_PREPARED:
        print(f"  ✓ {ev.text}", flush=True)
    elif kind == run_events.VERIFICATION_STARTED:
        print(f"  ✻ {ev.text}", flush=True)
    elif kind == run_events.VERIFICATION_COMPLETED:
        p = ev.payload or {}
        status = p.get("status", "")
        emoji = "✓" if status == "pass" else "✗"
        print(f"  {emoji} {ev.text}", flush=True)
        checks = p.get("checks", [])
        if checks and status != "pass":
            for c in checks[:3]:  # 只打前 3 个,避免刷屏
                print(f"    · [{c.get('status')}] {c.get('name')}: {c.get('summary', '')[:80]}", flush=True)
    elif kind == run_events.REPAIR_PLANNED:
        print(f"  ⚙ {ev.text}", flush=True)
    elif kind == run_events.LOOP_COMPLETED:
        print(f"\n  ✓ {ev.text}", flush=True)
        p = ev.payload or {}
        if p.get("diff_summary"):
            print(f"    改动: {p['diff_summary'][:200]}", flush=True)
    elif kind == run_events.LOOP_FAILED:
        print(f"\n  ✗ {ev.text}", flush=True)
    elif kind == run_events.LOOP_BLOCKED:
        print(f"\n  ⊘ {ev.text}", flush=True)
    elif kind == run_events.LOOP_BUDGET_EXHAUSTED:
        print(f"\n  ⏱ {ev.text}", flush=True)


# 工具按用途分组，供 /tools 与启动横幅的"能力概览"共用。
# 分组的唯一目的是让人一眼看出"这个会话能对世界做什么"，而不是罗列名字。
_TOOL_GROUPS: list[tuple[str, str, tuple[str, ...]]] = [
    ("读取", "读文件、看目录、搜代码、回看工具输出",
     ("read_file", "read_files", "list_dir", "code_search", "read_tool_output")),
    ("写入", "改文件、打补丁",
     ("write_file", "edit_file", "apply_patch")),
    ("执行", "跑命令、操作交互式终端",
     ("shell", "exec_command", "write_stdin", "terminal_open", "terminal_send", "terminal_close", "terminal_list")),
    ("网络", "搜索与抓取网页",
     ("web_search", "web_fetch")),
    ("交互", "请求确认、管理任务、加载 Skill",
     ("request_confirmation", "todo_write", "load_skill")),
]


def _group_tool_names(names: list[str]) -> list[tuple[str, list[str]]]:
    """把工具名按用途分组；未登记的工具归入"其他"，不丢弃。"""
    remaining = list(names)
    grouped: list[tuple[str, list[str]]] = []
    for label, _desc, members in _TOOL_GROUPS:
        hit = [name for name in remaining if name in members]
        if hit:
            grouped.append((label, hit))
            remaining = [name for name in remaining if name not in hit]
    if remaining:
        grouped.append(("其他", remaining))
    return grouped


def _tools_summary_line(tool_names: list[str], mcp_count: int = 0,
                        skill_total: int = 0, skill_enabled: int = 0) -> str:
    """启动横幅用的单行能力概览，替代平铺全部工具名。

    只给数量与分组，细节留给 /tools：十几个工具名平铺一行读起来很吃力，
    而且每次启动都占满整行宽度。
    """
    grouped = _group_tool_names(tool_names)
    parts = [f"{label} {len(names)}" for label, names in grouped]
    line = f"工具     : {len(tool_names)} 个（{' / '.join(parts)}）"
    if mcp_count:
        line += f" · MCP {mcp_count} 个 server"
    if skill_total:
        line += f" · Skill {skill_enabled}/{skill_total} 启用"
    line += "  — /tools 查看详情"
    return line


def _handle_tools_command(session: AgentSession | None, line: str) -> str:
    """处理 /tools：按用途列出可用工具、MCP server 与 Skill。"""
    parts = line.split()
    sub = parts[1].lower() if len(parts) > 1 else ""

    from app.tools.builtin import default_tools
    tools = default_tools()
    names = [t.name for t in tools]
    described = {t.name: (t.description or "").strip() for t in tools}

    if sub in {"mcp", "skills", "skill"}:
        names = []  # 只看对应分区

    lines: list[str] = []
    if names:
        lines.append(f"内置工具 {len(names)} 个:")
        for label, members in _group_tool_names(names):
            lines.append(f"  [{label}]")
            for name in members:
                desc = described.get(name, "")
                # 描述只取首句，避免把整段说明塞进终端
                brief = desc.split("。")[0].split("\n")[0]
                if len(brief) > 60:
                    brief = brief[:58] + "…"
                lines.append(f"    {name:<20} {brief}")

    # MCP server 与 Skill 放在同一份清单里，避免启动时分散在两处打印。
    manager = getattr(session, "mcp_manager", None) if session is not None else None
    mcp_servers = []
    try:
        from app.mcp.config import enabled_servers
        mcp_servers = enabled_servers()
    except Exception:
        mcp_servers = []
    if mcp_servers and sub not in {"skills", "skill"}:
        lines.append("")
        lines.append(f"MCP server {len(mcp_servers)} 个:")
        for server in mcp_servers:
            tool_names = []
            if manager is not None:
                tool_names = [t.name for t in manager.tools() if t.server == server.name]
            lines.append(
                f"  {server.name} [{server.transport}] risk={server.risk} "
                f"工具 {len(tool_names)} 个"
            )

    if sub not in {"mcp"}:
        from app.skills import SkillCatalog
        catalog = SkillCatalog.from_dir()
        all_skills = catalog.all()
        if all_skills:
            enabled_ids = {s.skill_id for s in catalog.enabled_skills()}
            lines.append("")
            lines.append(f"Skill {len(all_skills)} 个（默认启用 {len(enabled_ids)} 个）:")
            for skill in all_skills:
                mark = "✓" if skill.skill_id in enabled_ids else " "
                lines.append(f"  [{mark}] {skill.skill_id}")

    if not lines:
        # 分区的空状态要说清"为什么空"，否则和"工具全部失效"分不开。
        if sub == "mcp":
            return "未启用任何 MCP server（config/mcp_servers.yaml 中 enabled: true 才会加载）。"
        if sub in {"skills", "skill"}:
            return "skills/ 下没有可用的 Skill。"
        return "当前没有可用的工具。"
    return "\n".join(lines)


def _format_usage_summary(rows: list[dict]) -> str:
    from app.agent.usage import TOKEN_LABELS

    if not rows:
        return "当前会话没有已记录的模型请求。"
    sources = {"actual": "实际模型", "requested": "请求模型，实际未知", "unknown": "模型未知"}
    purposes = {"main": "主调用", "context_compaction": "上下文压缩"}
    phases = {"initial": "首次", "retry": "重试", "unknown": "尝试次数未知"}
    lines = ["当前会话用量（按已记录的请求尝试统计，含重试）："]
    for row in rows:
        count = row["requests"]
        values = []
        for name, label in TOKEN_LABELS.items():
            counter = row["tokens"][name]
            reported = counter["reported"]
            value = "未知" if not reported else f"{counter['total']:,}"
            if 0 < reported < count:
                value += f"（部分，{reported}/{count}）"
            values.append(f"{label} {value}")
        lines.append(
            f"{row['provider']} / {row['model']}（{sources[row['model_source']]}） · "
            f"{purposes.get(row['purpose'], row['purpose'])} · {phases[row['phase']]} · {count} 次："
            + " / ".join(values)
        )
    lines.append("输入、输出和明细采用各供应商口径，不可直接相加。费用：未知（未配置费率）。")
    return "\n".join(lines)


def _handle_usage_command(service: RuntimeService, line: str) -> str:
    args = line.split()[1:]
    if args and (args[0] not in PERIODS or args[1:] not in ([], ["--global"])):
        return "用法 /usage 或 /usage today|week|all|limits [--global]"
    period = args[0] if args else "session"
    report = service.usage_report(period, all_workspaces="--global" in args)
    result = format_report(report, period)
    if report.details:
        result += "\n\n" + _format_usage_summary(report.details)
    return result


def _handle_context_command(session: AgentSession, line: str) -> str:
    """处理 /context 命令族(§7.3 的 CLI 入口)。

      /context                      显示预算 + recent window + summary 状态
      /context last                 查看最近一次 context_plan
      /context stats                统计最近 context_plan
      /context compact              立即压缩当前会话的可压缩历史
      /context disable-auto-compact 禁用本会话自动压缩
      /context enable-auto-compact  重新启用本会话自动压缩
    """
    parts = line.split(maxsplit=1)
    sub = parts[1].strip().lower() if len(parts) > 1 else ""

    if sub == "last":
        records = getattr(session, "context_plan_records", [])
        if not records:
            return "还没有 context_plan 记录。发送一轮请求后再查看。"
        record = records[-1]
        return (
            f"作用域     : {record.get('scope', '')}（{record.get('reason', '')}）\n"
            f"计划项数   : {record.get('source_items', 0)} → {record.get('planned_items', 0)}\n"
            f"本地估算   : ~{record.get('estimated_input_tokens', 0)} tokens\n"
            f"投影       : {record.get('projection', 'none')}\n"
            f"前缀哈希   : {record.get('prefix_hash', '')}\n"
            f"时间       : {format_record_time(record.get('created_at'))}"
        )

    if sub == "stats":
        records = getattr(session, "context_plan_records", [])
        if not records:
            return "还没有 context_plan 记录。发送一轮请求后再查看。"
        total = len(records)
        counts = {"full": 0, "isolated": 0, "other": 0}
        estimated = 0
        for record in records:
            scope = str(record.get("scope", ""))
            counts[scope if scope in counts else "other"] += 1
            estimated += int(record.get("estimated_input_tokens", 0) or 0)
        legacy = f"旧作用域记录 : {counts['other']}\n" if counts["other"] else ""
        return (
            f"Direct 计划数 : {total}\n"
            f"作用域     : full {counts['full']} / isolated {counts['isolated']}\n"
            f"{legacy}"
            f"平均估算   : ~{estimated // total} tokens"
        )

    ctx = getattr(session, "context_manager", None)
    if ctx is None:
        return "本会话未启用上下文压缩。落盘记录可用 /context last 或 /context stats 查看。"

    if sub == "":
        rep = ctx.report(
            session.messages,
            system=session.system_prompt,
            tools=session.tools.schemas() or None,
        )
        pct = int(rep["usage_ratio"] * 100)
        lines = [
            f"模型窗口   : {rep['model_context_limit']} tokens"
            f"(预留输出 {rep['reserved_output_tokens']})",
            f"窗口来源   : {rep['context_limit_source']}",
            f"预计输入   : ~{rep['estimated_input_tokens']} tokens(~{pct}%) "
            f"[{rep['status']}]",
            f"输入构成   : 消息 ~{rep['message_tokens']} / system ~{rep['system_tokens']} / "
            f"tools ~{rep['tool_schema_tokens']}",
            f"阈值       : 警告 {rep['warn_threshold']} / 强制压缩 {rep['compact_threshold']}",
            f"消息条数   : {rep['messages']}(压缩时至少保留最近 {rep['keep_recent']} 条)",
            f"近期预算   : {rep['recent_messages_budget']} tokens（软上限，保护最近消息和工具调用对）",
            f"自动压缩   : {'开' if rep['auto_compact'] else '关'}",
            f"已生成摘要 : {rep['summaries']} 段"
            f"{'(有生效摘要)' if rep['has_summary'] else ''}",
        ]
        retry = rep.get("compaction_retry")
        if retry and retry["blocked"]:
            change = (f"，输入需变化至少 {retry['required_change_tokens']} tokens"
                      if retry.get("needs_change") else "")
            lines.append(f"压缩重试   : 暂缓（{retry['reason']}）；冷却剩余 "
                         f"{_fmt_duration(retry['remaining_seconds'])}{change}；/context compact 可立即手动重试")
        return "\n".join(lines)

    if sub == "compact":
        compacted = ctx.maybe_compact(
            session.messages,
            system=session.system_prompt,
            force=True,
            tools=session.tools.schemas() or None,
        )
        if compacted:
            return "已手动压缩当前会话的可压缩历史。"
        if getattr(session.llm, "provider", None) == "openai_chatgpt":
            reason = (ctx.retry_status(ctx.estimate(
                session.messages, system=session.system_prompt, tools=session.tools.schemas() or None,
            )).get("reason"))
            return "未执行 Responses 原生压缩：" + (reason or "没有可压缩的历史。")
        return "未压缩(没有可安全压缩的历史,或摘要生成失败)。"

    if sub == "disable-auto-compact":
        ctx.auto_compact = False
        return "已禁用本会话自动压缩。仍可用 /context compact 手动压缩。"

    if sub == "enable-auto-compact":
        ctx.auto_compact = True
        return "已启用本会话自动压缩。"

    return ("未知子命令: {0}。可用: last / stats / compact / "
            "disable-auto-compact / enable-auto-compact").format(sub)


# 可调采样参数的元数据。补全提示、/model param 列表、/model current 详情三处
# 共用这一份，避免各写一份说明之后慢慢分叉。
_MODEL_PARAM_SPECS = {
    "temperature": {
        "summary": "采样温度 0.0-2.0：越低越确定、越高越发散",
        "detail": (
            "控制每一步挑选下一个词时的随机程度。调低会让模型总是选它最有把握的\n"
            "     词，同一个问题反复问答案基本一致，适合写代码、翻译、抽取结构化数据；\n"
            "     调高会让低概率的词也有机会被选中，适合起名、头脑风暴、创意写作。"
        ),
        "values": [
            ("0.0", "确定性输出，适合代码/翻译/数据抽取"),
            ("0.2", "严谨，少发挥（推荐写代码）"),
            ("0.5", "平衡"),
            ("0.7", "偏创造性，措辞更多变"),
            ("1.0", "发散，适合头脑风暴"),
        ],
        "describe": lambda v: (
            "几乎确定性，同问题答案高度一致" if v <= 0.1 else
            "严谨保守，少自由发挥" if v <= 0.35 else
            "平衡" if v <= 0.6 else
            "偏创造性，措辞更多变" if v <= 0.9 else
            "发散，输出随机性高"
        ),
    },
    "top_p": {
        "summary": "核采样 0.0-1.0：每步只从累计概率前 p 的候选里选",
        "detail": (
            "先把候选词按概率从高到低排，累加到 p 为止，只在这个集合里采样，剩下的\n"
            "     长尾直接排除。0.9 表示只考虑累计概率前 90% 的候选。和 temperature\n"
            "     作用相近（都在控制多样性），官方建议二选一调，同时调容易叠加、效果难预期。"
        ),
        "values": [
            ("0.5", "只保留最有把握的少数候选，非常保守"),
            ("0.9", "裁掉长尾（常用默认）"),
            ("0.95", "略放开"),
            ("1.0", "不裁剪，全部候选参与"),
        ],
        "describe": lambda v: (
            "不裁剪，全部候选参与" if v >= 0.999 else
            "略放开" if v >= 0.94 else
            "裁掉长尾（常用）" if v >= 0.85 else
            "只保留少数高概率候选，很保守"
        ),
    },
    "reasoning_effort": {
        "summary": "推理强度：越高思考越充分，也越慢越贵",
        "detail": (
            "OpenAI Responses API 的 reasoning.effort。调高会让模型在给出答案前做更多\n"
            "     内部推理，复杂任务正确率更高，代价是延迟和 token 消耗显著上升；简单问答\n"
            "     调低更划算。具体支持范围随网关/模型版本变化。"
        ),
        "values": [
            ("none", "不做额外推理，最快最省"),
            ("minimal", "极少推理"),
            ("low", "少量推理，适合简单问答"),
            ("medium", "中等推理（平衡）"),
            ("high", "推理充分，适合复杂任务"),
            ("xhigh", "极高推理，明显更慢"),
            ("max", "最大推理，最慢最贵"),
        ],
        "describe": lambda v: dict(
            none="不做额外推理，最快最省",
            minimal="极少推理",
            low="少量推理，适合简单问答",
            medium="中等推理（平衡）",
            high="推理充分，适合复杂任务",
            xhigh="极高推理，明显更慢",
            max="最大推理，最慢最贵",
        ).get(str(v), ""),
    },
}


def _describe_param(key: str, value) -> str:
    """把参数当前值翻译成一句人话，说明它对输出的实际影响。"""
    spec = _MODEL_PARAM_SPECS.get(key)
    if spec is None or value is None:
        return ""
    try:
        return spec["describe"](value)
    except Exception:
        return ""


def _handle_model_command(router: SessionRouter, line: str) -> str:
    """处理 /model 命令族。

      /model                       列出所有配置的模型
      /model list                  列出所有配置的模型
      /model current               显示当前使用的模型详情
      /model switch <profile>      切换到指定模型
      /model param <key> <value>   调整当前会话的模型参数
      /model param                 显示可调参数列表
    """
    from app.config.loader import load_profiles, load_config

    parts = line.split(maxsplit=3)
    sub = parts[1].strip() if len(parts) > 1 else "list"

    # /model 或 /model list - 列出所有配置的模型
    if sub == "" or sub == "list":
        try:
            profiles = load_profiles()
            if not profiles:
                return "未找到任何模型配置。请检查 config/models.yaml。"

            # 获取当前激活的 profile
            current_profile = None
            if router.current and hasattr(router.current, 'llm'):
                llm = router.current.llm
                # 尝试从 llm 对象获取 profile_name
                current_profile = getattr(llm, 'profile_name', None)
                # 如果 llm 没有 profile_name，尝试从配置获取
                if not current_profile:
                    from app.config.loader import load_config
                    try:
                        cfg = load_config()
                        current_profile = cfg.profile_name
                    except Exception:
                        pass

            lines = ["可用模型配置:"]
            lines.append("")

            for name, profile in sorted(profiles.items()):
                marker = "→ " if name == current_profile else "  "
                caps = ", ".join(profile.capabilities) if profile.capabilities else "无"
                lines.append(f"{marker}{name}")
                lines.append(f"    provider: {profile.provider}")
                lines.append(f"    model   : {profile.model}")
                if profile.base_url:
                    lines.append(f"    base_url: {profile.base_url}")
                lines.append(f"    能力    : {caps}")
                lines.append("")

            if current_profile:
                lines.append(f"当前使用: {current_profile} (标记为 →)")
            else:
                lines.append("当前未激活任何模型")

            return "\n".join(lines)
        except Exception as e:
            return f"加载模型配置失败: {e}"

    # /model current - 显示当前模型详情
    elif sub == "current":
        if not router.current:
            return "当前无活跃 session。用 /session new 创建。"

        session = router.current
        if not hasattr(session, 'llm'):
            return "当前 session 没有 LLM 配置。"

        llm = session.llm
        lines = ["当前模型配置:"]
        lines.append("")
        lines.append(f"  profile    : {getattr(llm, 'profile_name', None) or '未知'}")
        lines.append(f"  provider   : {getattr(llm, 'provider', None) or '未知'}")
        lines.append(f"  model      : {getattr(llm, 'model', None) or '未知'}")

        base_url = getattr(llm, 'base_url', None)
        if base_url:
            lines.append(f"  base_url   : {base_url}")

        context_size = getattr(llm, 'context_size', None)
        if context_size:
            lines.append(f"  context    : {context_size} tokens")

        # 采样参数：带上"这个值意味着什么"，否则光看数字判断不了要不要调
        sampling = [
            ("temperature", getattr(llm, 'temperature', None)),
            ("top_p", getattr(llm, 'top_p', None)),
            ("reasoning_effort", getattr(llm, 'reasoning_effort', None)),
        ]
        shown = [(key, value) for key, value in sampling if value is not None]
        if shown:
            lines.append("")
            lines.append("采样参数 (可用 /model param 调整):")
            for key, value in shown:
                note = _describe_param(key, value)
                suffix = f"  — {note}" if note else ""
                lines.append(f"  {key:<16} = {value}{suffix}")

        # 显示使用统计
        if hasattr(session, 'cumulative_usage'):
            usage = session.cumulative_usage
            lines.append("")
            lines.append("本会话用量:")
            lines.append(f"  input      : {usage.get('input_tokens', 0)} tokens")
            lines.append(f"  output     : {usage.get('output_tokens', 0)} tokens")
            lines.append(f"  时长       : {session.cumulative_seconds:.1f}s")

        return "\n".join(lines)

    # /model switch <profile> - 切换模型
    elif sub == "switch":
        if len(parts) < 3:
            return "用法: /model switch <profile_name>\n使用 /model list 查看可用模型。"

        target_profile = parts[2].strip()

        try:
            profiles = load_profiles()
            if target_profile not in profiles:
                available = ", ".join(sorted(profiles.keys()))
                return f"未找到 profile '{target_profile}'。\n可用: {available}"

            # 立即切换当前会话的模型
            if router.current is None:
                # 没有活跃会话，只设置环境变量
                import os
                os.environ["ACTIVE_PROFILE"] = target_profile
                return (
                    f"已设置 ACTIVE_PROFILE={target_profile}\n"
                    f"\n"
                    f"模型切换将在新建 session 时生效。建议:\n"
                    f"  /session new - 新建使用新模型的会话"
                )

            from app.agent.planner import Planner

            # 加载目标 profile 的完整配置（包括认证信息）
            target_cfg = load_config(profile_name=target_profile)

            # 构建新的 ModelRouter
            new_llm = build_model_router(target_cfg)

            # 构建新的 Planner（如果当前会话启用了编排）
            new_planner = None
            if router.current._orchestrate:
                new_planner = Planner(new_llm)

            # 切换模型
            router.current.switch_model(new_llm, new_planner)

            # 更新环境变量，影响后续新建的会话
            import os
            os.environ["ACTIVE_PROFILE"] = target_profile

            # 持久化当前会话状态
            router.persist_current()

            return (
                f"✓ 已将当前会话切换到 {target_profile}\n"
                f"  模型: {target_cfg.model}\n"
                f"  提供商: {target_cfg.provider}\n"
                f"\n"
                f"历史消息已转换为跨模型兼容格式，可以继续对话。"
            )
        except Exception as e:
            import traceback
            traceback.print_exc()
            return f"切换模型失败: {e}"

    # /model param [<key> <value>] - 查看或调整当前会话的模型参数
    elif sub == "param":
        if not router.current:
            return "当前无活跃 session。用 /session new 创建。"

        if not hasattr(router.current, 'llm'):
            return "当前 session 没有 LLM 配置。"

        llm = router.current.llm
        adapter = llm._adapter
        if not hasattr(adapter, "_cfg"):
            return "当前 LLM 不支持动态参数调整。"

        cfg = adapter._cfg

        # 无参数：显示可调参数列表
        if len(parts) < 3:
            current = {
                "temperature": cfg.temperature,
                "top_p": cfg.top_p,
                "reasoning_effort": cfg.reasoning_effort,
            }
            lines = ["可调整的模型参数（只影响当前会话，不写回 models.yaml）:"]
            for key, spec in _MODEL_PARAM_SPECS.items():
                value = current.get(key)
                lines.append("")
                shown = "（未设置）" if value is None else value
                note = _describe_param(key, value)
                suffix = f"  — {note}" if note else ""
                lines.append(f"  {key} = {shown}{suffix}")
                lines.append(f"     {spec['summary']}")
                lines.append(f"     {spec['detail']}")
            lines.append("")
            lines.append("用法: /model param <key> <value>    例: /model param temperature 0.2")
            return "\n".join(lines)

        # 有参数：解析并更新
        if len(parts) < 4:
            return (
                f"缺少取值。用法: /model param {parts[2].strip()} <value>\n"
                f"用 /model param 查看每个参数的取值范围和含义。"
            )

        key = parts[2].strip().lower()
        value_str = parts[3].strip()
        if key not in _MODEL_PARAM_SPECS:
            return f"未知参数: {key}。可用: {', '.join(_MODEL_PARAM_SPECS)}"

        def _applied(name: str, value) -> str:
            note = _describe_param(name, value)
            old = describe_before or "未设置"
            tail = f"\n  {note}" if note else ""
            return f"✓ {name}: {old} → {value}{tail}"

        if key == "reasoning_effort":
            allowed = [v for v, _ in _MODEL_PARAM_SPECS[key]["values"]]
            value = value_str.lower()
            if value not in allowed:
                return f"无效的 reasoning_effort。可用: {', '.join(allowed)}"
            describe_before = cfg.reasoning_effort
            cfg.reasoning_effort = value
            router.persist_current()
            return _applied(key, value)

        try:
            value = float(value_str)
        except ValueError:
            return f"无效的数值: {value_str}"

        if key == "temperature":
            if not 0.0 <= value <= 2.0:
                return "temperature 必须在 0.0 到 2.0 之间。"
            describe_before = cfg.temperature
            cfg.temperature = value
        else:  # top_p
            if not 0.0 <= value <= 1.0:
                return "top_p 必须在 0.0 到 1.0 之间。"
            describe_before = cfg.top_p
            cfg.top_p = value
        router.persist_current()
        return _applied(key, value)

    else:
        return f"未知子命令: {sub}。可用: list / current / switch / param"


def _check_local_endpoint(cfg) -> None:
    """启动时探测本地 / 局域网 Ollama 端点是否在响应。

    背景:
      用户切到 local_qwen 这种 profile 时,如果 Ollama 没启动或没装,
      原先的报错要等到第一次工具调用 / chat 才出现,信息也是 SDK 内部
      的 ConnectionRefused,不友好。这里在 build_session 阶段提前 ping
      `/api/tags`,失败时给清晰的安装引导。

    只对"看起来是本地或局域网"的端点做检测(localhost / 127. / 192.168 /
    10. / 172.16-31),远程公网 OpenAI-compatible 端点不强检(可能临时网络
    抖动,等真实请求时让 SDK 自己报错更准)。
    """
    # 这些 provider 都走 OpenAICompatibleAdapter,需要本地 / 自建端点
    # (区别于 anthropic / openai 直连云端,无需检测)
    _LOCAL_PROVIDERS = {
        "openai_compatible", "ollama", "lmstudio", "vllm", "remote_openai_compatible",
    }
    if cfg.provider not in _LOCAL_PROVIDERS or not cfg.base_url:
        return

    base = cfg.base_url.lower()
    is_local = (
        "localhost" in base or "127.0.0.1" in base
        or "://192.168." in base or "://10." in base
        or "://172.1" in base or "://172.2" in base or "://172.3" in base
    )
    if not is_local:
        return

    # 把 /v1 之类的 OpenAI 后缀去掉,Ollama 健康检查接口是 /api/tags
    health_base = cfg.base_url.rstrip("/")
    if health_base.endswith("/v1"):
        health_base = health_base[:-3]
    health_url = f"{health_base}/api/tags"

    import urllib.error
    import urllib.request

    try:
        urllib.request.urlopen(health_url, timeout=3)
        return  # 服务正常
    except (urllib.error.URLError, OSError, ValueError):
        pass

    # 服务无响应:打印引导而不是让 SDK 报模糊的连接错误
    print(
        f"\n⚠ 无法连接到 {cfg.base_url}",
        file=sys.stderr,
    )
    print(
        "  本地 profile 需要 Ollama 服务在运行。可能原因:\n"
        "    1. 没装 Ollama        → 运行: bash scripts/install_local_model.sh\n"
        "                            或下载: https://ollama.com/download\n"
        "    2. 服务没启动         → 运行: ollama serve\n"
        "    3. 模型还没下载       → 运行: ollama pull qwen2.5-coder:7b-instruct\n"
        "    4. 局域网模式连不通   → 检查 5060Ti 主机防火墙 / OLLAMA_HOST=0.0.0.0\n\n"
        "  完整指南: docs/local_model_guide.md\n",
        file=sys.stderr,
    )
    sys.exit(2)


def _window_source_warning(llm) -> str:
    """上下文窗口来自兜底估算时给出告警。

    ``source == "default"`` 表示既没有配置也没从 provider 元数据查到窗口，
    系统按 ``DEFAULT_CONTEXT_LIMIT`` 估算。如果模型实际窗口更大，压缩会在
    远未到齐的地方触发，白白消耗摘要请求；更小则可能直接超限报错。
    两种都值得用户知道，因为启动横幅里的那个数字看起来"很正常"。
    """
    try:
        window = llm.context_window
    except Exception:
        return ""
    source = getattr(window, "source", "")
    if source != "default":
        return ""
    return (
        f"⚠ 上下文窗口未声明，按 {window.tokens:,} tokens 估算；"
        f"若模型实际更大，压缩会过早触发、白耗摘要请求。\n"
        f"   在 config/models.yaml 的该 profile 下设置 params.context_size 即可消除。"
    )


def _model_detail_lines(llm) -> list[str]:
    """启动横幅里与模型相关的行：上下文窗口、采样参数、推理强度、输出上限。

    抽成纯函数便于单测：这些值直接决定"压缩何时介入""每轮最多产出多少"，
    是排查长任务异常时最先要核对的信息，不该只靠肉眼看启动日志。
    """
    lines: list[str] = []
    window = llm.context_window
    lines.append(f"上下文   : {window.tokens:,} tokens（来源: {window.source}）")
    # 配置里写了 temperature 不代表它会生效：有的模型只接受默认采样温度，
    # adapter 会把参数整个摘掉。不标注的话，用户会拿这个数字去解释采样行为差异。
    ignored = getattr(llm, "temperature_ignored", False)
    sampling = [
        ("temperature", getattr(llm, "temperature", None)),
        ("top_p", getattr(llm, "top_p", None)),
    ]
    shown = [
        f"{key}={value}" + ("（模型不支持，已忽略）" if key == "temperature" and ignored else "")
        for key, value in sampling if value is not None
    ]
    if shown:
        lines.append(f"采样     : {'  '.join(shown)}")
    # 推理强度单列一行：它直接决定延迟和思考 token 消耗，且是排查"为什么这么慢"
    # 或"为什么额度掉得快"时最先要看的开关（none<minimal<low<medium<high<xhigh<max）。
    effort = getattr(llm, "reasoning_effort", None)
    if effort:
        lines.append(f"推理强度 : {effort}")
    max_output = getattr(getattr(getattr(llm, "_adapter", None), "_cfg", None), "max_tokens", None)
    if max_output:
        lines.append(f"输出上限 : {max_output:,} tokens/轮")
    return lines


def _session_resume_summary(messages: list[dict], limit: int) -> tuple[str, str]:
    """恢复会话时给出历史规模，以及超阈值时的告警。

    返回 ``(摘要文本, 告警文本)``；告警为空字符串表示不用提示。

    历史规模直接决定每次请求要重发的输入量：大历史在小窗口模型上会频繁触发
    压缩，在按输入计费的额度上则是实打实的花销。启动时就把这两个数摆出来，
    避免"跑了几小时才发现上下文早就撑到几十万 token"。
    """
    from app.agent.context_budget import estimate_active_messages_tokens

    detail = f"历史消息 {len(messages)} 条"
    if not messages:
        return detail, ""
    estimated = estimate_active_messages_tokens(messages)
    if limit:
        # 超过窗口时如实显示真实占比，不要夹到 100% —— 否则"已满"和"超出两倍"
        # 看起来一样，而后者根本无法发出请求。
        pct = int(estimated * 100 / limit)
        detail += f"，约 {estimated:,} tokens（占窗口 {pct}%）"
    else:
        detail += f"，约 {estimated:,} tokens"
    if limit and estimated * 2 >= limit:
        warning = (
            f"⚠ 该会话历史已占用窗口 {int(estimated * 100 / limit)}%，"
            f"每次请求都会完整重发；/context compact 可压缩，"
            f"或 /session new 开一个干净会话。"
        )
        return detail, warning
    return detail, ""


def _collaboration_details(history, records, *, full=False, unsafe=False):
    from app.agent.collaboration import display
    details = []
    archived = {}
    for item in history:
        root = item['root_run_id']
        delivery, execution = item.get("delivery"), item.get("execution")
        accepted = (delivery == "parent_verified" or
                    (execution == "succeeded" and delivery in {"integrated", "no_changes", "none"}))
        settled = (not unsafe and accepted and not item.get("review")
                   and item.get("kind") in {"blocked", "reply.consumed", "reply.invalidated"})
        if settled and not full:
            archived[root] = archived.get(root, 0) + 1
            continue
        label = f"{root[:8]} / {item.get('attempt_id', '')[-12:]} #{item['seq']}"
        text = f"协作{'历史' if full else '恢复'} [{label}] {item['label']}"
        if settled:
            text += " · " + {"parent_verified": "父级已复核", "integrated": "已集成"}.get(delivery, "已完成")
        for key, title in (("question", "问题摘要"), ("answer", "答复摘要"), ("workspace", "工作区"), ("review", "复核范围")):
            if item.get(key):
                text += f" · {title}: {display(str(item[key]))}"
        details.append(text)
    for root, count in archived.items():
        children = [r for r in records if r.get("parent_run_id") == root]
        succeeded = sum(r.get("status") == "succeeded" for r in children)
        verified = sum(r.get("delivery_status") == "parent_verified" for r in children)
        details.append(f"协作记录 [{root[:8]}] 子任务 {len(children)} 个，执行成功 {succeeded} 个，"
                       f"父级复核 {verified} 个。已归档 {count} 条消息，可用 /collaboration history 查看。")
    return details


def _collaboration_history(service):
    from app.agent.collaboration_recovery import recover_collaboration
    store, sid = service.router.storage, service.current_id
    records = store.load_child_runs(sid)
    history, unsafe = recover_collaboration(store, sid, records, workspace_root().resolve())
    return "\n".join(_collaboration_details(history, records, full=True, unsafe=unsafe)) or "当前会话没有协作记录。"


def _open_history_details(session: AgentSession) -> list[str]:
    messages = list(session.messages)
    limit = getattr(session.llm, "context_size", 0) or 0
    detail, warning = _session_resume_summary(messages, limit)
    if any(message.get("_agentlab_summary") for message in messages):
        detail += "（含压缩摘要）"
    recovery = session.latest_recovery()
    summary = session.task_store.summary()
    can_resume = recovery or session.pending_terminal_sessions or any(
        summary.get(status) for status in ("pending", "failed", "blocked", "in_progress")
    )
    hint = "有未完成任务；输入 /resume 才会继续。" if can_resume else "没有可继续的任务。"
    details = [part for part in (detail, hint, warning) if part]
    details.extend(_collaboration_details(getattr(session, "collaboration_history", []),
                   getattr(session, "child_records", []), unsafe=getattr(session, "collaboration_unsafe", False)))
    return details


def _build_session(
    auto_approve: bool,
    profile: str | None,
    *,
    session_id: str | None = None,
    new_session: bool = False,
) -> RuntimeService:
    cfg = load_config(profile_name=profile)
    if cfg.provider == "anthropic" and not (cfg.auth_token or cfg.api_key):
        print("未找到 ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY。\n请在 .env 或 ~/.claude/settings.json 中配置后重试。", file=sys.stderr)
        sys.exit(2)

    # 本地 profile:先 ping Ollama,不通就提前给安装引导(而不是等首次工具调用才报错)
    _check_local_endpoint(cfg)

    llm = build_model_router(cfg)
    if cfg.provider == "openai_chatgpt":
        from app.auth.chatgpt import TokenManager
        TokenManager(cfg.chatgpt_account).access_token()

    _print_init(f"== AgentLab v{__version__} ==")
    _print_init(f"provider : {cfg.provider}")
    _print_init(f"model    : {cfg.model}")
    if cfg.base_url:
        _print_init(f"base_url : {cfg.base_url}")
    if cfg.profile_name:
        _print_init(f"profile  : {cfg.profile_name}")
    if cfg.provider == "openai_chatgpt":
        _print_init(f"账号     : {cfg.chatgpt_account}")
    # 上下文窗口决定压缩何时介入，是排查"上下文涨到多大"时最先要看的值；
    # 来源标明它出自显式配置还是估算兜底，避免把兜底值当成模型真实上限。
    for line in _model_detail_lines(llm):
        _print_init(line)
    window_warning = _window_source_warning(llm)
    if window_warning:
        _print_init(window_warning)
    if cfg.capabilities:
        _print_init(f"能力     : {', '.join(cfg.capabilities)}")
    from app.config.loader import workspace_root
    ws = workspace_root()
    _print_init(f"workspace: {ws}")
    from app.util.process_sandbox import sandbox_mode
    process_sandbox = sandbox_mode()
    sandbox_note = "（仅审批，无系统级隔离）" if process_sandbox == "approval-only" else "（不可用时拒绝执行）"
    _print_init(f"进程沙箱 : {process_sandbox}{sandbox_note}")

    # 动态生成工具列表
    from app.tools.builtin import default_tools
    builtin_tools = default_tools()
    tool_names = [t.name for t in builtin_tools]
    # 只留计数，完整清单换到 /tools：十几个工具名平铺一行读起来很吃力。
    # 但这一行要在 MCP / Skill 解析之后才打印，才能合并成一段"能力概览"。
    _print_init(f"RTK      : {('enabled' if BuiltinRTK().config.enabled else 'disabled')} (built-in)")
    _print_init(
        "审批     : AUTO (-y)" if auto_approve else
        "审批     : 支持单次允许、工作区工具授权和 Session 命令前缀授权"
    )
    _print_init("输入 /version 查看版本; /tools 查看工具/MCP/Skill; /rtk 查看内置输出压缩; /image 或 Ctrl+V 附加图片; /reset 清空会话; /resume 继续未完成任务; /model [list|current|switch] 切换模型; /session [list|new|switch|...] 管理多 Agent; exit/quit 退出.")
    _print_init("执行中可直接输入补充方向；Esc 或 Ctrl-C 停止当前任务。\n")

    # ── MCP server 接入 ───────────────────────────────────────────────────────
    # 读 config/mcp_servers.yaml 中 enabled 的 server,启动 manager(供所有 session 共用)。
    # 没配过 / 没启用任何 server 时 mcp_manager 为 None,行为与之前一致。
    mcp_manager: MCPManager | None = None
    mcp_servers = enabled_servers()
    if mcp_servers:
        mcp_manager = MCPManager(mcp_servers)
        _print_init(f"MCP      : 正在连接 {len(mcp_servers)} 个 server "
                    f"({', '.join(s.name for s in mcp_servers)}) …", flush=True)
        mcp_manager.start()
        # 启用前展示:server、transport、发现的工具(落实 §9.2 "启用前展示可暴露能力")
        # 详细清单交给 /tools，这里只汇总一行，避免启动时被 MCP 明细刷屏。
        for s in mcp_servers:
            tool_names = [t.name for t in mcp_manager.tools() if t.server == s.name]
            _print_init(f"           ▸ {s.name} [{s.transport}] risk={s.risk} "
                        f"工具 {len(tool_names)} 个")
        _print_init("           动作经外部 MCP server 执行;非只读工具默认每次需审批。")

        # ── 云端数据边界提示(PRD §7.8.2 / §12)─────────────────────────────────
        # 浏览器/桌面控制 + 云端模型时,页面快照/截图/DOM/表单内容会进 LLM 上下文
        # → 离开本机。带 named profile(--user-data-dir,而非默认 --isolated)的话,
        # 用户登录态下的真实数据更敏感。这条提示必须在首次观察之前给到用户。
        cloud_providers = {"anthropic", "openai", "openai_chatgpt"}
        browser_servers = [s for s in mcp_servers
                           if any(t.name.startswith("browser_") for t in mcp_manager.tools()
                                  if t.server == s.name)]
        if browser_servers and cfg.provider in cloud_providers:
            named = [s.name for s in browser_servers
                     if any("--user-data-dir" in str(a) for a in s.args)]
            print(
                f"⚠ 数据边界:浏览器 MCP({', '.join(s.name for s in browser_servers)})"
                f"启用,模型 provider 是云端 '{cfg.provider}'。\n"
                f"   页面截图 / DOM 摘要 / 表单内容会发送到云端模型用于推理。",
                file=sys.stderr,
            )
            if named:
                print(
                    f"   且 {', '.join(named)} 用 named persistent profile,"
                    f"登录态下访问的真实数据(邮件、文档、内部页面等)同样会进上下文。\n"
                    f"   只在你接受这种数据流向时使用。需要严格隔离请改回 isolated profile。",
                    file=sys.stderr,
                )

    # 启动校验:profile 声明了能力但没包含 "tools" → 警告(不阻断)
    if cfg.capabilities and "tools" not in cfg.capabilities:
        print(
            f"⚠ profile '{cfg.profile_name}' 没有声明 tools 能力,"
            f"模型可能不会调用工具或直接报错。\n"
            f"   如果确认模型支持工具,在 config/models.yaml 的 capabilities 加上 'tools'。\n",
            file=sys.stderr,
        )

    # ── Storage + SessionRouter ───────────────────────────────────────────────
    storage = Storage()
    approval_broker = ApprovalBroker()
    # Broker 是进程级协调器；fallback policy 必须按 AgentSession 创建，避免
    # /session 切换后把“本会话允许”的工具或命令前缀泄漏给另一个 Agent。
    # 未来 HTTP/TUI 可不设置 fallback，通过 request_id 异步回应审批。
    def _new_session_approval() -> BrokerApprovalPolicy:
        fallback = AutoApprove() if auto_approve else InteractivePolicy()
        return BrokerApprovalPolicy(approval_broker, fallback=fallback)
    agent_profiles = load_agent_profiles()
    default_profile_id = cfg.profile_name or "default"

    # ── Skill Catalog ─────────────────────────────────────────────────────────
    # 扫描 skills/*/SKILL.md 生成 catalog（目录不存在则为空，行为与之前一致）。
    # Skill 只影响上下文（注入工作流说明），不授予工具权限。
    skill_catalog = SkillCatalog.from_dir()
    skill_total = len(skill_catalog.all())
    skill_enabled = len(skill_catalog.enabled_skills())

    # ── 能力概览 ──────────────────────────────────────────────────────────────
    # 把工具 / MCP / Skill 压成一行。它们原先分散在三处打印，读起来像三份互不
    # 相干的清单；实际上都是"这个会话能用什么"，合在一起看才有意义。
    # 完整清单用 /tools 查看。
    _print_init(_tools_summary_line(
        tool_names,
        mcp_count=len(mcp_servers),
        skill_total=skill_total,
        skill_enabled=skill_enabled,
    ))

    def _session_factory(agent_profile, session_id: str) -> AgentSession:
        """按 AgentProfile 构建一个隔离的 AgentSession:独立工具表 + 任务清单 + 记忆注入。"""
        task_store = TaskStore()

        def _persist_tool_audit(event) -> None:
            storage.log_tool_execution(
                session_id=session_id,
                tool_name=event.tool_name,
                args_summary=event.args_summary,
                result_summary=event.result_summary,
                is_error=event.is_error,
                elapsed_seconds=event.elapsed_seconds,
                risk=event.risk,
                target_type=event.target_type,
                scope=event.scope,
                origin=event.origin,
                host=event.host,
                approval_action=event.approval_action or "",
                outcome=event.outcome,
                requires_observation=event.requires_observation,
            )

        reg = ToolRegistry(audit_sink=_persist_tool_audit)
        for t in default_tools():
            reg.register(t)
        # 按会话绑定的工具都需要实例(存储、任务清单、Skill 目录),所以在这里
        # 注册而不是 default_tools()。这里是唯一构造 AgentSession 的入口;
        # RuntimeService 只包装 SessionRouter,新增前端请复用本工厂,别另建注册表。
        from app.tools.builtin.request_stats import make_request_stats_tool
        reg.register(make_request_stats_tool(storage, session_id))
        reg.register(make_todo_write_tool(task_store))
        reg.register(make_load_skill_tool(skill_catalog, agent_profile.skills))
        # 交互式终端会话:每个 session 一个 PtySessionManager(子进程随会话生死),
        # 命令会话和交互终端共用进程管理器及工作区。
        pty_manager = PtySessionManager(cwd=str(ws))
        for t in make_terminal_tools(pty_manager):
            reg.register(t)
        # MCP 工具:所有 session 共用同一个 manager,但各自注册到自己的 registry
        if mcp_manager:
            mcp_tools = build_mcp_tools(mcp_manager, mcp_servers,
                                        reserved_names={t.name for t in reg.all()})
            for t in mcp_tools:
                reg.register(t)
        # Skill 渐进披露：启动仅注入 L0 目录；规则明确命中的正文由 Runtime
        # 在每轮按 query 激活，不确定时模型可调用 load_skill。
        mem_policy = build_memory_policy(agent_profile.memory_policy, storage)
        base_prompt = agent_profile.system_prompt or build_system_prompt(str(ws))
        # The opening system instructions keep only the stable skill catalog.
        sys_prompt = skill_catalog.inject(base_prompt, agent_profile.skills)
        # ── 上下文预算 + 压缩(§7.3)──────────────────────────────────────────
        # 按显式配置、提供方元数据、默认值解析模型窗口
        # 预算,在编排稳定点接近 85% 时自动压缩旧历史,避免长 run 撞 token 上限。
        session_llm = llm.fork()
        ctx_budget = ContextBudget.from_llm(session_llm)
        # 获取可用的 skills 列表（skill_id）
        available_skills = [s.skill_id for s in skill_catalog.all()]
        ctx_manager = ContextManager(
            budget=ctx_budget,
            compressor=ContextCompressor(
                session_llm,
                model_profile=cfg.profile_name or "",
                available_skills=available_skills
            ),
            on_event=_print_run_event,
        )
        # ── progress 工厂 + panel_state(任务面板去重状态)────────────────────
        # _make_progress 返回 (progress_fn, panel_state),后者供 _print_run_event
        # 复用,避免 RUN_COMPLETED/RUN_FAILED 重复打印面板。
        progress_fn, panel_state = _make_progress(task_store)
        # 用 partial 把 panel_state 绑定到 _print_run_event,供 on_run_event 用
        from functools import partial
        print_run_event_with_state = partial(_print_run_event, panel_state=panel_state)
        sess = AgentSession(
            llm=session_llm,
            tools=reg,
            approval=_new_session_approval(),
            system_prompt=sys_prompt,
            max_steps=agent_profile.max_steps,
            max_task_steps=agent_profile.max_task_steps,
            delegation_policy=agent_profile.delegation_policy,
            max_parallel_agents=agent_profile.max_parallel_agents,
            max_tool_calls=agent_profile.max_tool_calls,
            timeout_seconds=agent_profile.timeout_seconds,
            auto_max_steps=agent_profile.auto_max_steps,
            auto_max_tool_calls=agent_profile.auto_max_tool_calls,
            auto_timeout_seconds=agent_profile.auto_timeout_seconds,
            # auto 可逐轮选择 Direct；两种路径使用不同事件，不会重复渲染。
            on_event=_print_event,
            progress=progress_fn,
            task_store=task_store,
            # PtySessionManager 随会话关闭(close_all 杀掉残留的交互式子进程)。
            # mcp_manager 不放这里:它由 router 全局统一关,否则切换/归档某个
            # session 会把全局 MCP 连接也关掉。
            closeables=[pty_manager],
            # ── 编排路径(§6.1)──────────────────────────────────────────────
            # 用 Planner/Executor/Replanner 编排:目标先拆任务,按依赖执行,失败
            # 重规划。Planner 用同一个 llm;system prompt 由 Orchestrator 注入到
            # 规划与执行两阶段。RunEvent 经 _print_run_event 渲染。
            # 编排模式/本地模式路由：legacy 沿用 profile 的 orchestrate 语义，
            # auto/direct/task 则显式交给 AgentSession。
            orchestrate=agent_profile.orchestrate,
            planner=Planner(session_llm),
            mode=(agent_profile.mode if agent_profile.mode != "legacy" else None),
            on_run_event=print_run_event_with_state,
            context_manager=ctx_manager,
        )
        # 附加 Skill catalog，Runtime 每轮按 query 激活规则明确命中的 L1 正文。
        sess.skill_catalog = skill_catalog
        sess.profile_skills = list(agent_profile.skills)
        sess.process_lookup = pty_manager.get
        # 附加 agent_profile 供 CLI prompt 显示用(非 AgentSession 核心属性)
        sess.agent_profile = agent_profile
        sess.session_id = session_id
        sess.recovery_sink = lambda record: storage.save_turn_recovery(record)
        sess.recovery_checkpoint_sink = storage.checkpoint_turn_recovery
        sess.recovery_status_sink = storage.mark_turn_recovery
        sess.recovery_records = storage.load_turn_recoveries(session_id)
        sess.context_plan_sink = lambda record: storage.save_turn_context_plan(record)
        sess.context_plan_records = storage.load_turn_context_plans(session_id)
        from app.tools.builtin.view_image import make_view_image_tool
        reg.register(make_view_image_tool(session_id, lambda: bool(getattr(sess.llm, "supports_vision", False))))
        from app.agent.user_questions import prompt_questions
        from app.tools.builtin.user_input import make_request_user_input_tool
        reg.register(make_request_user_input_tool(
            lambda questions, cancel: service.request_user_input(
                session_id, questions, cancel, resolver=lambda: prompt_questions(questions),
            )
        ))
        # 附加 mem_policy 供退出时写摘要(§6.2,read_write 策略会话结束写入)
        sess.mem_policy = mem_policy
        return sess

    router = SessionRouter(
        storage=storage,
        session_factory=_session_factory,
        profiles=agent_profiles,
        default_profile_id=default_profile_id,
    )
    # 把 mcp_manager 挂到 router 上,main() 退出时统一关闭
    router.mcp_manager = mcp_manager

    # ── Loop Engineering 命令处理器 ──────────────────────────────────────────
    # 提供 /goal 和 /loop 命令。需要访问当前 session 的 Orchestrator、workspace_root、
    # 以及一个执行 loop.run() 的回调(带 Ctrl-C 取消处理)。
    from app.agent.loop_commands import LoopCommandHandler

    def _run_loop_with_cancel(loop) -> str:
        """执行 loop.run()，并把 Esc/Ctrl-C 接到同一个取消令牌。"""
        from app.agent.cancel import CancelToken
        import signal
        import threading

        token = CancelToken()
        if _LIVE_INPUT is not None:
            return _LIVE_INPUT.run(lambda: loop.run(cancel=token), token)
        can_trap = threading.current_thread() is threading.main_thread()
        prev_handler = None

        def _request_cancel(via: str) -> None:
            if not token.cancelled:
                token.cancel()
                _emit_progress_notice(f"已收到 {via}，正在停止当前 Loop", marker="⏹")

        def _on_sigint(signum, frame):
            if token.cancelled:
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                raise KeyboardInterrupt
            _request_cancel("Ctrl-C")

        if can_trap:
            try:
                prev_handler = signal.signal(signal.SIGINT, _on_sigint)
            except ValueError:
                can_trap = False

        try:
            with _EscWatcher(on_esc=lambda: _request_cancel("Esc")):
                return loop.run(cancel=token)
        finally:
            if can_trap and prev_handler is not None:
                signal.signal(signal.SIGINT, prev_handler)

    router.loop_handler = LoopCommandHandler(
        storage=storage,
        get_session=lambda: router.current,
        run_loop_fn=_run_loop_with_cancel,
        workspace_root=ws,
    )

    service = RuntimeService(router, approval_broker=approval_broker)
    start_agent = default_profile_id if default_profile_id in agent_profiles else None
    try:
        if session_id is not None:
            if not service.switch_session(session_id):
                print(f"当前工作区找不到会话: {session_id}", file=sys.stderr)
                raise SystemExit(2)
            sid, opened = session_id, True
        elif new_session:
            sid, opened = service.new_session(agent_id=start_agent), False
        else:
            # 默认仍打开最近的非空会话；只加载历史，不执行任务。
            sid, opened = service.resume_or_new(agent_id=start_agent)
    except BaseException:
        service.close()
        raise
    row = storage.get_session(sid)
    title = row["title"] if row else ""
    if opened:
        _print_init(f"会话     : 已打开 {sid}  ({title})，未执行任务。")
        for detail in _open_history_details(service.current):
            _print_init(detail)
    else:
        _print_init(f"会话     : 新建 {sid}  ({title})\n")
    return service


def _normalize_model_id(name: str | None) -> str:
    """规范化模型 ID 用于比较,消除分隔符 / 大小写差异。

    例:
      "claude-opus-4-6"   ↔ "claude-opus-4.6"   ↔ "Claude_Opus_4.6"
      规范化后都变成 "claude-opus-4-6",视为指向同一模型。

    避免代理用 `.` 而 AgentLab 用 `-` 这种纯命名风格差异每次都误报警告。
    真实的"模型映射"(claude-opus-4-9 → claude-3-5-sonnet-20241022)规范化后
    仍然不同,警告会照常出来。
    """
    if not name:
        return ""
    return name.lower().replace(".", "-").replace("_", "-")


def _print_turn_separator() -> None:
    """打印对话轮次之间的分隔线。"""
    width = _term_width()
    # 使用细线字符和暗色
    separator = _ANSI_DIM + "─" * width + _ANSI_RESET
    print(separator, flush=True)


def _print_stats(session: AgentSession) -> None:
    t, c = session.last_turn_usage, session.cumulative_usage
    details = "".join(f" {label}={_fmt_tokens(t[key])}" for key, label in (
        ("cache_read_input_tokens", "cached"),
        ("reasoning_tokens", "reasoning"),
    ) if key in t)
    print(
        f"  [stats] turn {_fmt_duration(session.last_turn_seconds)} "
        f"in={_fmt_tokens(t['input_tokens'])} out={_fmt_tokens(t['output_tokens'])}{details} | "
        f"session {_fmt_duration(session.cumulative_seconds)} "
        f"in={_fmt_tokens(c['input_tokens'])} out={_fmt_tokens(c['output_tokens'])}",
        flush=True,
    )
    # 服务器实际返回的模型 ID 与请求模型不一致时给警告。
    # 这能立刻揭穿代理的"静默映射":你写 claude-opus-4-9 实际跑的是别的型号。
    # 规范化对比:忽略 . / - / _ / 大小写差异,这些只是命名风格而非模型本身不同。
    requested = session.llm.model
    actual = session.last_actual_model
    if actual and _normalize_model_id(actual) != _normalize_model_id(requested):
        print(
            f"  ⚠ requested '{requested}' but server returned model='{actual}'. "
            f"代理可能把请求的模型名映射到了别的真实模型。",
            file=sys.stderr,
        )
    # 打印轮次分隔线
    _print_turn_separator()


_PROMPT_STYLE = Style.from_dict({
    "prompt": "fg:#5fafff bold",
    "frame": "fg:#666666",
    "composer.rule": "fg:#666666",
    "composer.status": "fg:#d7af87",
    "composer.mode": "fg:#ffd700 bold",
    "composer.hint": "fg:#888888",
    "composer.agent.running": "fg:#5fafff",
    "composer.agent.succeeded": "fg:#87af87",
    "composer.agent.failed": "fg:#d78787",
    "bottom-toolbar": "",
})


def _print_input_separator() -> None:
    """在每次提示输入前打一条灰色分隔线,把本次输入与上一轮回复区分开。"""
    if not sys.stdout.isatty():
        return
    width = max(20, _term_width() - 4)
    sys.stdout.write(f"\n\033[2;90m{'─' * width}\033[0m\n")
    sys.stdout.flush()


# 顶层斜杠命令 → 说明,用于补全菜单右侧 meta 文本
_SLASH_COMMANDS = {
    "/rtk": "查看内置 RTK Shell 输出压缩状态",
    "/paste-image": "粘贴剪贴板图片并附加到下一条消息",
    "/image": "显示图片输入帮助；用 /image <路径> 添加图片",
    "/attachments": "查看或清空待发送图片",
    "/version": "显示当前 AgentLab 版本",
    "/reset": "清空当前会话的消息和任务",
    "/resume": "继续暂停的任务，或指定终端 ID 续接进程",
    "/session": "管理多 Agent 会话",
    "/context": "查看上下文预算 / 手动压缩",
    "/usage": "会话用量、工作区统计与额度（today / week / all / limits）",
    "/goal": "定义 Loop Engineering 目标",
    "/loop": "启动/查看/停止 Loop",
    "/review": "只读审查当前改动 / 隔离修复 / 查看审查记录",
    "/collaboration": "查看协作消息和最终交付状态",
    "/diagram": "查看最近回复中的 Mermaid 图，随窗口大小重绘",
    "/readonly": "本轮只读，例如 /readonly 检查当前改动",
    "/model": "查看和切换模型配置",
    "/tools": "列出可用工具、MCP server 与 Skill",
}
_ATTACHMENT_SUBCOMMANDS = {
    "clear": "清空尚未发送的图片",
    "clear-session": "清理当前 Session 的全部历史图片",
}
# /session 子命令 → 说明
_SESSION_SUBCOMMANDS = {
    "list": "列出所有活跃 session",
    "agents": "列出可用的 Agent",
    "new": "新建并切换到一个 Agent 会话",
    "open": "打开历史会话，不继续任务",
    "switch": "同 /session open",
    "rename": "重命名当前 session",
    "archive": "归档当前 session(软删除,可恢复)",
    "delete": "彻底删除 session 及消息(不可恢复)",
}
# /context 子命令 → 说明
_CONTEXT_SUBCOMMANDS = {
    "last": "查看最近一次 context_plan",
    "stats": "统计最近 context_plan 的作用域与估算",
    "compact": "立即压缩当前会话的可压缩历史",
    "disable-auto-compact": "禁用本会话的自动压缩",
    "enable-auto-compact": "重新启用本会话的自动压缩",
}
# /tools 子命令 → 说明
_TOOLS_SUBCOMMANDS = {
    "mcp": "只列出 MCP server 及其工具数量",
    "skills": "只列出 Skill 及启用状态",
}
# /goal 子命令 → 说明
_GOAL_SUBCOMMANDS = {
    "new": "创建新 GoalSpec",
    "show": "显示当前或指定 goal",
}
# /loop 子命令 → 说明
_REVIEW_SUBCOMMANDS = {"fix": "隔离修复 :: 验证命令", "show": "查看审查记录"}
_LOOP_SUBCOMMANDS = {
    "start": "启动 Loop，可选 --review",
    "evidence": "查看验证及审查证据",
    "diff": "查看交付差异",
    "resume": "恢复 Loop",
    "status": "显示 Loop 状态",
    "stop": "停止 Loop (Ctrl-C)",
}
# /model 子命令 → 说明
_MODEL_SUBCOMMANDS = {
    "list": "列出所有配置的模型",
    "current": "显示当前使用的模型详情",
    "switch": "切换到指定模型",
    "param": "调整当前会话的模型参数",
}


class _SlashCompleter(Completer):
    """斜杠命令补全器:输入 `/` 时弹出命令,并对 /session 做子命令 / 参数补全。

    三级补全:
      1. `/` / `/se…`           → 顶层命令(/reset, /session)
      2. `/session ` + 子命令前缀 → list/agents/new/open/rename/archive
      3. `/session open ` + 前缀 → 已有 session id(从 router 实时取)
         `/session new ` + 前缀    → 可用 agent id
    普通文本(不以 / 开头)不补全,不打扰正常对话输入。
    """

    def __init__(self, router: SessionRouter):
        self._router = router

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/"):
            return  # 普通对话输入,不补全

        parts = text.split()
        # ── 第一级:顶层命令 ──（还没打空格,或就一个 token）
        if len(parts) <= 1 and not text.endswith(" "):
            word = parts[0] if parts else "/"
            for cmd, desc in _SLASH_COMMANDS.items():
                if cmd.startswith(word):
                    yield Completion(cmd, start_position=-len(word), display_meta=desc)
            return

        if parts[0] == "/usage":
            prefix = "" if text.endswith(" ") else parts[-1]
            args = parts[1:] if not prefix else parts[1:-1]
            if not args:
                options = PERIODS
            elif len(args) == 1 and args[0] in PERIODS:
                options = {"--global": "全部工作区"}
            else:
                return
            for sub, desc in options.items():
                if sub.startswith(prefix):
                    yield Completion(sub, start_position=-len(prefix), display_meta=desc)
            return

        if parts[0] == "/collaboration":
            prefix = "" if len(parts) == 1 else parts[1]
            if (len(parts) == 1 or (len(parts) == 2 and not text.endswith(" "))) and "history".startswith(prefix):
                yield Completion("history", start_position=-len(prefix), display_meta="查看协作历史")
            return
        if parts[0] not in ("/session", "/context", "/goal", "/loop", "/review", "/model", "/attachments", "/tools"):
            return  # 只有这几个有更深层补全

        # ── 第二级:/attachments 子命令 ──
        if parts[0] == "/attachments":
            if len(parts) == 1 or (len(parts) == 2 and not text.endswith(" ")):
                prefix = parts[1] if len(parts) == 2 else ""
                for sub, desc in _ATTACHMENT_SUBCOMMANDS.items():
                    if sub.startswith(prefix):
                        yield Completion(
                            sub, start_position=-len(prefix), display_meta=desc,
                        )
            return

        # ── 第二级:/context 子命令 ──
        if parts[0] == "/context":
            if len(parts) == 1 or (len(parts) == 2 and not text.endswith(" ")):
                prefix = parts[1] if len(parts) == 2 else ""
                for sub, desc in _CONTEXT_SUBCOMMANDS.items():
                    if sub.startswith(prefix):
                        yield Completion(sub, start_position=-len(prefix), display_meta=desc)
            return

        # ── 第二级:/goal 子命令 ──
        if parts[0] == "/goal":
            if len(parts) == 1 or (len(parts) == 2 and not text.endswith(" ")):
                prefix = parts[1] if len(parts) == 2 else ""
                for sub, desc in _GOAL_SUBCOMMANDS.items():
                    if sub.startswith(prefix):
                        yield Completion(sub, start_position=-len(prefix), display_meta=desc)
            return

        # ── 第二级:/loop 子命令 ──
        if parts[0] in ("/loop", "/review"):
            if len(parts) == 1 or (len(parts) == 2 and not text.endswith(" ")):
                prefix = parts[1] if len(parts) == 2 else ""
                commands = _LOOP_SUBCOMMANDS if parts[0] == "/loop" else _REVIEW_SUBCOMMANDS
                for sub, desc in commands.items():
                    if sub.startswith(prefix):
                        yield Completion(sub, start_position=-len(prefix), display_meta=desc)
            return

        # ── 第二级:/tools 子命令 ──
        if parts[0] == "/tools":
            if len(parts) == 1 or (len(parts) == 2 and not text.endswith(" ")):
                prefix = parts[1] if len(parts) == 2 else ""
                for sub, desc in _TOOLS_SUBCOMMANDS.items():
                    if sub.startswith(prefix):
                        yield Completion(sub, start_position=-len(prefix), display_meta=desc)
            return

        # ── 第二级:/model 子命令 ──
        if parts[0] == "/model":
            if len(parts) == 1 or (len(parts) == 2 and not text.endswith(" ")):
                prefix = parts[1] if len(parts) == 2 else ""
                for sub, desc in _MODEL_SUBCOMMANDS.items():
                    if sub.startswith(prefix):
                        yield Completion(sub, start_position=-len(prefix), display_meta=desc)
            # ── 第三级:/model switch <profile_name> 的参数 ──
            elif len(parts) >= 2 and parts[1] == "switch":
                from app.config.loader import load_profiles
                arg_prefix = parts[2] if (len(parts) >= 3 and not text.endswith(" ")) else ""
                try:
                    profiles = load_profiles()
                    for profile_name, profile in profiles.items():
                        if profile_name.startswith(arg_prefix):
                            desc = f"{profile.provider} / {profile.model}"
                            yield Completion(profile_name, start_position=-len(arg_prefix),
                                           display_meta=desc)
                except Exception:
                    pass
            # ── 第三级:/model param <key> [<value>] 的参数 ──
            elif len(parts) >= 2 and parts[1] == "param":
                # 参数名与取值说明都取自 _MODEL_PARAM_SPECS，与 /model param
                # 的输出共用一份，避免补全提示和实际说明对不上。
                if len(parts) == 2 or (len(parts) == 3 and not text.endswith(" ")):
                    param_prefix = parts[2] if len(parts) == 3 else ""
                    for name, spec in _MODEL_PARAM_SPECS.items():
                        if name.startswith(param_prefix):
                            yield Completion(name, start_position=-len(param_prefix),
                                             display_meta=spec["summary"])
                elif len(parts) >= 3:
                    spec = _MODEL_PARAM_SPECS.get(parts[2].strip().lower())
                    if spec is None:
                        return
                    value_prefix = parts[3] if (len(parts) == 4 and not text.endswith(" ")) else ""
                    for value, desc in spec["values"]:
                        if value.startswith(value_prefix):
                            yield Completion(value, start_position=-len(value_prefix),
                                             display_meta=desc)
            return

        # ── 第二级:/session 子命令 ──
        if len(parts) == 1 or (len(parts) == 2 and not text.endswith(" ")):
            prefix = parts[1] if len(parts) == 2 else ""
            for sub, desc in _SESSION_SUBCOMMANDS.items():
                if sub.startswith(prefix):
                    yield Completion(sub, start_position=-len(prefix), display_meta=desc)
            return

        # ── 第三级:open/switch/delete <session_id> / new <agent_id> 的参数 ──
        sub = parts[1]
        arg_prefix = parts[2] if (len(parts) >= 3 and not text.endswith(" ")) else ""
        if sub in ("open", "switch", "delete"):
            for row in self._router.list_sessions():
                if row["id"].startswith(arg_prefix):
                    yield Completion(row["id"], start_position=-len(arg_prefix),
                                     display_meta=row.get("title", ""))
        elif sub == "new":
            for aid, prof in self._router.list_profiles().items():
                if aid.startswith(arg_prefix):
                    yield Completion(aid, start_position=-len(arg_prefix),
                                     display_meta=getattr(prof, "name", ""))



def _scan_for_esc(data: bytes) -> bool:
    """判断一段从 stdin 读到的字节里是否含"单独的 Esc 键"。

    Esc 键本身是单字节 0x1b。但方向键 / 功能键等也以 0x1b 开头(转义序列,如
    方向键是 ESC [ A)。区分办法:0x1b 后面紧跟 '[' 或 'O' 的是转义序列,不算;
    0x1b 是这段数据的最后一个字节、或后面跟的不是 '[' / 'O',才认定为真正的 Esc。

    抽成纯函数便于单测(终端 raw mode 本身难自动化测)。
    """
    i = 0
    n = len(data)
    while i < n:
        if data[i] == 0x1B:  # ESC
            nxt = data[i + 1] if i + 1 < n else None
            if nxt in (0x5B, 0x4F):  # '[' or 'O' → 转义序列(方向键等),跳过整段
                i += 2
                continue
            return True  # 单独的 Esc
        i += 1
    return False


class _EscWatcher:
    """监听 stdin 的 Esc 键,按下时调 on_esc()。用作上下文管理器。

    为什么需要它:模型调用是同步阻塞的,普通按键(非信号)无法像 Ctrl-C 那样靠
    signal 打断。这里把终端切到 cbreak(非规范、无回显),起一个 daemon 线程轮询
    stdin;读到单独的 Esc 就回调(通常去置位 CancelToken),实现"按 Esc 中断当前
    回复、回到提示符重新引导"。

    优雅降级:非 TTY(管道/重定向)或 Windows(无 termios)时不启用,直接空转,
    用户仍可用 Ctrl-C。退出时务必恢复终端原状(finally)。
    """

    def __init__(self, on_esc):
        self._on_esc = on_esc
        self._stop = threading.Event()
        self._paused = threading.Event()  # 置位时后台线程不读 stdin(让前台菜单独占)
        self._thread = None
        self._fd = None
        self._saved = None
        self._enabled = self._can_enable()

    def pause(self) -> None:
        """暂停读 stdin(前台 prompt_toolkit 菜单需要独占时调,见 input_arbiter)。"""
        self._paused.set()

    def resume(self) -> None:
        """恢复读 stdin。"""
        self._paused.clear()

    @staticmethod
    def _can_enable() -> bool:
        try:
            return sys.stdin.isatty()
        except (ValueError, AttributeError):
            return False

    def __enter__(self) -> "_EscWatcher":
        if not self._enabled:
            return self
        if platform.system() == "Windows":
            from app.util.input_arbiter import set_background_reader
            set_background_reader(self)
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
            return self
        import termios
        import tty
        try:
            self._fd = sys.stdin.fileno()
            self._saved = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)  # 非规范模式:按键即可读,无需回车;保留 Ctrl-C 信号
        except (termios.error, ValueError, OSError):
            self._enabled = False  # 拿不到终端属性就放弃,降级到仅 Ctrl-C
            return self
        # 注册为当前后台 reader,供菜单等前台 UI 临时暂停(独占 stdin)
        from app.util.input_arbiter import set_background_reader
        set_background_reader(self)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.5)
        if self._enabled:
            from app.util.input_arbiter import clear_background_reader
            clear_background_reader(self)
        if self._enabled and self._saved is not None and self._fd is not None:
            import termios
            try:
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
            except (termios.error, ValueError, OSError):
                pass

    def _run(self) -> None:
        if platform.system() == "Windows":
            self._run_windows()
            return
        import select
        last_esc_time = 0.0
        debounce_seconds = 0.5  # 防抖窗口:同一次按键产生的多个事件只触发一次
        while not self._stop.is_set():
            if self._paused.is_set():
                # 暂停期间不碰 stdin(前台菜单在用),睡一小会儿再看
                time.sleep(0.05)
                continue
            try:
                r, _, _ = select.select([self._fd], [], [], 0.1)
            except (ValueError, OSError):
                break  # fd 被关闭(主线程在退出),停
            if not r or self._paused.is_set():
                continue
            try:
                data = os.read(self._fd, 64)
            except (OSError, ValueError):
                break
            if not data:
                continue
            if _scan_for_esc(data):
                now = time.time()
                if now - last_esc_time > debounce_seconds:
                    last_esc_time = now
                    try:
                        self._on_esc()
                    except Exception:
                        pass

    def _run_windows(self) -> None:
        """Windows 控制台没有 termios/select，使用 msvcrt 非阻塞读取按键。"""
        import msvcrt

        while not self._stop.is_set():
            if self._paused.is_set() or not msvcrt.kbhit():
                time.sleep(0.02)
                continue
            key = msvcrt.getwch()
            if key in ("\x00", "\xe0"):
                if msvcrt.kbhit():
                    msvcrt.getwch()  # 消费方向键/功能键的第二个字符
                continue
            if key == "\x1b":
                try:
                    self._on_esc()
                except Exception:
                    pass


def _chat_with_cancel(
    session: AgentSession,
    line: str,
    *,
    resume: bool = False,
    service: RuntimeService | None = None,
    images: list[ImageAttachment] | None = None,
    live_input: LiveTurnInput | None = None,
) -> str:
    """跑一轮 chat,并把 Ctrl-C 接到协作式取消(对应 PRD 紧急停止)。

    编排路径(orchestrate=True)的模型调用是同步阻塞的,无法被强行打断;取消采用
    协作式:Ctrl-C 时把 CancelToken 置位,Orchestrator 在下一个安全检查点(claim
    下一个任务前 / 调模型前 / 执行工具前)抛 Cancelled 干净退出。第一次 Ctrl-C 触发
    取消;若用户连按(取消尚未生效),让默认 KeyboardInterrupt 冒泡到上层中断。

    resume=True 时继续上一轮未完成的任务(失败任务重置为 pending)。

    取消有两个入口,都置位同一个 CancelToken:
      - Ctrl-C:signal 处理器(连按强制中断);
      - Esc:_EscWatcher 监听 stdin(按一下中断,回提示符后可重新输入引导方向)。
    中断后历史保持可继续状态(executor 会给未执行工具补合成结果),下一轮输入即可
    在被中断的上下文上调整方向(steering)。

    只在主线程、且 stdin 为 TTY 时装 SIGINT 处理器;非交互(单测 / 管道)直接跑。
    """
    import signal

    token = CancelToken()
    run_id = f"run-{uuid.uuid4().hex}"

    def execute_chat():
        request_count = 0
        warned = set()

        def show_usage(kind, payload):
            nonlocal request_count
            if kind == "model.request.finished":
                request_count += 1
                text = _format_request_usage(request_count, payload)
                if warning := usage_alerts(payload, warned):
                    text += f" · {payload.get('model') or '模型'} · {warning}"
                _emit_progress_notice(text, marker="[request]")

        if service is None:
            from app.models.request_audit import observe_model_requests
            with observe_model_requests(show_usage):
                return session.chat(line, images=images, cancel=token, resume=resume)

        def handle_event(event):
            if event.turn_id == run_id:
                show_usage(event.kind, event.payload)

        unsubscribe = service.subscribe_protocol(handle_event)
        try:
            return service.send_message(line, images=images, cancel=token, resume=resume, run_id=run_id)
        finally:
            unsubscribe()

    if live_input is not None:
        global _LIVE_INPUT
        _LIVE_INPUT = live_input
        if service is not None:
            live_input.on_steer = lambda text: service.steer_turn(run_id, text)
        try:
            def execute():
                result = execute_chat()
                live_input.run_status = getattr(session, "last_run_status", "")
                usage = getattr(session, "last_turn_usage", None)
                if isinstance(usage, dict) and hasattr(live_input, "composer"):
                    live_input.composer.set_total_usage(usage)
                return result
            return live_input.run(execute, token)
        except (KeyboardInterrupt, Cancelled) as exc:
            token.cancel("keyboard_interrupt" if isinstance(exc, KeyboardInterrupt)
                         else exc.reason or "operation_cancelled")
            session.last_run_status = "cancelled"
            return "已中断。"
        finally:
            _LIVE_INPUT = None
            if token.cancelled and token.reason != "budget_exhausted":
                reason = {
                    "keyboard_escape": "收到 Esc",
                    "keyboard_interrupt": "收到 Ctrl+C / SIGINT",
                    "input_eof": "终端输入流已关闭（EOF）",
                    "approval_cancelled": "审批被取消",
                    "verification_approval_cancelled": "子任务集成的验证命令审批被取消",
                    "integration_approval_cancelled": "子任务补丁的应用审批被取消",
                    "model_callback_error": "模型输出回调异常",
                    "operation_cancelled": "工具或内部操作被取消",
                    "api_cancel": "收到 API 取消请求",
                    "service_shutdown": "运行服务关闭",
                    "input_worker_error": "执行或输入协程异常，详情见错误信息",
                }.get(token.reason, "来源未标记，请检查运行事件")
                _emit_progress_notice(f"本轮已停止：{reason}；任务未必完成，可继续输入指令")
    can_trap = threading.current_thread() is threading.main_thread()
    prev_handler = None

    def _request_cancel(via: str) -> None:
        if not token.cancelled:
            token.cancel("keyboard_escape" if via == "Esc" else "keyboard_interrupt")
            _emit_progress_notice(
                f"已收到 {via}，正在立即停止；之后可输入新指令或 /resume 继续",
                marker="⏹",
            )

    if can_trap:
        def _on_sigint(signum, frame):
            if not token.cancelled:
                _request_cancel("Ctrl-C")
            else:
                # 已请求过取消仍按:恢复默认行为,抛 KeyboardInterrupt 强制中断
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                raise KeyboardInterrupt
        try:
            prev_handler = signal.signal(signal.SIGINT, _on_sigint)
        except ValueError:
            can_trap = False  # 不在主线程,signal 不可用

    try:
        with _EscWatcher(on_esc=lambda: _request_cancel("Esc")):
            return execute_chat()
    finally:
        if can_trap and prev_handler is not None:
            signal.signal(signal.SIGINT, prev_handler)


def _image_command(line: str) -> tuple[str, str | None]:
    """解析 /image；返回 (action, payload)，裸命令只显示帮助，绝不发给 Agent。"""
    if line == "/image":
        return "help", None
    if line.startswith("/image "):
        value = line[len("/image "):].strip()
        return ("path", value) if value else ("help", None)
    return "not_image", None


def _image_help_text() -> str:
    return (
        "图片输入方式:\n"
        "  1. 复制图片后按 Ctrl+V / Shift+Insert，再输入问题并回车\n"
        "  2. /paste-image 读取系统剪贴板图片\n"
        "  3. /image <图片路径> 仅加入待发送队列\n"
        "  4. /image <图片路径> -- <提示词> 立即发送图片和提示词\n"
        "输入 /attachments 可查看待发送图片。"
    )


_IMAGE_PLACEHOLDER_RE = re.compile(r"\[AgentLab:image:([A-Za-z0-9_-]+)\]")


def _clipboard_key_bindings(
    pending_clipboard: dict[str, object],
    attachment_store: AttachmentStore,
    get_session_id,
) -> KeyBindings:
    """Ctrl+V/Shift+Insert：剪贴板是图片时加入待发送队列，否则正常粘贴文本。"""
    bindings = KeyBindings()

    def _paste(event) -> None:
        clipboard = capture_system_clipboard()
        if clipboard.image is not None:
            try:
                image = attachment_store.add_bytes(
                    get_session_id() or "unbound",
                    clipboard.image.data,
                    clipboard.image.name,
                )
            except AttachmentError as exc:
                pending_clipboard["error"] = str(exc)
                return
            images = pending_clipboard.setdefault("images", {})
            images[image.attachment_id] = image
            event.current_buffer.insert_text(
                f"[AgentLab:image:{image.attachment_id}]"
            )
            get_app().invalidate()
            return
        # 非图片剪贴板必须保留 prompt_toolkit 原有的文本粘贴体验。
        if clipboard.text:
            # 检测多行粘贴并显示提示（调试版本）
            import sys
            print(f"\n[DEBUG] Clipboard text length: {len(clipboard.text)}", file=sys.stderr)
            print(f"[DEBUG] Contains newline: {repr(clipboard.text[:100])}", file=sys.stderr)
            sys.stderr.flush()

            if "\n" in clipboard.text:
                lines = clipboard.text.split("\n")
                line_count = len(lines)
                # 获取或初始化粘贴计数器
                paste_count = pending_clipboard.get("paste_counter", 0) + 1
                pending_clipboard["paste_counter"] = paste_count
                # 直接打印到标准输出
                print(f"\n{_ANSI_YELLOW}[Pasted text #{paste_count} +{line_count} lines]{_ANSI_RESET}")
                sys.stdout.flush()
            event.current_buffer.insert_text(clipboard.text)

    bindings.add("c-v")(_paste)
    bindings.add("s-insert")(_paste)
    return bindings


def _extract_pasted_images(
    line: str,
    pending_clipboard: dict[str, object],
) -> tuple[str, list[ImageAttachment]]:
    images_by_id = pending_clipboard.get("images", {})
    selected: list[ImageAttachment] = []

    def replace(match: re.Match) -> str:
        attachment = images_by_id.get(match.group(1))
        if attachment is not None and attachment not in selected:
            selected.append(attachment)
        return ""

    text = _IMAGE_PLACEHOLDER_RE.sub(replace, line).strip()
    # /paste-image 和 /image（无内联 prompt）没有占位符，也约定附加到下一条
    # 普通消息，因此把队列中剩余图片一并发送。发送后才清空，slash 命令不会误吞。
    for attachment in list(images_by_id.values()):
        if attachment not in selected:
            selected.append(attachment)
    images_by_id.clear()
    return text, selected


def _extract_pasted_text(
    line: str,
    pending_clipboard: dict[str, object],
) -> str:
    """提取粘贴文本占位符，替换为实际内容。

    占位符格式：[Pasted text #N +X lines]
    实际内容存储在：pending_clipboard["paste_N"]
    """
    import re

    def replace(match: re.Match) -> str:
        paste_num = match.group(1)
        paste_id = f"paste_{paste_num}"
        actual_text = pending_clipboard.get(paste_id, "")
        if actual_text:
            # 清除已使用的粘贴内容
            pending_clipboard.pop(paste_id, None)
        return actual_text or match.group(0)  # 找不到就保留占位符

    # 匹配 [Pasted text #N +X lines]
    text = re.sub(r'\[Pasted text #(\d+) \+\d+ lines\]', replace, line)
    return text


def _format_pending_attachments(pending_clipboard: dict[str, object]) -> str:
    images = list((pending_clipboard.get("images") or {}).values())
    if not images:
        return "当前没有待发送图片。"
    lines = [f"待发送图片: {len(images)} 张"]
    for image in images:
        lines.append(
            f"  - {image.attachment_id}: {image.original_name} "
            f"({image.width}x{image.height}, {image.size_bytes} bytes)"
        )
    return "\n".join(lines)


def _prompt_fragments(router: RuntimeService, label: str) -> FormattedText:
    """每次重绘都重新读自动执行状态。

    prompt_toolkit 支持 message 为可调用对象，会在每帧求值。若在轮次开始时把
    文案固化成字符串快照，Ctrl+A 或审批菜单里的切换就不会反映到提示符上：
    关闭后 🚀 继续留着，开启后又看不到 🚀，直到下一轮重新构建提示符。
    """
    session = router.current
    if label and session is not None and session.auto_execute_enabled:
        label += " 🚀"
    return FormattedText([("class:prompt", f"{label} ❯ " if label else "❯ ")])


def _repl(router: RuntimeService) -> int:
    """交互式对话。

    用 prompt_toolkit 替代内建 input(),解决:
      - 中文宽字符按退格只删 1 列、视觉残留的问题
      - 缺少历史回放(↑/↓)、Ctrl-A/E 编辑等
    Ctrl-C 清空当前行(不退出);Ctrl-D / exit / quit 退出。
    斜杠命令:/reset 清空当前会话;/session ... 管理多 Agent。
    输入 `/` 时弹出命令补全(由 _SlashCompleter 提供)。
    """
    attachment_store = AttachmentStore()
    pending_clipboard: dict[str, object] = {"images": {}, "paste_counter": 0}

    # 创建 key_bindings
    key_bindings = _clipboard_key_bindings(
        pending_clipboard,
        attachment_store,
        lambda: router.current_id,
    )

    # Ctrl+A: 切换全自动执行模式
    @key_bindings.add("c-a")
    def _toggle_auto_execute(event) -> None:
        session = router.current
        if session is None:
            return
        enabled = session.toggle_auto_execute()
        status = "🚀 已启用" if enabled else "❌ 已关闭"
        detail = (f"（持续执行，预算 {session.auto_max_steps} 轮 / "
                  f"{session.auto_max_tool_calls} 次工具 / {session.auto_timeout_seconds / 3600:g} 小时，"
                  "Esc/Ctrl+C 停止）") if enabled else ""
        print(f"\n{status}全自动执行模式{detail}")
        get_app().invalidate()

    # 添加 bracketed paste 处理
    @key_bindings.add(Keys.BracketedPaste)
    def _handle_bracketed_paste(event):
        """处理终端的 bracketed paste mode（真正的粘贴检测）"""
        data = event.data
        if "\n" in data or "\r" in data:
            # 检测到多行粘贴
            lines = data.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            line_count = len(lines)
            paste_count = pending_clipboard.get("paste_counter", 0) + 1
            pending_clipboard["paste_counter"] = paste_count

            # 保存粘贴的完整内容
            paste_id = f"paste_{paste_count}"
            pending_clipboard[paste_id] = data

            # 显示折叠的粘贴提示，而不是完整内容
            placeholder = f"[Pasted text #{paste_count} +{line_count} lines]"
            event.current_buffer.insert_text(placeholder)
        else:
            # 单行粘贴，正常插入
            event.current_buffer.insert_text(data)

    pt_session: PromptSession = PromptSession(
        history=InMemoryHistory(),
        completer=_SlashCompleter(router),
        complete_while_typing=True,   # 边打边弹,不用按 Tab
        enable_open_in_editor=False,
        multiline=False,
        key_bindings=key_bindings,
    )

    composer = None
    if sys.stdin.isatty() and sys.stdout.isatty():
        composer = configure_composer(pt_session)
        composer.mode = lambda: bool(router.current and router.current.auto_execute_enabled)

        def active_profile():
            session = router.current
            if session is not None:
                llm = getattr(session, "llm", None)
                return getattr(llm, "profile_name", None) or "未知"
            return os.getenv("ACTIVE_PROFILE") or "未设置"

        composer.active_profile = active_profile
        recent_outputs = deque(maxlen=40)
        output_lock = threading.Lock()
        output_number = 0
        viewer_task = None

        def record_tool_output(entry, workspace):
            nonlocal output_number
            with output_lock:
                output_number += 1
                recent_outputs.append((router.current_id, output_number, entry, workspace))
                return output_number

        composer.record_tool_output = record_tool_output

        @key_bindings.add("c-o")
        def _view_tool_outputs(event):
            nonlocal viewer_task
            if viewer_task is not None and not viewer_task.done():
                return
            session_id = router.current_id
            with output_lock:
                entries = [(number, entry, workspace) for owner, number, entry, workspace in recent_outputs
                           if owner == session_id]
            if not entries:
                print("当前会话还没有可查看的工具输出。", flush=True)
                return
            from app.util.output_viewer import show_tool_outputs
            viewer_task = event.app.create_background_task(show_tool_outputs(event.app, entries))

        pt_session.bottom_toolbar = composer.hints
        pt_session.key_bindings = merge_key_bindings([key_bindings, composer.navigation_bindings])

    queued_input = None
    input_draft = ""

    def prepare_steering(text: str) -> str:
        # Image placeholders remain queued for the next turn; steering is text-only.
        return _IMAGE_PLACEHOLDER_RE.sub("", _extract_pasted_text(text, pending_clipboard)).strip()

    def thread_label() -> str:
        """Thread 摘要要查存储，按轮取一次即可：标题不会在一轮之内变化。"""
        thread = router.current_thread_summary()
        if not thread:
            return ""
        title = thread.get("title") or "?"
        # 标题可能很长，截断到合理长度
        if len(title) > 30:
            title = title[:27] + "..."
        return f"[{thread['thread_id'][:6]}·{title}]"

    prompt_label = ""

    def prompt_fragments():
        return _prompt_fragments(router, prompt_label)

    def run_chat(session, text, *, resume=False, images=None):
        nonlocal queued_input, input_draft
        live = None
        if sys.stdin.isatty() and sys.stdout.isatty():
            live = LiveTurnInput(
                pt_session, message=prompt_fragments, style=_PROMPT_STYLE,
                prepare_input=prepare_steering,
            )
        try:
            return _chat_with_cancel(
                session, text, resume=resume, service=router, images=images,
                live_input=live,
            )
        finally:
            if live is not None:
                queued_input = live.next_input
                input_draft = live.draft

    with composer_output(composer):
        while True:
            if composer is None:
                _print_input_separator()
            # 动态构建 prompt:通过 RuntimeService 获取当前 Thread 摘要。
            prompt_label = thread_label()

            try:
                if queued_input is not None:
                    line, queued_input = queued_input.strip(), None
                else:
                    if sys.stdin.isatty():
                        prewarm = getattr(getattr(router.current, "llm", None), "prewarm", None)
                        if callable(prewarm):
                            prewarm()
                    line = pt_session.prompt(
                        composer.message(prompt_fragments) if composer else prompt_fragments,
                        style=_PROMPT_STYLE, default=input_draft,
                    ).strip()
                input_draft = ""

                # 检测粘贴的多行文本并显示提示
                # 注意：prompt_toolkit 默认将多行粘贴转换为单行（用空格替换换行符）
                # 我们需要在粘贴时就检测，而不是在 prompt 返回后
                # 但如果用户在输入框内输入了很长的文本，也可以提示

            except KeyboardInterrupt:
                # Ctrl-C: 清空当前行后继续
                continue
            except EOFError:
                # Ctrl-D: 退出
                print()
                return 0

            if not line:
                # Ctrl+V 粘贴图片会插入可见占位符，因此这里不会误丢图片。
                continue
            if composer is not None:
                composer.clear_diagram()
            if line in ("exit", "quit"):
                return 0
            if line == "/version":
                print(version_text())
                continue
            if line == "/rtk":
                print(format_rtk_status())
                continue
            image_action, image_payload = _image_command(line)
            if image_action == "help":
                print(_image_help_text())
                continue
            if line == "/paste-image":
                clipboard = capture_system_clipboard()
                if clipboard.image is None:
                    print("剪贴板中没有图片。")
                    continue
                try:
                    current_session = router.current
                    if current_session is None or "vision" not in getattr(
                        current_session.llm, "capabilities", [],
                    ):
                        print(
                            "当前模型 profile 未声明 vision 能力，不能粘贴图片；"
                            "请先切换到视觉模型。"
                        )
                        continue
                    image = attachment_store.add_bytes(
                        router.current_id or "unbound",
                        clipboard.image.data,
                        clipboard.image.name,
                    )
                except AttachmentError as exc:
                    print(f"无法粘贴图片: {exc}")
                    continue
                pending_clipboard["images"][image.attachment_id] = image
                print(
                    f"已附加剪贴板图片 {image.attachment_id} "
                    f"({image.width}x{image.height})；下一条消息将发送该图片。"
                )
                continue
            if line == "/attachments":
                print(_format_pending_attachments(pending_clipboard))
                continue
            if line == "/attachments clear-session":
                session = router.current
                if session is None or router.current_id is None:
                    print("当前无活跃 session。")
                    continue
                try:
                    approved = session.approval.request(
                        "clear_session_images",
                        {
                            "session_id": router.current_id,
                            "path": str(attachment_store.root / router.current_id),
                            "purpose": "delete_all_session_images",
                        },
                    )
                except Exception as exc:
                    print(f"图片清理审批失败: {format_exception(exc)}")
                    continue
                if not approved:
                    print("已取消清理 Session 图片。")
                    continue
                try:
                    result = router.clear_session_images()
                except Exception as exc:
                    print(f"清理 Session 图片失败: {format_exception(exc)}")
                    continue
                pending_clipboard["images"].clear()
                print(
                    f"已清理当前 Session 的全部图片：删除 {result['files']} 个文件，"
                    f"移除 {result['references']} 个历史引用。文本对话已保留。"
                )
                continue
            if line == "/attachments clear":
                pending_clipboard["images"].clear()
                print("已清空待发送图片。")
                continue

            # 图片附件必须进入当前 session 的隔离目录；切换 session 时清空待发送队列，
            # 避免上一会话的敏感截图被误发到另一个 Agent。
            if line.startswith("/session"):
                before_session = router.current_id
                out = router.handle_session_command(line)
                if router.current_id != before_session:
                    pending_clipboard["images"].clear()
                if out is not None:
                    print(out)
                    if out.startswith("已打开会话:"):
                        print("\n".join(_open_history_details(router.current)))
                continue

            session = router.current
            if session is None:
                print("当前无活跃 session。用 /session new 创建。")
                continue

            if line.split(maxsplit=1)[0] == "/diagram":
                from app.util.diagram_view import show_diagrams
                show_diagrams(session.messages, line[len("/diagram"):].strip(),
                              pt_session.app if composer is not None else None)
                continue

            direct_images: list[ImageAttachment] = []
            if image_action == "path":
                raw = image_payload or ""
                # `--` 是唯一“立即发送”分隔符；只有路径时永远只入队，不触发 Agent。
                path_text, separator, prompt = raw.partition(" -- ")
                if not path_text:
                    print("用法: /image <图片路径> [-- 提示词]")
                    continue
                try:
                    image = attachment_store.add_path(
                        router.current_id or "unbound",
                        path_text.strip('"\''),
                        workspace_root=workspace_root(),
                        approval=getattr(session, "approval", None),
                    )
                except (AttachmentError, OSError) as exc:
                    print(f"无法附加图片: {exc}")
                    continue
                if "vision" not in getattr(session.llm, "capabilities", []):
                    print(
                        "当前模型 profile 未声明 vision 能力，不能发送图片；"
                        "请先用 /model switch 切换到视觉模型并新建 session。"
                    )
                    continue
                if separator and prompt.strip():
                    line = prompt.strip()
                    direct_images = [image]
                else:
                    pending_clipboard["images"][image.attachment_id] = image
                    print(
                        f"已附加 {image.original_name} ({image.width}x{image.height})；"
                        "下一条消息将发送该图片。"
                    )
                    continue
            else:
                direct_images = []

            # 其余 slash 命令也不应消耗待发送附件。
            if line == "/reset":
                session.reset()
                print("(history cleared)")
                continue

            if line == "/usage" or line.startswith("/usage "):
                print(_handle_usage_command(router, line))
                continue

            if line == "/context" or line.startswith("/context "):
                if line.split() == ["/context", "compact"]:
                    with router.observe_current_model_requests():
                        print(_handle_context_command(session, line))
                else:
                    print(_handle_context_command(session, line))
                continue

            # /model 命令:查看和切换模型配置
            if line == "/model" or line.startswith("/model "):
                print(_handle_model_command(router, line))
                continue

            # /tools 命令:查看工具 / MCP / Skill 详情
            if line == "/tools" or line.startswith("/tools "):
                print(_handle_tools_command(session, line))
                continue

            if line == "/readonly":
                print("用法 /readonly <本轮只读任务>")
                continue

            if line == "/collaboration" or line.startswith("/collaboration "):
                print(_collaboration_history(router) if line in ("/collaboration", "/collaboration history")
                      else "用法 /collaboration history")
                continue

            # /goal 和 /loop 命令通过 RuntimeService 显式入口处理。
            if line.startswith(("/goal", "/loop", "/review")):
                live = None
                if line.startswith(("/loop start", "/loop resume", "/review")) and sys.stdin.isatty() and sys.stdout.isatty():
                    live = LiveTurnInput(
                        pt_session, message=prompt_fragments, style=_PROMPT_STYLE,
                        prepare_input=prepare_steering,
                    )
                global _LIVE_INPUT
                _LIVE_INPUT = live
                try:
                    if line.startswith("/review"):
                        out = router.handle_review_command(line)
                    elif line.startswith("/goal"):
                        out = router.handle_goal_command(line)
                    else:
                        out = router.handle_loop_command(line)
                except (Cancelled, KeyboardInterrupt):
                    out = "已中断。"
                except Exception as exc:
                    out = format_exception(exc)
                finally:
                    _LIVE_INPUT = None
                    if live is not None:
                        queued_input, input_draft = live.next_input, live.draft
                if out:
                    print(out)
                continue

            # 提取粘贴文本占位符，替换为实际内容
            line = _extract_pasted_text(line, pending_clipboard)

            line, pasted_images = _extract_pasted_images(line, pending_clipboard)
            images = direct_images + pasted_images
            if not line and images:
                line = "请分析这些图片。"

            # /resume:继续上一轮未完成的任务(失败任务重置为 pending 重试)。
            # 可带补充说明(/resume <提示>),否则用默认继续指令。
            if line == "/resume" or line.startswith("/resume "):
                recovery = getattr(session, "latest_recovery", lambda: None)()
                if recovery:
                    try:
                        run_chat(session, line[len("/resume"):].strip() or "继续", resume=True, images=images)
                    except Exception as exc:
                        print(f"  !! {format_exception(exc)}\n", file=sys.stderr)
                        continue
                    _print_stats(session)
                    continue
                store = getattr(session, "task_store", None)
                pending_processes = getattr(session, "pending_terminal_sessions", {})
                if (store is None or store.is_empty()) and not pending_processes:
                    print("没有可继续的任务(任务列表为空)。直接输入新目标即可开始。")
                    continue
                summary = store.summary() if store is not None else {}
                if not pending_processes and not summary.get("failed") and not summary.get("pending") \
                        and not summary.get("blocked") and not summary.get("in_progress"):
                    print("所有任务都已完成,没有需要继续的任务。")
                    continue
                extra = line[len("/resume"):].strip()
                goal = extra or "继续完成上一轮未完成的任务。"
                try:
                    run_chat(
                        session,
                        goal,
                        resume=True,
                        images=images,
                    )
                except Exception as exc:
                    print(f"  !! {format_exception(exc)}\n", file=sys.stderr)
                    continue
                _print_stats(session)
                continue

            try:
                repaired = _repair_dangling_tool_use(session)
                if repaired:
                    print(f"  ⚠ 检测到 {repaired} 个悬空 tool_use，已自动修复（历史损坏可能由上次中断引起）。",
                          file=sys.stderr)
                run_chat(session, line, images=images)
            except Exception as exc:
                # 脱敏后输出,避免 Authorization / API key 等凭据泄漏到终端
                print(f"  !! {format_exception(exc)}\n", file=sys.stderr)
                continue
            _print_stats(session)


def _repair_dangling_tool_use(session) -> int:
    """检测并修复 messages 里悬空的 tool_use（没有配对 tool_result 的 assistant 消息）。

    Anthropic / Bedrock 要求每个 tool_use 块后面紧跟 tool_result，否则报
    TOOL_USE_RESULT_MISMATCH 500 错误。executor 的 except BaseException 兜底已
    能阻止新损坏产生；这个函数处理已存在于 session.messages 里的历史损坏
    （从 SQLite 恢复的旧会话、或极端情况下漏网的损坏）。

    返回修复的悬空 tool_use 数量（0 表示无需修复）。
    """
    from app.agent.executor import INTERRUPTED_TOOL_RESULT

    messages = getattr(session, "messages", None)
    if not messages:
        return 0

    llm = getattr(session, "llm", None)
    if llm is None:
        return 0

    repaired = 0
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") != "assistant":
            i += 1
            continue
        # 收集本条 assistant 消息里所有 tool_use 的 id
        content = msg.get("content", [])
        tool_use_ids = []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_use_ids.append(block["id"])
        if not tool_use_ids:
            i += 1
            continue
        # 检查紧跟的下一条消息是否是 tool_result
        next_i = i + 1
        if next_i < len(messages):
            next_msg = messages[next_i]
            next_content = next_msg.get("content", [])
            if isinstance(next_content, list):
                result_ids = {
                    b.get("tool_use_id") for b in next_content
                    if isinstance(b, dict) and b.get("type") == "tool_result"
                }
                if result_ids >= set(tool_use_ids):
                    i += 1
                    continue  # 配对完整
        # 有悬空 tool_use，在其后插入合成 tool_result
        from app.models.protocol import ToolResult
        synthetic = [
            ToolResult(tool_call_id=tid, output=INTERRUPTED_TOOL_RESULT, is_error=False)
            for tid in tool_use_ids
        ]
        patch = llm.format_tool_results(synthetic)
        messages[next_i:next_i] = patch
        repaired += len(tool_use_ids)
        i += 2  # 跳过刚插入的 tool_result
    return repaired


def _workspace_directory(value: str) -> Path:
    """解析并校验 CLI workspace 参数。"""
    try:
        path = Path(value).expanduser().resolve(strict=True)
    except OSError as exc:
        raise argparse.ArgumentTypeError(f"workspace 不可访问: {exc}") from exc
    if not path.is_dir():
        raise argparse.ArgumentTypeError(f"workspace 不是目录: {path}")
    return path


def main(argv: list[str] | None = None) -> int:
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "auth":
        from app.auth.cli import main as auth_main
        return auth_main(argv[1:])
    parser = argparse.ArgumentParser(prog="agentlab")
    parser.add_argument(
        "--version",
        action="version",
        version=version_text(),
        help="显示当前 AgentLab 版本后退出",
    )
    parser.add_argument("-p", "--prompt", help="一次性 prompt，执行完即退出")
    parser.add_argument(
        "--image", action="append", default=[],
        help="为单次 prompt 附加图片路径，可重复使用",
    )
    parser.add_argument("-y", "--yes", action="store_true", help="自动放行所有工具调用")
    parser.add_argument("--profile", help="使用 config/models.yaml 中的指定 profile")
    session_selection = parser.add_mutually_exclusive_group()
    session_selection.add_argument("--session", metavar="ID", help="打开指定历史会话，不继续任务")
    session_selection.add_argument("--last-session", action="store_true", help="打开最近会话（默认），没有历史则新建")
    session_selection.add_argument("--new-session", action="store_true", help="新建会话，不加载历史")
    parser.add_argument(
        "-w",
        "--workspace",
        type=_workspace_directory,
        help="Agent 可操作的工作区目录；相对路径按当前终端目录解析",
    )
    args = parser.parse_args(argv)
    if args.image and not args.prompt:
        parser.error("--image 必须和 -p/--prompt 一起使用；交互模式请用 /image")

    # 显式 CLI 参数优先于项目 .env。load_dotenv(override=False) 会保留该值。
    if args.workspace is not None:
        os.environ["WORKSPACE_ROOT"] = str(args.workspace)

    try:
        session_options = {}
        if args.session is not None:
            session_options["session_id"] = args.session
        elif args.new_session:
            session_options["new_session"] = True
        router = _build_session(auto_approve=args.yes, profile=args.profile, **session_options)

        try:
            if args.prompt:
                session = router.current
                images: list[ImageAttachment] = []
                try:
                    attachment_store = AttachmentStore()
                    for image_path in args.image:
                        images.append(attachment_store.add_path(
                            router.current_id or "unbound",
                            image_path,
                            workspace_root=workspace_root(),
                            approval=session.approval,
                        ))
                    _chat_with_cancel(
                        session, args.prompt, service=router, images=images,
                    )
                finally:
                    _print_stats(session)
                return 0
            return _repl(router)
        finally:
            router.close()  # 取消 run/审批并关闭所有 session、PTY 和 MCP
    except KeyboardInterrupt:
        print()
        return 130
    except SystemExit:
        raise
    except Exception as exc:
        # 顶层兜底:打印脱敏后的 traceback,避免凭据泄漏
        sys.stderr.write((str(exc) + "\n") if getattr(exc, "user_actionable", False) else format_traceback(exc))
        sys.stderr.flush()
        return 1



if __name__ == "__main__":
    raise SystemExit(main())
