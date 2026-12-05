"""内联方向键菜单 —— 替代 input("y/n") 风格的字符提示。

使用场景:
  审批工具调用时给用户展示选项菜单,用户用 ↑↓ 移动 / Enter 确认 / 数字快捷键 /
  Esc 取消。退出时擦掉菜单本身的渲染,只在终端历史里留下用户选择的结果。

实现要点:
  - 用 prompt_toolkit Application(full_screen=False) 实现内联渲染,不会清屏
  - erase_when_done=True 让菜单关闭后自己擦掉,后续输出不会有残影
  - 数字键 1-9 是快捷键,跳过方向键直接选

参考 Claude Code 的审批弹窗样式:
    Bash command
      conda activate myenv && python -m pytest ...
    Do you want to proceed?
    > 1. Yes
      2. Yes, and don't ask again
      3. No
    Esc to cancel · Tab to amend
"""
from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Optional, TypeVar

from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout
from prompt_toolkit.layout.containers import HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style

from app.util.text import display_width, truncate_to_width, wrap_display_line as _wrap_display_line

if TYPE_CHECKING:
    from app.agent.cancel import CancelToken

T = TypeVar("T")

_MENU_STYLE = Style.from_dict({
    "header": "fg:#ffd75f bold",     # 黄色:待审批工具、参数和风险内容
    "title": "fg:#ffd75f bold",      # 黄色:审批问题
    "selected": "fg:#5fafff bold",   # 蓝色加粗:当前光标所在选项
    "shortcut": "fg:#888888",        # 灰色:数字快捷键
    "footer": "fg:#666666 italic",   # 暗灰斜体:键位说明
})


def _wrap_display_lines(lines: list[str], width: int) -> list[str]:
    """展开输入中的换行，再把每个物理行限制在终端宽度内。"""
    wrapped: list[str] = []
    for source in lines:
        physical_lines = str(source).splitlines() or [""]
        for line in physical_lines:
            wrapped.extend(_wrap_display_line(line, width))
    return wrapped


