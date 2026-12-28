"""Passive quota observations. Only allowlisted numeric fields enter the audit."""
from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime
import math
import re
import time


def _number(value):
    if type(value) not in (str, float, int):
        return None
    try:
        n = float(value)
    except (ValueError, OverflowError):
        return None
    if math.isfinite(n) and 0 <= n <= 2**53:
        return int(n) if n.is_integer() else n
    return None


def retry_delay(fields):
    """Read explicit stream error fields, in seconds or milliseconds."""
    for key, divisor in (("retry_after_seconds", 1), ("retry_after", 1), ("retry_after_ms", 1000)):
        value = _number(fields.get(key))
        if value is not None and value / divisor <= 366 * 86400:
            return value / divisor
    return None


def _timestamp(value):
    # Leave room for timezone conversion, even with malformed provider dates.
    return value if value and 0 < value < 253402214400 else None


def _reset(value, now):
    if not isinstance(value, str) or len(value) > 80:
        return None
    value = value.strip()
    if re.fullmatch(r"(?:\d+(?:\.\d+)?(?:ms|[dhms]))+", value):
        units = {"d": 86400, "h": 3600, "m": 60, "s": 1, "ms": .001}
        seconds = sum(float(n) * units[u] for n, u in re.findall(r"(\d+(?:\.\d+)?)(ms|[dhms])", value))
        return now + seconds if seconds <= 366 * 86400 else None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return _timestamp(dt.timestamp()) if dt.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def _field(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _codex(limits, windows, credits, now):
    for name in ("primary", "secondary"):
        window = _field(windows, name)
        used = _number(_field(window, "used_percent"))
        if used is None or used > 100:
            continue
        reset = _number(_field(window, "reset_at"))
        limits[name] = dict(observed_at=now, used_percent=used,
                            window_minutes=_number(_field(window, "window_minutes")),
                            reset_at=_timestamp(reset))
    balance = _number(_field(credits, "balance"))
    if str(_field(credits, "unlimited")).lower() == "true":
        limits["credits"] = dict(observed_at=now, unlimited=True)
    elif balance is not None:
        limits["credits"] = dict(observed_at=now, remaining=balance)


def observe_limits(audit, *, headers=None, event=None, error=None):
    """Collect response headers or a Codex stream event without affecting execution."""
    if audit is None:
        return
    try:
        now = time.time()
        limits = {}
        h = {}
        if event is not None:
            # Independently metered products must not overwrite the default window.
            product = _field(event, "metered_limit_name") or _field(event, "limit_name")
            if product not in (None, "codex"):
                return
            _codex(limits, _field(event, "rate_limits"), _field(event, "credits"), now)
        if error is not None:
            headers = getattr(getattr(error, "response", None), "headers", None)
        if headers:
            items = getattr(headers, "raw_items", None) or headers.items
            h = {k.lower(): v for k, v in items() if isinstance(k, str)}
            for name in ("requests", "tokens", "input-tokens", "output-tokens", "project-tokens"):
                def read(field):
                    return h.get(f"x-ratelimit-{field}-{name}", h.get(f"anthropic-ratelimit-{name}-{field}"))
                remaining = _number(read("remaining"))
                if remaining is not None:
                    limits[name] = dict(observed_at=now, remaining=remaining, limit=_number(read("limit")),
                                        reset_at=_reset(read("reset"), now))
            windows = {name: {k: h.get(f"x-codex-{name}-{k.replace('_', '-')}") for k in
                              ("used_percent", "window_minutes", "reset_at")} for name in ("primary", "secondary")}
            _codex(limits, windows, dict(balance=h.get("x-codex-credits-balance"),
                                        unlimited=h.get("x-codex-credits-unlimited")), now)
        if limits:
            audit.setdefault("rate_limits", {}).update(limits)
        if error is not None:
            delay = _number(h.get("retry-after-ms"))
            if delay is not None:
                delay /= 1000
            else:
                delay = _number(h.get("retry-after", getattr(error, "retry_after", None)))
                if delay is None and h.get("retry-after"):
                    delay = parsedate_to_datetime(h["retry-after"]).timestamp() - now
            if delay is not None and 0 <= delay <= 366 * 86400:
                audit["retry_after_seconds"] = delay
    except Exception:
        # Third-party SDK headers and extra fields can be malformed or unavailable.
        return
