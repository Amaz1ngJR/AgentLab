"""Reopen diagrams from the active session without involving a model."""
from prompt_toolkit.application import Application
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.widgets import TextArea

from app.util.markdown import mermaid_layout
from app.util.terminal import terminal_columns, usable_columns, watch_diagram_width
from app.util.text import strip_ansi, wrap_display_line
from app.util.text_blocks import Fence


def latest_diagrams(messages):
    """Only inspect visible assistant text. Never interpret tool results or reasoning."""
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(block["text"] for block in content
                              if isinstance(block, dict) and block.get("type") in {"text", "output_text"}
                              and isinstance(block.get("text"), str))
        if not isinstance(content, str) or "mermaid" not in content.lower():
            continue
        fence, blocks, lines = Fence(), [], None
        for line in content.splitlines():
            opened = fence.marker
            fence.consume(line)
            if not opened and fence.marker:
                if line.strip()[len(fence.marker):].strip().lower() == "mermaid":
                    lines = []
            elif opened and not fence.marker:
                if lines:
                    blocks.append("\n".join(lines))
                lines = None
            elif lines is not None:
                lines.append(line)
        if blocks:
            return blocks
    return []


def _viewer(owner, sources, index):
    keys = KeyBindings()
    body = TextArea(read_only=True, wrap_lines=False, scrollbar=False)
    previous = None

    def refresh(app):
        nonlocal previous
        width = usable_columns(terminal_columns(output=app.output))
        if previous == (index, width):
            return
        old = body.buffer.document
        fraction = old.cursor_position_row / max(1, old.line_count - 1) if previous and previous[0] == index else 0
        previous = index, width
        layout = mermaid_layout(sources[index], width)
        if layout and layout.text:
            text = strip_ansi(layout.text)
        else:
            text = "\n".join(row for line in strip_ansi(sources[index]).splitlines()
                             for row in wrap_display_line(line, width, continuation_indent=""))
        doc = Document(text)
        position = doc.translate_row_col_to_index(round(fraction * (doc.line_count - 1)), 0)
        body.buffer.set_document(Document(text, position), bypass_readonly=True)
        body.window.vertical_scroll = body.window.horizontal_scroll = 0

    @keys.add("left")
    @keys.add("right")
    def switch(event):
        nonlocal index
        delta = 1 if event.key_sequence[-1].key == "right" else -1
        index = max(0, min(len(sources) - 1, index + delta))

    @keys.add("escape", eager=True)
    @keys.add("q")
    @keys.add("c-c")
    def close(event):
        event.app.exit()

    header = Window(FormattedTextControl(lambda: f"Mermaid  {index + 1}/{len(sources)}"), height=1)
    help_line = Window(FormattedTextControl("←→ 切图 · ↑↓/PgUp/PgDn 滚动 · Esc 退出"), height=1)
    app = Application(layout=Layout(HSplit([header, body, help_line]), focused_element=body),
                      key_bindings=keys, full_screen=True, input=owner.input, output=owner.output,
                      before_render=refresh, min_redraw_interval=.08)
    watch_diagram_width(app)
    return app


def show_diagrams(messages, argument, owner):
    sources = latest_diagrams(messages)
    if not sources:
        print("当前会话没有找到完整的 Mermaid 图。")
        return
    if argument and (not argument.isdecimal() or len(argument) > 6 or not 1 <= int(argument) <= len(sources)):
        print(f"用法 /diagram [序号]，可选范围 1–{len(sources)}")
        return
    index = int(argument) - 1 if argument else len(sources) - 1
    if owner is None:
        print(sources[index])
        return
    try:
        _viewer(owner, sources, index).run()
    except (KeyboardInterrupt, EOFError):
        pass
