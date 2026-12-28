"""Executor —— 执行单个任务:驱动"模型 → 工具 → 模型"循环直到该任务产出结果。

与 runtime.AgentSession.chat 的关系:
  AgentSession 是面向"一整轮对话"的循环(CLI 当前主路径)。Executor 是面向
  "TaskStore 里的一个子任务"的循环:它把任务目标作为指令注入共享的 messages,
  跑有限步工具循环,把结果作为 evidence 返回给编排器。多个任务共享同一份
  messages,所以后做的任务能看到先做任务积累的上下文。

输出 RunEvent(message_delta / tool_requested / approval_required / tool_completed /
tool_denied),由编排器统一转发给 UI。任务级状态(completed/failed/blocked)由
Replanner 根据这里返回的 TaskOutcome 决定,Executor 自己不写 TaskStore。
"""
from __future__ import annotations

import hashlib
import json
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Optional

from app.agent import events
from app.agent.tool_batch import ToolCallBatch
from app.agent.context import ContextBudgetExceeded
from app.agent.approval import (
    ApprovalPolicy,
    ApprovalResult,
    AutoApprove,
    request_tool_approval,
)
from app.agent.cancel import CancelToken, Cancelled, apply_steering
from app.agent.events import RunEvent
from app.agent.tasks import BLOCKED, COMPLETED, FAILED, Task
from app.models.protocol import ToolResult
from app.models.router import ModelRouter, call_create_message
from app.tools.output_budget import TOOL_OUTPUT_MAX_CHARS, truncate_tool_output as _truncate_tool_output
from app.tools.registry import ToolRegistry, delegated_manager


def _add_usage(total, usage):
    if total is not None:
        for key, value in usage.items():
            total[key] = total.get(key, 0) + value

DENIED_MESSAGE = (
    "User denied execution of this tool. Do not retry without first confirming with the user."
)

# 取消 / 早返回时,给"模型已请求但未执行"的工具补的合成结果。Anthropic 要求每个
# tool_use 都必须有配对的 tool_result,否则下一轮请求会因悬空 tool_call 报错。
# 中断后用户往往要重新引导(steering),历史必须处于可继续状态,所以这里兜底补齐。
INTERRUPTED_TOOL_RESULT = "[用户已中断,此工具未执行]"

def _looks_like_action_task(task_content: str) -> bool:
    """判断任务描述是否明显需要工具操作（而不是纯思考/总结）。

    用于空转检测：如果任务看起来需要工具但模型没调用，给予提示。
    """
    content_lower = task_content.lower()
    # 包含这些关键词的任务通常需要工具操作
    action_keywords = [
        "读", "read", "查看", "打开", "文件",
        "写", "write", "修改", "编辑", "edit", "改",
        "执行", "运行", "run", "shell", "命令",
        "搜索", "search", "查找", "grep", "find",
        "创建", "create", "新建", "删除", "delete",
        "测试", "test", "验证", "check",
    ]
    # 包含这些关键词的任务通常是纯思考，不需要工具
    thinking_keywords = [
        "分析", "总结", "解释", "说明", "描述",
        "思考", "判断", "评估", "建议",
    ]
    has_action = any(kw in content_lower for kw in action_keywords)
    only_thinking = all(kw not in content_lower for kw in action_keywords) and \
                    any(kw in content_lower for kw in thinking_keywords)
    return has_action and not only_thinking


# progress 工厂签名:接收 label,返回一个上下文管理器(可带 .update / .on_text)
ProgressFn = Callable[[str], ContextManager[Any]]

# 注入到 messages 的任务指令模板：工具仅用于确实需要外部操作的任务，
# 无需外部信息的任务应直接回答；项目相关问题需要先核实工作区内容。
_TASK_DIRECTIVE = (
    "【当前子任务】{content}\n\n"
    "执行要求:\n"
    "- 用户执行中补充的约束和方向优先于原有计划；不要继续执行已被用户否定的动作。\n"
    "- 先判断任务是否确实需要读取文件、修改代码、执行命令或联网查询。\n"
    "- 需要外部操作时，立即调用最相关的工具，不要只描述计划。\n"
    "- 介绍项目、文件或代码时，先读取相关资料，再基于实际内容回答。\n"
    "- 自我介绍、纯对话或无需外部信息的问题，直接回答，不要调用工具。\n"
    "- 完成后直接给出结果，避免重复调用工具或重复回答。"
)


