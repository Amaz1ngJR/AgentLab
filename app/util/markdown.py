"""终端 markdown 渲染：块级结构 + 行内标记 + 代码语法高亮。

为什么是一个类而不是一个函数：
  流式路径拿到的是任意切分的增量，``` 围栏、`code`、**粗体** 都必须收齐才能
  判定，所以需要跨调用保留状态(当前是否在代码块、表格缓冲、半截的行)。
  非流式路径 render() 只是"喂一次再 flush"的包装 —— 两条路径共用同一套实现，
  避免各写一份之后慢慢分叉(之前就是这么分叉的)。

刻意不产出 OSC 8 超链接：app.util.text.strip_ansi 只剥 SGR 序列，OSC 会被算进
显示宽度，导致 cli 的 footer 擦除行数算错、出现重影。链接改用下划线 + 暗色 URL。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

from app.util.terminal import usable_columns
from app.util.text import display_width, wrap_styled

RESET = "\033[0m"
BOLD = "\033[1m"
BOLD_OFF = "\033[22m"
DIM = "\033[2;90m"
ITALIC = "\033[3m"
ITALIC_OFF = "\033[23m"
UNDERLINE = "\033[4m"
UNDERLINE_OFF = "\033[24m"
STRIKE = "\033[9m"
STRIKE_OFF = "\033[29m"
WHITE = "\033[97m"
CYAN = "\033[36m"
BLUE = "\033[94m"

# ── 块级：整行判定 ────────────────────────────────────────────────────────────
FENCE_OPEN_RE = re.compile(r"^\s{0,3}```+\s*(\S*)\s*$")
FENCE_CLOSE_RE = re.compile(r"^\s{0,3}```+\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*$")
HR_RE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
OL_RE = re.compile(r"^(\s*)(\d{1,9})[.)]\s+(.*)$")
TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
TABLE_SEP_RE = re.compile(r"^\s*\|[\s:|-]+\|\s*$")

# ── 行内 ─────────────────────────────────────────────────────────────────────
INLINE_CODE_RE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
LINK_RE = re.compile(r"\[([^\]\n]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
# 用反向引用配对，避免 **粗体__ 这种错配也被当成一对
BOLD_RE = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
ITALIC_RE = re.compile(
    r"(?<![*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*\w])"
    r"|(?<![_\w])_(?=\S)([^_\n]+?)(?<=\S)_(?![_\w])"
)

# 行内标记的开合符号：流式时用来判断"这段能安全吐出多少"
_PAIRED_MARKS = ("```", "``", "`", "***", "**", "*", "~~", "___", "__", "_")


def unclosed_mark_pos(text: str) -> int:
    """返回第一个未闭合行内标记的位置；全部闭合则返回 len(text)。

    流式渲染靠它决定能安全输出多少 —— 标记闭合前就吐出去，正则永远匹配不到那
    一对，`**` 就只能原样打在屏幕上。未闭合的 `[` 也要压住，否则链接会被拆开。
    """
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "[":
            close = text.find(")", i)
            if close == -1:
                return i
            i = close + 1
            continue
        if ch in "`*~_":
            for mark in _PAIRED_MARKS:
                if text.startswith(mark, i):
                    close = text.find(mark, i + len(mark))
                    if close == -1:
                        return i
                    i = close + len(mark)
                    break
            else:
                i += 1
            continue
        i += 1
    return n


# ── pygments：style / formatter 构造不便宜，代码块每行都要用，缓存住 ──────────
_PYG: dict = {}


def _vscode_dark_style():
    cached = _PYG.get("style")
    if cached is not None:
        return cached
    from pygments.style import Style
    from pygments.token import (Comment, Error, Generic, Keyword, Name, Number,
                                Operator, Punctuation, String, Token)

    class _VSCodeDark(Style):
        """VS Code Dark+ 的 token 配色。"""

        background_color = "#1e1e1e"
        styles = {
            Token: "#d4d4d4",
            Comment: "#6a9955",
            Comment.Preproc: "#c586c0",
            Keyword: "#569cd6",
            Keyword.Control: "#c586c0",
            Keyword.Type: "#569cd6",
            Operator: "#d4d4d4",
            Operator.Word: "#c586c0",
            Punctuation: "#d4d4d4",
            Name: "#9cdcfe",
            Name.Builtin: "#4ec9b0",
            Name.Builtin.Pseudo: "#569cd6",
            Name.Class: "#4ec9b0",
            Name.Namespace: "#4ec9b0",
            Name.Function: "#dcdcaa",
            Name.Decorator: "#dcdcaa",
            Name.Attribute: "#9cdcfe",
            Name.Tag: "#569cd6",
            Name.Constant: "#4fc1ff",
            Name.Exception: "#4ec9b0",
            String: "#ce9178",
            String.Escape: "#d7ba7d",
            Number: "#b5cea8",
            Generic.Deleted: "#f44747",
            Generic.Inserted: "#6a9955",
            Generic.Emph: "italic",
            Generic.Strong: "bold",
            Error: "#f44747",
        }

    _PYG["style"] = _VSCodeDark
    return _VSCodeDark


def _formatter():
    """优先 truecolor：256 色近似会把 Dark+ 压得偏灰。"""
    cached = _PYG.get("formatter")
    if cached is not None:
        return cached
    style = _vscode_dark_style()
    if os.getenv("COLORTERM", "").lower() in ("truecolor", "24bit"):
        from pygments.formatters import TerminalTrueColorFormatter
        formatter = TerminalTrueColorFormatter(style=style)
    else:
        from pygments.formatters import Terminal256Formatter
        formatter = Terminal256Formatter(style=style)
    _PYG["formatter"] = formatter
    return formatter


def _lexer_for(language: str, code: str = ""):
    """stripall 必须为 False：流式一次只喂一行，开启后会把代码缩进吃掉。"""
    from pygments.lexers import TextLexer, get_lexer_by_name, guess_lexer
    from pygments.util import ClassNotFound
    if language:
        try:
            return get_lexer_by_name(language, stripall=False)
        except ClassNotFound:
            pass
    if code:
        try:
            return guess_lexer(code)
        except ClassNotFound:
            pass
    return TextLexer()


# 块级标记全都出现在行首。流式时一旦提前把行首吐出去，就再没机会把这一行
# 渲染成标题/列表/表格了 —— 所以行首像块标记就压住等换行，其余照常逐字符流。
_BLOCK_LEAD_CHARS = "#-*+>|`~_=0123456789"


def _maybe_block_prefix(pending: str) -> bool:
    stripped = pending.lstrip(" \t")
    if not stripped:
        return True  # 目前只有缩进，可能是缩进列表
    return stripped[0] in _BLOCK_LEAD_CHARS


def _vertical_flowchart(source: str, width: int, base: str) -> str | None:
    """按节点列出出边，用稳定编号表示汇合、回环以及同名节点。"""
    from termaid import parse

    graph = parse(source)
    numbers = {key: i for i, key in enumerate(graph.node_order, 1)}
    outgoing = {key: [] for key in numbers}
    for edge in graph.edges:
        if edge.style.name == "INVISIBLE":
            continue
        if edge.source not in numbers or edge.target not in numbers:
            return None
        outgoing[edge.source].append(edge)

    rows = []

    def add(prefix, label):
        indent = " " * display_width(prefix)
        parts = wrap_styled(" ".join(label.split()), width - len(indent))
        rows.append(prefix + base + parts[0] + RESET)
        rows.extend(indent + base + part + RESET for part in parts[1:])

    for key, number in numbers.items():
        add(f"{CYAN}[{number}]{RESET} ", graph.nodes[key].label or key)
        edges = outgoing[key]
        for i, edge in enumerate(edges):
            if (len(edges) == 1 and numbers[edge.target] == number + 1
                    and edge.style.name == "SOLID" and not edge.has_arrow_start
                    and edge.has_arrow_end and edge.arrow_type_end.name == "ARROW"):
                add(f" {BLUE}▼{RESET} ", edge.label)
                continue
            branch = "└" if i == len(edges) - 1 else "├"
            line = {"DOTTED": "┄", "THICK": "━"}.get(edge.style.name, "─")
            start = {"CIRCLE": "○", "CROSS": "×"}.get(edge.arrow_type_start.name, "◀")
            end = {"CIRCLE": "○", "CROSS": "×"}.get(edge.arrow_type_end.name, "▶")
            arrow = (start if edge.has_arrow_start else line) + line
            arrow += end if edge.has_arrow_end else line
            target = f"[{numbers[edge.target]}]"
            add(f"  {BLUE}{branch}{arrow}{RESET} ", f"{edge.label} {target}")
    return "\n".join(rows) or None


def _sequence_timeline(source: str, width: int, base: str) -> str | None:
    """Use the same typed events as termaid, preserving branches in source order."""
    from termaid.model.sequence import (ActivateEvent, AutonumberEvent, Block, CreateEvent,
                                        DestroyEvent, Message, Note)
    from termaid.parser.sequence import parse_sequence_diagram

    diagram = parse_sequence_diagram(source)
    if diagram.warnings or not diagram.events:
        return None
    names = {p.id: p.label or p.id for p in diagram.participants}
    rows = []

    def add(depth, marker, text):
        indent = " " * min(2 * depth, width // 4)
        prefix = indent + marker
        label = " ".join(text.split())
        label = "".join(c for c in label if c.isprintable())
        parts = wrap_styled(label, width - display_width(prefix))
        rows.append(f"{BLUE}{prefix}{RESET}{base}{parts[0]}{RESET}")
        rows.extend(" " * display_width(prefix) + base + part + RESET for part in parts[1:])

    number, step, numbered = 1, 1, False

    def walk(events, depth):
        nonlocal number, step, numbered
        for event in events:
            if isinstance(event, AutonumberEvent):
                numbered = event.visible
                if event.start is not None:
                    number = event.start
                if event.step is not None:
                    step = event.step
            elif isinstance(event, Message):
                arrow = {"cross": "×", "open": "▷", "async": "↗",
                         "bidirectional": "↔"}.get(event.arrow_type, "▶")
                line = "┄┄" if event.line_type == "dotted" else "──"
                title = f"{names[event.source]} {line}{arrow} {names[event.target]}"
                add(depth, "• ", (f"{number}. " if numbered else "") + title)
                if event.label:
                    add(depth, "  ", event.label)
                number += step
            elif isinstance(event, Block):
                add(depth, "┌ ", f"{event.kind} {event.label}")
                walk(event.events, depth + 1)
                for section in event.sections:
                    kind = {"par": "and", "critical": "option"}.get(event.kind, "else")
                    add(depth, "├ ", f"{kind} {section.label}")
                    walk(section.events, depth + 1)
                add(depth, "└ ", "end")
            elif isinstance(event, Note):
                label = ", ".join(names[p] for p in event.participants)
                add(depth, "· ", f"注 {label}  {event.text}")
            elif isinstance(event, (ActivateEvent, CreateEvent, DestroyEvent)):
                if isinstance(event, ActivateEvent):
                    verb = "激活" if event.active else "结束激活"
                else:
                    verb = "创建" if isinstance(event, CreateEvent) else "销毁"
                add(depth, "· ", f"{verb} {names[event.participant]}")
            else:
                raise ValueError("unknown sequence event")

    if diagram.title:
        add(0, "", diagram.title)
    for box in diagram.boxes:
        add(0, "", f"{box.title}  " + ", ".join(names[p] for p in box.participants))
    walk(diagram.events, 0)
    return "\n".join(rows) or None


def _vertical_diagram(source: str, width: int, base: str) -> str | None:
    # termaid 0.16 exposes only the rendered lines publicly. Use the same
    # parser input as render_styled, including directive and YAML handling.
    from termaid import _source_text

    _, text = _source_text(source, partial=False)
    if not text:
        return None
    keyword = text.split(maxsplit=1)[0].rstrip(":;").partition("-")[0]
    if keyword == "sequenceDiagram":
        return _sequence_timeline(text, width, base)
    if keyword.lower() in {"flowchart", "graph"}:
        return _vertical_flowchart(text, width, base)
    return None


@dataclass(frozen=True)
class DiagramLayout:
    text: str
    # Next useful width, in display cells excluding the terminal's last column.
    upgrade_at: int | None = None


def mermaid_layout(source: str, width: int, base: str = WHITE) -> DiagramLayout | None:
    """Measure the renderer's actual output. Only emit layouts that fit."""
    if not source.strip() or len(source) > 32_768 or source.count("\n") > 300:
        return None
    try:
        from termaid import render_styled

        def measure(label=None, *, compact=True):
            lines = render_styled(source, padding_x=0 if compact else 2, gap=1 if compact else 2,
                                  max_label_width=label)["lines"]
            required = max(sum(display_width(part["text"]) for part in line) for line in lines)
            return required, lines

        def styled(lines, upgrade_at=None):
            colors = {"node": CYAN, "edge": BLUE, "arrow": BOLD + CYAN, "edge_label": CYAN}
            rows = []
            for line in lines:
                chunks = []
                for part in line:
                    text = part["text"]
                    if text.strip():
                        text = colors.get(part["style"], base) + text + RESET
                    chunks.append(text)
                rows.append("".join(chunks))
            return DiagramLayout("\n".join(rows), upgrade_at)

        natural, lines = measure(compact=False)
        if natural <= width:
            return styled(lines)
        compact, lines = measure()
        if compact <= width:
            return styled(lines)
        minimum, best = measure(6)
        if minimum <= width:
            # Keep a known fit even if layout widths are not strictly monotone.
            low, high = 6, min(64, width)
            for _ in range(6):
                if low >= high:
                    break
                mid = (low + high + 1) // 2
                size, lines = measure(mid)
                if size <= width:
                    low, best = mid, lines
                else:
                    high = mid - 1
            return styled(best, min(natural, compact))
        if width >= 12:
            text = _vertical_diagram(source, width, base)
            if text:
                return DiagramLayout(text, min(natural, compact, minimum))
        return DiagramLayout("", max(12, min(natural, compact, minimum)))
    except Exception:
        # An unsupported diagram or missing dependency must not interrupt a turn.
        return None


