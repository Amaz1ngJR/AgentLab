"""Shell 工具 —— 跨平台执行命令。

使用场景:
  Agent 需要跑测试、查 git 状态、构建项目等"系统命令"时调用。

安全约束:
  - requires_approval=True,首次执行需同意;交互策略可按安全命令前缀记住到 Session
  - cwd 默认是 workspace;指定外部 cwd 时使用独立的越界审批
  - timeout 默认 30s,超时后子进程被杀掉
  - 输出先经过 AgentLab 内置 RTK 风格过滤器（无需外部二进制），失败时回退原文
  - 模型预览最多4000字符，完整长输出留存在用户缓存供分页读取

跨平台说明:
  - Unix(macOS / Linux): 用 ["bash", "-c", command],利用 shell 解析管道、
    重定向、引号等;模型可写自然 shell 脚本片段
  - Windows: 用 ["powershell", "-NoProfile", "-Command", command],
    -NoProfile 避免加载用户个人配置(更可重现);PowerShell 比 cmd 表达力更强

为什么不用 shell=True?
  shell=True 会把 command 字符串通过登录 shell 解析,行为依赖 SHELL 环境变量,
  Windows 下还会走 cmd.exe,跨平台不可控。明确给 ["bash"/"powershell", ...]
  能让命令解释方式可预期。
"""
from __future__ import annotations

import platform
import re
import subprocess

from app.agent.recovery_git import shell_invocation
from app.agent.terminal_execution import record_shell_exit
from app.tools.builtin.files import (
    WorkspacePathError,
    _outside_workspace_approval,
    _resolve_within_workspace,
)
from app.tools.registry import ProcessFailure, Tool, ToolExecutionError, current_cancel_token
from app.tools.output_budget import OUTPUT_TOKEN_LIMIT_SCHEMA
from app.tools.rtk_builtin import BuiltinRTK
from app.util.process import decode_process_output, run_process
from app.util.process_sandbox import ProcessSandboxError, sandbox_command

# 单次预览上限（字符）；完整输出由 output_archive 留存。
MAX_OUTPUT_BYTES = 4_000

# 默认超时:30 秒。模型可在 args 里指定更长(比如 pytest 大概要 60s+)。
DEFAULT_TIMEOUT = 30

_EXIT_CODE_RE = re.compile(r"\[exit code: (-?\d+)\]")


def reported_exit_code(output: str) -> int | None:
    """Extract the exit status appended by _run_shell; the last marker wins.

    A non-zero exit is a normal tool result, so callers that need pass/fail
    semantics (for example delivery verification) read the status from here.
    """
    matches = _EXIT_CODE_RE.findall(output or "")
    return int(matches[-1]) if matches else None


def _build_argv(command: str) -> list[str]:
    """根据当前操作系统构造 subprocess 的 argv。

    返回的 argv 第一个元素是 shell 可执行,后面是参数;subprocess.run 会用
    这个 argv 直接 exec(没有 shell=True 的二次解析)。
    """
    if platform.system() == "Windows":
        # -NoProfile: 不加载用户 PowerShell profile,行为更确定
        # -Command: 后跟一段 PowerShell 脚本字符串
        return ["powershell", "-NoProfile", "-Command", command]
    # Unix(macOS / Linux): bash -c 让模型可写带管道、重定向的脚本片段
    return ["bash", "-c", command]


