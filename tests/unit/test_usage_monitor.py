from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from prompt_toolkit.document import Document

from app.agent.service import RuntimeService
from app.agent.usage import usage_report
from app.cli import _handle_usage_command, _SlashCompleter
from app.models.rate_limits import observe_limits
from app.models.request_audit import (
    audited_request, copy_request_observer, observe_model_requests, record_stream, start_request,
)
from app.protocol.envelopes import EventEnvelope
from app.storage import Storage
from app.util.usage_display import format_report, usage_alerts


def test_sdk_stream_and_error_capture_only_limits(monkeypatch):
    monkeypatch.setattr("app.models.rate_limits.time.time", lambda: 1000)
    audit = []
    headers = {"X-RateLimit-Remaining-Tokens": "0", "x-ratelimit-limit-tokens": "1500",
               "x-ratelimit-reset-tokens": "1m1.5s250ms", "authorization": "private",
               "x-ratelimit-remaining-requests": "nan", "X-Api-Key": "private"}
    error = RuntimeError("private")
    error.response = NS(headers={"Retry-After-Ms": "1250", "anthropic-ratelimit-requests-remaining": "2",
                                 "anthropic-ratelimit-requests-reset": "2026-01-01T00:00:00Z"})
    error.status_code = 429

    @audited_request
    def invoke(adapter, fail):
        if fail:
            raise error
        record_stream(NS(response=NS(headers=headers, status_code=200)))
        return NS(actual_model="actual")

    adapter = NS(_cfg=NS(profile_name="work", provider="compatible", reasoning_effort=None), model="alias")
    with observe_model_requests(lambda kind, data: audit.append(data)):
        invoke(adapter, False)
        with pytest.raises(RuntimeError) as caught:
            invoke(adapter, True)
    assert caught.value is error
    ok, failed = audit
    assert ok["rate_limits"] == {"tokens": dict(observed_at=1000, remaining=0, limit=1500, reset_at=1061.75)}
    assert "private" not in str(audit)
    assert failed["http_status"] == 429
    assert failed["retry_after_seconds"] == 1.25
    assert failed["rate_limits"]["requests"]["reset_at"] == 1767225600
    assert "建议等待 1.25 秒" in usage_alerts(failed, set(), now=1000)


def test_codex_windows_and_alert_deduplication(monkeypatch):
    monkeypatch.setattr("app.models.rate_limits.time.time", lambda: 1000)
    event = {}
    observe_limits(event, headers={"X-Codex-Primary-Used-Percent": "90",
                                   "x-codex-primary-window-minutes": "300",
                                   "x-codex-primary-reset-at": "1100",
                                   "x-codex-secondary-used-percent": "0",
                                   "x-codex-credits-balance": "bad"})
    seen = set()
    assert "5 小时" in usage_alerts(event, seen, now=1000)
    assert not usage_alerts(event, seen, now=1001)
    assert not usage_alerts(event, set(), now=1100)
    assert "credits" not in event["rate_limits"]
    observe_limits(event, event=NS(rate_limits={"primary": NS(used_percent=100)}, credits={"balance": "0"}))
    assert "已用尽" in usage_alerts(event, seen, now=1001)
    assert event["rate_limits"]["secondary"]["used_percent"] == 0
    assert event["rate_limits"]["credits"]["remaining"] == 0
    observe_limits(event, event={"metered_limit_name": "other", "credits": {"balance": 20}})
    assert event["rate_limits"]["credits"]["remaining"] == 0
    observe_limits(event, event={"credits": {"unlimited": True, "balance": 0}})
    assert event["rate_limits"]["credits"]["unlimited"]
    assert not usage_alerts(event, set(), now=2000)


@pytest.fixture
def storage(tmp_path):
    db = Storage(tmp_path / "monitor.db")
    try:
        for sid, workspace in [("a", "project"), ("b", "project"), ("c", "elsewhere")]:
            db.create_session(sid, "default", "test", workspace=workspace)
        yield db
    finally:
        db.close()


def append(db, sid, seq, when, kind="model.request.finished", **fields):
    db.append_runtime_event(EventEnvelope(
        schema_version=1, sequence=seq, thread_id=sid, turn_id=None, item_id=None, kind=kind,
        timestamp=when.astimezone(timezone.utc).isoformat(), payload=fields,
    ))


