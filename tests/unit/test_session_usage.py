from types import SimpleNamespace

from app.agent.usage import summarize_usage
from app.cli import _format_usage_summary
from app.models.request_audit import request_usage_fields
from app.protocol.envelopes import EventEnvelope, utc_now
from app.storage import Storage


def test_session_usage_reads_persisted_pages_and_preserves_reporting_coverage(tmp_path, monkeypatch):
    path = tmp_path / "usage.db"
    sid = "aabbccdd"
    other = "ddccbbaa"
    storage = Storage(path)
    try:
        for thread_id in (sid, other):
            storage.create_session(thread_id, "default", "test", workspace=str(tmp_path))
        openai = {"provider": "openai", "model": "alias", "actual_model": "gpt-test", "attempt": 1}
        for thread_id, sequence, kind, payload in [
            (sid, 1, "model.request.finished", dict(openai, input_tokens=100, output_tokens=8, cached_tokens=0)),
            (sid, 2, "model.request.finished", dict(openai, input_tokens=50, output_tokens=3, reasoning_tokens=2)),
            (sid, 3, "model.request.started", dict(openai, input_tokens=999)),
            (sid, 5, "model.request.finished", dict(openai, attempt=2, operation="native_compaction")),
            (sid, 6, "model.request.finished", {"provider": "anthropic", "model": "claude-alias", "attempt": 1,
                                               "cache_creation_input_tokens": 32}),
            (other, 1, "model.request.finished", dict(openai, input_tokens=999)),
        ]:
            storage.append_runtime_event(EventEnvelope(
                schema_version=1, sequence=sequence, thread_id=thread_id, turn_id=None, item_id=None,
                kind=kind, timestamp=utc_now(), payload=payload,
            ))
    finally:
        storage.close()

    storage = Storage(path)
    try:
        list_events = storage.list_runtime_events
        monkeypatch.setattr(storage, "list_runtime_events",
                            lambda thread_id, after_sequence: list_events(thread_id, after_sequence, limit=2))
        rows = summarize_usage(storage, sid)
    finally:
        storage.close()

    claude, compaction, main = rows
    assert claude["model_source"] == "requested"
    assert claude["tokens"]["cache_creation_input_tokens"] == {"total": 32, "reported": 1}
    assert (compaction["purpose"], compaction["phase"]) == ("context_compaction", "retry")
    assert compaction["tokens"]["input_tokens"] == {"total": None, "reported": 0}
    assert main["requests"] == 2
    assert main["tokens"]["input_tokens"] == {"total": 150, "reported": 2}
    assert main["tokens"]["output_tokens"] == {"total": 11, "reported": 2}
    assert main["tokens"]["cached_tokens"] == {"total": 0, "reported": 1}
    assert main["tokens"]["reasoning_tokens"] == {"total": 2, "reported": 1}
    display = _format_usage_summary(rows)
    assert "请求模型，实际未知" in display
    assert "上下文压缩 · 重试" in display
    assert "缓存读 0（部分，1/2）" in display
    assert "费用：未知" in display


def test_request_usage_extracts_reasoning_without_filling_missing_counters():
    usage = SimpleNamespace(input_tokens=100, output_tokens=10,
                            input_tokens_details=SimpleNamespace(cached_tokens=0),
                            output_tokens_details=SimpleNamespace(reasoning_tokens=2))
    assert request_usage_fields(usage, provider="openai") == {
        "input_tokens": 100, "output_tokens": 10, "cached_tokens": 0,
        "cache_creation_input_tokens": None, "reasoning_tokens": 2,
    }
    assert all(value is None for value in request_usage_fields(None, provider="openai").values())
