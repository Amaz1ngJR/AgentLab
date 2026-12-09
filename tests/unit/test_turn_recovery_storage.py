"""TurnRecovery 存储往返测试。"""
from app.storage import Storage


def test_turn_recovery_roundtrip(tmp_path):
    store = Storage(tmp_path / "agentlab.db")
    store.create_session("s1", "default", "codex", workspace=str(tmp_path))
    recovery_id = store.save_turn_recovery({
        "session_id": "s1",
        "scope": "isolated",
        "task_text": "拆分暂存区",
        "completed_steps": [{"tool": "shell", "args": {"command": "git add a"}, "output": "ok"}],
        "remaining_steps": [{"tool": "shell", "args": {"command": "git add b"}}],
        "workspace_fingerprint": {
            "head": "abc", "index_sha256": "def", "index_blobs": {"a.py": "blob-a"},
        },
        "pause_reason": "context_budget",
        "status": "suspended",
    })

    records = store.load_turn_recoveries("s1")
    assert len(records) == 1
    record = records[0]
    assert record["recovery_id"] == recovery_id
    assert record["scope"] == "isolated"
    assert record["completed_steps"][0]["tool"] == "shell"
    assert record["workspace_fingerprint"]["head"] == "abc"
    assert record["workspace_fingerprint"]["index_blobs"] == {"a.py": "blob-a"}

    assert record["status"] == "suspended"

    store.mark_turn_recovery(recovery_id, "resumed")
    assert store.load_turn_recoveries("s1")[0]["status"] == "resumed"
    store.close()


def test_turn_context_plan_roundtrip(tmp_path):
    store = Storage(tmp_path / "agentlab.db")
    store.create_session("s1", "default", "codex", workspace=str(tmp_path))
    first = store.save_turn_context_plan({
        "session_id": "s1",
        "scope": "full",
        "reason": "session_history",
        "source_items": 627,
        "planned_items": 40,
        "estimated_input_tokens": 30_000,
        "projection": "compacted",
        "prefix_hash": "sha256:first",
    })
    second = store.save_turn_context_plan({
        "session_id": "s1",
        "scope": "isolated",
        "reason": "resume_recovery",
        "source_items": 627,
        "planned_items": 2,
        "estimated_input_tokens": 11_800,
        "projection": "none",
        "prefix_hash": "sha256:second",
    })

    plans = store.load_turn_context_plans("s1")
    assert [plan["plan_id"] for plan in plans] == [first, second]
    assert plans[-1]["scope"] == "isolated"
    assert plans[-1]["prefix_hash"] == "sha256:second"

    assert [plan["plan_id"] for plan in store.load_turn_context_plans("s1", limit=1)] == [second]
    store.close()
