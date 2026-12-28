"""Run-scoped delegation policy. Execution mode and tool approval are independent."""
from __future__ import annotations

from app.agent.turn_request import Delegation, TurnRequest, instruction_text, read_only_command

__all__ = ["POLICIES", "delegation_allowed", "delegation_vetoed", "instruction_text",
           "read_only_command", "read_only_requested"]

POLICIES = frozenset({"off", "explicit", "auto"})


def delegation_vetoed(text: str) -> bool:
    return TurnRequest.parse(text).delegation is Delegation.VETO


def read_only_requested(text: str) -> bool:
    return TurnRequest.parse(text).read_only


def delegation_allowed(policy: str, goal: str | TurnRequest, *, workflow: str = "", authorized_resume=False) -> bool:
    if policy not in POLICIES:
        raise ValueError("delegation_policy must be off/explicit/auto")
    if policy == "off":
        return False
    # User veto takes precedence over auto and any applicable local workflow.
    request = goal if isinstance(goal, TurnRequest) else TurnRequest.parse(goal)
    if request.delegation is Delegation.VETO:
        return False
    if policy == "auto" or authorized_resume:
        return True
    # workflow must come only from enabled, applicable local Skills, never retrieval.
    if workflow and delegation_allowed("explicit", workflow):
        return True
    return request.delegation is Delegation.REQUEST
