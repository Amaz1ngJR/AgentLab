"""A bottom composer using native terminal output, selection and scrollback."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
import asyncio
import sys
import threading
import time

from prompt_toolkit.formatted_text import to_formatted_text
from prompt_toolkit.filters import to_filter
from prompt_toolkit.layout.containers import VerticalAlign
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import StdoutProxy
from prompt_toolkit.application.current import set_app
from prompt_toolkit.application import run_in_terminal
from app.util.progress_format import SPINNER_FRAMES, format_duration
from app.util.terminal import terminal_columns, usable_columns, watch_diagram_width
from app.util.text import display_width, truncate_to_width, wrap_display_line


# 运行结果 → 结束横幅文案。key 是 AgentSession.last_run_status 的取值集合
# （见 app/agent/orchestrator.py 与 runtime.py 的赋值点）。
_RUN_STATUS_LABELS: dict[str, tuple[str, str]] = {
    "completed": ("Done", "已完成"),
    "failed": ("Failed", "执行失败"),
    "blocked": ("Blocked", "尚未完成"),
    "budget_exhausted": ("Stopped", "预算耗尽，尚未完成"),
    "cancelled": ("Stopped", "已停止"),
}

# 既没有 run_status（旧调用方 / 交互式中断）也没有 cancelled/failed 标记时的文案。
_UNKNOWN_END_STATE = "Ended", "本轮结束，完成状态未确认"

_SUBAGENT_STATES = {
    "running": ("↳", "执行中", "running"),
    "succeeded": ("✓", "已返回", "succeeded"),
    "failed": ("×", "失败", "failed"),
    "blocked": ("!", "受阻", "failed"),
    "budget_exhausted": ("!", "预算耗尽", "failed"),
    "cancelled": ("–", "已停止", "hint"),
}

@dataclass(frozen=True)
class _SubagentProgress:
    role: str = ""
    task: str = ""
    status: str = "running"
    activity: str = ""
    started: float = 0.0
    elapsed: float | None = None
    output_tokens: int | None = None
    parent: str = ""


def _terminated_state(*, cancelled: bool, failed: bool, run_status: str | None) -> tuple[str, str]:
    """决定一轮结束时显示的 (标题, 阶段说明)。

    ``cancelled`` / ``failed`` 是 LiveTurnInput 自己的中断标记，优先级最高：
    worker 线程异常或用户按键时，运行状态根本来不及写入，只有这两个参数是可信的。
    其余情况以 ``run_status`` 为准 —— 它是 AgentSession 的真实结论，能区分
    "已完成"与"任务清单还没做完""预算耗尽"这些过去一律显示为已完成的情形。
    """
    if failed:
        return "Failed", "执行失败"
    if cancelled:
        return "Stopped", "已停止"
    if run_status is None:
        # 空串表示这一轮还没写入结论；与"从未设置"同样按未知处理。
        return "Done", "已完成"
    return _RUN_STATUS_LABELS.get(run_status, _UNKNOWN_END_STATE)


class NativeStdoutProxy(StdoutProxy):
    """Bind terminal writes to the owner app even on a Python 3.14 flush thread."""
    def __init__(self, application):
        self._application = application
        super().__init__(raw=True)

    def _get_app_loop(self):
        return self._application.loop if self._application.is_running else None

    def _write_and_flush(self, loop, text):
        if loop is None:
            return super()._write_and_flush(None, text)

        async def emit():
            with set_app(self._application):
                await run_in_terminal(
                    lambda: super(NativeStdoutProxy, self)._write_and_flush(None, text),
                )

        loop.call_soon_threadsafe(lambda: loop.create_task(emit()))


class ComposerLayout:
    def __init__(self, prompt):
        self.prompt = prompt
        self.status = "Ready · 等待输入"
        self.mode = lambda: False
        self.active_profile = lambda: None
        self.running = False
        self.started = None
        self.cancelled = False
        self.activity = ""
        self.usage_summary = ""
        self.phase = "启动中"
        self._native_sink = sys.stdout
        self.suspended = False
        self._lock = threading.RLock()
        self._subagents = {}
        self.reset_usage()
        prompt.layout.container.align = VerticalAlign.BOTTOM
        for window in prompt.layout.find_all_windows():
            if getattr(window.content, "buffer", None) is prompt.default_buffer:
                window.dont_extend_height = to_filter(True)
        prompt.reserve_space_for_menu = 0
        prompt.mouse_support = False
        prompt.erase_when_done = False
        prompt.app.full_screen = False
        prompt.app.renderer.full_screen = False
        prompt.app.min_redraw_interval = .05
        self.navigation_bindings = KeyBindings()
        self._diagram = None
        self._resize_task = None
        watch_diagram_width(prompt.app, lambda: self._diagram is not None and not self.running)
        prompt.app.after_render += self._check_diagram_width

    def remember_diagram(self, source, layout):
        # A terminal cannot edit its scrollback. Retain only the latest diagram
        # with a useful wider representation, scoped to the current prompt.
        self._diagram = (source, layout.upgrade_at) if layout and layout.upgrade_at else None

    def clear_diagram(self):
        self._diagram = None

    def _check_diagram_width(self, app):
        pending = self._diagram
        if (not pending or self.running or self.suspended or not app.is_running or app.is_done
                or (self._resize_task and not self._resize_task.done())):
            return
        if usable_columns(terminal_columns(output=app.output)) >= pending[1]:
            self._resize_task = app.create_background_task(self._upgrade_diagram(app, pending))

    async def _upgrade_diagram(self, app, pending):
        from app.util.markdown import mermaid_layout
        # Wait for the user to finish dragging. Never erase text above the prompt.
        while self._diagram is pending and not self.running and not self.suspended:
            columns = terminal_columns(output=app.output)
            width = usable_columns(columns)
            if width < pending[1]:
                return
            await asyncio.sleep(.35)
            if terminal_columns(output=app.output) != columns:
                continue
            layout = await asyncio.to_thread(mermaid_layout, pending[0], width)
            if self._diagram is not pending or self.running or self.suspended or app.is_done:
                return
            if terminal_columns(output=app.output) != columns:
                continue
            self.remember_diagram(pending[0], layout)
            if layout and layout.text:
                self.append_output(f"\nMermaid · {columns} 列\n{layout.text}\n")
            return

    def reset_subagents(self):
        with self._lock:
            self._subagents.clear()

    def update_subagent(self, payload, *, activity=None):
        sid = payload.get("subagent_id")
        if not sid:
            return
        with self._lock:
            now = time.monotonic()
            started_at = payload.get("started_at")
            age = max(0, time.time() - started_at) if isinstance(started_at, (int, float)) else 0
            previous = self._subagents.get(sid, _SubagentProgress(started=now - age))
            status = payload.get("execution_status", payload.get("status", previous.status))
            elapsed = previous.elapsed
            if elapsed is None and status != "running":
                finished_at = payload.get("finished_at")
                elapsed = (max(0, finished_at - started_at)
                           if isinstance(finished_at, (int, float)) and isinstance(started_at, (int, float))
                           else max(0, now - previous.started))
            usage = payload.get("usage") or {}
            output_tokens = usage.get("output_tokens", payload.get("output_tokens", previous.output_tokens))
            self._subagents[sid] = replace(
                previous, role=payload.get("role") or previous.role,
                task=payload.get("task_preview") or previous.task, status=status,
                activity=previous.activity if activity is None else activity,
                elapsed=elapsed, output_tokens=output_tokens,
                parent=payload.get("parent_subagent_id") or previous.parent,
            )

    @staticmethod
    def _subagent_tree(agents):
        """按 parent 聚合成树，返回 DFS 序的 (sid, prefix)。父级在前，同级运行中优先。"""
        by_id = dict(agents)
        children: dict[str, list[str]] = {}
        roots: list[str] = []
        for sid, agent in agents:
            parent = agent.parent if agent.parent in by_id and agent.parent != sid else ""
            (children.setdefault(parent, []).append(sid) if parent else roots.append(sid))
        order = sorted(roots, key=lambda s: by_id[s].status != "running")
        lines: list[tuple[str, str]] = []
        visited: set[str] = set()

        def walk(sids, ancestor_last):
            pending = sorted([s for s in sids if s not in visited],
                             key=lambda s: by_id[s].status != "running")
            for index, sid in enumerate(pending):
                if sid in visited:
                    continue
                visited.add(sid)
                last = index == len(pending) - 1
                if ancestor_last:
                    prefix = "".join("   " if done else "│  " for done in ancestor_last) + "⎿ "
                else:
                    prefix = "└─ " if last else "├─ "
                lines.append((sid, prefix))
                nested = children.get(sid)
                if nested:
                    walk(nested, ancestor_last + [last])

        walk(order, [])
        return lines

    def subagent_fragments(self, width, rows):
        if not self.running or rows < 2:
            return []
        with self._lock:
            agents = list(self._subagents.items())
        if not agents:
            return []
        by_id = dict(agents)
        lines = self._subagent_tree(agents)
        hidden = max(0, len(agents) - (rows - 1))
        summary = f"主 Agent · 子任务 {len(agents)}"
        if hidden:
            summary += f" · +{hidden}"
        fragments = [("class:composer.hint", "\n" + truncate_to_width(summary, width))]
        now = time.monotonic()
        for sid, prefix in lines[:rows - 1]:
            agent = by_id[sid]
            marker, label, color = _SUBAGENT_STATES.get(agent.status, ("·", "已结束", "hint"))
            style = "class:composer.hint" if color == "hint" else f"class:composer.agent.{color}"
            action = agent.activity if agent.status == "running" else ""
            detail = " · ".join(part for part in (action or agent.task, agent.role) if part)
            text = f"{prefix}{marker} {label} #{sid[-6:]}  {detail}".rstrip()
            text = "".join(ch if ch.isprintable() else " " for ch in text)
            if width >= 55:
                elapsed = agent.elapsed if agent.elapsed is not None else now - agent.started
                metrics = format_duration(elapsed)
                if agent.output_tokens is not None:
                    tokens = agent.output_tokens
                    amount = str(tokens) if tokens < 1000 else f"{tokens / 1000:.1f}k"
                    metrics += f" · ↓ {amount} tokens"
                text = truncate_to_width(text, width - display_width(metrics) - 2)
                padding = width - display_width(text) - display_width(metrics)
                fragments.extend([(style, "\n" + text), ("class:composer.hint", " " * padding + metrics)])
            else:
                fragments.append((style, "\n" + truncate_to_width(text, width)))
        return fragments

    def reset_usage(self):
        with self._lock:
            self._usage_sources = {}
            self.usage_totals = {"input_tokens": 0, "output_tokens": 0}
            self._usage_known = {"input_tokens": 0, "output_tokens": 0}
            self._usage_authoritative = False
            self._refresh_usage_summary()

    def record_usage(self, source, metrics, *, final=False):
        """同一次调用覆盖快照，不同调用累加；刷新次数不会重复计费。"""
        with self._lock:
            if self._usage_authoritative:
                return
            old = self._usage_sources.get(source, {})
            current = {}
            for key in self.usage_totals:
                value = max(0, int(metrics.get(key, 0) or 0))
                known = final or value > 0 or old.get(key, (0, False))[1]
                before, was_known = old.get(key, (0, False))
                self.usage_totals[key] += value - before
                self._usage_known[key] += int(known) - int(was_known)
                current[key] = (value, known)
            self._usage_sources[source] = current
            self._refresh_usage_summary()

    def set_total_usage(self, usage):
        """轮次结束后，用运行层的实际累计值校准，包括未流式展示的调用。"""
        with self._lock:
            for key in self.usage_totals:
                self.usage_totals[key] = max(0, int(usage.get(key, 0) or 0))
                self._usage_known[key] = 1
            self._usage_authoritative = True
            self._refresh_usage_summary()

    def _refresh_usage_summary(self):
        def formatted(n):
            if n < 1000:
                return str(n)
            if n < 1_000_000:
                return f"{n / 1000:.1f}k" if n < 100_000 else f"{n / 1000:.0f}k"
            return f"{n / 1_000_000:.2f}m" if n < 100_000_000 else f"{n / 1_000_000:.1f}m"
        self.usage_summary = " · ".join(
            f"累计 {label} {formatted(self.usage_totals[key])} tokens" if self._usage_known[key]
            else f"累计 {label} 等待统计"
            for label, key in (("in", "input_tokens"), ("out", "output_tokens"))
        )

    def message(self, message):
        def formatted():
            width = max(1, self.prompt.app.output.get_size().columns - 1)
            style, status = self.status_fragments()[0]
            rows = [row for line in status.splitlines()
                    for row in wrap_display_line(line, width, continuation_indent="  ")]
            fragments = [(style, "\n".join(rows) + "\n"), ("class:composer.rule", "─" * width + "\n")]
            fragments += list(to_formatted_text(message() if callable(message) else message))
            return fragments
        return formatted

    def finish_turn(self, *, cancelled=False, failed=False, run_status=None):
        details = [time.strftime("%Y-%m-%d %H:%M:%S")]
        if self.started is not None:
            details.append(format_duration(time.monotonic() - self.started))
        title, phase = _terminated_state(
            cancelled=cancelled, failed=failed, run_status=run_status,
        )
        self.status = f"{title} ({' · '.join(details)})\n  {phase}"
        if self.usage_summary:
            self.status += f" · {self.usage_summary}"
        self.started = None
        self.activity = ""
        self.running = False
        self.cancelled = False

    def status_fragments(self):
        status = self.status
        frame = "✻"
        if self.running:
            details = []
            elapsed = max(0, time.monotonic() - self.started) if self.started is not None else 0
            frame = SPINNER_FRAMES[int(elapsed * 10) % len(SPINNER_FRAMES)]
            if self.started is not None:
                details.append(format_duration(elapsed))
            activity = self.activity() if callable(self.activity) else self.activity
            details.append("正在收尾" if self.cancelled else activity or self.phase)
            title = "Stopping…" if self.cancelled else "Thinking…"
            status = f"{title} ({' · '.join(details)})"
            if self.usage_summary:
                status += f"\n  {self.usage_summary}"
        return [("class:composer.status", frame + " " + status)]

    def append_output(self, text):
        # 正文由终端原生滚动缓冲保留，不再在全屏输出面板里重画/截断。
        self._native_sink.write(text)
        if not isinstance(self._native_sink, StdoutProxy):
            self._native_sink.flush()

    def hints(self):
        state = "自动执行开启" if self.mode() else "自动执行关闭"
        action = "Enter 补充 · Esc 停止" if self.running else "Enter 发送 · / 命令"
        if self.cancelled:
            action = "正在停止 · Enter 留待下一轮"
        size = self.prompt.app.output.get_size()
        width = max(1, size.columns - 1)
        fragments = [("class:composer.rule", "─" * width + "\n"),
                     ("class:composer.hint", action)]
        used = display_width(action)
        hints = [("class:composer.hint", "Ctrl+O 查看最近输出"),
                 ("class:composer.mode", f"Ctrl+A {state}")]
        profile = self.active_profile()
        if profile:
            hints.append(("class:composer.hint", "\n".join(
                wrap_display_line(f"ACTIVE_PROFILE={profile}", width)
            )))
        for style, hint in hints:
            hint_width = display_width(hint)
            if used + 3 + hint_width <= width:
                fragments.append(("class:composer.hint", " · "))
                used += 3
            else:
                fragments.append(("", "\n"))
                used = 0
            fragments.append((style, hint))
            used += hint_width
        fragments.extend(self.subagent_fragments(width, min(5, (size.rows - 6) // 2)))
        return fragments


class _ComposerStream:
    def __init__(self, composer, original):
        self.composer, self.original = composer, original
        self._parts = []
        self._lock = threading.RLock()

    def write(self, text):
        if self.composer.suspended:
            return self.original.write(text)
        with self._lock:
            for part in text.splitlines(keepends=True):
                self._parts.append(part)
                if part.endswith("\n"):
                    self.composer.append_output("".join(self._parts))
                    self._parts.clear()
        return len(text)

    def flush(self):
        if self.composer.suspended:
            self.original.flush()

    def finish(self):
        with self._lock:
            if self._parts:
                self.composer.append_output("".join(self._parts) + "\n")
                self._parts.clear()

    def __getattr__(self, name):
        return getattr(self.original, name)


@contextmanager
def composer_output(composer):
    if composer is None:
        yield
        return
    stdout, stderr = sys.stdout, sys.stderr
    previous_sink = composer._native_sink
    # StdoutProxy 在输入区上方提交完整行，正文仍写入普通终端及其 scrollback。
    with NativeStdoutProxy(composer.prompt.app) as proxy:
        composer._native_sink = proxy
        stream = _ComposerStream(composer, stdout)
        sys.stdout = sys.stderr = stream
        try:
            yield
        finally:
            stream.finish()
            sys.stdout, sys.stderr = stdout, stderr
            composer._native_sink = previous_sink


def configure_composer(prompt):
    view = getattr(prompt, "_agentlab_composer", None)
    if view is None:
        view = ComposerLayout(prompt)
        prompt._agentlab_composer = view
    return view
