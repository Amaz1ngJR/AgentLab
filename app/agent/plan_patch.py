"""Restricted plan edits. Validate a detached graph, then commit before publishing it."""
import copy
import hashlib
import json
from uuid import uuid4

from app.agent.events import RunEvent
from app.agent.execution_plan import ExecutionPlan, ExecutionPolicy, PlannedTask, parse_execution_plan, validate_execution_plan
from app.agent.subagents import SubagentSpec
from app.agent.tasks import BLOCKED, PENDING, Task, valid_task_key
from app.util.redact import redact


class PatchError(ValueError):
    pass


FIELDS = {
    "add_task": {"op", "id", "content", "dependencies", "executor", "subagent"},
    "add_dependency": {"op", "task_id", "depends_on"},
    "requeue": {"op", "task_id"},
    "reassign": {"op", "task_id", "role"},
}


def _validate(candidate, available_tools):
    tasks = candidate.all()
    graph = {task.id: task.dependencies for task in tasks}
    if len(graph) != len(tasks):
        raise PatchError("duplicate_task")
    visited = set()

    def visit(node, path):
        if node in path:
            raise PatchError("cycle: " + " -> ".join(path[path.index(node):] + [node]))
        if node not in graph:
            raise PatchError("missing_dependency")
        if node not in visited:
            for dep in graph[node]:
                visit(dep, path + [node])
            visited.add(node)

    plan = ExecutionPlan(1, "", ExecutionPolicy(mode="hybrid"))
    for task in tasks:
        visit(task.id, [])
        if task.execution.get("executor") == "tree_leaf":
            if task.dependencies:
                raise PatchError("invalid_leaf_dependency")
            continue
        raw = task.execution.get("subagent")
        spec = SubagentSpec(**raw) if raw else None
        plan.tasks.append(PlannedTask(task, task.execution.get("executor", "main_agent"), spec))
    nested = any(t.task.execution.get("can_delegate") for t in plan.tasks)
    if nested:
        plan.policy = ExecutionPolicy(allow_nested_subagents=True)
    errors = validate_execution_plan(plan, allowed_tools=available_tools, allow_nested=nested)
    if errors:
        raise PatchError("; ".join(errors))


def _new_task(op):
    if not valid_task_key(op["id"]) or not op["content"].strip():
        raise PatchError("invalid_task")
    deps = op.get("dependencies", [])
    if not isinstance(deps, list) or len(set(deps)) != len(deps) or any(not isinstance(d, str) for d in deps):
        raise PatchError("invalid_dependencies")
    if op.get("executor", "main_agent") == "subagent":
        spec = op["subagent"]
        if (set(spec) - {"id", "role", "instruction", "read_only", "tools", "max_steps", "max_tool_calls",
                         "timeout_seconds", "output_limit"} or spec.get("read_only") is not True
                or spec.get("role") not in {"research", "reviewer", "verifier"}
                or not isinstance(spec.get("tools"), list) or not spec["tools"]
                or not all(isinstance(t, str) and t.strip() for t in spec["tools"])
                or any(type(spec.get(k, 1)) is not int or spec.get(k, 1) < 1
                       for k in ("max_steps", "max_tool_calls", "timeout_seconds", "output_limit"))):
            raise PatchError("invalid_subagent")
    elif "subagent" in op or op.get("executor", "main_agent") != "main_agent":
        raise PatchError("invalid_executor")
    return parse_execution_plan({"version": 1, "tasks": [op]}, "").tasks[0].task


