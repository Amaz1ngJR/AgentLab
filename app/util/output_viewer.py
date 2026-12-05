"""A read-only view of recent tool results."""
from prompt_toolkit.application import Application, in_terminal
from prompt_toolkit.application.current import create_app_session, set_app
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.widgets import TextArea

from app.config.loader import use_workspace_root
from app.tools.output_archive import read_output_page
from app.tools.registry import ToolExecutionError
from app.util.tool_display import _clean


async def show_tool_outputs(owner, entries):
    index = len(entries) - 1
    offsets = [(1, 0)]
    next_offset = None
    heading = ""
    body = TextArea(read_only=True, scrollbar=True, wrap_lines=True)
    keys = KeyBindings()

    def show_page():
        nonlocal next_offset, heading
        number, entry, workspace = entries[index]
        content = entry.body
        heading = f"#{number} · {index + 1}/{len(entries)} · {entry.title}"
        next_offset = None
        if entry.output_id:
            offset, column = offsets[-1]
            try:
                with use_workspace_root(workspace):
                    page = read_output_page({
                        "output_id": entry.output_id, "offset": offset, "column_offset": column,
                    })
            except ToolExecutionError:
                heading += " · 归档不可用，显示已有输出"
            else:
                heading += f" · 第 {len(offsets)} 页"
                content = _clean(page["content"])
                if page["truncated"]:
                    next_offset = (page["next_offset"], page["next_column"] or 0)
        body.buffer.set_document(Document(content, cursor_position=0), bypass_readonly=True)
        body.window.vertical_scroll = 0
        body.window.horizontal_scroll = 0

    @keys.add("left")
    @keys.add("right")
    def select(event):
        nonlocal index, offsets
        step = -1 if event.key_sequence[-1].key == "left" else 1
        target = max(0, min(len(entries) - 1, index + step))
        if target != index:
            index = target
            offsets = [(1, 0)]
            show_page()

    @keys.add("n")
    def next_page(event):
        if next_offset is not None:
            offsets.append(next_offset)
            show_page()

    @keys.add("p")
    def previous_page(event):
        if len(offsets) > 1:
            offsets.pop()
            show_page()

    @keys.add("escape", eager=True)
    @keys.add("c-c")
    @keys.add("c-o")
    @keys.add("q")
    def close(event):
        event.app.exit()

    show_page()
    layout = Layout(HSplit([
        Window(FormattedTextControl(lambda: heading), height=1),
        body,
        Window(FormattedTextControl("←→ 工具 · ↑↓/PgUp/PgDn 滚动\nn/p 归档翻页 · Esc/Ctrl+O 关闭"), height=2),
    ]), focused_element=body)
    with set_app(owner):
        async with in_terminal():
            with create_app_session(input=owner.input, output=owner.output):
                viewer = Application(layout=layout, key_bindings=keys, full_screen=True)
                try:
                    await viewer.run_async(handle_sigint=False)
                except EOFError:
                    pass
