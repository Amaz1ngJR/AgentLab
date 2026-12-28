from types import SimpleNamespace

import pytest

from app.agent import peer_router


@pytest.fixture
def group(monkeypatch):
    now = [10]
    monkeypatch.setattr(peer_router, "monotonic", lambda: now[0])
    events = []
    config = SimpleNamespace(max_unread_per_peer=16, peer_wait_seconds=5)
    router = peer_router.PeerRouter(config, 3, lambda *event: events.append(event))
    refs = {sid: router.register(sid, "executor", sid.upper(), 100) for sid in "abc"}

    def send(src, dst, kind="question", text="?", **extra):
        return router.execute(src, "send_peer_message", {
            "peer_ref": refs[dst], "kind": kind, "text": text, **extra,
        })

    return router, refs, send, events, now


def test_two_node_cycle_and_cancel_racing_reserved_answer(group):
    router, refs, send, events, _ = group
    router.config.max_unread_per_peer = 1
    ab = send("a", "b")["message_id"]
    ba = send("b", "a")["message_id"]
    assert router.poll("a", ab, 90, set()) is None
    assert router.poll("b", ba, 90, set())["path"] == [refs["b"], refs["a"], refs["b"]]
    assert send("b", "a", "note")["reason"] == "inbox_full"
    answer = send("b", "a", "answer", reply_to=ab)["message_id"]
    router.close("a")
    router.close("a")
    assert router.poll("a", ab, 90, set())["status"] == "cancelled"
    assert sum(e[1] == answer and e[2] == "peer.undeliverable" for e in events) == 1
    assert send("b", "a", "answer", reply_to=ab)["status"] == "rejected"


def test_three_node_cycle_and_incoming_question(group):
    router, refs, send, _, _ = group
    ab = send("a", "b")["message_id"]
    bc = send("b", "c")["message_id"]
    assert router.poll("a", ab, 90, set()) is None
    assert router.poll("b", bc, 90, set()) is None
    ca = send("c", "a")["message_id"]
    cycle = router.poll("c", ca, 90, set())
    assert cycle["status"] == "wait_cycle"
    assert cycle["path"] == [refs[s] for s in "cabc"]
    incoming = router.poll("a", ab, 90, set())
    assert incoming["status"] == "incoming_question" and incoming["message_id"] == ab
    assert incoming["messages"][0]["message_id"] == ca
    assert router.poll("c", ca, 90, set()) is None


def test_wait_limits_and_cancel(group):
    router, _, send, _, _ = group
    router.max_parallel = 2
    ab = send("a", "b")["message_id"]
    bc = send("b", "c")["message_id"]
    assert router.poll("a", ab, 90, {"b"})["status"] == "parent_waiting"
    assert router.poll("a", ab, 90, set()) is None
    assert router.poll("b", bc, 90, set())["status"] == "no_slots"
    router.cancel_wait("a")
    assert router.poll("b", bc, 90, set()) is None


def test_close_fails_consumed_open_question_and_unread_note(group):
    router, _, send, events, _ = group
    question = send("a", "b")["message_id"]
    note = send("c", "b", "note")["message_id"]
    router.consume("b", [question])
    assert router.poll("a", question, 90, set()) is None
    router.close("b")
    router.close("b")
    assert [mid for _, mid, kind, _ in events if kind == "peer.undeliverable"] == [question, note]
    assert router.poll("a", question, 90, set())["status"] == "target_closed"
    router.register("new", "executor", "B", 100)
    assert send("a", "b")["status"] == "rejected"
    assert not router.before_model("new")["messages"]


def test_reply_identity_capacity_and_delivery(group):
    router, refs, send, events, _ = group
    router.config.max_unread_per_peer = 1
    q = send("a", "b")["message_id"]
    send("a", "c")
    assert send("a", "c")["reason"] == "too_many_questions"
    send("c", "a", "note")
    assert send("b", "a", "note")["reason"] == "inbox_full"
    assert send("c", "a", "answer", reply_to=q)["reason"] == "invalid_reply"
    assert send("b", "c", "answer", reply_to=q)["reason"] == "invalid_reply"
    assert router.poll("a", q, 90, set()) is None
    mid = send("b", "a", "answer", reply_to=q)["message_id"]
    assert send("b", "a", "answer", reply_to=q)["reason"] == "invalid_reply"
    answer = router.poll("a", q, 90, set())
    assert answer["status"] == "answer" and answer["messages"][0]["peer_ref"] == refs["b"]
    assert [m["kind"] for m in router.before_model("a")["messages"]] == ["note"]
    router.consume("c", [mid])
    router.consume("a", [mid, mid])
    assert [e[:2] for e in events if e[2] == "peer.consumed"] == [("a", mid)]


def test_run_budget_reserves_answer(group):
    router, _, send, events, _ = group
    router.config.max_unread_per_peer = 100
    q = send("a", "b")["message_id"]
    for _ in range(98):
        assert send("a", "c", "note")["status"] == "accepted"
    assert send("a", "c", "note")["reason"] == "send_limit"
    assert send("b", "a", "answer", reply_to=q)["status"] == "accepted"
    assert len(events) == 100


def test_timeout_late_reply_only_in_explicit_read(group):
    router, _, send, _, now = group
    q = send("a", "b")["message_id"]
    assert router.poll("a", q, 90, set()) is None
    now[0] += 6
    mid = send("b", "a", "answer", reply_to=q)["message_id"]
    assert router.poll("a", q, 90, set())["status"] == "timeout"
    assert not router.before_model("a")["messages"]
    assert router.execute("a", "read_peer_messages", {})["messages"][0]["message_id"] == mid


def test_pagination_and_non_prefix_receipts(group):
    router, _, send, _, _ = group
    assert send("a", "b", text="x" * 1501)["status"] == "rejected"
    ids = [send("a", "b", "note")["message_id"] for _ in range(11)]
    router.consume("b", [ids[1]])
    page = router.before_model("b")
    assert len(page["messages"]) == 5 and page["messages"][0]["message_id"] == ids[0]
    first = router.execute("b", "read_peer_messages", {"limit": 50})
    assert first["next_cursor"] == 10 and first["messages"][1]["consumed"]
    last = router.execute("b", "read_peer_messages", {"cursor": first["next_cursor"]})
    assert [m["message_id"] for m in last["messages"]] == ids[10:]


def test_emit_failure_does_not_commit(group):
    router, _, send, _, _ = group
    original = router.emit

    def fail(*args):
        raise OSError("storage")

    router.emit = fail
    with pytest.raises(OSError):
        send("a", "b")
    assert not router.before_model("b")["messages"]
    router.emit = original
    q = send("a", "b")["message_id"]
    router.emit = fail
    with pytest.raises(OSError):
        router.consume("b", [q])
    with pytest.raises(OSError):
        send("b", "a", "answer", reply_to=q)
    router.emit = original
    assert router.before_model("b")["messages"][0]["message_id"] == q
    assert send("b", "a", "answer", reply_to=q)["status"] == "accepted"