def build_candidate(store, operations, *, available_tools, active, pending_delivery, rounds_left, tools_left):
    if not isinstance(operations, list) or not 1 <= len(operations) <= 8:
        raise PatchError("operation_limit")
    candidate = copy.deepcopy(store)
    visible = {t.id for t in store.turn_tasks()}
    for op in operations:
        kind = op["op"]
        if kind not in FIELDS or set(op) - FIELDS[kind]:
            raise PatchError("unsupported_operation")
        if kind == "add_task":
            task = _new_task(op)
            if candidate.get(task.id):
                raise PatchError("duplicate_task")
            candidate.add(task)
            visible.add(task.id)
            continue
        key = op["task_id"]
        task = candidate.get(key)
        if not task or key not in visible:
            raise PatchError("unknown_task")
        if key in active or task.status not in {PENDING, BLOCKED}:
            raise PatchError("task_not_stopped")
        meta = task.execution
        if meta.get("executor") == "tree_leaf":
            raise PatchError("immutable_leaf")
        if key in pending_delivery or meta.get("delivery_for"):
            raise PatchError("pending_delivery")
        blocker = meta.get("blocker")
        if meta.get("denied") or (isinstance(blocker, dict) and blocker.get("reason") == "approval_denied"):
            raise PatchError("user_denied")
        # A legacy error message is not a retry authorization. Only a known
        # recoverable block can be changed automatically.
        if task.status == BLOCKED and (blocker is not None or task.error):
            if not isinstance(blocker, dict) or blocker.get("reason") not in ("dependency", "acceptance"):
                raise PatchError("unsafe_attempt")
        if kind == "add_dependency":
            if op["depends_on"] in task.dependencies:
                raise PatchError("duplicate_dependency")
            task.dependencies.append(op["depends_on"])
        elif kind == "requeue":
            if task.status != BLOCKED or task.recovered_by:
                raise PatchError("not_blocked")
            if (meta.get("result") or {}).get("execution_status") in {"interrupted", "cancelled", "cancelling"}:
                raise PatchError("unsafe_attempt")
            if meta.get("executor") == "subagent" and not meta.get("child_run_id"):
                raise PatchError("missing_attempt")
            if meta.get("child_run_id"):
                meta.setdefault("previous_attempts", []).append(meta["child_run_id"])
            meta["retries"] = meta.get("retries", 0) + 1
            candidate.update_status(key, PENDING, error="", note="approved plan requeue")
        else:
            raw = meta.get("subagent")
            if (not raw or not raw.get("read_only") or op["role"] not in {"research", "reviewer", "verifier"}
                    or task.status == PENDING and meta.get("child_run_id")):
                raise PatchError("permission_expansion")
            if not raw.get("tools") and not meta.get("effective_tools"):
                raise PatchError("unbounded_tools")
            if meta.get("effective_tools"):
                raw["tools"] = list(meta["effective_tools"])
            raw["role"] = op["role"]
    _validate(candidate, available_tools)
    for task in candidate.turn_tasks():
        if task.status != PENDING:
            continue
        spec = task.execution.get("subagent")
        used = task.execution.get("consumed", {})
        if spec:
            steps = spec["max_steps"] - used.get("model_rounds", 0)
            calls = spec["max_tool_calls"] - used.get("tool_calls", 0)
            if min(steps, calls, spec["timeout_seconds"] - used.get("elapsed_seconds", 0)) <= 0:
                raise PatchError("budget_exhausted")
            tools_left -= calls
            rounds_left -= steps
        else:
            rounds_left -= 1
    if rounds_left < 0 or tools_left < 0:
        raise PatchError("budget_exhausted")
    return candidate


