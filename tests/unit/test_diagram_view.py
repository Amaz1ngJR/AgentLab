"""Regression coverage for wide diagrams, stored turns and terminal resizes."""
import asyncio
import io
import os
from types import SimpleNamespace

import pytest

from prompt_toolkit import PromptSession
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output

from app import cli
from app.util import markdown as md
from app.util.composer import configure_composer
from app.util.diagram_view import _viewer, latest_diagrams
from app.util.terminal import terminal_columns, usable_columns
from app.util.text import display_width, strip_ansi


SEQUENCE = "sequenceDiagram\nautonumber\n" + "\n".join(
    f"participant A{i} as 服务模块{i}" for i in range(9)
) + """
alt 启用同步
A0->>A4: 创建业务请求并开始等待响应结果
A4-->>A0: 返回处理结果
else 使用缓存
opt 缓存命中
A0->>A8: 查询
end
end"""
FENCED = "```mermaid\n" + SEQUENCE + "\n```"


class _WindowsOutput(Vt100_Output):
    """Model prompt_toolkit's visible Win32 window and reserved last column."""
    def __init__(self, size):
        self.size = size
        super().__init__(io.StringIO(), lambda: Size(rows=20, columns=size[0] - 1), enable_cpr=False)

    def get_win32_screen_buffer_info(self):
        return SimpleNamespace(srWindow=SimpleNamespace(Left=7, Right=7 + self.size[0] - 1))


@pytest.mark.parametrize("prefix", [
    "%% a comment\n",
    '%%{init: {"theme":"dark"}}%%\n',
    "---\ntitle: demo\n---\n",
    "---\ntitle: demo\n---\n%% comment\n%%{init: {} }%%\n",
])
def test_vertical_fallback_uses_renderer_input(prefix):
    flow = "flowchart LR\n A[测试]-->B[测试]-->C-->D-->E-->F-->G"
    for source, marker in [(SEQUENCE, "alt 启用同步"), (flow, "[1] 测试")]:
        layout = md.mermaid_layout(prefix + source, 32)
        assert layout and marker in strip_ansi(layout.text)
        assert layout.upgrade_at and layout.upgrade_at > 32
        assert max(map(display_width, layout.text.splitlines())) <= 32


def test_viewer_source_wrap_is_plain_text():
    source = "unknownDiagram\n" + "中文A" * 40
    output = Vt100_Output(io.StringIO(), lambda: Size(rows=20, columns=32), enable_cpr=False)
    with create_pipe_input() as pipe:
        app = _viewer(PromptSession(input=pipe, output=output).app, [source], 0)
        app.before_render.fire()
        text = app.current_buffer.text
        assert "\x1b" not in text
        assert text.replace("\n", "") == source.replace("\n", "")
        assert max(map(display_width, text.splitlines())) <= 31


def test_windows_and_vt_use_same_physical_width():
    size = [105]
    windows = _WindowsOutput(size)
    vt = Vt100_Output(io.StringIO(), lambda: Size(rows=20, columns=size[0]), enable_cpr=False)
    for columns in (105, 220, 221):
        size[0] = columns
        assert windows.get_size().columns == columns - 1
        for output in (windows, vt):
            assert terminal_columns(output=output) == columns
            assert usable_columns(terminal_columns(output=output)) == columns - 1


def test_streamed_sequence_fits_and_keeps_branches():
    for width in (16, 40, 80, 111, 160):
        events = []
        renderer = md.MarkdownRenderer(width_fn=lambda: width, on_diagram=lambda *args: events.append(args))
        styled = "".join(renderer.feed(ch) for ch in FENCED) + renderer.flush()
        assert styled == md.render(FENCED, width_fn=lambda: width)
        assert len(events) == 1 and events[0][0] == SEQUENCE
        text = strip_ansi(styled)
        assert max(map(display_width, text.splitlines())) < width
        assert "sequenceDiagram" not in text
        if width <= 80:
            compact = "".join(text.split())
            for value in ["1.服务模块0", "2.服务模块4", "3.服务模块0", "alt启用同步",
                          "else使用缓存", "opt缓存命中", "返回处理结果", "┄┄▶"]:
                assert value in compact
            assert text.count("└ end") == 2
        else:
            assert "►" in text


