"""Preserve optional cache accounting; absent is unknown, explicit zero is known."""
from __future__ import annotations


def _field(obj, key):
    """Read a field from a dict, an SDK object, or its extra-fields bag."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    value = getattr(obj, key, None)
    if value is None:
        extra = getattr(obj, "model_extra", None)
        if isinstance(extra, dict):
            value = extra.get(key)
    return value


def _first_int(*values):
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def cache_usage(usage, *, provider: str) -> dict[str, int]:
    if usage is None:
        return {}
    if provider == "anthropic":
        values = {
            key: _field(usage, key)
            for key in ("cache_read_input_tokens", "cache_creation_input_tokens")
        }
    else:
        details = _field(
            usage, "input_tokens_details" if provider == "openai" else "prompt_tokens_details",
        )
        values = {
            "cache_read_input_tokens": _field(details, "cached_tokens"),
            # OpenAI 协议本身不返回缓存写入量；部分网关会以扩展字段暴露，
            # 有则展示，没有则保持未知（不猜测，也不拿未命中量冒充写入量）。
            "cache_creation_input_tokens": _first_int(
                _field(usage, "cache_creation_input_tokens"),
                _field(usage, "cache_write_input_tokens"),
                _field(details, "cache_creation_tokens"),
                _field(details, "cache_write_tokens"),
            ),
        }
    return {
        key: value for key, value in values.items()
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
    }