def _run_shell(args: dict) -> str:
    """执行命令，并使用 AgentLab 内置 RTK 风格过滤器压缩输出。"""
    command = args.get("command", "")
    max_tokens = args.get("max_output_tokens")
    if not command:
        raise ToolExecutionError("refused: empty command")

    # timeout 字段允许 int 或 str(模型有时给字符串)
    try:
        timeout = int(args.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT

    try:
        cwd = _resolve_within_workspace(
            args.get("cwd", "."),
            "shell_outside_workspace",
        )
    except WorkspacePathError as exc:
        raise ToolExecutionError(f"refused: {exc}")
    if not cwd.exists():
        raise ToolExecutionError(f"working directory not found: {cwd}")
    if not cwd.is_dir():
        raise ToolExecutionError(f"not a working directory: {cwd}")
    invocation = shell_invocation.get()
    argv = _build_argv(command)
    cancel = current_cancel_token()
    try:
        if invocation is None:
            argv = sandbox_command(argv, cwd=cwd)
            completed = run_process(argv, cwd=str(cwd), timeout=timeout, cancel=cancel)
            stdout, stderr = completed.stdout, completed.stderr
        else:
            scope, prepared = invocation
            if cwd != scope.cwd:
                raise ToolExecutionError("recovery command working directory changed")
            if isinstance(prepared, ToolExecutionError):
                raise prepared
            completed = prepared.publish(cancel)
            windows = platform.system() == "Windows"
            stdout = decode_process_output(completed.stdout, windows=windows)
            stderr = decode_process_output(completed.stderr, windows=windows)
        returncode = completed.returncode
        record_shell_exit(returncode)
    except ProcessSandboxError as exc:
        raise ToolExecutionError(str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        details = []
        windows = platform.system() == "Windows"
        for part in (exc.output, exc.stderr):
            part = decode_process_output(part, windows=windows)
            if part:
                details.append(part.rstrip())
        partial = "\n".join(details)
        from app.tools.output_archive import archive_output, output_reference
        if max_tokens is not None:
            partial, partial_path = _budget_shell_preview(partial, partial, max_tokens)
        else:
            partial_path = archive_output(partial) if len(partial) > MAX_OUTPUT_BYTES else None
        if max_tokens is None and len(partial) > MAX_OUTPUT_BYTES:
            partial = "[...truncated partial output]\n" + partial[-MAX_OUTPUT_BYTES:]
        message = (
            f"timeout: command exceeded {timeout}s and was killed\n"
            "Only this command timed out; inspect partial changes before retrying. "
            "Use a longer timeout or terminal_open with wait_for_exit=true for non-interactive long-running work."
        )
        if partial:
            message += "\n[partial output]\n" + partial
        if partial_path:
            message += "\n" + output_reference(partial_path)
        # The process itself did not finish: no model round can fix that.
        raise ProcessFailure(message) from exc
    except FileNotFoundError as exc:
        # 没装 bash / powershell 时
        raise ProcessFailure(f"shell not found: {exc}") from exc
    except OSError as exc:
        # Spawn or pipe failure (resource limits, sandbox denial, lost cwd).
        raise ProcessFailure(f"failed to start command: {exc}") from exc

    # ── 内置 RTK 输出过滤 ────────────────────────────────────────────────────
    # 命令仍由 AgentLab 原样执行：审批、cwd、timeout 与退出码完全不变。RTK 仅在
    # 执行完成后处理输出；过滤失败或收益不足时会返回原始 stdout/stderr。
    compression = BuiltinRTK().compress(
        command,
        stdout or "",
        stderr or "",
        returncode,
    )
    body = compression.output
    from app.tools.output_archive import archive_output, output_reference
    full = (stdout or "") + ("\n[stderr]\n" + stderr if stderr else "")
    archive = archive_output(full) if compression.applied or len(body) > MAX_OUTPUT_BYTES else None
    if compression.applied and archive is None:
        body = full  # Do not discard evidence if full-output retention failed.
    if max_tokens is not None:
        body, archive = _budget_shell_preview(body, full, max_tokens, archive)

    parts: list[str] = []
    if body:
        parts.append(body.rstrip())
    if compression.applied and archive:
        parts.append(
            f"[rtk: {compression.category}, "
            f"{compression.original_bytes}->{compression.output_bytes} bytes, "
            f"-{compression.savings_percent:.0f}%]"
        )
    parts.append(f"[exit code: {returncode}]")

    output = "\n".join(parts)

    # 截断超长输出。把截断标记放末尾,模型能看见"原始输出多大",决定要不要
    # 改命令(比如加 head / tail)
    if max_tokens is None and len(output) > MAX_OUTPUT_BYTES:
        if archive is None:
            archive = archive_output(full)
        truncated = output[:MAX_OUTPUT_BYTES * 3 // 4] + "\n…\n" + output[-MAX_OUTPUT_BYTES // 4:]
        output = f"{truncated}\n\n[...truncated, total {len(output)} bytes]\n[exit code: {returncode}]"
    if archive:
        output += "\n" + output_reference(archive)
    # A non-zero exit is a normal result, not a tool failure: the output already
    # ends with [exit code: N], and the model interprets it the same way it
    # interprets exec_command's {"status": "exited", "exit_code": N}.
    return output


def _budget_shell_preview(body, full, max_tokens, output_id=None):
    from app.agent.context_budget import estimate_tokens
    from app.tools.output_archive import archive_output
    from app.tools.output_budget import truncate_tool_output

    if estimate_tokens(body) <= max_tokens and len(body) <= MAX_OUTPUT_BYTES:
        return body, output_id
    return truncate_tool_output(body, MAX_OUTPUT_BYTES, max_tokens=max_tokens), output_id or archive_output(full)


SHELL = Tool(
    name="shell",
    description=(
        "执行 shell 命令(macOS/Linux 用 bash,Windows 用 PowerShell)。"
        "Windows 启用系统沙箱时使用 WSL2 Bash 语法。"
        "cwd 默认是 workspace;外部 cwd 需要独立审批。"
        "输出预览最多4000字符，完整输出通过 read_tool_output 按输出 ID 读取。"
        "常见开发命令会先经内置 RTK 风格过滤器压缩，"
        "无需安装外部 rtk；过滤失败或收益不足时自动返回原始输出。"
        "默认超时 30 秒,可通过 timeout 字段指定更长(单位秒)。"
        "查状态、退出码或验证结果时用较小的 max_output_tokens；需要具体证据时再分页查看。"
        "适用:跑测试、看 git 状态、构建项目、列文件等。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "max_output_tokens": OUTPUT_TOKEN_LIMIT_SCHEMA,
            "command": {
                "type": "string",
                "minLength": 1,
                "description": "要执行的命令字符串,例如 'git status' 或 'pytest tests/'",
            },
            "timeout": {
                "type": "integer",
                "minimum": 1,
                "description": f"超时秒数,默认 {DEFAULT_TIMEOUT}",
                "default": DEFAULT_TIMEOUT,
            },
            "cwd": {
                "type": "string",
                "description": "可选工作目录;相对路径基于 workspace,外部目录需要审批",
                "default": ".",
            },
        },
        "required": ["command"],
    },
    executor=_run_shell,
    risk="execute",
    target_type="process",
    scope="workspace_or_approved_external",
    origin="builtin",
    requires_approval=True,  # 默认审批；会话策略可在执行前匹配已授权的安全前缀
    approval_resolver=lambda args: _outside_workspace_approval(
        "shell",
        args,
        path_key="cwd",
    ),
)


def default_tools() -> list[Tool]:
    """返回 shell 模块的默认工具列表。"""
    return [SHELL]
