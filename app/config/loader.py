"""配置加载器 —— 唯一的配置来源是 .env + config/models.yaml profile。

加载流程：
  1. 加载 .env 到进程环境变量
  2. 通过 --profile / ACTIVE_PROFILE 选择 config/models.yaml 中的 profile
  3. profile 声明 api_key_env / auth_token_env / base_url_env，从环境变量取值
  4. 推理参数从 profile.params 取，可被 LLM_TEMPERATURE 等环境变量覆盖
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, Optional

from dotenv import load_dotenv

from app.config.paths import CONFIG_DIR, PROJECT_ROOT, load_yaml
from app.config.schemas import CollaborationConfig, LLMConfig, ModelProfile

# 临时覆盖 workspace_root() 的根目录(线程/协程局部)。Loop 模式在隔离 worktree 内
# 执行任务时,用 use_workspace_root() 把文件/shell 工具的根目录临时指向 worktree,
# 退出时自动还原。默认 None 表示不覆盖,走 WORKSPACE_ROOT env / 项目根的原有逻辑。
_workspace_override: ContextVar[Optional[Path]] = ContextVar(
    "workspace_override", default=None
)


def workspace_root() -> Path:
    """返回 Agent 文件工具被允许操作的根目录(绝对路径)。

    优先级:
      0. use_workspace_root() 设置的临时覆盖(Loop worktree 隔离)
      1. WORKSPACE_ROOT 环境变量(由 .env 注入或显式 --workspace 参数)
      2. 启动时的当前工作目录(os.getcwd())

    使用场景:
      文件工具(read_file / write_file / list_dir)在执行前调用此函数,
      把用户传入的路径限制在返回的根目录内,越界请求会被拒绝。
    """
    override = _workspace_override.get()
    if override is not None:
        return override
    raw = os.getenv("WORKSPACE_ROOT")
    if raw and raw.strip():
        return Path(raw.strip()).expanduser().resolve()
    # 默认使用启动时的当前工作目录，而非项目根目录
    return Path.cwd().resolve()


@contextmanager
def use_workspace_root(path: str | Path) -> Iterator[Path]:
    """在 with 块内把 workspace_root() 临时指向 path,退出后还原。

    用于 Loop 模式:LoopRunner 进入一轮 worktree 内执行时包一层,文件/shell 工具
    便都落在 worktree 里,主工作区不被未验证改动污染。基于 ContextVar,线程安全、
    可重入(嵌套覆盖退出后恢复上一层),不会污染全局 env。
    """
    resolved = Path(path).expanduser().resolve()
    token = _workspace_override.set(resolved)
    try:
        yield resolved
    finally:
        _workspace_override.reset(token)


def _env(name: str) -> Optional[str]:
    val = os.getenv(name)
    return val.strip() if val and val.strip() else None


def _env_float(name: str) -> Optional[float]:
    raw = _env(name)
    return float(raw) if raw else None


def _env_int(name: str) -> Optional[int]:
    raw = _env(name)
    return int(raw) if raw else None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    return raw.lower() in ("1", "true", "yes", "on") if raw else default


def _env_optional_bool(name: str) -> Optional[bool]:
    """未设置时返回 None，让调用方区分「显式关闭」和「按 provider 默认」。"""
    raw = _env(name)
    if raw is None:
        return None
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _resolve_env_ref(value: str) -> str:
    """解析 YAML 中的 ${ENV_VAR:-default} 语法。"""
    def replace(m: re.Match) -> str:
        var, _, default = m.group(1).partition(":-")
        return os.getenv(var, default)
    return re.sub(r"\$\{([^}]+)\}", replace, value)


def load_profiles() -> dict[str, ModelProfile]:
    """加载 config/models.yaml 中所有 profile。"""
    return _parse_profiles(load_yaml(CONFIG_DIR / "models.yaml"))


def _parse_profiles(raw: dict) -> dict[str, ModelProfile]:
    profiles: dict[str, ModelProfile] = {}
    for name, body in (raw.get("models") or {}).items():
        body = body or {}
        profiles[name] = ModelProfile(
            name=name,
            provider=body.get("provider", "openai_compatible"),
            model=_resolve_env_ref(body.get("model", name)),
            base_url=body.get("base_url"),
            api_key_env=body.get("api_key_env"),
            auth_token_env=body.get("auth_token_env"),
            base_url_env=body.get("base_url_env"),
            capabilities=list(body.get("capabilities") or []),
            params=dict(body.get("params") or {}),
        )
    return profiles


def check_model_egress(cfg: LLMConfig) -> None:
    """Validate model destinations before client creation and model switching."""
    from urllib.parse import urlsplit

    allowed = os.getenv("AGENTLAB_ALLOWED_MODEL_PROFILES")
    if allowed is not None and cfg.profile_name not in {p.strip() for p in allowed.split(",") if p.strip()}:
        raise PermissionError("当前模型外发策略不允许此 profile，已保留原会话。")
    local_only = os.getenv("AGENTLAB_LOCAL_ONLY", "").strip().lower()
    if local_only not in {"", "0", "false", "no", "off"}:
        target = urlsplit(cfg.base_url or "")
        if (cfg.provider == "openai_chatgpt" or target.scheme not in {"http", "https"}
                or target.hostname not in {"localhost", "127.0.0.1", "::1"}
                or target.username is not None or "\\" in target.netloc):
            raise PermissionError("当前模型外发策略仅允许本机回环地址，已保留原会话。")


def _parse_collaboration(settings: object) -> CollaborationConfig:
    if isinstance(settings, bool):
        return CollaborationConfig(
            enabled=settings, event_wait=settings, durable_messages=settings,
            peer_messages=settings, shared_findings=settings, dynamic_plan=settings,
        )
    if not isinstance(settings, dict):
        raise ValueError("collaboration 必须是布尔值或映射")
    try:
        return CollaborationConfig(**settings)
    except TypeError as exc:
        raise ValueError("collaboration 包含未知设置") from exc


def review_enabled(*, write: bool = False) -> bool:
    """单独读取运行开关，关闭写入无需重建模型客户端。"""
    options = load_yaml(CONFIG_DIR / "models.yaml").get("review", {})
    return (isinstance(options, dict) and options.get("enabled") is True
            and (not write or options.get("allow_fix") is True))


def load_config(profile_name: Optional[str] = None) -> LLMConfig:
    """合并 .env + profile，返回 LLMConfig。

    profile_name: 来自 --profile CLI 参数或 ACTIVE_PROFILE 环境变量。
    必须能解析出一个 profile，否则报错让用户显式选择。
    """
    load_dotenv(PROJECT_ROOT / ".env", override=False)

    active_profile = profile_name or _env("ACTIVE_PROFILE")
    if not active_profile:
        raise RuntimeError(
            "未指定 model profile。请在 .env 设置 ACTIVE_PROFILE=xxx，"
            "或用 --profile xxx 启动。可选 profile 见 config/models.yaml。"
        )

    raw = load_yaml(CONFIG_DIR / "models.yaml")
    profiles = _parse_profiles(raw)
    profile = profiles.get(active_profile)
    if profile is None:
        raise RuntimeError(
            f"未找到 profile '{active_profile}'。可选: {sorted(profiles)}"
        )

    # 凭据：profile 声明用哪个环境变量名，从进程 env 读值
    base_url = (
        os.getenv(profile.base_url_env) if profile.base_url_env else None
    ) or profile.base_url
    api_key = os.getenv(profile.api_key_env) if profile.api_key_env else None
    auth_token = os.getenv(profile.auth_token_env) if profile.auth_token_env else None

    # 推理参数：profile.params 默认值，环境变量可覆盖
    params = profile.params
    temperature = _env_float("LLM_TEMPERATURE") or params.get("temperature", 0.2)
    top_p = _env_float("LLM_TOP_P") or params.get("top_p")
    context_size = _env_int("LLM_CONTEXT_SIZE") or params.get("context_size")

    # 单轮输出上限：profile.params.max_tokens 默认值，LLM_MAX_TOKENS 可覆盖。
    # 小于等于 0 或未设置时回落到 16384。开启扩展思考的模型建议 >= 16384，
    # 因为推理内容与正文共用同一份预算（见 Anthropic max_tokens 语义）。
    max_tokens = _env_int("LLM_MAX_TOKENS") or params.get("max_tokens") or 16384

    # 深度思考开关：profile.params.enable_thinking 默认值，LLM_ENABLE_THINKING 可覆盖。
    # 仅 Qwen3 / DeepSeek-R1 等支持 reasoning_content 的模型需要;其他模型留 False。
    env_thinking = _env("LLM_ENABLE_THINKING")
    if env_thinking is not None:
        enable_thinking = env_thinking.lower() in ("1", "true", "yes", "on")
    else:
        enable_thinking = bool(params.get("enable_thinking", False))

    # OpenAI Responses 推理强度。YAML 使用 reasoning_effort，兼容用户熟悉的
    # model_reasoning_effort 名称；环境变量可临时覆盖而无需修改 profile。
    reasoning_effort = (
        _env("LLM_REASONING_EFFORT")
        or params.get("reasoning_effort")
        or params.get("model_reasoning_effort")
    )
    if reasoning_effort is not None:
        reasoning_effort = str(reasoning_effort).strip().lower()
        allowed_efforts = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
        if reasoning_effort not in allowed_efforts:
            raise ValueError(
                "reasoning_effort 必须是 "
                f"{sorted(allowed_efforts)} 之一，当前值: {reasoning_effort!r}"
            )

    auto_compact_limit = None
    service_tier = None
    if profile.provider == "openai_chatgpt":
        service_tier = params.get("service_tier")
        if service_tier is not None:
            service_tier = str(service_tier).strip().lower()
            if service_tier not in {"auto", "default", "fast", "priority"}:
                raise ValueError("service_tier 必须是 auto、default、fast 或 priority")
        value = _env("LLM_AUTO_COMPACT_TOKEN_LIMIT") or params.get("auto_compact_token_limit")
        if value is not None:
            auto_compact_limit = int(value)
            if auto_compact_limit < 0:
                raise ValueError("LLM_AUTO_COMPACT_TOKEN_LIMIT 必须是非负整数")

    prompt_cache_enabled = _env_optional_bool("LLM_PROMPT_CACHE_ENABLED")
    if prompt_cache_enabled is None:
        configured = params.get("prompt_cache_enabled")
        prompt_cache_enabled = configured if isinstance(configured, bool) else None

    prompt_cache_ttl = _env("LLM_PROMPT_CACHE_TTL") or params.get("prompt_cache_ttl")
    if prompt_cache_ttl is not None:
        prompt_cache_ttl = str(prompt_cache_ttl).strip().lower()
        if prompt_cache_ttl not in {"5m", "1h"}:
            raise ValueError("LLM_PROMPT_CACHE_TTL 只能是 '5m' 或 '1h'")

    disabled = params.get("disabled_capabilities", [])
    if not isinstance(disabled, list) or not all(isinstance(name, str) for name in disabled):
        raise ValueError("disabled_capabilities 必须是能力名列表")
    cfg = LLMConfig(
        collaboration=_parse_collaboration(raw.get("collaboration", False)),
        provider=profile.provider,
        model=profile.model,
        base_url=base_url,
        api_key=api_key,
        auth_token=auth_token,
        temperature=temperature,
        top_p=top_p,
        context_size=context_size,
        timeout_seconds=float(_env("LLM_TIMEOUT_SECONDS") or "120"),
        stream=_env_bool("LLM_STREAM", default=False),
        max_tokens=max_tokens,
        enable_thinking=enable_thinking,
        reasoning_effort=reasoning_effort,
        service_tier=service_tier,
        prompt_cache_enabled=prompt_cache_enabled,
        prompt_cache_ttl=prompt_cache_ttl,
        profile_name=active_profile,
        chatgpt_account=_env("CHATGPT_ACCOUNT") or "default",
        chatgpt_websocket=(profile.provider == "openai_chatgpt" and _env_bool(
            "LLM_CHATGPT_WEBSOCKET", default=params.get("chatgpt_websocket", True) is True,
        )),
        capabilities=list(profile.capabilities),
        disabled_capabilities=disabled,
        auto_compact_token_limit=auto_compact_limit,
    )
    check_model_egress(cfg)
    return cfg
