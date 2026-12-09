"""单笔请求预算闸门测试。"""
from app.agent.context_budget import (
    RequestBudgetDecision,
    ensure_request_budget,
)


def test_under_budget_is_ok():
    decision = ensure_request_budget(
        10_000 - 1, budget=10_000, requests_sent=False, side_effects=False,
    )
    assert decision.status == "ok"


def test_first_request_over_budget_is_blocked_before_send():
    decision = ensure_request_budget(
        10_000 + 1, budget=10_000, requests_sent=False, side_effects=False,
    )
    assert decision.status == "blocked"
    assert decision.phase == "before_send"
    assert decision.blocked


def test_sent_request_without_side_effects_is_blocked_no_side_effect():
    decision = ensure_request_budget(
        10_000 + 1, budget=10_000, requests_sent=True, side_effects=False,
    )
    assert decision.status == "blocked"
    assert decision.phase == "no_side_effect"


def test_side_effects_over_budget_is_exhausted():
    decision = ensure_request_budget(
        10_000 + 1, budget=10_000, requests_sent=True, side_effects=True,
    )
    assert decision.status == "exhausted"
    assert decision.exhausted


def test_decision_is_frozen():
    decision = RequestBudgetDecision("ok", 1)
    try:
        decision.status = "blocked"
    except Exception:
        return
    raise AssertionError("RequestBudgetDecision should be frozen")
