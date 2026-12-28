"""Bounded task state, separate from long-term memory and provider history."""
from __future__ import annotations

import hashlib
import json

from app.agent.turn_request import TurnRequest, instruction_text
from app.config.loader import workspace_root
from app.util.redact import redact, redact_value


def _version(name):
    root = workspace_root().resolve()
    try:
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return None
        stat = path.stat()
        if stat.st_size > 2_000_000:
            return f"{stat.st_size}:{stat.st_mtime_ns}"
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, RuntimeError, ValueError):
        return None


def begin(previous, request, continuing, *, intent: TurnRequest | None = None):
    state = previous if continuing and previous else {
        "workspace": str(workspace_root().resolve()), "goal": redact(request[:1500]),
        "constraints": [], "files": {}, "checks": [], "steps": [], "observations": [],
        "ruled_out": [], "pending": [], "processes": {},
    }
    intent = intent or TurnRequest.parse(request)
    for clause in intent.clauses:
        if (clause.negative or clause.read_only or clause.has("禁止", "不要", "不得", "必须", "仅限", "只允许")
                or clause.has_words("never", "must", "do not", "only")):
            constraint = redact(clause.raw[:250])
            if constraint not in state["constraints"]:
                state["constraints"].append(constraint)
    state["constraints"] = state["constraints"][-8:]
    return state


def write_paths(name, args):
    """Use the same parsed patch operations for acceptance and recovery."""
    if name != "apply_patch":
        path = args.get("path")
        return [path] if isinstance(path, str) and path else []
    from app.tools.builtin.patch import parse_patch
    from app.tools.registry import ToolExecutionError
    patch = args.get("patch")
    if not isinstance(patch, str):
        return []
    try:
        operations = parse_patch(patch)
    except ToolExecutionError:
        return []  # Rejected by the tool, never credit a partial header.
    return [path for op in operations for path in (op.path, op.move) if path]


def observe(state, event, exit_code=None):
    if not state:
        return
    name, args = event.tool_name, event.tool_input or {}
    if name in {"write_file", "edit_file", "apply_patch"} and not event.tool_error:
        paths = write_paths(name, args)
        for path in paths:
            if isinstance(path, str) and (path in state["files"] or len(state["files"]) < 32):
                state["files"][path] = _version(path)
        state["steps"].append(f"{name}: {', '.join(str(p) for p in paths if p)[:250]}")
        state["steps"] = state["steps"][-8:]
        for check in state["checks"]:
            check["stale"] = True
    elif name in {"shell", "exec_command", "write_stdin", "terminal_send"}:
        # Tool stdout can contain a fake exit marker. Only trust the runtime ledger.
        command = args.get("command") or args.get("session_id") or ""
        state["checks"].append({"tool": name, "command": redact(str(command)[:160]),
                                "exit": exit_code, "error": bool(event.tool_error)})
        state["checks"] = state["checks"][-6:]


def checkpoint(state, tasks, processes, answer=""):
    if not state:
        return
    state["processes"] = dict(processes)
    if tasks:
        state["pending"] = [redact(t.content[:200]) for t in tasks if t.status != "completed"][:10]
    for task in tasks:
        if task.status == "completed":
            step = redact(task.content[:200])
            if step not in state["steps"]:
                state["steps"].append(step)
    state["steps"] = state["steps"][-8:]
    # Model conclusions are leads, not independently verified facts.
    for line in instruction_text(answer).splitlines():
        label, sep, detail = line.replace("：", ":", 1).partition(":")
        if not sep or not detail.strip():
            continue
        label = label.strip().casefold()
        if label in {"排除", "已排除", "ruled out"}:
            key = "ruled_out"
        elif label in {"确认", "已确认", "根因", "结论", "已验证", "confirmed", "root cause"}:
            key = "observations"
        else:
            continue
        state[key].append(redact(line.strip()[:200]))
        state[key] = state[key][-4:]


def recovery_hint(state):
    if not state or state["workspace"] != str(workspace_root().resolve()):
        return ""
    stale = [name for name, version in state["files"].items() if not version or _version(name) != version]
    if stale or not state["files"]:
        for check in state["checks"]:
            check["stale"] = True
    data = {k: state[k] for k in ("goal", "constraints", "pending", "processes", "steps", "checks",
                                 "observations", "ruled_out") if state.get(k)}
    data["files"] = list(state["files"])
    data["待复核文件"] = stale
    return ("\n【任务快照】仅作历史线索，不能替代当前用户授权。结论和排除项须核实；"
            "stale 或缺少退出码的检查不能作为通过证据。先核对变更和待办，不重复执行已完成操作。\n"
            + json.dumps(redact_value(data), ensure_ascii=False)[:5000])
