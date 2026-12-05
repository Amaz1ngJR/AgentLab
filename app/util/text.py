"""终端文本宽度工具。

cli 的 footer 擦除、markdown 的表格对齐都要按"终端上占几列"算宽度，
两边必须用同一套实现 —— 各写一份迟早在中日韩宽字符上对不齐。
"""
from __future__ import annotations

import re
import unicodedata

# 只匹配 SGR(颜色/粗体等)序列。注意：OSC 8 超链接这类 \033]...\033\\ 不在此列，
# 所以渲染层不要产出 OSC 序列，否则这里剥不掉，宽度会算多、footer 会错位。
_ANSI_SGR_RE = re.compile(r"\033\[[0-9;]*m")
_ANSI_SGR_SPLIT_RE = re.compile(f"({_ANSI_SGR_RE.pattern})")


def strip_ansi(text: str) -> str:
    """去掉 SGR 转义，只留可见字符。"""
    return _ANSI_SGR_RE.sub("", text)


def _character_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    """终端显示宽度：东亚宽字符算 2，其余算 1。先剥 ANSI，否则会把色码算进去。"""
    return sum(map(_character_width, strip_ansi(text)))


def wrap_styled(text: str, limit: int) -> list[str]:
    """Wrap rendered terminal text and restore its SGR style on continuation lines."""
    reset = "\033[0m"
    rows, line, style = [], [], []
    width = 0
    for part in _ANSI_SGR_SPLIT_RE.split(text):
        if _ANSI_SGR_RE.fullmatch(part):
            line.append(part)
            if part in (reset, "\033[m"):
                style.clear()
            else:
                style.append(part)
            continue
        for ch in part:
            ch_width = _character_width(ch)
            if width and width + ch_width > limit:
                rows.append("".join(line) + reset)
                line, width = list(style), 0
            line.append(ch)
            width += ch_width
    rows.append("".join(line))
    return rows


def truncate_to_width(text: str, limit: int, ellipsis: str = "…") -> str:
    """按显示宽度截断（不含 ANSI 的纯文本用）。"""
    if display_width(text) <= limit:
        return text
    room = max(0, limit - display_width(ellipsis))
    out, width = [], 0
    for ch in text:
        w = _character_width(ch)
        if width + w > room:
            break
        out.append(ch)
        width += w
    return "".join(out) + ellipsis


def wrap_display_line(
    text: str,
    width: int,
    *,
    continuation_indent: str | None = None,
) -> list[str]:
    """按终端显示宽度换行，兼容中文宽字符并保留续行缩进。"""
    width = max(1, width)
    text = text.expandtabs(4)
    if display_width(text) <= width:
        return [text]

    if continuation_indent is None:
        leading = text[:len(text) - len(text.lstrip())]
        continuation_indent = leading + "  "
    continuation_indent = truncate_to_width(
        continuation_indent,
        max(0, width - 1),
        ellipsis="",
    )

    rows: list[str] = []
    remaining = text
    first = True
    while remaining:
        prefix = "" if first else continuation_indent
        room = max(1, width - display_width(prefix))
        used = 0
        end = 0
        last_space = 0
        for index, char in enumerate(remaining):
            char_width = display_width(char)
            if used + char_width > room:
                break
            used += char_width
            end = index + 1
            if char.isspace():
                last_space = end

        # 极窄终端遇到双宽字符时也必须向前推进，避免死循环。
        if end == 0:
            end = 1
        if end < len(remaining) and last_space:
            end = last_space

        chunk = remaining[:end].rstrip()
        remaining = remaining[end:].lstrip()
        rows.append(prefix + chunk)
        first = False

    return rows or [""]