@dataclass
class TaskOutcome:
    """Executor 执行完一个任务后的结论,交给 Replanner 决定如何回写 TaskStore。

    status   - 建议状态:completed / failed / blocked。
    evidence - 给后续任务/审计看的产出摘要(通常是模型最后那段文本)。
    error    - 失败/阻塞原因(status != completed 时填)。
    text     - 模型本任务最后一段自然语言输出(可作为最终答复的素材)。
    """
    status: str
    evidence: str = ""
    error: str = ""
    text: str = ""
    tool_calls_made: int = 0
    model_rounds: int = 0
    block_reason: str = ""
    blocked_children: tuple[str, ...] = ()


@dataclass
class _RunCounters:
    """run_task 里跨轮累计的计数器。

    单独打包是因为它们要同时被"外层循环"和"单轮工具执行"读写；拆成独立对象后，
    工具执行那段子过程就不必再往 run_task 里塞五六个 nonlocal。
    """
    tool_calls_made: int = 0
    successful_tool_calls: int = 0
    repeated_requests: int = 0


@dataclass
class _ToolCallGuard:
    """单轮工具执行的结果：更新后的计数器 + 需要外层立即收尾的结论。

    outcome 非 None 表示本轮中途就要结束任务（重复调用 / 工具失败 / 自动空转），
    由 run_task 原样返回，避免子过程直接 return 造成的隐式控制流。
    """
    counters: _RunCounters
    auto_execute: bool = False
    denied_any: bool = False
    outcome: Optional[TaskOutcome] = None


