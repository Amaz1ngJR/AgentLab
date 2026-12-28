from types import SimpleNamespace

import pytest

from app.models.compatible_adapter import _extract_tool_calls_from_text


def test_retry_delay_ignores_message_and_uses_typed_units():
    from app.models.chatgpt_compaction import _stream_failure
    event = SimpleNamespace(type="error", error={"message": "try again in 500s", "retry_after": True})
    assert _stream_failure(event).retry_after is None
    event.error["retry_after_ms"] = "1250"
    assert _stream_failure(event).retry_after == 1.25


def test_tool_fallback_respects_json_string_boundaries_and_envelopes():
    raw = '{"name":"list_dir","arguments":{"path":"</tool_call>"}}'
    extract = _extract_tool_calls_from_text
    names = {"list_dir"}
    assert extract(f"<tool_call>{raw}</tool_call>", names) == [("list_dir", {"path": "</tool_call>"})]
    assert extract(f"<tool_call>{raw}", names) == []
    assert extract('{"name":[]}', names) == []
    assert extract('{"name":"list_dir","arguments":"bad json"}', names) == []
