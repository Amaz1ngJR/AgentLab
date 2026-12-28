"""Formatting for the interactive usage monitor. All times are local."""
from datetime import datetime
from math import ceil
import time

from app.agent.usage import is_limited


PERIODS = {"today": "今日", "week": "本周", "all": "全部历史", "limits": "额度与限流（近 7 天）"}
_NAMES = {"requests": "请求", "tokens": "Token", "input-tokens": "输入 Token",
          "output-tokens": "输出 Token", "project-tokens": "项目 Token",
          "primary": "主窗口", "secondary": "次窗口", "credits": "点数"}
_STALE_SECONDS = 15 * 60


def _clock(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _duration(minutes):
    if minutes % 1440 == 0:
        return f"{minutes / 1440:g} 天"
    if minutes % 60 == 0:
        return f"{minutes / 60:g} 小时"
    return f"{minutes:,} 分钟"


def _until(reset, now):
    seconds = ceil(reset - now)
    if seconds < 60:
        return f"{seconds} 秒"
    minutes = ceil(seconds / 60)
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时" + (f" {minutes} 分钟" if minutes else "")


def _label(name, window):
    label = _NAMES.get(name, name)
    minutes = window.get("window_minutes")
    return f"{label}（{_duration(minutes)}）" if minutes else label


def _remaining_percent(window):
    if "used_percent" in window:
        return round(100 - window["used_percent"], 6)
    if window.get("limit"):
        return 100 * window["remaining"] / window["limit"]
    return None


def _warning(window, now):
    if now - window["observed_at"] >= _STALE_SECONDS:
        return ""
    if window.get("reset_at") is not None and window["reset_at"] <= now:
        return ""
    pct = _remaining_percent(window)
    if window.get("remaining") == 0 or pct == 0:
        return "已用尽"
    return "余量低" if pct is not None and pct <= 10 else ""


def usage_alerts(event, seen, *, now=None):
    """Warn once per route and severity each turn, including escalation to zero."""
    now = time.time() if now is None else now
    route = (event.get("provider"), event.get("profile_name"), event.get("model"))
    alerts = []
    if is_limited(event):
        delay = event.get("retry_after_seconds")
        alerts.append("触发限流或额度限制" + (f"，建议等待 {delay:g} 秒" if delay is not None else ""))
    for name, window in (event.get("rate_limits") or {}).items():
        warning = _warning(window, now)
        key = (route, name, warning)
        if not warning or key in seen:
            continue
        seen.add(key)
        pct = _remaining_percent(window)
        text = f"{_label(name, window)}{warning}"
        if pct:
            text += f"（剩 {pct:.3g}%）"
        if window.get("reset_at"):
            text += f"，{_clock(window['reset_at'])} 重置"
        alerts.append(text)
    return " · ".join(alerts)


def _format_window(name, window, now):
    label = _label(name, window)
    if window.get("unlimited"):
        value = "不限"
    elif "used_percent" in window:
        value = f"剩余 {_remaining_percent(window):g}%"
    else:
        value = f"剩余 {window['remaining']:,}"
        if window.get("limit") is not None:
            value += f" / {window['limit']:,}"
    observed = window["observed_at"]
    reset = window.get("reset_at")
    if reset is not None and reset <= now:
        return f"{label} · 已过重置时间 {_clock(reset)}，待刷新 · 采样 {_clock(observed)}"
    if now - observed >= _STALE_SECONDS:
        value = "历史快照，当时" + value
    elif warning := _warning(window, now):
        value += f"（{warning}）"
    if reset is not None:
        value += f" · {_until(reset, now)}后重置（{_clock(reset)}）"
    return f"{label} · {value} · 采样 {_clock(observed)}"


def _stats(stats):
    def display(value, reported):
        if not reported:
            return "未知"
        return value if reported == stats.requests else f"{value}（部分，{reported}/{stats.requests}）"

    rate = display(f"{stats.cache_hits / stats.cache_base:.1%}", stats.cache_reported) if stats.cache_base else "未知"
    return (f"{stats.requests:,} 次请求 · 重试 {stats.retries} · 失败 {stats.failed} · "
            f"限流/额度限制 {stats.limited} · 压缩 {stats.compactions}\n"
            f"  输入 {display(f'{stats.inputs:,}', stats.inputs_reported)} · "
            f"输出 {display(f'{stats.outputs:,}', stats.outputs_reported)} · 缓存命中率 {rate}")


def format_report(report, period, *, now=None):
    now = time.time() if now is None else now
    label = PERIODS.get(period, "用量")
    count = "" if report.scope == "当前会话" else f" · {report.sessions} 个会话"
    lines = [f"{report.scope} · {label}{count}（本地时间）"]
    if report.total.requests:
        lines.append(_stats(report.total))
    else:
        lines.append(f"{report.scope}没有已记录的模型请求。")
    if report.models:
        lines.append("按模型统计")
    for (provider, profile, model, source), stats in sorted(report.models.items()):
        suffix = "（请求模型，实际未知）" if source == "requested" else ""
        lines.append(f"{provider} / {profile} / {model}{suffix} · {_stats(stats)}")
    if report.roles:
        lines.append("按 Agent 角色统计（已计入总量）")
        for role, stats in sorted(report.roles.items()):
            lines.append(f"{'主 Agent' if role == 'main' else role} · {_stats(stats)}")
    if report.models:
        lines.append("输入含缓存读写，推理计入输出。费用未知，未配置费率。")
    if period not in ("session", "limits"):
        lines.append("查看最近额度和重置时间请用 /usage limits" + (" --global" if report.scope == "全部工作区" else ""))
        return "\n".join(lines)
    if report.limits or report.throttles:
        lines.append("服务商最近回报（按配置与请求模型展示，额度可能共享）")
    for route in sorted(report.limits.keys() | report.throttles.keys()):
        lines.append(" / ".join(route))
        windows = report.limits.get(route, {})
        for name in _NAMES:
            if name in windows:
                lines.append("  " + _format_window(name, windows[name], now))
        if route in report.throttles:
            when, delay = report.throttles[route]
            retry = f"，当时建议等待 {delay:g} 秒" if delay is not None else ""
            lines.append(f"  最近限流或额度限制 {_clock(when)}{retry}")
    if not report.limits:
        lines.append("额度未知，所选范围内没有服务商额度数据。")
    return "\n".join(lines)
