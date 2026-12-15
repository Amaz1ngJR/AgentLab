"""ContextBudget —— 按模型上下文窗口计算各部分的 token 预算与压缩阈值。

职责(technical_architecture.md §7.3.2):
  Runtime 在每次模型调用前需要知道"还能塞多少 token"。这里:
    1. 解析当前模型 profile 的上下文窗口(model_context_limit);
    2. 扣掉为输出预留的空间(reserved_output)与 system+tools 固定预算;
    3. 把剩余预算切给 memory / summary / recent / evidence 各项;
    4. 在扣除输出预留后的输入预算上计算警告和压缩阈值。

为什么自己估 token 而不调 tokenizer:
  AgentLab 要保持"全离线可测、零额外依赖"。各 provider 的 tokenizer 不一,
  也不能为了估算去打网络。这里用一个对中英文都偏保守(略高估)的字符启发式,
  宁可早一点触发压缩,也不要因低估而撞真实窗口上限。真实用量以 API 回传的
  usage 为准(见 ModelResponse.usage),估算只用于"该不该压缩"的本地决策。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from app.models.context_window import DEFAULT_CONTEXT_LIMIT, ContextWindow, positive_int

# 阈值基于扣除输出预留后的输入预算，另留 2% 给估算误差与协议开销。
INPUT_SAFETY_RATIO = 0.98
WARN_RATIO = 0.80
COMPACT_RATIO = 0.92
MAX_RECENT_MESSAGES_TOKENS = 32_768

@dataclass(frozen=True)
class RequestBudgetDecision:
    """单笔请求的预算结论。

    status: ok / blocked / exhausted
    phase:  blocked 时区分 before_send / no_side_effect
    """
    status: str
    estimated: int = 0
    phase: str = ""

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"

    @property
    def exhausted(self) -> bool:
        return self.status == "exhausted"


def ensure_request_budget(
    estimated: int,
    *,
    requests_sent: bool,
    side_effects: bool,
    budget: int,
) -> RequestBudgetDecision:
    """Check a request against the model input budget."""
    if estimated <= budget:
        return RequestBudgetDecision("ok", estimated)
    if side_effects:
        return RequestBudgetDecision("exhausted", estimated)
    phase = "no_side_effect" if requests_sent else "before_send"
    return RequestBudgetDecision("blocked", estimated, phase)



# ── token 估算 ────────────────────────────────────────────────────────────────

def estimate_tokens(text: str) -> int:
    """估算一段文本的 token 数(偏保守 / 略高估)。

    启发式:CJK 字符按约 1.0 token/字(中文一个字常占 1~2 token,这里取下界
    再用 ASCII 部分的高估来补),其余字符按约 0.30 token/char(英文经验值
    ~0.25,这里上调到 0.30 多留余量)。空串返回 0。

    高估是有意的:估算只用于"要不要压缩"的本地决策,早压缩比晚压缩(撞窗口)安全。
    """
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        # 常见 CJK 区段:中日韩统一表意文字 + 扩展A + 假名 + 全角标点
        o = ord(ch)
        if (0x3000 <= o <= 0x9FFF) or (0xF900 <= o <= 0xFAFF) or (0xFF00 <= o <= 0xFFEF):
            cjk += 1
        else:
            other += 1
    return int(cjk * 1.0 + other * 0.30) + (1 if (cjk or other) else 0)


def estimate_message_tokens(message: dict[str, Any]) -> int:
    """估算完整消息对象的 token 数，覆盖 Responses 顶层 input item。

    Responses API 的 function_call/function_call_output 把 arguments/output 放在
    顶层，不能只统计 ``content``，否则长工具历史会被严重低估。
    """
    try:
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        body = str(message)
    blocks = message.get("output") if message.get("type") == "function_call_output" else message.get("content")
    image_tokens = 0
    if isinstance(blocks, list):
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "image":
                metadata = block.get("metadata") or {}
                width, height = metadata.get("width"), metadata.get("height")
                image_tokens += (min(8192, 85 + 170 * ((width + 511) // 512) * ((height + 511) // 512))
                                 if isinstance(width, int) and width > 0 and isinstance(height, int) and height > 0
                                 else 2048)
    return estimate_tokens(body) + image_tokens + 4


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


def estimate_active_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate replay cost when no matching provider usage is available."""
    total = 0
    for item in messages:
        encrypted = item.get("encrypted_content")
        if item.get("type") in {"reasoning", "compaction"} and isinstance(encrypted, str):
            if item["type"] == "compaction":
                # Cold replay of native summaries costs roughly one input token
                # per four encoded characters in observed OAuth requests.
                total += (len(encrypted) + 3) // 4
            else:
                # Codex estimates decoded reasoning bytes minus envelope overhead.
                decoded = max(0, len(encrypted) * 3 // 4 - 650)
                total += (decoded + 3) // 4
            item = {key: value for key, value in item.items() if key != "encrypted_content"}
        total += estimate_message_tokens(item)
    return total


@dataclass
class ContextBudget:
    """当前模型窗口下的各部分 token 预算。

    由 from_model 工厂按窗口大小派生。各 *_budget 是"建议上限",上层(Builder /
    Compressor)据此裁剪;真正的硬约束只有 model_context_limit 这一根线。
    """
    model_context_limit: int
    reserved_output_tokens: int
    system_and_tools_budget: int
    memory_budget: int
    summary_budget: int
    recent_messages_budget: int
    evidence_budget: int
    context_limit_source: str = "default"
    auto_compact_token_limit: int | None = None

    @property
    def input_budget(self) -> int:
        """留给"输入"(system+历史+摘要+证据)的总预算 = 窗口 - 预留输出。"""
        return max(0, self.model_context_limit - self.reserved_output_tokens)

    @property
    def warn_threshold(self) -> int:
        """预计输入超过这个值就该发 context_budget_warning。"""
        window_warning = int(self.input_budget * WARN_RATIO)
        if self.compact_threshold < self.window_compact_threshold:
            return min(window_warning, self.compact_threshold * 9 // 10)
        return window_warning

    @property
    def compact_threshold(self) -> int:
        """预计输入超过这个值就必须在下次模型调用前压缩旧历史。"""
        return min(self.window_compact_threshold, self.auto_compact_token_limit or self.window_compact_threshold)

    @property
    def window_compact_threshold(self) -> int:
        return int(self.input_budget * COMPACT_RATIO)

    @property
    def safe_input_limit(self) -> int:
        """请求前的硬上限，含估算安全余量。"""
        return int(self.input_budget * INPUT_SAFETY_RATIO)

    def status_for(self, estimated_input_tokens: int) -> str:
        """根据预计输入 token 给出预算状态:ok / warn / compact。"""
        if estimated_input_tokens >= self.compact_threshold:
            return "compact"
        if estimated_input_tokens >= self.warn_threshold:
            return "warn"
        return "ok"

    @classmethod
    def from_llm(cls, llm) -> "ContextBudget":
        """从运行时模型能力构造预算，窗口来源由路由器解析。"""
        window = getattr(llm, "context_window", None)
        auto_limit = positive_int(getattr(llm, "auto_compact_token_limit", None))
        if isinstance(window, ContextWindow):
            return cls.from_context_size(window.tokens, source=window.source, auto_compact_token_limit=auto_limit)
        return cls.from_context_size(getattr(llm, "context_size", None), auto_compact_token_limit=auto_limit)

    @classmethod
    def from_context_size(
        cls,
        context_size: Optional[int] = None,
        *,
        reserved_output_tokens: Optional[int] = None,
        source: str | None = None,
        auto_compact_token_limit: int | None = None,
    ) -> "ContextBudget":
        """按已解析的窗口计算预算；默认预留窗口的25%输出空间，最多8192。"""
        declared = positive_int(context_size)
        limit = declared or DEFAULT_CONTEXT_LIMIT
        reserved = (
            reserved_output_tokens
            if reserved_output_tokens is not None
            else min(8_192, max(512, int(limit * 0.25)))
        )
        reserved = min(limit, max(0, reserved))
        usable = max(0, limit - reserved)
        # 各项为建议上限；近期原文额外封顶，避免大窗口保留几十万 token。
        # 完整请求仍统一受 safe_input_limit 约束。
        return cls(
            model_context_limit=limit,
            context_limit_source=source or ("config" if declared else "default"),
            auto_compact_token_limit=auto_compact_token_limit,
            reserved_output_tokens=reserved,
            system_and_tools_budget=int(usable * 0.15),
            memory_budget=int(usable * 0.10),
            summary_budget=int(usable * 0.15),
            recent_messages_budget=min(MAX_RECENT_MESSAGES_TOKENS, int(usable * 0.50)),
            evidence_budget=int(usable * 0.10),
        )
