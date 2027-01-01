"""配置数据结构 —— LLMConfig dataclass。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


def valid_profile_name(name) -> bool:
    return (isinstance(name, str) and 1 <= len(name) <= 128 and name.isascii()
            and not name.startswith(".") and all(c.isalnum() or c in "_.-" for c in name))


@dataclass
class ModelProfile:
    """config/models.yaml 中一条 profile 记录（新格式）。"""
    name: str
    provider: str
    model: str
    base_url: Optional[str] = None
    api_key_env: Optional[str] = None
    auth_token_env: Optional[str] = None
    base_url_env: Optional[str] = None
    capabilities: list[str] = None
    params: dict[str, Any] = None

    def __post_init__(self):
        if self.capabilities is None:
            self.capabilities = []
        if self.params is None:
            self.params = {}


@dataclass(frozen=True)
class TreeBudgetConfig:
    enabled: bool = False
    max_depth: int = 2
    max_agents_total: int = 8
    max_running: int = 4
    max_model_rounds: int = 48
    max_tool_calls: int = 160
    max_total_tokens: int = 120000
    timeout_seconds: float = 900
    reserve_root_rounds: int = 4
    reserve_root_tools: int = 8
    reserve_root_tokens: int = 12000
    strict_tokens: bool = False
    max_per_model: int = 4

    def __post_init__(self):
        import math
        for name, value in vars(self).items():
            if name in {"enabled", "strict_tokens"}:
                valid = type(value) is bool
            elif name == "timeout_seconds":
                valid = type(value) in (float, int) and math.isfinite(value) and value > 0
            else:
                valid = type(value) is int and value > 0
            if not valid:
                raise ValueError(f"tree_budget.{name} 无效")
        if self.max_depth > 2 or self.max_agents_total > 8 or max(self.max_running, self.max_per_model) > 4:
            raise ValueError("tree_budget 超出深度、节点或并发上限")
        if (self.reserve_root_rounds >= self.max_model_rounds or self.reserve_root_tools >= self.max_tool_calls
                or self.reserve_root_tokens >= self.max_total_tokens):
            raise ValueError("tree_budget 根预留必须小于上限")


@dataclass(frozen=True)
class CollaborationConfig:
    enabled: bool = False
    max_questions_per_child: int = 3
    max_decisions_per_run: int = 8
    question_timeout_seconds: float = 60
    progress_interval_seconds: float = 10
    event_wait: bool = False
    durable_messages: bool = False
    peer_messages: bool = False
    shared_findings: bool = False
    dynamic_plan: bool = False
    peer_wait_seconds: float = 15
    max_unread_per_peer: int = 16
    max_plan_patches: int = 8
    nested_agents: bool = False
    role_routing: bool = False
    role_profiles: dict[str, list[str]] = field(default_factory=dict)
    tree_budget: TreeBudgetConfig = field(default_factory=TreeBudgetConfig)

    def __post_init__(self):
        import math
        if isinstance(self.tree_budget, dict):
            try:
                object.__setattr__(self, "tree_budget", TreeBudgetConfig(**self.tree_budget))
            except TypeError as exc:
                raise ValueError("tree_budget 包含未知设置") from exc
        if not isinstance(self.tree_budget, TreeBudgetConfig) or not isinstance(self.role_profiles, dict):
            raise ValueError("tree_budget 和 role_profiles 必须为映射")
        for role, names in self.role_profiles.items():
            if (role not in {"research", "reviewer", "verifier", "executor"} or not isinstance(names, list)
                    or not names or not all(valid_profile_name(n) for n in names) or len(set(names)) != len(names)):
                raise ValueError("role_profiles 角色或候选配置无效")
        for name, value in vars(self).items():
            if name in {"tree_budget", "role_profiles"}:
                continue
            if name in {"enabled", "event_wait", "durable_messages", "peer_messages", "shared_findings", "dynamic_plan",
                        "nested_agents", "role_routing"}:
                if type(value) is not bool:
                    raise ValueError(f"collaboration.{name} 必须是布尔值")
                continue
            types = (int, float) if name.endswith("_seconds") else (int,)
            if type(value) not in types or not math.isfinite(value) or value <= 0:
                raise ValueError(f"collaboration.{name} 必须是有效正数")
        if (self.peer_messages or self.shared_findings or self.dynamic_plan) and not (
                self.enabled and self.event_wait and self.durable_messages):
            raise ValueError("横向协作需要启用 enabled、event_wait 和 durable_messages")
        if self.max_plan_patches > 8:
            raise ValueError("collaboration.max_plan_patches 不能超过 8")
        if self.tree_budget.enabled and not (self.enabled and self.event_wait and self.durable_messages):
            raise ValueError("tree_budget 需要启用协作、事件等待和持久化")
        if (self.nested_agents or self.role_routing) and not self.tree_budget.enabled:
            raise ValueError("nested_agents 和 role_routing 需要启用 tree_budget")
        if self.nested_agents and (not self.dynamic_plan or self.tree_budget.max_depth != 2):
            raise ValueError("nested_agents 需要 dynamic_plan 和 max_depth=2")


@dataclass
class LLMConfig:
    """运行时使用的完整配置，由 load_config() 生成。"""
    provider: str
    model: str
    base_url: Optional[str]
    api_key: Optional[str]
    auth_token: Optional[str]
    temperature: float
    top_p: Optional[float]
    context_size: Optional[int]
    timeout_seconds: float
    stream: bool
    # 单轮输出上限。4096 对开启扩展思考的模型偏小——推理内容会先吃掉整个预算，
    # 导致 stop_reason=max_tokens 时正文/工具调用还没开始写。默认给足余量。
    max_tokens: int = 16384
    enable_thinking: bool = False  # 深度思考模型：是否请求并展示推理过程
    # None = 按 provider 默认（Anthropic 默认开启 prompt caching；OpenAI 的
    # prompt_cache_key 仍是 opt-in）。False 显式关闭。
    prompt_cache_enabled: Optional[bool] = None
    # Anthropic 缓存 TTL：None/"5m" 用默认 5 分钟，"1h" 用于交互式会话的
    # 稳定断点（停顿超过 5 分钟时避免每次全量重写）。
    prompt_cache_ttl: Optional[str] = None
    reasoning_effort: Optional[str] = None  # OpenAI Responses: low/medium/high 等推理强度
    profile_name: Optional[str] = None   # 激活的 profile 名称（如 "cloud_claude"）
    capabilities: list[str] = field(default_factory=list)  # 例 ["chat", "tools", "streaming"]
    chatgpt_account: str = "default"  # Credential reference only, never OAuth tokens.
    chatgpt_websocket: bool = True
    auto_compact_token_limit: int | None = None
    disabled_capabilities: list[str] = field(default_factory=list)
    collaboration: CollaborationConfig = field(default_factory=CollaborationConfig)
    service_tier: Optional[str] = None
