"""审批菜单必须在独立 AppSession 中运行。

回归背景:prompt_toolkit 的 ``set_app()`` 是直接改写"当前 AppSession"上的
``app`` 字段,不是 ContextVar 隔离。聊天 composer(主线程 loop)和审批菜单
(工作线程里新建的 loop)如果共用一个 AppSession,两边会互相覆盖:

  * 菜单按键产生的 ``KeyPressEvent`` 会把 ``get_app()`` 快照成 composer;
  * ``_digit``/``_enter`` 里的 ``event.app.exit()`` 于是退出的是 composer,
    菜单自己的 ``app.run()`` 永远不返回 —— 用户看到的就是"卡在选择框"。

下面三个用例覆盖:菜单使用独立会话、菜单不劫持 composer 的当前 app、以及在
composer 真正运行期间菜单仍能读到按键并返回。
"""
import threading
import time
from contextvars import copy_context
from unittest.mock import patch

import pytest
from prompt_toolkit import PromptSession
from prompt_toolkit.application.current import (
    create_app_session,
    get_app_or_none,
    get_app_session,
)
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from app.util import menu as menu_module


@pytest.fixture
def fake_tty(monkeypatch):
    """让 select_menu 走 prompt_toolkit 分支,而不是非 TTY 的 input() 回退。"""
    monkeypatch.setattr(menu_module.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(menu_module.sys.stdout, "isatty", lambda: True, raising=False)


def _press(pipe, keys, delay=0.3):
    def run():
        time.sleep(delay)
        pipe.send_text(keys)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _composer_like_app(pipe):
    from prompt_toolkit.application import Application
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    return Application(
        layout=Layout(Window(FormattedTextControl(lambda: "composer"))),
        input=pipe,
        output=DummyOutput(),
    )


def test_cancelling_child_closes_open_approval_menu(fake_tty):
    from queue import Queue

    from app.agent.approval import InteractivePolicy
    from app.agent.approval_broker import ApprovalBroker, BrokerApprovalPolicy
    from app.agent.cancel import CancelToken
    from app.agent.child_approval import PendingChildApproval, service_child_approvals
    from app.tools.builtin.shell import SHELL

    broker = ApprovalBroker(default_timeout=None)
    cancel = CancelToken()
    requests = Queue()
    request = PendingChildApproval(BrokerApprovalPolicy(broker, fallback=InteractivePolicy()),
                                   SHELL, "shell", {"command": "pwd"}, cancel)
    requests.put(request)
    menu_ready = threading.Event()

    class _Probe(menu_module.Application):
        def run(self, pre_run=None):
            def ready():
                if pre_run is not None:
                    pre_run()
                menu_ready.set()

            return super().run(pre_run=ready)

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()), \
         patch.object(menu_module, "Application", _Probe):
        owner = threading.Thread(target=copy_context().run, args=(service_child_approvals, requests), daemon=True)
        owner.start()
        try:
            assert menu_ready.wait(5), "approval menu did not open"
            cancel.cancel("child stopped")
            assert request.done.wait(5), "approval menu did not close without input"
            assert request.result.cancelled and not request.result.approved
            assert broker.pending() == []
        finally:
            pipe.close()
            broker.close()
            owner.join(2)


def test_menu_runs_in_a_separate_app_session(fake_tty):
    """菜单运行期间持有独立 AppSession,退出后恢复调用方会话。"""
    from prompt_toolkit.application.current import set_app

    with create_pipe_input() as pipe:
        composer_app = _composer_like_app(pipe)
        seen = {}
        original = menu_module.Application

        class _Probe(original):
            def run(self, *args, **kwargs):
                # 采样点是 app.run() 内部,此时菜单应已切到自己的 AppSession。
                seen["app"] = self
                seen["session"] = get_app_session()
                return super().run(*args, **kwargs)

        typer = _press(pipe, "1")
        try:
            with create_app_session(input=pipe, output=DummyOutput()):
                caller_session = get_app_session()
                with set_app(composer_app), patch.object(menu_module, "Application", _Probe):
                    result = menu_module.select_menu(
                        [("接受", "yes"), ("拒绝", "no")],
                        header_lines=["● shell"],
                        title="是否允许执行?",
                    )
        finally:
            typer.join(2)

        assert result == "yes"
        # 菜单用的是新会话,而不是 composer 所在的会话。
        assert seen["session"] is not caller_session


def test_menu_does_not_steal_the_composer_app(fake_tty):
    """菜单退出后当前 app 仍是 composer,菜单自身不再处于运行态。"""
    from prompt_toolkit.application.current import set_app

    with create_pipe_input() as pipe:
        composer_app = _composer_like_app(pipe)
        holder = {}
        original = menu_module.Application

        class _Probe(original):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                holder["app"] = self

        typer = _press(pipe, "2")
        try:
            with create_app_session(input=pipe, output=DummyOutput()), \
                 set_app(composer_app), \
                 patch.object(menu_module, "Application", _Probe):
                result = menu_module.select_menu(
                    [("接受", "yes"), ("拒绝", "no")],
                    header_lines=["● shell"],
                    title="是否允许执行?",
                )
        finally:
            typer.join(2)

        assert result == "no"
        assert holder["app"] is not composer_app
        assert not holder["app"]._is_running