def test_live_tty_has_priority_over_exported_columns(monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr(cli.sys, "stdout", type("Sink", (), {"fileno": lambda self: 1})())
    size = [90]
    monkeypatch.setattr(os, "get_terminal_size", lambda fd: os.terminal_size((size[0], 30)))
    assert cli._term_width() == 90
    size[0] = 225
    assert cli._term_width() == 225


def test_find_last_complete_assistant_diagrams_only():
    msg = {"role": "assistant", "content": [
        {"type": "reasoning", "text": FENCED},
        {"type": "text", "text": "```mermaid\ngraph LR\nA-->B\n```\n"},
        {"type": "output_text", "text": FENCED},
    ]}
    messages = [msg, {"role": "assistant", "content": FENCED[:-3]},
                {"role": "user", "content": FENCED}, {"role": "tool", "content": FENCED}]
    assert latest_diagrams(messages) == ["graph LR\nA-->B", SEQUENCE]
    assert latest_diagrams([{"role": "assistant", "content": "````text\n" + FENCED + "\n````"}]) == []


def test_viewer_rerenders_on_resize_and_switches_diagram():
    size = [80]
    output = Vt100_Output(io.StringIO(), lambda: Size(rows=20, columns=size[0]), enable_cpr=False)
    with create_pipe_input() as pipe:
        owner = PromptSession(input=pipe, output=output).app
        app = _viewer(owner, ["graph TD\nX-->Y", SEQUENCE], 1)
        app.before_render.fire()
        assert "alt 启用同步" in app.current_buffer.text
        size[0] = 160
        app.before_render.fire()
        assert "►" in app.current_buffer.text
        size[0] = 40
        app.before_render.fire()
        assert "alt 启用同步" in app.current_buffer.text
        pipe.send_text("\x1b[Dq")
        app.run()
        assert "X" in app.current_buffer.text


def test_viewer_handles_first_resize_without_signal_or_keypress():
    size = [80]
    output = _WindowsOutput(size)
    boundary = md.mermaid_layout(SEQUENCE, 79).upgrade_at

    async def exercise():
        app = _viewer(PromptSession(input=pipe, output=output).app, [SEQUENCE], 0)
        # Delay toolkit polling beyond the test, as if the first poll missed the resize.
        app.terminal_size_polling_interval = 10
        rendered = asyncio.Event()
        app.after_render += lambda _: rendered.set()
        task = asyncio.create_task(app.run_async(handle_sigint=False))
        try:
            await asyncio.wait_for(rendered.wait(), 3)
            assert "alt 启用同步" in app.current_buffer.text
            for columns, marker in [(boundary + 1, "►"), (boundary, "alt 启用同步")]:
                rendered.clear()
                size[0] = columns
                async with asyncio.timeout(3):
                    while marker not in app.current_buffer.text:
                        await rendered.wait()
                        rendered.clear()
        finally:
            pipe.send_text("q")
            await asyncio.wait_for(task, 3)

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        asyncio.run(exercise())


@pytest.mark.parametrize("windows", [False, True])
def test_idle_resize_appends_only_better_layout_without_touching_draft(windows):
    size, sink = [80], io.StringIO()
    output = (_WindowsOutput(size) if windows else
              Vt100_Output(io.StringIO(), lambda: Size(rows=20, columns=size[0]), enable_cpr=False))

    async def exercise(prompt):
        view = configure_composer(prompt)
        prompt.app.terminal_size_polling_interval = 10
        view._native_sink = sink
        view.remember_diagram(SEQUENCE, md.mermaid_layout(SEQUENCE, 79))
        task = asyncio.create_task(prompt.prompt_async(default="draft"))
        try:
            for _ in range(100):
                if prompt.app.is_running:
                    break
                await asyncio.sleep(.01)
            for width in (90, 111, 145, 160):
                size[0] = width
                await asyncio.sleep(.04)
            for _ in range(100):
                if sink.getvalue():
                    break
                await asyncio.sleep(.02)
            assert "►" in sink.getvalue()
            assert sink.getvalue().count("Mermaid ·") == 1
            assert "Mermaid · 160 列" in sink.getvalue()
            assert view._diagram is None
            assert prompt.default_buffer.text == "draft"
        finally:
            pipe.send_text("\r")
            await asyncio.wait_for(task, timeout=3)

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        asyncio.run(exercise(PromptSession(input=pipe, output=output)))