def test_workspace_time_filters_and_coverage(storage):
    now = datetime(2026, 1, 7, 12)
    midnight = now.replace(hour=0)
    monday = midnight - timedelta(days=2)
    append(storage, "a", 1, monday - timedelta(seconds=1), input_tokens=10000)
    append(storage, "a", 2, monday, input_tokens=1000)
    append(storage, "a", 3, midnight, provider="openai", model="alias", actual_model="actual",
           input_tokens=100, cached_tokens=70, output_tokens=12, reasoning_tokens=10, attempt=1)
    append(storage, "a", 4, now, kind="model.request.started", input_tokens=999)
    append(storage, "a", 5, now, provider="openai", model="alias", status="failed", http_status=429,
           retry_after_seconds=2, attempt=1, input_tokens=False)
    append(storage, "b", 1, now, provider="anthropic", model="sonnet", input_tokens=20, cached_tokens=30,
           cache_creation_input_tokens=50, output_tokens=0, operation="native_compaction", attempt=2)
    append(storage, "c", 1, now, model="foreign", input_tokens=2000)

    def report(period, **kwargs):
        return usage_report(storage, period, thread_id="a", workspace="project", now=now, **kwargs)

    today = report("today")
    total = today.total
    assert (today.sessions, total.requests, total.limited, total.failed) == (2, 3, 1, 1)
    assert (total.inputs, total.outputs, total.cache_hits, total.cache_base) == (200, 12, 100, 200)
    assert total.compactions == total.retries == 1
    text = format_report(today, "today")
    assert "50.0%（部分，2/3）" in text and "foreign" not in text
    assert report("week").total.inputs == 1200
    assert report("all").total.inputs == 11200
    assert report("all", all_workspaces=True).total.inputs == 13200
    assert report("session").total.inputs == 11100
    assert usage_report(storage, "all").total.requests == 0
    assert usage_report(storage, "all", workspace="", thread_id="b").total.inputs == 100
    limits = format_report(report("limits"), "limits")
    assert "额度未知" in limits and "当时建议等待 2 秒" in limits


def test_agent_roles_survive_nested_delegation_without_double_counting(storage):
    with observe_model_requests(lambda kind, data: None):
        child = copy_request_observer(agent_role="research")
        nested = child.run(copy_request_observer, agent_role="review")
        requests = [start_request(), child.run(start_request), nested.run(start_request), start_request()]
    assert [r["agent_role"] for r in requests] == ["main", "research", "review", "main"]
    for seq, request in enumerate(requests, 1):
        append(storage, "a", seq, datetime.now(), input_tokens=20, **request)
    append(storage, "a", 5, datetime.now(), input_tokens=10)
    report = usage_report(storage, "session", thread_id="a")
    assert report.total.inputs == 90
    assert report.roles["main"].inputs == 40
    assert report.roles["research"].inputs == report.roles["review"].inputs == 20
    assert report.roles["未记录角色"].inputs == 10
    assert "按 Agent 角色统计" in format_report(report, "session")


def test_latest_per_window_expiry_and_profile_isolation(storage):
    now = datetime.now()
    ts = now.timestamp()
    for sid, seq, profile, used, age in [
        ("a", 1, "one", 99, 5), ("b", 1, "one", 60, 50), ("b", 2, "two", 80, 1200),
    ]:
        append(storage, sid, seq, now, provider="openai_chatgpt", profile_name=profile, model="test",
               rate_limits={"primary": dict(observed_at=ts-age, used_percent=used, reset_at=ts+20)})
    report = usage_report(storage, "limits", workspace="project", now=now)
    text = format_report(report, "limits", now=ts)
    assert "20 秒后重置" in text
    assert "剩余 1%" in text and "余量低" in text
    assert "历史快照，当时剩余 20%" in text and "剩余 40%" not in text
    expired = format_report(report, "limits", now=ts+21)
    assert "已过重置时间" in expired and "剩余" not in expired and "余量低" not in expired


def test_usage_commands_and_completions(storage):
    now = datetime.now()
    append(storage, "a", 1, now, input_tokens=2, model="local")
    append(storage, "c", 1, now, input_tokens=3, model="foreign")
    service = RuntimeService(NS(storage=storage, current_id="a", session_record=storage.get_session,
                                close_all=lambda: None))
    try:
        assert "local" in _handle_usage_command(service, "/usage")
        assert "foreign" not in _handle_usage_command(service, "/usage all")
        assert "foreign" in _handle_usage_command(service, "/usage all --global")
        assert "用法" in _handle_usage_command(service, "/usage --global")
        assert "用法" in _handle_usage_command(service, "/usage limits wrong")
        completer = _SlashCompleter(service)
        assert [c.text for c in completer.get_completions(Document("/usage l"), None)] == ["limits"]
        assert [c.text for c in completer.get_completions(Document("/usage today "), None)] == ["--global"]
    finally:
        service.close()
