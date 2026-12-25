import queue
import threading
from types import SimpleNamespace

import pytest

from app.agent import agent_manager
from app.agent.agent_manager import AgentManager, ChildRun
from app.agent.cancel import CancelToken, Cancelled
from app.agent.child_approval import ChildApprovalPolicy, service_child_approvals
from app.agent.run_wakeup import RunWakeup
from app.agent.subagents import SubagentResult, SubagentSpec
from app.config.schemas import CollaborationConfig


def test_notify_between_inspection_and_wait(monkeypatch):
    wake = RunWakeup()
    observed = wake.generation()
    wake.notify()
    monkeypatch.setattr(wake._condition, "wait", lambda _: pytest.fail("lost notification"))
    assert wake.wait_until_changed(observed)


def test_spurious_wakeup_rechecks_absolute_deadline(monkeypatch):
    clock = iter([0, 2, 10])
    wake = RunWakeup(clock=lambda: next(clock))
    delays = []
    monkeypatch.setattr(wake._condition, "wait", delays.append)
    assert not wake.wait_until_changed(wake.generation(), deadline=10)
    assert delays == [10, 8]


@pytest.fixture
def manager(tmp_path):
    llm = SimpleNamespace(fork_decision=lambda: pytest.fail("wait must not invoke a model"))
    config = CollaborationConfig(enabled=True, event_wait=True, progress_interval_seconds=3)
    owner = AgentManager(llm=llm, tools=None, approval=None, workspace=tmp_path,
                         cancel=CancelToken(), allowed=True, collaboration=config)
    for sid in ("a", "b"):
        child = ChildRun(SubagentSpec(sid, "inspect", read_only=True))
        owner.children[sid] = child
        owner.collaboration.channel(sid, child, None, "")
    return owner


def test_idle_and_coalesced_progress(manager, monkeypatch):
    now = 100
    box = manager.collaboration.box
    box.clock = lambda: now
    monkeypatch.setattr(agent_manager, "time", SimpleNamespace(monotonic=box.clock))
    manager.deadline = 200
    deadlines = []
    emitted = []
    manager._emit = emitted.append

    def advance(observed, deadline):
        nonlocal now
        assert deadline > now
        deadlines.append(deadline)
        now = deadline
        return False

    monkeypatch.setattr(manager.wakeup, "wait_until_changed", advance)
    assert manager.wait(["a"], 10, consume=False)["wait_timed_out"]
    assert deadlines == [110]
    box.report("b", "first")
    manager.pump()
    before = manager.wakeup.generation()
    for n in range(100):
        box.report("b", str(n))
    assert manager.wakeup.generation() == before + 1
    assert manager.wait(["a"], 10, consume=False)["wait_timed_out"]
    assert deadlines == [110, 113, 120]
    assert [event.payload["summary"] for event in emitted] == ["first", "99"]


def test_wait_subset_sees_other_question_and_zero_timeout(manager, monkeypatch):
    monkeypatch.setattr(manager.wakeup, "wait_until_changed", lambda *a, **kw: pytest.fail("slept"))
    assert manager.wait(["a"], 0, consume=False)["wait_timed_out"]
    observed = manager.wakeup.generation()
    manager.collaboration.box.submit("b", "which?", "", manager.deadline)
    assert manager.wakeup.generation() > observed
    result = manager.wait(["a"], 10, consume=False)
    assert result["wake_reason"] == "subagent_question"
    assert not result["wait_timed_out"]
    assert [item["child_run_id"] for item in result["agents"]] == ["a"]


def test_dispatch_wait_has_no_poll_interval_and_preserves_input(manager, monkeypatch):
    def steer(observed, deadline):
        assert deadline == manager.deadline
        manager.cancel.steer("stop editing")
        assert manager.wakeup.generation() > observed
        return True

    monkeypatch.setattr(manager.wakeup, "wait_until_changed", steer)
    manager.wait_for_dispatch(["a"])
    assert manager.cancel.drain_steering() == ["stop editing"]
    observed = manager.wakeup.generation()
    manager.cancel.cancel()
    assert manager.wakeup.generation() > observed
    with pytest.raises(Cancelled):
        manager.wait_for_dispatch(["a"])


def test_release_reservations_after_worker_finishes(manager, monkeypatch):
    manager.long_run = True
    manager.rounds_left = 0
    child = manager.children["a"]

    def complete(observed, deadline):
        assert deadline == manager.deadline
        assert not child.done.is_set()
        child.result = SubagentResult("a", child.spec.role, "succeeded", model_rounds=1)
        child.done.set()
        manager._wake()
        return True

    monkeypatch.setattr(manager.wakeup, "wait_until_changed", complete)
    manager.charge_parent_round()
    assert manager.rounds_left == child.spec.max_steps - 2


def test_legacy_config_uses_original_dispatch_timeout(tmp_path, monkeypatch):
    owner = AgentManager(llm=None, tools=None, approval=None, workspace=tmp_path,
                         cancel=CancelToken(), allowed=True, collaboration=SimpleNamespace(enabled=False))
    waits = []
    monkeypatch.setattr(owner, "wait", lambda ids, **kw: waits.append((ids, kw)))
    owner.wait_for_dispatch(["a"])
    assert waits == [(["a"], {"timeout": 0.1, "consume": False})]


def test_cancelled_approval_notifies_on_enqueue_and_result():
    requests = queue.Queue()
    token = CancelToken()
    wake = RunWakeup()
    policy = ChildApprovalPolicy(None, requests, token, wake=wake.notify)
    cancelled = threading.Event()

    def request():
        try:
            policy.request_tool(None, "edit", {})
        except Cancelled:
            cancelled.set()

    worker = threading.Thread(target=request, daemon=True)
    worker.start()
    try:
        assert policy.waiting.wait(1)
        assert wake.wait_until_changed(0, deadline=agent_manager.time.monotonic() + 1)
    finally:
        token.cancel()
        worker.join(1)
    assert cancelled.is_set()
    service_child_approvals(requests)
    assert wake.generation() == 2


def test_compaction_interleaves_approval_and_steering_once(manager):
    from app.agent.cancel import apply_steering
    from app.agent.context import ContextManager
    from app.agent.context_budget import ContextBudget
    from app.agent.context_compaction import ContextCompressor
    from tests.support.context import _long_messages

    messages = _long_messages(20)
    decisions, results = [], []
    approval = SimpleNamespace(request=lambda action, args: decisions.append(action) or True)
    queued = threading.Event()

    def notify():
        manager.wakeup.notify()
        queued.set()

    policy = ChildApprovalPolicy(approval, manager._approvals, manager.children["a"].token, wake=notify)
    worker = threading.Thread(target=lambda: results.append(policy.request_tool(None, "edit", {})), daemon=True)

    class SlowSummary:
        def create_message(self, *args, **kwargs):
            worker.start()
            assert queued.wait(2)
            manager.cancel.steer("only inspect")
            raise TimeoutError("local fallback")

    context = ContextManager(ContextBudget.from_context_size(context_size=256_000),
                             ContextCompressor(SlowSummary(), allow_local_fallback=True), keep_recent=4)
    assert context.maybe_compact(messages, force=True)
    assert not decisions
    assert apply_steering(manager.cancel, messages) == ["only inspect"]
    manager.pump()
    manager.pump()
    worker.join(2)
    assert not apply_steering(manager.cancel, messages)
    assert decisions == ["edit"] and len(results) == 1 and results[0].approved