def test_long_menu_choice_wraps_and_can_be_read_by_paging(fake_tty, monkeypatch):
    size = Size(rows=10, columns=38)

    class NarrowOutput(DummyOutput):
        def get_size(self):
            return size

    frames = []
    keys = iter(["\x1b[B", "\x1b[A", "\x1b[6~", "\x1b[B", "\r"])

    def record_frame(app):
        if app.is_done:
            return
        screen = app.renderer.last_rendered_screen
        frames.append("\n".join(
            "".join(screen.data_buffer[y][x].char for x in range(size.columns))
            for y in range(screen.height)
        ))
        pipe.send_text(next(keys, "\r"))

    class RecordingApplication(menu_module.Application):
        def __init__(self, **kwargs):
            super().__init__(after_render=record_frame, **kwargs)

    monkeypatch.setattr(menu_module, "Application", RecordingApplication)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=NarrowOutput()):
        result = menu_module.select_menu([
            ("方案开头" + "详细" * 65 + "末尾标记", "first"),
            ("另一方案", "second"),
        ], title="请选择方案")

    assert "❯ 1. 方案开头" in frames[0]
    assert "    详细" in frames[0]
    assert "末尾标记" not in frames[0]
    assert "❯ 2. 另一方案" in frames[1]
    assert "❯ 1. 方案开头" in frames[2]
    assert "末尾标记" in frames[3]
    assert "当前 1 · PgUp/PgDn" in frames[3]
    assert "❯ 2. 另一方案" in frames[4]
    assert result == "second"


def test_menu_reflows_when_terminal_shrinks(fake_tty, monkeypatch):
    class ResizableOutput(DummyOutput):
        size = Size(rows=24, columns=90)

        def get_size(self):
            return self.size

    output = ResizableOutput()
    frames = []

    def record(app):
        if app.is_done:
            return
        screen = app.renderer.last_rendered_screen
        frames.append([
            "".join(screen.data_buffer[y][x].char for x in range(output.size.columns))
            for y in range(screen.height)
        ])
        if len(frames) == 1:
            output.size = Size(rows=10, columns=38)
            app.invalidate()
        else:
            pipe.send_text("\r")

    class RecordingApplication(menu_module.Application):
        def __init__(self, **kwargs):
            super().__init__(after_render=record, **kwargs)

    monkeypatch.setattr(menu_module, "Application", RecordingApplication)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        result = menu_module.select_menu([("详细说明" * 7 + "末尾标记", "first"), ("跳过", "second")])

    wide, narrow = frames
    assert any("❯ 1." in row and "末尾标记" in row for row in wide)
    assert any("末尾标记" in row for row in narrow)
    assert all("❯ 1." not in row for row in narrow if "末尾标记" in row)
    assert result == "first"


def test_menu_returns_while_a_composer_app_is_running(fake_tty):
    """菜单与运行中的 composer 隔离 AppSession，且不会结束 composer。"""
    import asyncio

    # 本用例只验证 AppSession 隔离；共用 stdin 的交接由 LiveTurnInput 测试覆盖。
    with create_pipe_input() as composer_input, create_pipe_input() as menu_input, \
         create_app_session(input=menu_input, output=DummyOutput()) as caller_session:
        composer = PromptSession(input=composer_input, output=DummyOutput())
        composer_ready = threading.Event()
        menu_ready = threading.Event()
        answer = {}

        class _Probe(menu_module.Application):
            def run(self):
                def ready():
                    answer["session"] = get_app_session()
                    menu_ready.set()

                return super().run(pre_run=ready)

        def drive():
            try:
                asyncio.run(composer.prompt_async("> ", pre_run=composer_ready.set))
            except EOFError:
                pass

        def open_menu():
            try:
                answer["result"] = menu_module.select_menu(
                    [("接受", "yes"), ("拒绝", "no")],
                    header_lines=["● shell"],
                    title="是否允许执行?",
                )
            except EOFError:
                pass

        # 模拟生产 worker 继承 composer 的上下文：两个线程初始共享 AppSession。
        composer_thread = threading.Thread(target=copy_context().run, args=(drive,), daemon=True)
        menu_thread = threading.Thread(target=copy_context().run, args=(open_menu,), daemon=True)
        with patch.object(menu_module, "Application", _Probe):
            composer_thread.start()
            try:
                assert composer_ready.wait(5), "composer 未启动"
                menu_thread.start()
                assert menu_ready.wait(5), "审批菜单未启动"
                assert answer["session"] is not caller_session

                menu_input.send_text("1")
                menu_thread.join(5)
                assert not menu_thread.is_alive(), "审批菜单没有响应按键"
                assert answer["result"] == "yes"
                assert composer_thread.is_alive(), "审批菜单意外结束了 composer"
            finally:
                menu_input.close()
                composer_input.close()
                if menu_thread.ident is not None:
                    menu_thread.join(2)
                composer_thread.join(2)

    assert not composer_thread.is_alive()
