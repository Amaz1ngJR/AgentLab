"""配置数据结构 —— LLMConfig dataclass。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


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
class CollaborationConfig:
    enabled: bool = False
    max_questions_per_child: int = 3
    max_decisions_per_run: int = 8
    question_timeout_seconds: float = 60
    progress_interval_seconds: float = 10
    event_wait: bool = False
    durable_messages: bool = False

    def __post_init__(self):
        import math
        for name, value in vars(self).items():
            if name in {"enabled", "event_wait", "durable_messages"}:
                if type(value) is not bool:
                    raise ValueError(f"collaboration.{name} 必须是布尔值")
                continue
            types = (int, float) if name.endswith("_seconds") else (int,)
            if type(value) not in types or not math.isfinite(value) or value <= 0:
                raise ValueError(f"collaboration.{name} 必须是有效正数")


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
