"""Settling a failed writer against a replacement must never drop a delivery."""
import pytest

from app.agent.agent_manager import ChildRun, scope_covers
from app.agent.subagents import SubagentResult, SubagentSpec


def child(sid, scope, *, status, delivery, started, finished=None, changed=(), read_only=False,
          parent="parent", continuation=None, superseded_by=None):
    spec = SubagentSpec(sid, "write", role="executor", read_only=read_only,
                        workspace_mode="shared", file_scope=tuple(scope))
    run = ChildRun(spec, started=started, parent_run_id=parent, continuation_id=continuation,
                   superseded_by=superseded_by)
    run.result = SubagentResult(sid, "executor", status=status, delivery_status=delivery,
                                changed_files=list(changed))
    run.finished = started + 1 if finished is None else finished
    run.done.set()
    return run


def stopped(scope=("src/a.py",), **overrides):
    return child("old", scope, **{"status": "budget_exhausted", "delivery": "no_changes",
                                  "started": 1, **overrides})


def accepted(scope=("src/a.py",), **overrides):
    return child("new", scope, **{"status": "succeeded", "delivery": "integrated",
                                  "started": 3, "changed": scope, **overrides})


@pytest.mark.parametrize("covering,covered,expected", [
    (["src/a.py"], ["src/a.py"], True),
    (["src"], ["src/a.py"], True),
    (["src/a.py", "docs"], ["src/a.py"], True),
    (["src/a.py"], ["src/a.py", "docs"], False),
    (["src/a.py"], ["src"], False),
    (["src/ab.py"], ["src/a.py"], False),
    (["other.py"], ["src/a.py"], False),
])
def test_scope_covers_is_containment_not_equality(covering, covered, expected):
    assert scope_covers(covering, covered) is expected


@pytest.mark.parametrize("original_scope,replacement_scope,expected", [
    (["src/a.py"], ["src/a.py"], True),             # equal
    (["src/a.py"], ["src/a.py", "docs"], True),     # replacement is a superset
    (["src/a.py"], ["src"], True),                  # replacement directory contains the file
    (["src/a.py", "docs"], ["src/a.py"], False),    # replacement is a subset: docs unaccounted for
    (["src/a.py"], ["src/b.py"], False),            # disjoint
])
def test_replacement_must_cover_the_original_scope(original_scope, replacement_scope, expected):
    assert stopped(original_scope).can_be_replaced_by(accepted(replacement_scope)) is expected


@pytest.mark.parametrize("original,replacement", [
    ({"parent": "other"}, {}),                                   # different parent run
    ({"continuation": "old-2"}, {}),                             # a continuation owns the original's work
    ({"status": "succeeded"}, {}),                               # a successful original needs verification
    ({"delivery": "applied_unverified", "changed": ["src/a.py"]}, {}),  # original has changes to deliver
    ({"changed": ["src/a.py"]}, {}),
    ({"read_only": True}, {}),
    ({}, {"read_only": True}),
    ({}, {"delivery": "applied_unverified"}),                    # replacement not accepted
    ({}, {"status": "failed", "delivery": "integrated"}),        # integration of a failed run is not acceptance
    ({}, {"started": 1}),                                        # started before the original stopped
    ({}, {"superseded_by": "newer"}),                            # no longer the live delivery
])
def test_replacement_is_rejected_when_a_delivery_could_be_lost(original, replacement):
    assert not stopped(**original).can_be_replaced_by(accepted(**replacement))


def test_parent_adopted_replacement_counts_despite_failed_execution():
    replacement = accepted(status="budget_exhausted", delivery="parent_verified")
    assert stopped().can_be_replaced_by(replacement)


def test_child_cannot_replace_itself():
    run = stopped()
    assert not run.can_be_replaced_by(run)


def test_chain_settles_against_the_live_end_in_any_order():
    first = stopped()
    second = accepted(superseded_by="third")
    third = child("third", ["src"], status="succeeded", delivery="integrated", started=5)
    assert not first.can_be_replaced_by(second)
    assert first.can_be_replaced_by(third)
