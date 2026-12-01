import json

from app.protocol.envelopes import EventEnvelope, utc_now
from app.storage import Storage
from app.tools.builtin.request_stats import make_request_stats_tool


def test_request_stats_reads_only_target_session_and_filters_payload(tmp_path):
    workspace = str(tmp_path)
    storage = Storage(tmp_path / "requests.db")
    try:
        storage.create_session("aaaaaaaa", "default", "codex", workspace=workspace)
        storage.create_session("bbbbbbbb", "default", "codex", workspace="/elsewhere")
        for thread_id, sequence, kind, payload in [
            ("bbbbbbbb", 1, "model.request.finished", {"cached_tokens": 0, "input_tokens": 128}),
            ("bbbbbbbb", 2, "model.request.finished", {"input_tokens": 64, "text": "private prompt"}),
            ("bbbbbbbb", 3, "turn.completed", {"cached_tokens": 99}),
            ("aaaaaaaa", 1, "model.request.finished", {"cached_tokens": 13}),
        ]:
            storage.append_runtime_event(EventEnvelope(
                schema_version=1, sequence=sequence, thread_id=thread_id, turn_id=None, item_id=None,
                kind=kind, timestamp=utc_now(), payload=payload,
            ))
        tool = make_request_stats_tool(storage, "aaaaaaaa")
        raw = tool.executor({"session_id": "#BBBBBBBB"})
        assert "private prompt" not in raw
        rows = json.loads(raw)["requests"]
        assert [(row["sequence"], row["cached_tokens"]) for row in rows] == [(2, None), (1, 0)]
        assert len(json.loads(tool.executor({"session_id": "bbbbbbbb", "limit": 1}))["requests"]) == 1
        assert json.loads(tool.executor({}))["requests"][0]["cached_tokens"] == 13
    finally:
        storage.close()
