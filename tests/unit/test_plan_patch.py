import pytest

from app.agent.plan_patch import PatchError, build_candidate
from app.agent.tasks import TaskStore, Task


def graph():
    store = TaskStore()
    store.extend([Task("T1", "api", status="completed"), Task("T2", "frontend", status="blocked",
        dependencies=["T1"], execution={"consumed": {"model_rounds": 2}}), Task("T4", "tests", dependencies=["T2"])])
    return store


OPS = [dict(op="add_task", id="T5", content="check migration", executor="main_agent", dependencies=["T1"]),
       dict(op="add_dependency", task_id="T2", depends_on="T5"), dict(op="requeue", task_id="T2")]


def candidate(store, ops, active=(), pending=()):
    return build_candidate(store, ops, available_tools={"read_file"}, active=active, pending_delivery=pending,
                           rounds_left=12, tools_left=20)


def test_candidate_preserves_history_and_dependencies():
    store = graph()
    before = store.snapshot()
    new = candidate(store, OPS)
    assert store.snapshot() == before
    store.install_candidate(new)
    task = store.get("T2")
    assert task.status == "pending" and task.dependencies == ["T1", "T5"]
    assert task.execution["consumed"] == {"model_rounds": 2}
    assert store.claim_next().id == "T5"


@pytest.mark.parametrize("bad", [dict(op="add_dependency", task_id="T2", depends_on="T4"),
    dict(op="add_dependency", task_id="T2", depends_on="missing"), dict(op="requeue", task_id="T1"),
    dict(op="reassign", task_id="T2", role="executor"), dict(op="requeue", task_id="T2", status="completed"),
    dict(op="add_task", id="T7", content="escape", executor="subagent", subagent={"read_only": False})])
def test_no_partial_edits(bad):
    store = graph()
    before = store.snapshot()
    with pytest.raises(PatchError):
        candidate(store, [OPS[0], bad])
    assert store.snapshot() == before


def test_blocked_requeue_uses_reason_not_localized_text():
    store = graph()
    task = store.get("T2")
    task.execution["blocker"] = {"reason": "approval_denied"}
    task.error = "unavailable"
    with pytest.raises(PatchError, match="user_denied"):
        candidate(store, [OPS[-1]])
    task.execution["blocker"] = {"reason": "acceptance"}
    task.error = "policy.py has not been tested"
    assert candidate(store, [OPS[-1]]).get("T2").status == "pending"


def test_active_and_pending_delivery():
    with pytest.raises(PatchError, match="task_not_stopped"):
        candidate(graph(), OPS, active={"T2"})
    with pytest.raises(PatchError, match="pending_delivery"):
        candidate(graph(), OPS, pending={"T2"})


def test_subagent_reassign_preserves_bounds():
    store = graph()
    add = dict(op="add_task", id="inspect", content="check", executor="subagent", subagent=dict(
        id="reader", role="research", tools=["read_file"], read_only=True, max_steps=3, max_tool_calls=4))
    change = dict(op="reassign", task_id="inspect", role="verifier")
    new = candidate(store, [add, change])
    spec = new.get("inspect").execution["subagent"]
    assert spec["read_only"] and spec["role"] == "verifier" and tuple(spec["tools"]) == ("read_file",)
    with pytest.raises(PatchError, match="permission_expansion"):
        candidate(new, [dict(change, role="executor")])
    with pytest.raises(PatchError, match="budget_exhausted"):
        candidate(store, [dict(add, subagent=dict(add["subagent"], max_tool_calls=30))])