def _mermaid_diagram(source: str, width: int, base: str) -> str | None:
    layout = mermaid_layout(source, width, base)
    return (layout.text or None) if layout else None


class MarkdownRenderer:
    """按行消费 markdown 增量，产出带 ANSI 的终端文本。

    feed() 只在收到完整行时渲染块级结构；行尾未闭合的部分会压住等下一次
    feed()。收尾必须调 flush()，因为模型末尾常常不带换行。
    """

    # 代码块用纯缩进而不是竖线：竖线会被用户一起复制走，粘到 commit message
    # 或别处就成了每行一个 "│ " 的垃圾前缀。
    CODE_BAR = "  "
    QUOTE_BAR = "▌ "

    def __init__(self, *, color: bool = True, width_fn=None, base: str = WHITE, on_diagram=None):
        self._on_diagram = on_diagram
        self._color = color
        self._width_fn = width_fn or (lambda: 80)
        self._base = base
        self._pending = ""
        self._at_line_start = True
        self._in_code = False
        self._code_lang = ""
        self._lexer = None
        self._table: list[str] = []
        self._mermaid: list[str] | None = None

    # ── 对外 ────────────────────────────────────────────────────────────────
    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        if not self._color:
            return delta
        out: list[str] = []
        for ch in delta:
            self._pending += ch
            if ch != "\n":
                continue
            line = self._pending[:-1]
            self._pending = ""
            at_start = self._at_line_start
            self._at_line_start = True
            rendered = self._render_line(line, at_start)
            # None = 这一行被吞掉了(缓冲进表格 / 收尾围栏)，连换行一起不输出，
            # 否则每缓冲一行就在屏幕上留一个空行。
            if rendered is not None:
                out.append(rendered + "\n")

        # 行尾残留：代码块内与表格中必须整行才能处理，整段压住；正文只压住
        # 未闭合标记之后那一小截，前面的照常即时输出，保住流式手感。
        if self._pending and not self._in_code and not self._table:
            if not (self._at_line_start and _maybe_block_prefix(self._pending)):
                cut = unclosed_mark_pos(self._pending)
                if cut > 0:
                    out.append(self._inline(self._pending[:cut]))
                    self._pending = self._pending[cut:]
                    self._at_line_start = False
        return "".join(out)

    def flush(self) -> str:
        """吐出所有缓冲内容：未闭合的表格、代码块和最后一行残留。"""
        if not self._color:
            out, self._pending = self._pending, ""
            return out
        out: list[str] = []
        if self._pending:
            line, self._pending = self._pending, ""
            rendered = self._render_line(line, self._at_line_start)
            if rendered is not None:
                out.append(rendered)
        out.append(self._drain_table())
        if self._mermaid is not None:
            self._in_code = False
            self._code_lang = ""
            out.append(self._drain_mermaid(complete=False))
        self._at_line_start = True
        return "".join(out)

    # ── 块级 ────────────────────────────────────────────────────────────────
    def _render_line(self, line: str, at_start: bool) -> str | None:
        """渲染一整行。返回 None 表示这一行被吞掉了(缓冲进表格 / 收尾围栏)。"""
        if self._in_code:
            if at_start and FENCE_CLOSE_RE.match(line):
                self._in_code = False
                self._code_lang = ""
                self._lexer = None
                if self._mermaid is not None:
                    return self._drain_mermaid(complete=True)
                return None
            if self._mermaid is not None:
                self._mermaid.append(line)
                return None
            return self._code_line(line)

        if at_start:
            match = FENCE_OPEN_RE.match(line)
            if match:
                flushed = self._drain_table()
                self._in_code = True
                self._code_lang = match.group(1)
                if self._code_lang.lower() == "mermaid":
                    self._mermaid = []
                    return flushed.rstrip("\n") or None
                self._lexer = _lexer_for(self._code_lang)
                if not self._code_lang:
                    return flushed or None
                # 语言标签使用正常颜色，更清晰
                return f"{flushed}{self._base}{self._code_lang}{RESET}"

            if TABLE_ROW_RE.match(line):
                self._table.append(line)
                return None

        flushed = self._drain_table()

        if not at_start:
            return flushed + self._inline(line)

        if HR_RE.match(line):
            # 水平线使用正常颜色
            return flushed + f"{self._base}{'─' * max(4, self._width_fn())}{RESET}"

        match = HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            color = CYAN if level <= 2 else ""
            return flushed + f"{color}{BOLD}{self._inline(match.group(2))}{BOLD_OFF}{RESET}"

        match = QUOTE_RE.match(line)
        if match:
            # 引用块使用正常颜色
            body = self._inline(match.group(1), base=self._base)
            return flushed + f"{self._base}{self.QUOTE_BAR}{body}{RESET}"

        match = OL_RE.match(line)
        if match:
            indent, number, body = match.groups()
            # 有序列表序号使用正常颜色
            return flushed + f"{indent}{self._base}{number}.{RESET}{self._base} {self._inline(body)}"

        match = UL_RE.match(line)
        if match:
            indent, body = match.groups()
            # 使用正常颜色而非 DIM，让圆点更清晰
            return flushed + f"{indent}{self._base}•{RESET}{self._base} {self._inline(body)}"

        return flushed + self._inline(line)

    def _drain_mermaid(self, *, complete: bool) -> str:
        lines = self._mermaid or []
        self._mermaid = None
        source = "\n".join(lines)
        if complete:
            layout = mermaid_layout(source, usable_columns(self._width_fn()), self._base)
            if self._on_diagram:
                self._on_diagram(source, layout)
            if layout and layout.text:
                return layout.text
        return "\n".join([f"{self._base}mermaid{RESET}", *(self.CODE_BAR + line for line in lines)])

    def _code_line(self, line: str) -> str:
        try:
            from pygments import highlight
            body = highlight(line, self._lexer, _formatter()).rstrip("\n") if line else ""
        except Exception:
            body = line
        # 代码块左侧只留缩进，不画竖线
        return f"{self._base}{self.CODE_BAR}{RESET}{body}"

    # ── 表格 ────────────────────────────────────────────────────────────────
    def _drain_table(self) -> str:
        """把缓冲的表格行按列宽对齐后一次性输出。

        必须整表缓冲：列宽要看过所有行才能定，流式一行行吐是对不齐的。
        """
        if not self._table:
            return ""
        rows = [r for r in self._table if not TABLE_SEP_RE.match(r)]
        self._table = []
        cells = [[c.strip().expandtabs(4) for c in row.strip()[1:-1].split("|")] for row in rows]
        if not cells:
            return ""
        columns = max(len(r) for r in cells)
        cells = [r + [""] * (columns - len(r)) for r in cells]
        rendered = [[self._inline(c) for c in row] for row in cells]
        terminal_width = max(2, self._width_fn() - 1)
        available = terminal_width - (columns * 3 + 1)
        if available < columns * 2:
            # A grid cannot fit even two display cells per column.
            out = []
            for row in rendered[1:] or rendered:
                if out:
                    out.append("")
                for header, value in zip(rendered[0], row):
                    label = f"{header}: {value}" if len(rendered) > 1 else value
                    out.extend(wrap_styled(label, terminal_width))
            return "\n".join(out) + "\n"

        widths = [max(2, max(display_width(row[i]) for row in rendered)) for i in range(columns)]
        # Start with the shortest columns so spare space can go to long cells.
        for offset, i in enumerate(sorted(range(columns), key=widths.__getitem__)):
            widths[i] = min(widths[i], available // (columns - offset))
            available -= widths[i]

        def border(left, middle, right):
            return self._base + left + middle.join("─" * (w + 2) for w in widths) + right + RESET

        out = [border("┌", "┬", "┐")]
        for index, row in enumerate(rendered):
            wrapped = [wrap_styled(cell, width) for cell, width in zip(row, widths)]
            sep = f"{self._base}│{RESET}{self._base}"
            for line in range(max(map(len, wrapped))):
                padded = []
                for fragments, width in zip(wrapped, widths):
                    cell = fragments[line] if line < len(fragments) else ""
                    space = width - display_width(cell)
                    left = space // 2 if index == 0 else 0
                    padded.append(" " * (left + 1) + cell + " " * (space - left + 1))
                out.append(f"{self._base}│{sep.join(padded)}{self._base}│{RESET}")
            if index < len(rendered) - 1:
                out.append(border("├", "┼", "┤"))
        out.append(border("└", "┴", "┘"))
        return "\n".join(out) + "\n"

    # ── 行内 ────────────────────────────────────────────────────────────────
    def _inline(self, text: str, base: str | None = None) -> str:
        """渲染行内标记。代码片段先切出来，里面的 ** 不能当粗体。"""
        base = self._base if base is None else base
        out: list[str] = []
        pos = 0
        for match in INLINE_CODE_RE.finditer(text):
            out.append(self._emphasis(text[pos:match.start()], base))
            out.append(f"{RESET}{CYAN}{match.group(1)}{RESET}{base}")
            pos = match.end()
        out.append(self._emphasis(text[pos:], base))
        return f"{base}{''.join(out)}{RESET}"

    @staticmethod
    def _emphasis(text: str, base: str) -> str:
        # 关粗体/斜体用 22/23 而不是 0 —— 整体 reset 会把这段的底色一并清掉
        text = LINK_RE.sub(
            lambda m: (
                f"{BLUE}{UNDERLINE}{m.group(1) or m.group(2)}{UNDERLINE_OFF}{RESET}"
                f"{DIM} {m.group(2)}{RESET}{base}"
            ),
            text,
        )
        text = STRIKE_RE.sub(lambda m: f"{STRIKE}{m.group(1)}{STRIKE_OFF}", text)
        text = BOLD_RE.sub(lambda m: f"{BOLD}{m.group(2)}{BOLD_OFF}", text)
        text = ITALIC_RE.sub(
            lambda m: f"{ITALIC}{m.group(1) or m.group(2)}{ITALIC_OFF}", text,
        )
        return text


def render(text: str, *, color: bool = True, width_fn=None, base: str = WHITE, on_diagram=None) -> str:
    """一次性渲染整段 markdown（非流式路径）。与流式共用同一套实现。"""
    renderer = MarkdownRenderer(color=color, width_fn=width_fn, base=base, on_diagram=on_diagram)
    return renderer.feed(text) + renderer.flush()