class PlanController:
    def __init__(self, group, store):
        self.group, self.store = group, store
        self.proposals = {}
        self.committed = {}
        self.review = set()

    def restore(self, event):
        payload = event["payload"]
        mid = event["message_id"]
        if event["kind"] == "plan.patched":
            self.committed[mid] = payload
            self.proposals.pop(payload.get("proposal_id"), None)
        elif event["kind"] == "plan.proposed":
            self.proposals[mid] = dict(payload, task_id=event["task_id"], attempt_id=event["attempt_id"])
        elif event["kind"] in {"plan.rejected", "plan.superseded"}:
            self.proposals.pop(payload.get("proposal_id"), None)

    def propose(self, sid, args):
        mid = "proposal_" + uuid4().hex
        task_id = self.group.owner.collaboration.tasks[sid][0]
        payload = dict(reason=redact(args["reason"]), text=redact(args["evidence"]),
                       change=redact(args["change"]), status="proposed", revision=self.group.revision)
        self.group.emit(sid, mid, "plan.proposed", payload)
        self.proposals[mid] = dict(payload, task_id=task_id, attempt_id=sid)
        self.review.add(mid)
        return {"proposal_id": mid}

    def supersede(self, sid):
        for mid, proposal in list(self.proposals.items()):
            if proposal["attempt_id"] == sid:
                self.group.emit("parent", mid, "plan.superseded", dict(proposal_id=mid, status="superseded",
                                revision=self.group.revision, reason="来源尝试已替代"))
                del self.proposals[mid]
                self.review.discard(mid)

    def review_pending(self):
        if not self.review.intersection(self.proposals):
            return
        self.review.clear()
        task = Task(id="review-" + uuid4().hex[:12], execution={"executor": "main_agent"},
                    content="调用 list_plan_proposals 审核低信任提案；仅在原目标和权限内使用 apply_plan_patch，禁止重放写入。")
        self.revise(lambda store: store.add(task), "审核子任务计划提案", [task.id])

    def _install(self, candidate, mid, kind, data, *, expected=None):
        group = self.group
        payload = dict(data, base_revision=group.revision, revision=group.revision + 1)
        # A plan may be edited before its first child is dispatched. Keep its
        # root and reserved budget recoverable even when child_runs is empty.
        anchor = candidate.get(candidate.turn_tasks()[0].id)
        anchor.execution["plan_checkpoint"] = dict(parent_run_id=group.owner.run_id,
            parent_started_at=group.owner.started, budget=group.owner.budget_snapshot(),
            delegation_allowed=True, revision=group.revision + 1)
        if expected is not None:
            group.owner.cancel.check_revision(expected)
        if group.owner.tree:
            event = dict(root_run_id=group.owner.run_id, epoch=group.journal.epoch, message_id=mid,
                         event_id=f"{mid}:{kind}", attempt_id="parent", task_id=None, kind=kind,
                         payload=dict(schema_version=1, **payload))
            group.owner.tree.save(kind, mid, event=event, candidate=candidate)
        else:
            group.journal.append(mid, "parent", kind, payload, candidate=candidate)
        group.revision += 1
        try:
            self.store.install_candidate(candidate)
        except Exception:
            group.owner.cancel.cancel("plan_install_failed")
            self.store.restore(group.journal.store.load_tasks(group.journal.session_id))
            raise
        group.owner._emit(RunEvent("collaboration_update", payload={"transition": kind, "message_id": mid,
            "revision": group.revision, "reason": data["reason"], "affected": data["affected"]}))
        return payload

    def revise(self, update, reason, affected):
        self.group.owner.start_collaboration()
        candidate = copy.deepcopy(self.store)
        result = update(candidate)
        self._install(candidate, uuid4().hex, "plan.revised", dict(reason=reason, affected=affected))
        return result

    def _state(self):
        from app.agent.agent_delivery import scope_state
        active, pending = set(), set()
        owner = self.group.owner
        for task in self.store.all():
            sid = task.execution.get("child_run_id")
            if not sid:
                continue
            child = owner.children.get(sid)
            if not child or not child.done.is_set():
                active.add(task.id)
            elif not child.spec.read_only:
                if (not child.closed or not child.left_nothing_to_deliver()
                        or child.spec.workspace_mode != "shared"
                        or scope_state(owner.workspace, child.spec.file_scope) != child.result.metrics.get("shared_artifact")):
                    pending.add(task.id)
        return active, pending

    def execute(self, name, args):
        group, owner = self.group, self.group.owner
        if name == "list_plan_proposals":
            return dict(revision=group.revision, trust="low", proposals=self.proposals,
                        tasks=[dict(id=t.id, status=t.status, dependencies=t.dependencies) for t in self.store.turn_tasks()])
        mid = args["patch_id"]
        digest = hashlib.sha256(json.dumps({k: v for k, v in args.items() if k != "preview"},
                                           sort_keys=True).encode()).hexdigest()
        previous = self.committed.get(mid)
        if previous:
            if previous["digest"] != digest:
                return dict(status="rejected", reason="patch_id_conflict")
            return dict(status="accepted", revision=previous["revision"], affected=previous["affected"])
        proposal = args.get("proposal_id")
        try:
            if not valid_task_key(mid):
                raise PatchError("invalid_patch_id")
            if args["base_revision"] != group.revision:
                raise PatchError("stale_revision")
            if proposal and proposal not in self.proposals:
                raise PatchError("unknown_proposal")
            if proposal:
                source = self.proposals[proposal]
                task = self.store.get(source["task_id"])
                if not task or task.execution.get("child_run_id", source["attempt_id"]) != source["attempt_id"]:
                    raise PatchError("superseded_proposal")
            if len(self.committed) >= group.config.max_plan_patches:
                raise PatchError("patch_limit")
            before, state = self.store.snapshot(), self._state()
            with owner.cancel.steering_guard() as version:
                owner.cancel.raise_if_cancelled()
            candidate = build_candidate(self.store, args["operations"], available_tools={t.name for t in owner.tools.all()},
                active=state[0], pending_delivery=state[1], rounds_left=owner.rounds_left, tools_left=owner.tools_left)
            affected = [t.id for t in candidate.all() if t != self.store.get(t.id)]
            with owner.cancel.steering_guard() as current:
                if current != version or owner.cancel.has_steering or owner.cancel.cancelled:
                    raise PatchError("instructions_changed")
            if before != self.store.snapshot() or state != self._state():
                raise PatchError("state_changed")
        except (TypeError, AttributeError, KeyError, IndexError, ValueError) as exc:
            reason = str(exc)[:300] if isinstance(exc, PatchError) else "invalid_operation"
            if not args.get("preview"):
                rejection = dict(reason=reason, digest=digest, source=mid, revision=group.revision, status="rejected")
                if proposal in self.proposals and reason not in {"stale_revision", "state_changed", "instructions_changed"}:
                    rejection["proposal_id"] = proposal
                group.emit("parent", uuid4().hex, "plan.rejected", rejection)
                self.proposals.pop(rejection.get("proposal_id"), None)
            return dict(status="rejected", reason=reason, revision=group.revision)
        if args.get("preview"):
            return dict(status="preview", revision=group.revision, affected=affected)
        data = dict(reason=redact(args["reason"]), digest=digest, affected=affected, status="accepted")
        if proposal:
            data["proposal_id"] = proposal
        self.committed[mid] = self._install(candidate, mid, "plan.patched", data, expected=version)
        self.proposals.pop(proposal, None)
        return dict(status="accepted", revision=group.revision, affected=affected)