class Executor:
    """按任务目标驱动有限步工具循环。"""

    def __init__(
        self,
        llm: ModelRouter,
        tools: ToolRegistry,
        approval: Optional[ApprovalPolicy] = None,
        on_event: Optional[Callable[[RunEvent], None]] = None,
        progress: Optional[ProgressFn] = None,
        context_manager: Optional[Any] = None,
    ):
        self._llm = llm
        self._tools = tools
        self._approval: ApprovalPolicy = approval or AutoApprove()
        self._emit = on_event or (lambda e: None)
        self._progress: ProgressFn = progress or (lambda label: nullcontext())
        self._ctx = context_manager  # 任务内压缩用

    def _tools_for_task(self, task: str, *, mode: str = "task") -> list[dict[str, Any]]:
        """按任务文本为 Executor 提供动态工具 Schema。"""
        selector = getattr(self._tools, "schemas_for_task", None)
        tools = selector(task, mode=mode) if callable(selector) else self._tools.schemas()
        if not getattr(self._llm, "supports_vision", False):
            tools = [tool for tool in tools if tool.get("name") != "view_image"]
        return tools

    def _emit_provider_retry(
        self,
        task_id: str,
        attempt: int,
        delay: float,
        exc: BaseException,
    ) -> None:
        self._emit(RunEvent(
            kind=events.PROVIDER_RETRY,
            task_id=task_id,
            text=(
                f"模型服务暂时不可用（{type(exc).__name__}），"
                f"{delay:.1f}s 后重试（第 {attempt} 次）"
            ),
            payload={
                "attempt": attempt,
                "delay": delay,
                "error": type(exc).__name__,
            },
        ))

    def _call_model_round(
        self,
        task: Task,
        messages: list[dict[str, Any]],
        *,
        system: str,
        tools: list[dict[str, Any]] | None,
        cancel: Optional[CancelToken],
        auto_execute: bool,
        usage_acc: Optional[dict[str, int]],
        on_actual_model: Optional[Callable[[str], None]],
        defer_text: bool = False,
    ) -> tuple[Any, str, bool]:
        """跑一轮模型调用，返回 (resp, 本轮正文, 是否已流式打印过正文)。

        这里集中处理三件和"轮次"强绑定、但与任务状态无关的事：
          1. 开 progress handle 并接上 text / thinking / discard 三个回调；
          2. 调用前压缩上下文（压缩失败不能中断任务主路径）；
          3. 把 usage 累加进 run 级统计、回调真实模型 ID。

        抽出来的动机是它和 runtime 里的对话路径几乎逐字相同；留在 run_task 里
        会让那个函数被十几行与任务逻辑无关的流式样板撑长，改动风险也随之上升。
        """
        text_streamed = False
        streamed_parts: list[str] = []

        with self._progress("thinking") as handle:
            on_progress = getattr(handle, "update", None)
            raw_on_text = getattr(handle, "on_text", None)
            raw_on_thinking = getattr(handle, "on_thinking", None)
            on_discard = getattr(handle, "discard_text", None)
            manager = delegated_manager(self._tools)

            if self._ctx is not None:
                try:
                    warm_prefix = getattr(self._llm, "has_warm_prefix", None)
                    self._ctx.compact_before_model_call(
                        messages,
                        system=system,
                        tools=tools,
                        on_progress=on_progress,
                        cancel=cancel,
                        preserve_cached_prefix=bool(warm_prefix and warm_prefix(messages, system=system, tools=tools)),
                        on_summary_usage=lambda usage: _add_usage(usage_acc, usage),
                    )
                except (Cancelled, ContextBudgetExceeded):
                    raise
                except Exception:
                    pass

            def _discard_partial(_exc: BaseException) -> None:
                """重试前作废本次尝试已流出的半截文本。

                重试时 adapter 会从头再流一遍，不清空的话 spinner 会把同一段内容推
                第二遍，而 ``streamed_parts`` 里的残文还可能被当成最终答复。
                """
                nonlocal text_streamed
                if not streamed_parts:
                    return
                streamed_parts.clear()
                text_streamed = False
                if on_discard is not None:
                    on_discard()

            def on_text_delta(delta: str) -> None:
                nonlocal text_streamed
                text_streamed = True
                streamed_parts.append(delta)
                if raw_on_text is not None:
                    raw_on_text(delta)

            resp = call_create_message(
                self._llm,
                messages,
                tools=tools,
                system=system,
                on_progress=on_progress,
                on_text_delta=(on_text_delta if raw_on_text and not defer_text
                               and not (manager and manager.defer_writer_text()) else None),
                on_thinking_delta=raw_on_thinking,
                cancel=cancel,
                discard_partial=_discard_partial,
                on_retry=lambda attempt, delay, exc: self._emit_provider_retry(
                    task.id, attempt, delay, exc,
                ),
                retry_until_cancelled=auto_execute,
            )

        _add_usage(usage_acc, getattr(resp, "usage", None) or {})
        if on_actual_model is not None and getattr(resp, "actual_model", None):
            on_actual_model(resp.actual_model)

        return resp, resp.text or "".join(streamed_parts), text_streamed

    def _run_tool_calls(
        self,
        task: Task,
        tool_calls: list[Any],
        *,
        messages: list[dict[str, Any]],
        batch: ToolCallBatch,
        tool_results: list[ToolResult],
        resulted_ids: set[str],
        visited_ids: set[str],
        seen_tool_signatures: set[tuple[str, str]],
        last_outputs: dict[tuple[str, str], bytes],
        counters: _RunCounters,
        cancel: Optional[CancelToken],
        auto_execute: bool,
        last_text: str,
        model_rounds: int,
        flush: Callable[[], None],
        on_auto_execute: Optional[Callable[[], None]],
    ) -> _ToolCallGuard:
        """执行本轮全部工具调用。

        每个调用的三种结局都写在同一处，方便对照：参数非法 → 只回灌错误让模型自行
        纠正；需要审批 → 走审批策略，拒绝则记为 denied；否则真正执行。

        控制流约定：本方法**不直接结束任务**，需要收尾时把 TaskOutcome 塞进
        guard.outcome 交回 run_task。这样"何时退出"只在外层判断一次，读代码时不必
        在两处 return 之间来回跳。
        """
        guard = _ToolCallGuard(counters=counters, auto_execute=auto_execute)

        for call in tool_calls:
            if cancel is not None:
                cancel.raise_if_cancelled()
                if cancel.has_steering:
                    flush()
                    return guard
            counters.tool_calls_made += 1
            visited_ids.add(call.id)
            signature = (call.name, json.dumps(call.arguments, sort_keys=True, default=repr))
            channel = getattr(self._tools, "channel", None)
            local = channel and call.name in channel.names
            if local:
                channel.call_id = call.id
            if not local and signature in seen_tool_signatures and not guard.auto_execute:
                flush()
                guard.outcome = TaskOutcome(
                    status=FAILED,
                    error=f"模型重复请求工具 {call.name}，任务无进展",
                    evidence=last_text.strip(),
                    text=last_text.strip(),
                    tool_calls_made=counters.tool_calls_made,
                    model_rounds=model_rounds,
                )
                return guard
            seen_tool_signatures.add(signature)
            batch.announce(call)

            tool = self._tools.get(call.name)
            validation_error = tool.validate_arguments(call.arguments) if tool else None
            if validation_error:
                output, _ = self._tools.execute(call.name, call.arguments, cancel=cancel)
                tool_results.append(ToolResult(
                    tool_call_id=call.id, output=output, is_error=True,
                ))
                resulted_ids.add(call.id)
                self._emit(RunEvent(
                    kind=events.TOOL_COMPLETED, task_id=task.id,
                    tool_name=call.name, tool_input=call.arguments,
                    tool_output=output, tool_error=True,
                ))
                if local and call.name == "ask_parent":
                    flush()
                    return guard
                # 参数错误允许模型在剩余预算内纠正，但不审批、不执行。
                continue

            approval_action = tool.approval_action(call.arguments) if tool else None
            needs_approval = approval_action is not None
            if needs_approval:
                self._emit(RunEvent(kind=events.APPROVAL_REQUIRED, task_id=task.id,
                                    tool_name=call.name, tool_input=call.arguments,
                                    payload={"approval_action": approval_action}))

            approval_result = self._resolve_approval(
                call, tool, approval_action, needs_approval, guard, on_auto_execute,
            )

            if approval_result and not approval_result.approved:
                # 用户拒绝或按 ESC 取消
                if approval_result.feedback:
                    output = f"[denied] 用户拒绝并提供了修改建议:\n\n{approval_result.feedback}"
                else:
                    output = DENIED_MESSAGE
                guard.denied_any = True
                self._tools.record_denied(
                    call.name,
                    call.arguments,
                    approval_action=approval_action,
                )
                self._emit(RunEvent(kind=events.TOOL_DENIED, task_id=task.id,
                                    tool_name=call.name))

                # 修改建议和 Esc 都意味着"停止当前 turn，回到主输入框"。先补齐
                # tool_result 配对，避免历史损坏，再用协作式 Cancelled 收尾。
                if approval_result.cancelled:
                    if cancel is not None:
                        cancel.cancel("approval_cancelled")
                    tool_results.append(ToolResult(
                        tool_call_id=call.id, output=output, is_error=False,
                    ))
                    resulted_ids.add(call.id)
                    flush()
                    raise Cancelled(approval_result.feedback or "用户取消操作", reason="approval_cancelled")
                continue

            t0 = time.monotonic()
            outcome = batch.execute(
                call,
                approved_action=approval_action,
                cancel=cancel,
            )
            output, is_error = outcome
            # Only a process anomaly (timeout, failed spawn, dead PTY) ends the
            # task. Ordinary tool errors — bad arguments, missing paths, refused
            # scope, a non-zero exit already reported as text — go back to the
            # model, which can correct within its remaining budget.
            process_failure = getattr(outcome, "fatal", False)
            # 进入对话历史前截断超大输出(根治"单条大结果撑爆窗口")。
            # 截断后再发事件 / 入 messages,保证历史里的副本是有界的。
            output = batch.limit_output(call, output, is_error)
            # wait batches are bounded per result before serialization.
            if call.name == "wait_agent":
                binder = delegated_manager(self._tools)
                if binder is not None:
                    if binder.bind_wait_tool_result(call.id, output, is_error):
                        # A question interrupted this wait. The same IDs can still be live.
                        seen_tool_signatures.discard(signature)
            if not is_error and not local and call.name not in {
                    "todo_write", "load_skill", "request_user_input", "list_findings", "publish_finding",
                    "withdraw_finding", "list_plan_proposals", "apply_plan_patch"}:
                counters.successful_tool_calls += 1
            self._emit(RunEvent(
                kind=events.TOOL_COMPLETED, task_id=task.id,
                tool_name=call.name, tool_input=call.arguments,
                tool_output=output, tool_error=is_error,
                tool_call_id=call.id,
                elapsed_seconds=batch.elapsed(call, time.monotonic() - t0),
            ))
            # 进程异常(超时/启动失败/PTY 断开)让任务失败。先补齐 tool_result
            # 配对，再返回，否则 assistant 的 tool_use 悬空，Replanner 重试时
            # provider 报错。普通工具错误只回灌给模型，任务在剩余预算内继续。
            if local and call.name == "ask_parent":
                tool_results.append(ToolResult(call.id, output, is_error))
                resulted_ids.add(call.id)
                flush()
                if channel.blocker:
                    guard.outcome = TaskOutcome(
                        BLOCKED, error=channel.blocker, text=channel.blocker,
                        model_rounds=model_rounds, tool_calls_made=counters.tool_calls_made,
                    )
                return guard
            if process_failure and not guard.auto_execute:
                tool_results.append(ToolResult(
                    tool_call_id=call.id, output=output, is_error=is_error,
                ))
                resulted_ids.add(call.id)
                flush()
                # flush 会给同批中已并发完成的兄弟调用补结果，并把它们计入
                # tool_calls_made；必须在 flush 之后再读计数，否则报的是"发起时"的数量。
                guard.outcome = TaskOutcome(
                    status=FAILED,
                    error=f"工具 {call.name} 执行失败: {output}",
                    evidence=last_text.strip(),
                    text=last_text.strip(),
                    tool_calls_made=counters.tool_calls_made,
                    model_rounds=model_rounds,
                )
                return guard

            if guard.auto_execute:
                digest = hashlib.sha256(output.encode("utf-8", errors="replace")).digest()
                unchanged = last_outputs.get(signature) == digest
                counters.repeated_requests = counters.repeated_requests + 1 if unchanged else 0
                if (not unchanged and not is_error and tool is not None
                        and (tool.risk == "write" or call.name in {"write_file", "edit_file"})):
                    last_outputs.clear()
                last_outputs[signature] = digest
                if counters.repeated_requests >= 3:
                    tool_results.append(ToolResult(call.id, output, is_error))
                    resulted_ids.add(call.id)
                    flush()
                    guard.outcome = TaskOutcome(
                        FAILED, error="重复工具调用且结果未变化，停止自动空转",
                        text=last_text, model_rounds=model_rounds,
                        tool_calls_made=counters.tool_calls_made,
                    )
                    return guard

            tool_results.append(ToolResult(
                tool_call_id=call.id, output=output, is_error=is_error,
            ))
            resulted_ids.add(call.id)

        return guard

    def _resolve_approval(
        self,
        call: Any,
        tool: Any,
        approval_action: Optional[str],
        needs_approval: bool,
        guard: _ToolCallGuard,
        on_auto_execute: Optional[Callable[[], None]],
    ) -> Optional[ApprovalResult]:
        """按审批策略拿到本调用的审批结论；不需要审批时返回 None。"""
        if not needs_approval or tool is None:
            return None
        manager = delegated_manager(self._tools)
        if manager is not None and manager.long_run:
            guard.auto_execute = manager.auto_execute_active
        if guard.auto_execute and call.name != "request_confirmation":
            return ApprovalResult(approved=True)

        approval_result = request_tool_approval(
            self._approval,
            tool,
            approval_action,
            call.arguments,
        )
        if (
            approval_result is not None
            and approval_result.approved
            and approval_result.feedback == "__enable_auto_execute__"
        ):
            guard.auto_execute = True
            approval_result.feedback = None
            if on_auto_execute is not None:
                on_auto_execute()
        return approval_result

    def answer_planned_question(self, messages, *, system, cancel, usage_acc, on_actual_model):
        """Use the owner's context without giving a worker control of the scheduler."""
        manager = delegated_manager(self._tools)
        pending = manager.collaboration.escalations
        qid = next(reversed(pending))
        question, resolve = pending[qid]
        tool = self._tools.get("send_input")
        try:
            if not tool or not manager.allowed or resolve():
                return 0
            manager.charge_parent_round()
            response, _, _ = self._call_model_round(
                Task(qid, "核对并答复子任务的技术问题"), messages, system=system,
                tools=[tool.to_schema()], cancel=cancel, auto_execute=False,
                usage_acc=usage_acc, on_actual_model=on_actual_model, defer_text=True)
            if len(response.tool_calls) == 1:
                call = response.tool_calls[0]
                args = call.arguments
                if (call.name == "send_input" and isinstance(args, dict)
                        and args.get("sid") == question.child_run_id and args.get("question_id") == qid
                        and args.get("mode") == "answer" and not tool.validate_arguments(args)):
                    self._tools.execute("send_input", args, cancel=cancel)
            return 1
        finally:
            if qid in pending:
                resolve("blocked", "父级未能确认技术问题")
                manager.pump()

    def run_task(
        self,
        task: Task,
        messages: list[dict[str, Any]],
        *,
        system: str,
        max_steps: int,
        cancel: Optional[CancelToken] = None,
        usage_acc: Optional[dict[str, int]] = None,
        on_actual_model: Optional[Callable[[str], None]] = None,
        auto_execute: bool = False,
        on_auto_execute: Optional[Callable[[], None]] = None,
        adoption_scope: Callable[[str], bool] | None = None,
        delivery_sid: str | None = None,
        final_task: bool = False,
    ) -> TaskOutcome:
        """执行一个任务。就地把对话追加进共享 messages,返回 TaskOutcome。

        max_steps 是分给"这一个任务"的步数预算;编排器从全局预算里切一块给它。
        usage_acc 若传入,会把每轮 token 用量累加进去(供 run 级统计)。
        on_actual_model 在拿到服务器真实模型 ID 时回调一次(揭穿代理静默映射)。
        """
        messages.append({"role": "user", "content": _TASK_DIRECTIVE.format(content=task.content)})

        last_text = ""
        tool_calls_made = 0
        successful_tool_calls = 0
        corrected_no_tool = False
        terminal = getattr(self._tools, "terminal_execution", None)
        criteria = terminal.acceptance if terminal is not None else None
        model_rounds = 0
        no_progress_rounds = 0
        seen_tool_signatures: set[tuple[str, str]] = set()
        repeated_requests = 0
        error_rounds = 0
        last_outputs: dict[tuple[str, str], bytes] = {}
        task_context = task.content
        manager = delegated_manager(self._tools)

        def delivery_pending():
            if "delivery_for" not in task.execution:
                return False
            child = manager.children.get(delivery_sid) if manager is not None else None
            return (child is None or not child.done.is_set() or child.result is None
                    or child.result.delivery_status not in {"integrated", "parent_verified"})

        while auto_execute or (manager is not None and manager.long_run) or model_rounds < max(1, max_steps):
            if manager is not None and manager.long_run:
                auto_execute = manager.auto_execute_active
            model_rounds += 1
            if cancel is not None:
                cancel.raise_if_cancelled()
            steering = apply_steering(cancel, messages)
            manager = delegated_manager(self._tools)
            if manager is not None:
                manager.deliver(messages)
                model_rounds += manager.process_question(
                    None if manager.long_run else max_steps - model_rounds + 1, steering, messages=messages)
                if manager.collaboration and manager.cancel.has_steering:
                    updates = apply_steering(cancel, messages)
                    manager.collaboration.remember(updates)
                    steering.extend(updates)
                manager.charge_parent_round()
            if steering:
                if criteria:
                    for instruction in steering:
                        criteria.update(instruction)
                seen_tool_signatures.clear()
                repeated_requests = 0
                error_rounds = 0
                last_outputs.clear()
                task_context += "\n" + "\n".join(steering)

            tools = self._tools_for_task(task_context, mode="task") or None
            if channel := getattr(self._tools, "channel", None):
                channel.before_model(messages, self._llm)
            resp, response_text, text_streamed = self._call_model_round(
                task,
                messages,
                system=system,
                tools=tools,
                cancel=cancel,
                auto_execute=auto_execute,
                usage_acc=usage_acc,
                on_actual_model=on_actual_model,
                defer_text=delivery_pending() or bool(criteria and (criteria.change or criteria.tests)),
            )

            if not resp.tool_calls:
                if manager is not None and manager.settle_before_final(
                        messages, can_follow_up=auto_execute or model_rounds < max_steps,
                        delivery_errors=self._tools.delivery_errors, adoption_scope=adoption_scope):
                    continue
                if delivery_pending() or (manager is not None and manager.pending_adoptions(adoption_scope)):
                    reason = "委派尚未交付：找不到关联的子任务结果"
                    blocked_children = ()
                    if manager is not None and ("delivery_for" not in task.execution
                                                or delivery_sid in manager.children):
                        reason = manager.delivery_blocker(self._tools.delivery_errors, adoption_scope)
                        blocked_children = tuple(sid for sid, _, _ in manager.unresolved_records(adoption_scope))
                    return TaskOutcome(status=BLOCKED, text=reason, error=reason, model_rounds=model_rounds,
                                       block_reason="delivery", blocked_children=blocked_children,
                                       tool_calls_made=tool_calls_made)

            if final_task and criteria and not resp.tool_calls and response_text and not (cancel and cancel.has_steering):
                problem = terminal.acceptance_error(response_text)
                if problem and not terminal.completion_error():
                    retry = (auto_execute or model_rounds < max_steps) and not terminal.denied
                    correction = criteria.correction(problem, retry, tools)
                    if correction:
                        messages.append(correction)
                        continue
                    return TaskOutcome(status=BLOCKED, error=problem,
                                       block_reason="approval_denied" if terminal.denied else "acceptance",
                                       text=f"[未完成] {problem}",
                                       model_rounds=model_rounds, tool_calls_made=tool_calls_made)
            messages.extend(resp.provider_payload)
            if response_text:
                last_text = response_text
                # 文本若已被 spinner 流式打印过,就不再发 message_delta(避免重复)
                if not text_streamed:
                    self._emit(RunEvent(kind=events.MESSAGE_DELTA, text=response_text,
                                        task_id=task.id))

            # 没有工具调用 = 模型认为这个子任务已经做完
            if not resp.tool_calls:
                steering = apply_steering(cancel, messages)
                if steering:
                    if manager is not None and manager.collaboration:
                        manager.collaboration.remember(steering)
                    if criteria:
                        for instruction in steering:
                            criteria.update(instruction)
                    seen_tool_signatures.clear()
                    task_context += "\n" + "\n".join(steering)
                    continue
                if not response_text.strip():
                    no_progress_rounds += 1
                    truncated = resp.finish_reason in {"max_tokens", "length", "MAX_TOKENS"}
                    if not truncated and no_progress_rounds == 1 and (auto_execute or model_rounds < max_steps):
                        messages.append({
                            "role": "user",
                            "content": (
                                "上一轮没有返回正文，也没有调用工具，任务尚未完成。"
                                "请直接回答当前任务，或调用必要的工具；不要只输出推理内容。"
                            ),
                        })
                        continue
                    output_types = [
                        item.get("type", "unknown")
                        for item in (resp.provider_payload or [])
                        if isinstance(item, dict)
                    ]
                    return TaskOutcome(
                        status=FAILED,
                        error=(
                            "模型输出被 max_tokens 截断，正文/工具调用尚未开始写入"
                            if truncated else
                            "模型未返回正文或工具调用，任务未完成"
                            f" (status={resp.finish_reason or 'unknown'}, "
                            f"output_types={output_types})"
                        ),
                        tool_calls_made=tool_calls_made,
                        model_rounds=model_rounds,
                    )
                # 模型输出新的完成文本，说明本轮有进展；只有首次空转才给一次纠正机会。
                no_progress_rounds = 0
                # 完成措辞不是执行证据；元工具(todo/skill)也不能证明操作已完成。
                if successful_tool_calls == 0 and _looks_like_action_task(task.content):
                    if corrected_no_tool or model_rounds >= max_steps:
                        return TaskOutcome(
                            status=FAILED,
                            error="任务需要实际操作，但没有成功的工具执行证据",
                            text=last_text.strip(),
                            tool_calls_made=tool_calls_made,
                            model_rounds=model_rounds,
                        )
                    corrected_no_tool = True
                    messages.append({
                        "role": "user",
                        "content": (
                            "你尚未成功执行任何相关工具，不能仅凭完成措辞标记任务完成。"
                            "请通过结构化工具接口核实或执行当前任务；"
                            "更新任务清单、加载 Skill 或询问用户均不能作为实际操作证据。"
                        ),
                    })
                    continue
                # 否则认为任务确实完成了
                return TaskOutcome(
                    status=COMPLETED,
                    evidence=last_text.strip(),
                    text=last_text.strip(),
                    tool_calls_made=tool_calls_made,
                    model_rounds=model_rounds,
                )

            no_progress_rounds = 0
            tool_results: list[ToolResult] = []
            denied_any = False
            # 记录本轮已产出结果的 tool_call id;取消/早返回时据此给剩余的补合成结果,
            # 保证 assistant 里每个 tool_use 都有配对 tool_result(否则下一轮 provider 报错)。
            resulted_ids: set[str] = set()
            batch = ToolCallBatch(
                self._tools, resp.tool_calls, cancel=cancel, seen=seen_tool_signatures,
                on_start=lambda call: self._emit(RunEvent(
                    kind=events.TOOL_REQUESTED, task_id=task.id,
                    tool_name=call.name, tool_input=call.arguments, tool_call_id=call.id,
                )),
            )
            visited_ids: set[str] = set()

            def _flush_pending_tool_results(reason: str | None = None) -> None:
                """保留已并发完成的结果，仅给未执行调用补占位结果。"""
                nonlocal tool_calls_made
                pending = []
                for c in resp.tool_calls:
                    if c.id in resulted_ids:
                        continue
                    actual = batch.pending_result(c)
                    if actual is not None:
                        actual.output = batch.limit_output(c, actual.output, actual.is_error)
                        if c.id not in visited_ids:
                            tool_calls_made += 1
                        self._emit(RunEvent(kind=events.TOOL_COMPLETED, task_id=task.id,
                                            tool_name=c.name, tool_input=c.arguments,
                                            tool_output=actual.output, tool_error=actual.is_error,
                                            tool_call_id=c.id))
                    elif c.id in batch.announced and (reason or (cancel and cancel.cancelled)):
                        self._emit(RunEvent(
                            kind="tool_cancelled", task_id=task.id, tool_name=c.name, tool_call_id=c.id,
                            reason=reason or cancel.reason or "operation_cancelled",
                        ))
                    pending.append(actual or ToolResult(tool_call_id=c.id,
                                                        output=INTERRUPTED_TOOL_RESULT, is_error=False))
                    resulted_ids.add(c.id)
                if pending or tool_results:
                    combined = tool_results + pending
                    messages.extend(self._llm.format_tool_results(combined))
                    if channel := getattr(self._tools, "channel", None):
                        channel.acknowledge(combined)
                    manager = delegated_manager(self._tools)
                    if manager is not None:
                        # 合成占位结果与已绑定输出不相等,不会被误确认。
                        manager.acknowledge_tool_results(combined)
                    tool_results.clear()  # 已随 pending 一起入历史,避免下方重复 extend

            try:
                guard = self._run_tool_calls(
                    task,
                    resp.tool_calls,
                    messages=messages,
                    batch=batch,
                    tool_results=tool_results,
                    resulted_ids=resulted_ids,
                    visited_ids=visited_ids,
                    seen_tool_signatures=seen_tool_signatures,
                    last_outputs=last_outputs,
                    counters=_RunCounters(
                        tool_calls_made=tool_calls_made,
                        successful_tool_calls=successful_tool_calls,
                        repeated_requests=repeated_requests,
                    ),
                    cancel=cancel,
                    auto_execute=auto_execute,
                    last_text=last_text,
                    model_rounds=model_rounds,
                    flush=_flush_pending_tool_results,
                    on_auto_execute=on_auto_execute,
                )
            except BaseException as exc:
                # Cancelled / KeyboardInterrupt / 任何其他异常:
                # 必须给本轮所有未执行的工具补合成 tool_result,保证 tool_use/tool_result
                # 配对完整。否则 messages 里留下悬空 tool_use,下一轮 API 调用会因
                # TOOL_USE_RESULT_MISMATCH 报错,且每轮都会持续失败(内存损坏即成立,
                # 无需持久化)。原先只捕获 Cancelled,双击 Ctrl-C(KeyboardInterrupt)
                # 或工具/回调的意外异常会直接逃逸,导致高频复现。
                reason = None
                if isinstance(exc, Cancelled):
                    reason = exc.reason or "operation_cancelled"
                elif isinstance(exc, KeyboardInterrupt):
                    reason = "keyboard_interrupt"
                _flush_pending_tool_results(reason)
                raise

            tool_calls_made = guard.counters.tool_calls_made
            successful_tool_calls = guard.counters.successful_tool_calls
            repeated_requests = guard.counters.repeated_requests
            auto_execute = guard.auto_execute
            denied_any = denied_any or guard.denied_any
            if guard.outcome is not None:
                return guard.outcome

            if tool_results:
                messages.extend(self._llm.format_tool_results(tool_results))
                if channel := getattr(self._tools, "channel", None):
                    channel.acknowledge(tool_results)
                manager = delegated_manager(self._tools)
                if manager is not None:
                    manager.acknowledge_tool_results(tool_results)
                error_rounds = error_rounds + 1 if all(r.is_error for r in tool_results) else 0
                if auto_execute and error_rounds >= 3:
                    return TaskOutcome(FAILED, error="连续三轮工具失败且无执行进展，停止自动重试",
                                       text=last_text, model_rounds=model_rounds,
                                       tool_calls_made=tool_calls_made)

            # tool_result 刚入历史后再次预检，尽早压缩下一轮要发送的上下文。
            if self._ctx is not None:
                try:
                    warm_prefix = getattr(self._llm, "has_warm_prefix", None)
                    self._ctx.compact_before_model_call(
                        messages, system=system, tools=tools,
                        on_progress=on_progress,
                        cancel=cancel,
                        preserve_cached_prefix=bool(warm_prefix and warm_prefix(messages, system=system, tools=tools)),
                        on_summary_usage=lambda usage: _add_usage(usage_acc, usage),
                    )
                except (Cancelled, ContextBudgetExceeded):
                    raise
                except Exception:
                    pass  # 压缩失败不能中断任务主路径

            # 审批被拒:本任务阻塞,等用户介入,不继续往下试
            if denied_any:
                return TaskOutcome(
                    status=BLOCKED,
                    error="用户拒绝了所需工具的执行", block_reason="approval_denied",
                    evidence=last_text.strip(),
                    text=last_text.strip(),
                    tool_calls_made=tool_calls_made,
                    model_rounds=model_rounds,
                )

        # 步数耗尽仍未收口:标记失败,让 Replanner 决定是否追加任务继续
        return TaskOutcome(
            status=FAILED,
            error=f"任务在 {max_steps} 步内未完成",
            evidence=last_text.strip(),
            text=last_text.strip(),
            tool_calls_made=tool_calls_made,
            model_rounds=model_rounds,
        )
