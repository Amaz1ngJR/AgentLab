"""Compact terminal rendering only; never modifies model input or tool history."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from prompt_toolkit.utils import get_cwidth
from app.util.redact import redact

_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]")
_PTY_OPEN = re.compile(r"\[session (term-\d+)\]\n")
_PTY_EXIT = re.compile(r"\[进程已结束，exit_code=(-?[0-9]{1,12})\]")
_PTY_RUNNING = "[进程仍在运行；可用 terminal_send 空输入继续等待]"
_ARCHIVE_REFERENCE = re.compile(
    r"(?:\[本轮探索输出达到共享上限\] )?"
    r"(?:\[完整输出: (out_[0-9a-f]{64})；使用 read_tool_output 的 output_id/offset/limit 按行读取\]"
    r"|\[继续使用 read_tool_output: output_id=(out_[0-9a-f]{64}) offset=(\d+)"
    r"(?: column_offset=(\d+))?\])"
)
_BUDGET_NOTICE = re.compile(r"\[工具输出超过历史预算，已省略中间部分（共 \d+ 字符）；(.+)\]")


def _clean(text):
    text = _ANSI.sub("", str(text)).replace("\r\n", "\n").replace("\r", "\n")
    return redact("".join(c for c in text if c in "\n\t" or ord(c) >= 32 and not 127 <= ord(c) < 160)).expandtabs(4)


def _clip(text, width):
    if get_cwidth(text) <= width:
        return text
    result, used = [], 0
    for char in text:
        used += max(0, get_cwidth(char))
        if used > width - 1:
            break
        result.append(char)
    return "".join(result) + "…"


def action_label(name, args):
    """Describe the invocation, not its first output line."""
    args = args if isinstance(args, dict) else {}
    if name in {"shell", "bash", "terminal_open"}:
        label = "Bash" if name != "terminal_open" else "TerminalOpen"
        return f"{label}({args.get('command', '')})"
    if name == "terminal_send":
        return f"Terminal[{args.get('session_id', '?')}]({args.get('input', '')})"
    if name == "exec_command":
        return f"Exec({args.get('command', '')})"
    if name == "write_stdin":
        return f"Terminal[{args.get('session_id', '?')}]"
    if name == "terminal_close":
        return f"TerminalClose({args.get('session_id', '?')})"
    if name == "read_files":
        requests = args.get("requests", [])
        if not isinstance(requests, list):
            return "ReadFiles()"
        paths = [str(item.get("path", "?")) for item in requests if isinstance(item, dict)]
        return f"ReadFiles({', '.join(paths)})"
    if name in {"read_file", "write_file", "edit_file", "edit_file_outside_workspace", "list_dir"}:
        label = {"read_file": "Read", "write_file": "Write", "list_dir": "List"}.get(name, "Edit")
        target = args.get("path", ".")
        if name == "read_file" and args.get("offset"):
            target = f"{target}, offset={args['offset']}"
        return f"{label}({target})"
    # Avoid rendering file contents, replacement strings, or large tool schemas.
    target = next((args[key] for key in ("command", "query", "pattern", "url", "path", "session_id") if args.get(key)), "")
    return f"{name}({target})"


def _command_display(name, output, *, error):
    """Return the output body, separate process status, and display failure flag."""
    if error:
        return output, "", True
    if name == "shell":
        from app.tools.builtin.shell import reported_exit_code

        code = reported_exit_code(output)
        if code is not None:
            body, marker, suffix = output.rpartition(f"[exit code: {code}]")
            return (body + suffix if marker else output), f"已退出 · exit_code={code}", code != 0
    if name in {"exec_command", "write_stdin"}:
        try:
            data = json.loads(output)
        except ValueError:
            pass
        else:
            if isinstance(data, dict):
                body = data.get("output", "")
                body = body if isinstance(body, str) else output
                sid, code = data.get("session_id"), data.get("exit_code")
                if data.get("status") == "running" and isinstance(sid, str):
                    return body, f"仍在运行 · {sid}", False
                if data.get("status") == "exited" and type(code) is int:
                    return body, f"已退出 · exit_code={code}", code != 0
    if name in {"terminal_open", "terminal_send"}:
        sid = None
        if name == "terminal_open":
            if not (opened := _PTY_OPEN.match(output)):
                return output, "", False
            sid = opened[1]
            output = output[opened.end():]
        body, sep, footer = output.rpartition("\n")
        if sep and (exited := _PTY_EXIT.fullmatch(footer)):
            code = int(exited[1])
            return body, f"已退出 · exit_code={code}", code != 0
        if sep and footer == _PTY_RUNNING:
            status = f"仍在运行 · {sid}" if sid else "仍在运行"
            return body, status, False
        if sep and (footer in {"[进程已结束]", "[session 已结束]"}
                    or re.fullmatch(r"\[session term-\d+ 已结束\]", footer)):
            return body, "已退出", False
        if sid:
            return output, f"交互会话已就绪 · {sid}", False
    return output, "", False


def _archive_details(reference):
    match = _ARCHIVE_REFERENCE.fullmatch(reference)
    if not match:
        return []
    output_id, next_id, offset, column = match.groups()
    details = ["使用 read_tool_output 读取完整输出" if output_id else "使用 read_tool_output 继续读取",
               f"output_id={output_id or next_id}"]
    if offset is not None:
        details.append(f"offset={offset}" + (f" column_offset={column}" if column is not None else ""))
    return details


def _extract_archive_details(output):
    head, _, tail = output.rstrip().rpartition("\n")
    if details := _archive_details(tail):
        return head, details
    for line in output.splitlines():
        if (notice := _BUDGET_NOTICE.fullmatch(line)) and (details := _archive_details(notice[1])):
            return output, details
    return output, []


def _result_text(name, output):
    if name in {"read_files", "code_search"}:
        try:
            data = json.loads(output)
            notice = data.get("batch_notice", "") if isinstance(data, dict) else ""
            details = _archive_details(notice) if isinstance(notice, str) else []
            if name == "code_search":
                return output, details
            files = data["files"]
            if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
                return output, details
            parts = []
            for entry in files:
                span = f" ({entry['start_line']}-{entry.get('end_line', '?')})" if "start_line" in entry else ""
                parts.append(str(entry.get("path", "?")) + span)
                parts.append(str(entry.get("error") or entry.get("content") or entry.get("note") or "(无内容)"))
            pending = data.get("pending_indices")
            failed = sum(bool(entry.get("error")) for entry in files)
            paged = sum(bool(entry.get("truncated")) for entry in files)
            if failed:
                details.append(f"读取失败：{failed} 项")
            if paged:
                details.append(f"文件内容已分页：{paged} 项")
            if isinstance(pending, list) and pending:
                details.append(f"尚未读取 {len(pending)} 个请求")
            return "\n".join(parts), details
        except (ValueError, KeyError, TypeError):
            pass
    return output, []


def _detail_lines(text, width):
    line, used = [], 0
    for char in _clean(text).replace("\n", " "):
        size = max(0, get_cwidth(char))
        if line and used + size > width:
            yield "".join(line)
            line, used = [], 0
        line.append(char)
        used += size
    if line:
        yield "".join(line)


def activity_label(name, args, width=90):
    return _clip(_clean(action_label(name, args)).replace("\n", " ↵ "), max(24, width))


@dataclass(frozen=True)
class ToolOutputView:
    title: str
    body: str
    output_id: str | None

    @classmethod
    def from_event(cls, event):
        name = event.tool_name
        output, status, _ = _command_display(name, event.tool_output or "", error=event.tool_error)
        body, archive = _extract_archive_details(output)
        body, details = _result_text(name, body)
        output_id = next((line.removeprefix("output_id=") for line in archive + details
                          if line.startswith("output_id=")), None)
        return cls(
            activity_label(name, event.tool_input),
            _clean("\n".join(part for part in (status, body) if part)) or "(无输出)",
            output_id,
        )


def render_tool_result(name, args, output, *, error=False, elapsed=0, width=100, colorize_marker=None,
                       output_number=None):
    width = max(24, width)
    output, status, error = _command_display(name, output or "", error=error)
    archive = []
    if name in {"shell", "exec_command", "write_stdin", "terminal_open", "terminal_send",
                "read_tool_output", "read_file", "read_files", "code_search", "list_dir"}:
        output, archive = _extract_archive_details(output)
    output, details = _result_text(name, output)
    duration = f"{elapsed * 1000:.0f}ms" if elapsed < 1 else f"{elapsed:.1f}s"
    title = ("ERR · " if error else "") + _clean(action_label(name, args)).replace("\n", " ↵ ")
    if output_number is not None:
        title = f"#{output_number} {title}"
    # Keep commands readable across terminal lines, with a bounded header for scripts.
    header, current, used = [], "", 0
    for char in f"{title} · {duration}":
        size = max(0, get_cwidth(char))
        if used + size > width - 4:
            header.append(current)
            current, used = "", 0
        current += char
        used += size
    header.append(current)
    if len(header) > 2:
        header = header[:2]
        suffix = f" · {duration}"
        header[-1] = _clip(header[-1] + "…", width - 4 - get_cwidth(suffix)) + suffix
    marker = colorize_marker("●", error) if colorize_marker else "●"
    rendered = [(f"  {marker} " if index == 0 else "    ") + line for index, line in enumerate(header)]
    metadata = archive + details
    if output_number is not None:
        if any(line.startswith("output_id=") for line in metadata):
            metadata = ["完整输出已归档", *metadata]
        metadata = [line for line in metadata if not line.startswith(
            ("使用 read_tool_output", "output_id=", "offset="))]
    for detail in ([status] if status else []) + metadata:
        rendered.extend("    " + line for line in _detail_lines(detail, width - 4))
    lines = _clean(output).splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    lines = lines or ["(无输出)"]
    for index, line in enumerate(lines[:4]):
        suffix = f" … +{len(lines) - 4} 行" if index == 3 and len(lines) > 4 else ""
        rendered.append(("    ⎿ " if index == 0 else "      ") +
                        _clip(line, width - 6 - get_cwidth(suffix)) + suffix)
    return "\n".join(rendered)
