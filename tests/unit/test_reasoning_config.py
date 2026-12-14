"""模型推理强度配置加载测试。"""
import pytest

from app.config.loader import load_config


@pytest.fixture(autouse=True)
def ignore_local_dotenv(monkeypatch):
    monkeypatch.setattr("app.config.loader.load_dotenv", lambda *args, **kwargs: None)


def test_llm_gpt_profile_loads_configured_reasoning_effort(monkeypatch):
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
    cfg = load_config("llm_gpt")
    assert cfg.reasoning_effort == "high"


def test_reasoning_effort_environment_override(monkeypatch):
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")
    cfg = load_config("llm_gpt")
    assert cfg.reasoning_effort == "low"


def test_max_reasoning_effort_is_supported(monkeypatch):
    monkeypatch.setenv("LLM_REASONING_EFFORT", "max")
    cfg = load_config("llm_gpt")
    assert cfg.reasoning_effort == "max"


def test_invalid_reasoning_effort_is_rejected(monkeypatch):
    """非法强度值必须报错，而不是静默降级。"""
    monkeypatch.setenv("LLM_REASONING_EFFORT", "maximum")
    with pytest.raises(ValueError, match="reasoning_effort"):
        load_config("llm_gpt")


def test_llm_gpt_profile_declares_context_window(monkeypatch):
    """回归：llm_gpt 必须显式声明足够大的 context_size。

    模型名匹配不到已知前缀时，8192 的兜底窗口会导致频繁压缩旧历史。
    """
    monkeypatch.delenv("LLM_CONTEXT_SIZE", raising=False)
    cfg = load_config("llm_gpt")
    assert cfg.context_size is not None and cfg.context_size > 8192

    from app.agent.context_budget import ContextBudget
    # 声明值优先于按名查表：即使模型名匹配不到任何前缀，也用 profile 的窗口。
    assert ContextBudget.from_context_size(cfg.context_size).model_context_limit > 8192


def test_context_size_env_overrides_profile(monkeypatch):
    """LLM_CONTEXT_SIZE 仍可临时覆盖 profile 声明的窗口。"""
    monkeypatch.setenv("LLM_CONTEXT_SIZE", "12000")
    assert load_config("llm_gpt").context_size == 12000
