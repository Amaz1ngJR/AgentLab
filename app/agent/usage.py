"""Local usage and provider snapshots from finished request attempts."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

TOKEN_LABELS = {
    "input_tokens": "输入",
    "output_tokens": "输出",
    "cached_tokens": "缓存读",
    "cache_creation_input_tokens": "缓存写",
    "reasoning_tokens": "推理",
}


def is_limited(event):
    return event.get("http_status") == 429 or event.get("error_code") in (
        "rate_limit_exceeded", "rate_limit_error", "usage_limit_reached", "insufficient_quota",
        "subscription_sharing_usage_limit_exceeded",
    )


def token_count(event, key):
    value = event.get(key)
    return value if type(value) is int and value >= 0 else None


def input_counts(event):
    """Total input, cache hits and misses. Anthropic reports three disjoint counts."""
    total = token_count(event, "input_tokens")
    cached = token_count(event, "cached_tokens")
    if event.get("provider") == "anthropic":
        written = token_count(event, "cache_creation_input_tokens")
        total = total + cached + written if None not in (total, cached, written) else None
    missed = total - cached if total is not None and cached is not None and cached <= total else None
    return total, cached, missed


def _dimensions(event):
    provider = event.get("provider") or "unknown"
    actual, requested = event.get("actual_model"), event.get("model")
    model = actual or requested or "unknown"
    source = "actual" if actual else "requested" if requested else "unknown"
    purpose = event.get("purpose") or (
        "context_compaction" if event.get("operation") == "native_compaction" else "main"
    )
    attempt = event.get("attempt")
    phase = "unknown"
    if type(attempt) is int and attempt > 0:
        phase = "initial" if attempt == 1 else "retry"
    return provider, model, source, purpose, phase


def _add_detail(groups, key, event):
    if key not in groups:
        provider, model, source, purpose, phase = key
        groups[key] = dict(provider=provider, model=model, model_source=source,
                           purpose=purpose, phase=phase, requests=0,
                           tokens={name: {"total": None, "reported": 0} for name in TOKEN_LABELS})
    group = groups[key]
    group["requests"] += 1
    for name, counter in group["tokens"].items():
        value = token_count(event, name)
        if value is not None:
            counter["total"] = (counter["total"] or 0) + value
            counter["reported"] += 1


@dataclass
class UsageStats:
    requests: int = 0
    retries: int = 0
    failed: int = 0
    limited: int = 0
    compactions: int = 0
    inputs: int = 0
    inputs_reported: int = 0
    outputs: int = 0
    outputs_reported: int = 0
    cache_hits: int = 0
    cache_base: int = 0
    cache_reported: int = 0

    def add(self, event, purpose, phase):
        self.requests += 1
        self.retries += phase == "retry"
        self.compactions += purpose == "context_compaction"
        self.failed += event.get("status") == "failed"
        self.limited += is_limited(event)
        total, cached, missed = input_counts(event)
        output = token_count(event, "output_tokens")
        if total is not None:
            self.inputs += total
            self.inputs_reported += 1
        if output is not None:
            self.outputs += output
            self.outputs_reported += 1
        if missed is not None:
            self.cache_hits += cached
            self.cache_base += total
            self.cache_reported += 1


@dataclass
class UsageReport:
    scope: str
    sessions: int = 0
    total: UsageStats = field(default_factory=UsageStats)
    models: dict = field(default_factory=dict)
    roles: dict = field(default_factory=dict)
    limits: dict = field(default_factory=dict)
    throttles: dict = field(default_factory=dict)
    details: list = field(default_factory=list)


def usage_report(storage, period, *, thread_id=None, workspace=None, all_workspaces=False, now=None):
    """Bound a query to a session or workspace unless global scope was explicit."""
    now = now or datetime.now()
    since = None
    if period == "session":
        if not thread_id:
            return UsageReport("当前会话")
        scope = "当前会话"
        workspace = None
    else:
        if all_workspaces:
            scope, workspace, thread_id = "全部工作区", None, None
        elif workspace:
            scope, thread_id = "当前工作区", None
        elif thread_id:
            scope, workspace = "当前会话", None
        else:
            return UsageReport("当前工作区")
        if period in ("today", "week"):
            day = now.date() - timedelta(days=now.weekday() if period == "week" else 0)
            # Resolve midnight locally so a DST change doesn't shift Monday's cutoff.
            since = datetime.combine(day, datetime.min.time()).astimezone(timezone.utc)
        elif period == "limits":
            since = now.astimezone(timezone.utc) - timedelta(days=7)
        elif period != "all":
            raise ValueError(period)
    report = UsageReport(scope)
    sessions, details = set(), {}
    models, roles = defaultdict(UsageStats), defaultdict(UsageStats)
    for sid, timestamp, event in storage.iter_usage_events(
        thread_id=thread_id, workspace=workspace, since=since.isoformat() if since else None,
    ):
        sessions.add(sid)
        key = _dimensions(event)
        provider, model, source, purpose, phase = key
        profile = event.get("profile_name") or "未记录配置"
        report.total.add(event, purpose, phase)
        if period != "limits":
            roles[event.get("agent_role") or "未记录角色"].add(event, purpose, phase)
        if period == "session":
            _add_detail(details, key, event)
        elif period != "limits":
            models[provider, profile, model, source].add(event, purpose, phase)
            continue

        # Quotas can be shared across models. Never sum them or use a resolved
        # model version as proof of an account identity.
        route = (provider, profile, event.get("model") or model)
        for name, window in (event.get("rate_limits") or {}).items():
            windows = report.limits.setdefault(route, {})
            if name not in windows or window["observed_at"] >= windows[name]["observed_at"]:
                windows[name] = window
        if is_limited(event):
            observed = datetime.fromisoformat(timestamp).timestamp()
            if route not in report.throttles or observed >= report.throttles[route][0]:
                report.throttles[route] = (observed, event.get("retry_after_seconds"))
    report.sessions = len(sessions)
    report.models = dict(models)
    if roles.keys() - {"main", "未记录角色"}:
        report.roles = dict(roles)
    report.details = [details[key] for key in sorted(details)]
    return report


def summarize_usage(storage, thread_id: str) -> list[dict]:
    return usage_report(storage, "session", thread_id=thread_id).details
