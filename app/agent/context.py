"""ContextManager —— 把 ContextBudget 与 ContextCompressor 黏合到编排路径。

在模型调用前和任务稳定点检查预算。压缩仅替换通过完整输入预算校验的候选历史；
工具调用与结果按关联 ID 保护。无法容纳受保护的用户请求或尾部时，在发送前明确失败。

无 ContextManager 时(默认 / 既有测试):Orchestrator 不调本类,行为完全不变。
"""
from __future__ import annotations

import copy
import time

from typing import Any, Callable, Optional

from app.agent import events
from app.agent.cancel import Cancelled, CancelToken
from app.agent.context_budget import (ContextBudget, estimate_active_messages_tokens, estimate_messages_tokens,
                                      estimate_message_tokens, estimate_tokens)
from app.agent.context_compaction import ContextCompressor, ContextSummary
from app.agent.events import RunEvent
from app.models.context_window import ContextWindow
from app.models.request_audit import emit_request_event, model_request_purpose

# 压缩时至少保留的最近消息条数:保护最后一条用户请求 + 当前任务的近距上下文。
DEFAULT_KEEP_RECENT = 6
class ContextBudgetExceeded(RuntimeError):
    """受保护的上下文无法装入模型，阻止重复发送必然超限的请求。"""


class ContextManager:
    """单个 session 的上下文预算与压缩协调者。"""

    def __init__(
        self,
        budget: ContextBudget,
        compressor: ContextCompressor,
        *,
        keep_recent: int = DEFAULT_KEEP_RECENT,
        auto_compact: bool = True,
        on_event: Optional[Callable[[RunEvent], None]] = None,
    ):
        self.budget = budget
        self._compressor = compressor
        self.keep_recent = keep_recent
        self.auto_compact = auto_compact
        self._emit = on_event or (lambda e: None)
        # 攒下本会话产生的压缩摘要,等 SessionRouter.persist_current flush 到 storage。
        self._pending_records: list[ContextSummary] = []
        # 最近一次有效摘要（内部状态，不提供 CLI 查看命令）。
        self.last_summary: Optional[ContextSummary] = None
        self._warned = False  # 避免同一段历史反复发 warning
        self._failed_compaction: dict | None = None
        self._context_model = None
        self._counted_prefix = None
        self.before_compaction = None

    def bind_context_model(self, llm) -> None:
        if llm is not self._context_model:
            self._failed_compaction = None
            self._counted_prefix = None
            self._warned = False
        self._context_model = llm

    def _compact_oauth(self, llm, messages, *, system, tools, cancel, estimated, force):
        from app.models.append_prefix import INSTRUCTION
        from app.models.chatgpt_compaction import NativeCompactionError

        candidate = [item for item in messages if not item.get(INSTRUCTION)
                     and item.get("type") != "additional_tools"]
        # Do not compress the pending user input before it has been sampled.
        tail = []
        while candidate and candidate[-1].get("role") == "user" and candidate[-1].get("type") in {None, "message"}:
            tail.append(candidate.pop())
        if not any(item.get("role") == "assistant" or item.get("type") in {
            "compaction", "function_call", "function_call_output", "reasoning",
        } for item in candidate):
            return False

        strategy = "responses_native_compaction"
        audit = {
            "strategy": strategy, "mode": "manual" if force else "automatic",
            "token_before": estimated, "token_after": None,
            "safe_input_limit": self.budget.safe_input_limit,
            "applied": False, "outcome": "provider_error",
        }
        self._emit(RunEvent(kind=events.CONTEXT_COMPACTION_STARTED,
                            payload={"token_before": estimated, "strategy": strategy}))
        try:
            with model_request_purpose("context_compaction"):
                output = llm.compact_native_history(
                    candidate, system=system, cancel=cancel,
                )
            replacement = llm.rebuild_request_history(
                [*output, *reversed(tail)], messages, system=system, tools=tools,
            )
            after = self.estimate(replacement, system=system, tools=tools)
            audit.update(token_after_estimated=after, estimation_source="local",
                         opaque_chars=sum(len(item["encrypted_content"]) for item in output
                                          if item.get("type") == "compaction"))
            # Ciphertext length is only a heuristic. Before rejecting a candidate,
            # count the actual replay payload, including tools and pending input.
            count = getattr(llm, "count_compacted_input", None)
            if callable(count) and (after >= estimated or after > self.budget.safe_input_limit):
                measured = count(replacement, system=system, tools=tools, cancel=cancel)
                if type(measured) is int and measured > 0:
                    after = measured
                    audit["estimation_source"] = "responses/input_tokens"
                else:
                    audit["count_unavailable"] = True
            audit["token_after"] = after
            if after > self.budget.safe_input_limit:
                audit["outcome"] = "budget_exceeded"
                raise NativeCompactionError(
                    f"原生压缩后预计输入 {after} token，超过安全预算 {self.budget.safe_input_limit} token"
                )
            if after >= estimated:
                audit["outcome"] = "no_savings"
                raise NativeCompactionError(f"原生压缩未减少预计输入（压缩前 {estimated}，压缩后 {after} token）")
            if cancel is not None:
                cancel.raise_if_cancelled()
        except NativeCompactionError as exc:
            self._remember_failure(estimated, str(exc))
            emit_request_event("context.compaction.finished", audit)
            self._emit(RunEvent(kind=events.CONTEXT_COMPACTION_FAILED, text=str(exc),
                                payload=audit))
            return False

        messages[:] = replacement
        self._counted_prefix = None
        if audit["estimation_source"] == "responses/input_tokens":
            self._counted_prefix = (llm, system, copy.deepcopy(tools), copy.deepcopy(messages), after)
        audit.update(applied=True, outcome="completed")
        emit_request_event("context.compaction.finished", audit)
        self._failed_compaction = None
        self._warned = False
        self.last_summary = None
        self._emit(RunEvent(kind=events.CONTEXT_COMPACTION_COMPLETED, text="已使用 Responses 原生压缩",
                            payload={"token_before": estimated, "token_after": after,
                                     "strategy": strategy}))
        return True

    def _remember_failure(self, estimated: int, reason: str) -> None:
        self._failed_compaction = {
            "input_tokens": estimated, "retry_at": time.monotonic() + 300,
            "reason": reason,
            "budget": (self.budget.model_context_limit, self.budget.safe_input_limit, id(self._compressor)),
        }

    def retry_status(self, estimated: int) -> dict:
        failure = self._failed_compaction
        if not failure or failure["budget"] != (
                self.budget.model_context_limit, self.budget.safe_input_limit, id(self._compressor)):
            return {}
        growth = max(1024, int(min(self.budget.input_budget, self.budget.compact_threshold) * 0.05))
        remaining = max(0, failure["retry_at"] - time.monotonic())
        changed = abs(estimated - failure["input_tokens"]) >= growth
        escalated_to_window_pressure = (
            failure["input_tokens"] < self.budget.window_compact_threshold <= estimated
        )
        # At the hard limit the blocked request cannot generate new tool results.
        model = self._context_model or getattr(self._compressor, "_llm", None)
        needs_change = (getattr(model, "provider", None) != "openai_chatgpt"
                        and estimated <= self.budget.safe_input_limit and not changed)
        return {"reason": failure["reason"], "remaining_seconds": remaining,
                "required_change_tokens": growth, "input_changed": changed,
                "needs_change": needs_change,
                "blocked": (remaining > 0 or needs_change) and not escalated_to_window_pressure}

    # ── 查询 ──────────────────────────────────────────────────────────────────

    def estimate(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str = "",
        tools: Optional[list[dict[str, Any]]] = None,
    ) -> int:
        """Use a measured prefix when available and estimate subsequent items."""
        model = self._context_model or getattr(self._compressor, "_llm", None)
        if self.budget.context_limit_source != "config" and getattr(model, "provider", None) == "openai_chatgpt":
            # The router caches successful and failed metadata lookups separately.
            window = getattr(model, "context_window", None)
            if isinstance(window, ContextWindow) and (
                window.tokens != self.budget.model_context_limit or window.source != self.budget.context_limit_source
            ):
                self.budget = ContextBudget.from_llm(model)
                self._failed_compaction = None
                self._warned = False
        measured = getattr(model, "active_context_tokens", None)
        if callable(measured):
            total = measured(messages, system=system, tools=tools)
            if isinstance(total, int):
                return total
        if self._counted_prefix is not None:
            owner, prompt, definitions, prefix, count = self._counted_prefix
            if (owner is model and system == prompt and tools == definitions
                    and messages[:len(prefix)] == prefix):
                return count + estimate_active_messages_tokens(messages[len(prefix):])
        if getattr(model, "provider", None) == "openai_chatgpt":
            from app.models.append_prefix import INSTRUCTION, prepare_history

            # Managed histories already carry instructions and tool schemas.
            # Project pending updates on a copy so each definition counts once.
            if any(item.get(INSTRUCTION) for item in messages):
                messages = list(messages)
                prepare_history(messages, tools, system)
                fixed = 0
            else:
                fixed = self._fixed_request_tokens(system, tools)
            return fixed + estimate_active_messages_tokens(messages)
        return self._fixed_request_tokens(system, tools) + estimate_messages_tokens(messages)

    @staticmethod
    def _fixed_request_tokens(system, tools):
        import json
        tool_text = json.dumps(tools, ensure_ascii=False) if tools else ""
        return estimate_tokens(system) + estimate_tokens(tool_text)

    def report(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str = "",
        tools: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """给 /context 看的预算 + recent window + summary 状态快照。"""
        from app.agent.context_budget import estimate_tokens
        import json
        model = self._context_model or getattr(self._compressor, "_llm", None)
        message_tokens = (estimate_active_messages_tokens(messages)
                          if getattr(model, "provider", None) == "openai_chatgpt"
                          else estimate_messages_tokens(messages))
        system_tokens = estimate_tokens(system)
        tool_tokens = estimate_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0
        est = self.estimate(messages, system=system, tools=tools)
        b = self.budget
        return {
            "model_context_limit": b.model_context_limit,
            "context_limit_source": b.context_limit_source,
            "reserved_output_tokens": b.reserved_output_tokens,
            "safe_input_limit": b.safe_input_limit,
            "input_budget": b.input_budget,
            "estimated_input_tokens": est,
            "message_tokens": message_tokens,
            "system_tokens": system_tokens,
            "tool_schema_tokens": tool_tokens,
            "warn_threshold": b.warn_threshold,
            "compact_threshold": b.compact_threshold,
            "status": b.status_for(est),
            "usage_ratio": (est / b.model_context_limit) if b.model_context_limit else 0.0,
            "messages": len(messages),
            "keep_recent": self.keep_recent,
            "recent_messages_budget": b.recent_messages_budget,
            "auto_compact": self.auto_compact,
            "summaries": len(self._pending_records),
            "has_summary": self.last_summary is not None,
            "compaction_retry": self.retry_status(est),
        }

    def compact_before_model_call(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str = "",
        tools: Optional[list[dict[str, Any]]] = None,
        on_progress=None,
        cancel: CancelToken | None = None,
        preserve_cached_prefix: bool = False,
        on_summary_usage=None,
    ) -> bool:
        """在任何模型请求前压缩超限历史，返回是否发生压缩。"""
        if cancel is not None:
            cancel.raise_if_cancelled()
        estimate = self.estimate(messages, system=system, tools=tools)
        if self.budget.status_for(estimate) != "compact":
            return False
        defer_until = (self.budget.compact_threshold + self.budget.safe_input_limit) // 2
        if self.budget.compact_threshold < self.budget.window_compact_threshold:
            threshold = self.budget.compact_threshold
            defer_until = min(defer_until, threshold + min(8_000, threshold // 8))
        if preserve_cached_prefix and estimate < defer_until:
            return False
        try:
            compacted = self.maybe_compact(
                messages, system=system, tools=tools,
                on_progress=on_progress, cancel=cancel, on_summary_usage=on_summary_usage,
            )
        except Cancelled:
            raise
        except Exception:
            # 即使摘要过程异常，也必须检查即将发送的原始请求。
            self.ensure_fits(messages, system=system, tools=tools)
            raise
        self.ensure_fits(messages, system=system, tools=tools)
        return compacted

    def ensure_fits(
        self, messages: list[dict[str, Any]], *, system: str = "",
        tools: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        estimated = self.estimate(messages, system=system, tools=tools)
        if estimated > self.budget.safe_input_limit:
            retry = self.retry_status(estimated)
            if retry.get("blocked"):
                raise ContextBudgetExceeded(
                    f"上次上下文压缩失败：{retry['reason']}。当前预计输入 {estimated} token，"
                    f"已超过安全预算 {self.budget.safe_input_limit} token；已阻止重复压缩和超限请求。"
                    "请手动 /context compact 重试，或缩短上下文、切换模型后继续。"
                )
            raise ContextBudgetExceeded(
                f"上下文无法安全压缩：预计输入 {estimated} token，安全预算 "
                f"{self.budget.safe_input_limit} token。请缩短请求、工具定义或切换更大窗口模型。"
            )

    # ── 压缩 ──────────────────────────────────────────────────────────────────

    def maybe_compact(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str = "",
        source_run_ids: Optional[list[str]] = None,
        force: bool = False,
        tools: Optional[list[dict[str, Any]]] = None,
        on_progress=None,
        cancel: CancelToken | None = None,
        on_summary_usage=None,
    ) -> bool:
        """在稳定点检查预算并按需压缩。返回是否发生了压缩。

        force=True 时无视阈值与 auto_compact 直接尝试压缩(供 /context compact)。
        """
        if cancel is not None:
            cancel.raise_if_cancelled()
        est = self.estimate(messages, system=system, tools=tools)
        status = self.budget.status_for(est)
        early = not force and status == "compact" and est < self.budget.window_compact_threshold
        if status == "ok":
            self._failed_compaction = None

        if not force:
            if not self.auto_compact:
                return False
            if status == "warn" and not self._warned:
                self._warned = True
                self._emit(RunEvent(
                    kind=events.CONTEXT_BUDGET_WARNING,
                    text="上下文接近窗口上限,下个稳定点将压缩旧历史",
                    payload=self.report(messages, system=system, tools=tools),
                ))
                return False
            if status != "compact" or self.retry_status(est).get("blocked"):
                return False

        if self.before_compaction:
            self.before_compaction(messages)
        model = self._context_model or getattr(self._compressor, "_llm", None)
        capability = getattr(model, "capability", None)
        if (getattr(model, "provider", None) == "openai_chatgpt"
                and (not callable(capability) or capability("native_compaction").supported is not False)):
            applied = self._compact_oauth(model, messages, system=system, tools=tools, cancel=cancel,
                                          estimated=est, force=force)
            if applied or not callable(capability) or capability("native_compaction").supported is not False:
                return applied
            # Both endpoints were explicitly rejected during this attempt.
            self._failed_compaction = None

        compaction_started = time.monotonic()
        self._emit(RunEvent(kind=events.CONTEXT_COMPACTION_STARTED, payload={"token_before": est}))

        def emit_progress(progress):
            self._emit(RunEvent(kind=events.CONTEXT_COMPACTION_PROGRESS, payload={
                **progress, "elapsed_seconds": time.monotonic() - compaction_started,
            }))

        # 手动 compact 的语义是“尽可能压缩旧历史”。不能继续传 recent_budget，
        # 否则当整段历史本身低于 recent_messages_budget 时，选段算法会把全部消息
        # 都判为 recent tail，split=0，最终错误报告“无可安全压缩的前缀”。
        if early:
            recent_budgets = [min(self.budget.recent_messages_budget, self.budget.compact_threshold // 4), None]
        else:
            recent_budgets = [None] if force else [self.budget.recent_messages_budget, None]
        fixed_tokens = self._fixed_request_tokens(system, tools)
        target_limit = self.budget.compact_threshold * 3 // 4 if early else self.budget.safe_input_limit
        target = max(0, target_limit - fixed_tokens)
        summary_cap = getattr(self._compressor, "MAX_SUMMARY_OUTPUT_TOKENS", 4096)
        summary_budget = max(256, min(summary_cap, self.budget.summary_budget))
        summary_input = self.budget.safe_input_limit - self._compressor.summary_system_tokens - summary_budget - 64
        if summary_input < 256:
            self._remember_failure(est, "模型窗口不足以容纳摘要指令和输出预留")
            self._emit(RunEvent(kind=events.CONTEXT_COMPACTION_FAILED,
                                text="模型窗口不足以容纳摘要指令和输出预留"))
            return False
        deadline = compaction_started + self._compressor.timeout_for(messages, summary_input)
        policies = {}
        if early:
            policies["min_savings"] = min(12_000, self.budget.compact_threshold // 4)
        # 先尝试常规尾部预算；若仍超限，缩减到条数下限，始终对候选执行原子校验。
        for recent_budget in recent_budgets:
            try:
                with model_request_purpose("context_compaction"):
                    result = self._compressor.compact(
                        messages, keep_recent=self.keep_recent,
                        recent_budget=recent_budget,
                        summary_budget=summary_budget, input_token_budget=summary_input,
                        current_system=system, current_tools=tools,
                        target_message_tokens=target,
                        source_run_ids=source_run_ids, on_progress=on_progress, cancel=cancel,
                        deadline=deadline,
                        **policies,
                        on_compaction_progress=emit_progress,
                    )
            finally:
                if on_summary_usage is not None:
                    on_summary_usage(self._compressor.last_usage)
            if result.compacted or result.code != "budget_exceeded":
                break

        applied = result.compacted and result.summary is not None
        after = self.estimate(messages, system=system, tools=tools) if applied else est
        emit_request_event("context.compaction.finished", {
            "mode": "manual" if force else "automatic",
            "applied": applied,
            "outcome": result.code or ("completed" if applied else "unavailable"),
            "budget_seconds": round(deadline - compaction_started, 3),
            "elapsed_ms": round((time.monotonic() - compaction_started) * 1000),
            "token_before": est,
            "token_after": after,
        })
        if not applied:
            self._remember_failure(est, result.reason or "压缩未发生")
            self._emit(RunEvent(
                kind=events.CONTEXT_COMPACTION_FAILED,
                text=(result.reason or "压缩未发生") + "；超出安全预算时冷却5分钟后可自动重试，/context compact 可手动重试",
            ))
            return False

        if result.reason.startswith("local_fallback:"):
            self._emit(RunEvent(
                kind=events.CONTEXT_COMPACTION_FAILED,
                text=f"摘要模型不可用，已使用本地兜底压缩 ({result.reason.split(':', 1)[1]})",
            ))

        self._failed_compaction = None
        self._pending_records.append(result.summary)
        self.last_summary = result.summary
        self._warned = False  # 压缩后重置,下一轮增长可再次预警
        message_tokens = estimate_messages_tokens(messages)
        summary_message = next((m for m in messages if m.get("_agentlab_summary")), messages[0] if messages else None)
        summary_tokens = estimate_message_tokens(summary_message) if summary_message else 0
        self._emit(RunEvent(
            kind=events.CONTEXT_COMPACTION_COMPLETED,
            text="已压缩旧历史",
            payload={
                "token_before": est,
                "token_after": after,
                "summarized_before": result.summary.token_count_before,
                "summary_tokens": summary_tokens,
                "protected_tokens": result.summary.token_count_after - summary_tokens,
                "recent_tokens": message_tokens - result.summary.token_count_after,
                "fixed_tokens": after - message_tokens,
                "source_message_range": list(result.summary.source_message_range),
                "summary": result.summary.summary,
            },
        ))
        return True

    # ── 审计记录 flush ─────────────────────────────────────────────────────────

    def drain_records(self) -> list[ContextSummary]:
        """取走并清空待持久化的压缩摘要(由 SessionRouter.persist_current 调用)。"""
        out = self._pending_records
        self._pending_records = []
        return out

    def persist_records(self, save) -> None:
        while self._pending_records:
            summary = self._pending_records[0]
            save(summary.to_record())
            summary.source_messages = []
            del self._pending_records[0]