def select_menu(
    choices: list[tuple[str, T]],
    *,
    header_lines: Optional[list[str]] = None,
    title: str = "Do you want to proceed?",
    footer: str = "↑↓ 移动 · Enter 确认 · 1-9 快捷键 · Esc 取消",
    cancel: CancelToken | None = None,
) -> Optional[T]:
    """显示一个方向键菜单,返回选中的 value;用户取消时返回 None。

    参数:
      choices       - [(显示文本, 返回值), ...] 顺序即菜单顺序
      header_lines  - 选项前的描述行(例如展示工具调用的 name + arguments),
                      可以是多行,纯灰色,只用于上下文展示
      title         - 选项上方的提问句
      footer        - 选项下方的键位提示
      cancel        - 可选取消令牌；取消时关闭菜单并返回 None

    长内容处理:
      标题和选项按显示宽度换行。方向键选中时会把对应选项带入视口，
      PgUp/PgDn 可逐页阅读长选项；Ctrl+U/Ctrl+D 优先滚动审批说明。

    非 TTY(管道 / 重定向)时从 stdin 读一行数字作为简化输入。这条路径读行期间
    无法被取消令牌打断，只在读之前和读之后各检查一次；取消令牌的即时关闭
    只在 TTY 的菜单事件循环里生效。
    """
    if not choices or (cancel is not None and cancel.cancelled):
        return None

    # Without a TTY there are no key events for the app loop, and prompt_toolkit
    # may raise or hang on a pipe. A blocking line read is the predictable choice.
    if not sys.stdout.isatty() or not sys.stdin.isatty():
        result = _select_menu_fallback(choices, header_lines, title)
        return None if cancel is not None and cancel.cancelled else result

    source_header = list(header_lines or [])
    state = {"index": 0, "result": None, "cancelled": False, "offset": 0, "body_offset": 0}

    size = None
    content_width = header_budget = viewport_rows = max_offset = body_budget = body_max_offset = 0
    scrollable = show_scroll_hint = False
    body_rows = []
    choice_starts = []

    def reflow(columns, rows):
        nonlocal size, content_width, header_lines, body_rows, choice_starts
        nonlocal header_budget, body_budget, body_max_offset, scrollable
        nonlocal show_scroll_hint, viewport_rows, max_offset
        new_size = (columns, rows)
        if size == new_size:
            return
        resized = size is not None
        size = new_size
        # 最右侧留一列，避免部分终端在写满最后一列时自行再换一行。
        content_width = max(1, columns - 1)
        header_lines = _wrap_display_lines(source_header, content_width)
        body_rows = [(None, "", line) for line in _wrap_display_lines([title], content_width)]
        choice_starts = []
        for i, (label, _) in enumerate(choices):
            choice_starts.append(len(body_rows))
            number = f"{i + 1}. "
            label_width = content_width - display_width("  " + number)
            lines = [
                line
                for source in str(label).splitlines() or [""]
                for line in _wrap_display_line(source, label_width, continuation_indent="")
            ]
            body_rows.append((i, number, lines[0]))
            body_rows.extend((i, " " * len(number), line) for line in lines[1:])
        choice_starts.append(len(body_rows))

        # 给 footer 留两行。正文超长时，仍保留可滚动的审批说明。
        available = max(3, rows - 1)
        body_budget = available - 2
        header_budget = 0
        if header_lines and body_budget >= 4:
            header_budget = min(
                len(header_lines) + 1,
                max(body_budget // 3, body_budget - len(body_rows)),
            )
        body_budget -= header_budget
        body_max_offset = max(0, len(body_rows) - body_budget)
        scrollable = len(header_lines) > header_budget
        # 空间足够时留一行显示滚动位置；极矮终端优先展示审批内容本身。
        show_scroll_hint = scrollable and header_budget >= 2
        viewport_rows = header_budget - int(show_scroll_hint)
        max_offset = max(0, len(header_lines) - viewport_rows)

        state["offset"] = min(state["offset"], max_offset)
        if resized:
            state["body_offset"] = 0
            _move(0)

    def height():
        dimensions = app.output.get_size()
        reflow(dimensions.columns, dimensions.rows)
        return header_budget + min(len(body_rows), body_budget) + 2

    def render() -> FormattedText:
        """每次渲染都重新生成所有行(prompt_toolkit 会自动重绘)。"""
        height()
        out: list[tuple[str, str]] = []
        # header:黄色,展示待审批工具上下文
        if header_lines and header_budget:
            if scrollable:
                start = state["offset"]
                end = min(start + viewport_rows, len(header_lines))
                for line in header_lines[start:end]:
                    out.append(("class:header", line + "\n"))
                if show_scroll_hint:
                    more_above = start
                    more_below = len(header_lines) - end
                    hint = f"  ── {start + 1}-{end} / {len(header_lines)} 行"
                    if more_above:
                        hint += f" · ↑还有 {more_above}"
                    if more_below:
                        hint += f" · ↓还有 {more_below}"
                    hint += " · Ctrl+U/Ctrl+D 滚动 ──"
                    out.append((
                        "class:footer",
                        truncate_to_width(hint, content_width) + "\n",
                    ))
            else:
                for line in header_lines:
                    out.append(("class:header", line + "\n"))
            if len(header_lines) < header_budget:
                out.append(("", "\n"))
        start = state["body_offset"]
        for row_index in range(start, min(start + body_budget, len(body_rows))):
            i, number, line = body_rows[row_index]
            if i is None:
                out.append(("class:title", line + "\n"))
                continue
            selected = i == state["index"]
            # 滚到选项续行时，视口第一行也提示它是当前选项。
            prefix = "❯ " if selected and row_index in (choice_starts[i], start) else "  "
            num_style = "class:selected" if selected else "class:shortcut"
            text_style = "class:selected" if selected else ""
            out.append((num_style, prefix + number))
            out.append((text_style, line + "\n"))
        # 翻页不改变选择，即使当前项滚出屏幕也显示它的编号。
        hint = f"当前 {state['index'] + 1} · PgUp/PgDn 翻页" if body_max_offset else ""
        out.append(("class:footer", truncate_to_width(hint, content_width) + "\n"))
        out.append(("class:footer", truncate_to_width(footer.replace("\n", " "), content_width)))
        return FormattedText(out)

    kb = KeyBindings()

    def _move(step: int) -> None:
        index = state["index"] = (state["index"] + step) % len(choices)
        first, end = choice_starts[index:index + 2]
        earliest = min(first, end - body_budget)
        offset = max(earliest, min(first, state["body_offset"]))
        state["body_offset"] = max(0, min(body_max_offset, offset))

    @kb.add("up")
    @kb.add("c-p")
    @kb.add("k")
    def _up(event):
        _move(-1)

    @kb.add("down")
    @kb.add("c-n")
    @kb.add("j")
    def _down(event):
        _move(1)

    def _scroll(direction: int, *, prefer_body: bool) -> None:
        if body_max_offset and (prefer_body or not (header_budget and scrollable)):
            step = max(1, body_budget - 1)
            state["body_offset"] = max(0, min(body_max_offset, state["body_offset"] + direction * step))
        elif header_budget:
            step = max(1, viewport_rows // 2)
            state["offset"] = max(0, min(max_offset, state["offset"] + direction * step))

    @kb.add("c-u")
    def _scroll_up(event):
        _scroll(-1, prefer_body=False)

    @kb.add("c-d")
    def _scroll_down(event):
        _scroll(1, prefer_body=False)

    @kb.add("pageup")
    def _page_up(event):
        _scroll(-1, prefer_body=True)

    @kb.add("pagedown")
    def _page_down(event):
        _scroll(1, prefer_body=True)

    @kb.add("enter")
    def _enter(event):
        state["result"] = choices[state["index"]][1]
        event.app.exit()

    @kb.add("escape", eager=True)
    @kb.add("c-c")
    def _cancel(event):
        from app.util.input_arbiter import cancel_background_run
        cancel_background_run()
        state["cancelled"] = True
        event.app.exit()

    # 数字键 1-9: 直接选定对应项(无需先按方向键)
    for i in range(min(len(choices), 9)):
        digit = str(i + 1)

        @kb.add(digit)
        def _digit(event, idx=i):
            state["result"] = choices[idx][1]
            event.app.exit()

    # Window 高度必须是确定值,且不能超过终端可用行数 —— 超了 prompt_toolkit 会
    # 裁掉底部(也就是选项),而不是滚动。
    app = Application(
        layout=Layout(HSplit([
            Window(
                FormattedTextControl(render),
                height=height,
                wrap_lines=False,
            )
        ])),
        key_bindings=kb,
        style=_MENU_STYLE,
        full_screen=False,
        erase_when_done=True,  # 关闭后擦掉菜单本身,只留用户后续输出
    )
    # 独占 stdin:暂停后台 Esc 监听线程,否则它会抢走菜单的按键字节,
    # 导致"选 1 / Enter 要按很多次才生效"。
    from app.util.input_arbiter import foreground_stdin
    # 菜单必须在独立的 AppSession 里跑。prompt_toolkit 的 set_app() 是直接改写
    # 当前 AppSession 上的 app 字段;而 composer(主线程 loop)和审批菜单(工作线程
    # 新 loop)共享同一个 AppSession 对象时,两边会互相覆盖,KeyPressEvent 于是
    # 绑定到 composer,event.app.exit() 退的是 composer,菜单自己永远不退出。
    from prompt_toolkit.application.current import create_app_session
    with foreground_stdin(), create_app_session():
        if cancel is None:
            app.run()
        else:
            unsubscribe = None

            def register_cancel():
                nonlocal unsubscribe
                loop = app.loop

                def exit_menu():
                    if not app.is_done:
                        app.exit()

                unsubscribe = cancel.add_callback(lambda: loop.call_soon_threadsafe(exit_menu))

            try:
                app.run(pre_run=register_cancel)
            except EOFError:
                return None
            finally:
                if unsubscribe is not None:
                    unsubscribe()

    if state["cancelled"] or (cancel is not None and cancel.cancelled):
        return None
    return state["result"]


def _select_menu_fallback(
    choices: list[tuple[str, T]],
    header_lines: Optional[list[str]],
    title: str,
) -> Optional[T]:
    """非 TTY 退化:黄色打印审批内容后从 stdin 读单行数字。"""
    yellow = "\033[1;33m" if getattr(sys.stderr, "isatty", lambda: False)() else ""
    reset = "\033[0m" if yellow else ""
    for line in (header_lines or []):
        print(f"{yellow}{line}{reset}", file=sys.stderr)
    print(f"{yellow}{title}{reset}", file=sys.stderr)
    for i, (label, _) in enumerate(choices):
        print(f"  {i + 1}. {label}", file=sys.stderr)
    try:
        raw = input(f"[1-{len(choices)}] > ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    try:
        idx = int(raw) - 1
    except ValueError:
        return None
    if 0 <= idx < len(choices):
        return choices[idx][1]
    return None


def prompt_text(message: str) -> Optional[str]:
    """显示文本输入提示，返回用户输入的文本；用户取消时返回 None。

    参数:
      message - 提示文本

    在非 TTY 环境下退化为 input()。
    """
    if not sys.stdout.isatty() or not sys.stdin.isatty():
        try:
            return input(f"{message} ").strip()
        except (EOFError, KeyboardInterrupt):
            return None

    from prompt_toolkit import prompt as pt_prompt
    from prompt_toolkit.key_binding import KeyBindings

    kb = KeyBindings()

    @kb.add("escape")
    @kb.add("c-c")
    def _cancel(event):
        from app.util.input_arbiter import cancel_background_run
        cancel_background_run()
        event.app.exit(exception=KeyboardInterrupt())

    try:
        from app.util.input_arbiter import foreground_stdin
        # prompt_text 可能紧跟在 select_menu 后、且外层 Broker 已经持有前台锁；
        # foreground_stdin 可重入，整个“菜单→修改建议”流程不会让 EscWatcher 抢 stdin。
        with foreground_stdin():
            result = pt_prompt(
                message + " ",
                key_bindings=kb,
            )
        return result.strip() if result else None
    except (KeyboardInterrupt, EOFError):
        return None
