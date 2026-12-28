"""Root-thread scheduler for metered direct children and one read-only leaf level."""
import copy
import logging
import queue
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from app.agent.budget_ledger import BudgetLedger
from app.agent.cancel import Cancelled
from app.agent.events import RunEvent
from app.agent.role_routing import select_route
from app.agent.tasks import Task
from app.storage.run_tree_store import apply_usage, usage_receipt
from app.tools.registry import ToolExecutionError
from app.util.redact import redact


TERMINAL = {"succeeded", "blocked", "failed", "cancelled", "interrupted", "budget_exhausted", "timed_out"}
_usage_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tree-usage")
_log = logging.getLogger(__name__)


class RunTree:
    # One wait before a question, one isolated decision, then a follow-up wait.
    # The final-only reserve is unavailable while the child is still running.
    coordination_rounds = 3

    def __init__(self, manager, settings):
        self.owner, self.settings = manager, settings
        self.config = cfg = settings.tree_budget
        manager.max_parallel = min(manager.max_parallel, cfg.max_running)
        manager.max_agents = min(manager.max_agents, cfg.max_agents_total)
        manager.model_limit = manager.rounds_left = min(manager.model_limit, cfg.max_model_rounds)
        manager.tool_limit = manager.tools_left = min(manager.tool_limit, cfg.max_tool_calls)
        manager.timeout = min(manager.timeout, cfg.timeout_seconds)
        manager.deadline = min(manager.deadline, time.monotonic() + manager.timeout)
        self.limits = dict(rounds=manager.model_limit, tools=manager.tool_limit, tokens=cfg.max_total_tokens)
        self.reserve = dict(rounds=cfg.reserve_root_rounds, tools=cfg.reserve_root_tools, tokens=cfg.reserve_root_tokens)
        if any(self.reserve[k] >= value for k, value in self.limits.items()):
            raise ValueError("tree_budget 根收尾预留必须小于会话实际额度")
        self.ledger = BudgetLedger(self.limits, self.reserve, manager.max_agents, cfg.max_depth)
        self.thread = threading.get_ident()
        self.journal = None
        self.revision = 0
        self.nodes = {"root": dict(parent_node_id=None, depth=0, state="running", role="root", task_id=None,
                                  node_id="root", lease_id="root", can_delegate=True, attempt_no=1, auth_revision=0,
                                  allocation=self.limits, actual_profile=getattr(manager.llm, "profile_name", None))}
        self.routes = {}
        self.inflight = {}
        self.requests = queue.SimpleQueue()
        self.pending = deque()
        self.batches = {}
        self.branches = deque()
        self.waiting = {}
        self.nested = False
        self.busy = False
        self.peak = 0
        self.closed = False
        self._completion_lock = threading.Lock()
        self._closing = False
        self._late = []
        self.receipts = {}
        self.usage_conflicts = {}
        self.pending_reconciliation = {}
        self.revoked = threading.Event()
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self.unknown = {}
        self.rejections = []
        match = re.search(r"(?:指定模型|使用模型|model_profile)\s*[:：=]\s*([\w.-]+)", manager.context)
        self.explicit_profile = match[1] if match else None
        self.outcome = None
        self._frozen_branches = set()

    def start(self, journal):
        saved = journal.store.load_run_tree(journal.session_id, journal.root)
        if saved:
            self.revision, state = saved
            if state["workspace"] != str(self.owner.workspace) or state["limits"] != self.limits or state["reserve"] != self.reserve:
                raise ValueError("运行树预算或工作区已变化，禁止自动续接")
            if state["ledger"]["max_agents"] > self.owner.max_agents or state["ledger"]["max_depth"] > self.config.max_depth:
                raise ValueError("运行树授权已收紧，必须重新确认")
            self.ledger = BudgetLedger.restore(state["ledger"])
            self.ledger.assert_conserved()
            self.nodes, self.inflight = state["nodes"], state["inflight"]
            if state["plan_revision"] != journal.store.collaboration_head(journal.session_id, journal.root)["plan_revision"]:
                raise ValueError("运行树和计划修订不一致")
            self.unknown = state["unknown"]
            self.receipts = state.get("receipts", {})
            self.usage_conflicts = state.get("usage_conflicts", {})
            self.rejections = state["rejections"]
            self.peak = state["peak"]
            self.usage = state["usage"]
            self.owner.deadline = min(self.owner.deadline, time.monotonic() + self.owner.checkpoint_seconds_left(state["clock"]))
            if self.ledger.paused or time.monotonic() >= self.owner.deadline:
                raise ValueError("运行树额度暂停或已过期")
            for rid in list(self.inflight):
                self.ledger.freeze(rid, "interrupted")
                self.unknown[rid] = self.inflight.pop(rid)
            for sid in sorted(self.nodes, key=lambda s: -self.nodes[s]["depth"]):
                node = self.nodes[sid]
                if sid != "root" and node["state"] not in TERMINAL:
                    node["state"] = "interrupted"
                    self.ledger.close_lease(sid)
                    if node["depth"] == 2:
                        self._task_done(node, "interrupted")
            self.nodes["root"]["state"] = "running"
        self.journal = journal
        self.nodes["root"]["deadline"] = time.time() + self.owner.deadline - time.monotonic()
        self.owner._schedule_deadline()
        self.save("tree.restored" if saved else "tree.started")

    def _project(self):
        balance = self.ledger.available("root", final=True)
        self.owner.rounds_left, self.owner.tools_left = balance["rounds"], balance["tools"]

    def _accounting(self):
        return dict(inflight=self.inflight, unknown=self.unknown, usage=self.usage,
                    receipts=self.receipts, usage_conflicts=self.usage_conflicts)

    def save(self, kind, rid=None, *, candidate=None, event=None):
        if threading.get_ident() != self.thread or self.closed:
            raise RuntimeError("only the active root may checkpoint a tree")
        self.ledger.assert_conserved()
        self._project()
        leases = {}
        for sid, node in self.nodes.items():
            remaining = dict(rounds=0, tools=0, tokens=0) if node["state"] in TERMINAL and sid != "root" else self.ledger.available(sid)
            leases[sid] = dict(remaining=remaining, allocation=node["allocation"], state=node["state"])
        revision = self.revision + 1
        group = self.owner.group
        plan_revision = group.revision if group else self.journal.store.collaboration_head(
            self.journal.session_id, self.journal.root)["plan_revision"]
        if event:
            plan_revision += 1
        state = dict(nodes=self.nodes, leases=leases, ledger=self.ledger.snapshot(), limits=self.limits,
                     reserve=self.reserve, clock=self.owner.budget_snapshot(), workspace=str(self.owner.workspace),
                     **self._accounting(), rejections=self.rejections,
                     peak=self.peak, plan_revision=plan_revision, started=self.owner.started)
        entry = dict(root=self.journal.root, epoch=self.journal.epoch, revision=revision, operation_id=uuid4().hex,
                     kind=kind, request_id=rid, state=state, plan_revision=plan_revision)
        self.journal.commit(event, candidate, tree_entry=entry)
        self.revision = revision
        if kind.startswith("route.") or kind in {"node.suspended", "node.resumed", "tree.closed", "tree.restored"}:
            node = self.nodes.get(rid, {})
            self.owner._emit(RunEvent("tree_update", payload=dict(transition=kind, depth=node.get("depth"),
                role=node.get("role"), profile=node.get("actual_profile"), used=self.ledger.used,
                frozen=self.ledger.frozen, peak=self.peak, revision=revision)))
        if self.ledger.paused:
            self.owner._expire_budget("budget_exhausted: 实际用量超过预留，已暂停派发")

    def active(self):
        return sum(not c.done.is_set() and self.nodes.get(s, {}).get("state") != "waiting_children"
                   for s, c in self.owner.children.items())

    def route(self, role, instruction, tools):
        profiles = self.settings.role_profiles if self.settings.role_routing else {}
        try:
            return select_route(self.owner.llm, role, profiles, explicit=self.explicit_profile, required_tools=bool(tools),
                                context_chars=len(instruction) + len(self.owner.context))
        except ValueError as exc:
            self.rejections.append(dict(role=role, reason=str(exc)[:80], candidates=profiles.get(role, []), sent=False))
            self.save("route.rejected")
            raise ToolExecutionError(f"route.rejected: {role}: {exc}") from exc

    def _node(self, sid, parent, task_id, role, route, tools, allocation, timeout, scope=(), coordinator=False):
        prior = [s for s, n in self.nodes.items() if task_id and n["task_id"] == task_id]
        return dict(node_id=sid, lease_id=sid, parent_node_id=parent, depth=self.nodes[parent]["depth"] + 1, task_id=task_id,
                    attempt_no=len(prior)+1, retry_of=prior[-1] if prior else None, role=role, state="queued",
                    can_delegate=coordinator, scope=list(scope), effective_tools=sorted(tools), allocation=allocation,
                    requested_profile=route.requested_profile, actual_profile=route.actual_profile,
                    route_reason=route.reason, deadline=time.time() + timeout, sent=False, auth_revision=0)

    def admit(self, sid, child, task_id, coordinator, route):
        spec = child.spec
        if sid not in self.nodes:
            free = self.ledger.available("root")
            slots = max(1, self.owner.max_parallel - self.active())
            # The last worker must still be able to ask its parent for help.
            # This is ordinary balance, separate from the final-only reserve.
            from app.agent.collaboration import MAX_DECISION_TOKENS
            cfg = getattr(getattr(self.owner.llm, "_adapter", None), "_cfg", None)
            output = getattr(cfg, "max_tokens", None) or 1024
            coordination = min(MAX_DECISION_TOKENS + output, free["tokens"] // (slots + 1))
            coordination = max(coordination, output + 1)
            allocation = dict(rounds=spec.max_steps, tools=spec.max_tool_calls,
                              tokens=(free["tokens"] - coordination) // slots)
            for key, minimum in dict(rounds=self.coordination_rounds, tools=1, tokens=coordination).items():
                if allocation[key] <= 0 or allocation[key] + minimum > free[key]:
                    raise ToolExecutionError(f"budget_exhausted: {key}")
            try:
                self.ledger.reserve_batch("root", {sid: allocation}, sid)
            except ValueError as exc:
                raise ToolExecutionError(f"budget_exhausted: {exc}") from exc
            self.nodes[sid] = self._node(sid, "root", task_id, spec.role, route, spec.tools, allocation,
                                         spec.timeout_seconds, spec.file_scope, coordinator)
        self.routes[sid] = route
        self.nodes[sid]["state"] = "running"
        self._project()

    def check_send(self, sid):
        self.owner.cancel.raise_if_cancelled()
        if self.owner._closed or self.closed or time.monotonic() >= self.owner.deadline:
            raise Cancelled("tree stopped")
        if sid != "root":
            child = self.owner.children[sid]
            child.token.raise_if_cancelled()
            if (not self.owner.allowed or sid in self._frozen_branches or self.revoked.is_set()
                    or child.closed or self.owner.cancel.has_steering
                    or time.time() >= self.nodes[sid]["deadline"]):
                raise Cancelled("authorization changed")
            self.routes[sid].recheck()

    def _submit(self, sid, action, data, cancel=None, *, asynchronous=False):
        if self.closed:
            raise Cancelled("tree stopped")
        if threading.get_ident() == self.thread:
            return self._execute(sid, action, data)
        done, result = threading.Event(), []
        self.requests.put((sid, action, data, done, result))
        self.owner.wakeup.notify()
        if asynchronous:
            return
        token = cancel or self.owner.children[sid].token
        with token.callback(done.set):
            done.wait(max(0, self.owner.deadline - time.monotonic()))
        token.raise_if_cancelled()
        if not result:
            raise Cancelled("tree request expired")
        if isinstance(result[0], Exception):
            raise result[0]
        return result[0]

    def begin(self, sid, tokens, decision, cancel):
        if threading.get_ident() == self.thread:
            while not self._permit(sid):
                observed = self.owner.wakeup.generation()
                self.owner.pump()
                self.check_send(sid)
                if not self._permit(sid):
                    self.owner.wakeup.wait_until_changed(observed, self.owner.next_deadline())
        return self._submit(sid, "begin", (tokens, decision), cancel)

    def _permit(self, sid):
        profile = self.nodes[sid]["actual_profile"]
        return (len(self.inflight) < self.owner.max_parallel and
                sum(self.nodes[s]["actual_profile"] == profile for s in self.inflight.values()) < self.config.max_per_model)

    def complete(self, sid, rid, usage, provider):
        receipt = usage_receipt(sid, usage, provider)
        with self._completion_lock:
            if self.closed:
                if receipt is None:
                    return
                future = _usage_writer.submit(self._reconcile, rid, receipt)
            elif self._closing:
                if receipt is not None:
                    self._late.append((rid, receipt))
                return
            elif threading.get_ident() != self.thread:
                return self._submit(sid, "complete", (rid, receipt), asynchronous=True)
            else:
                future = None
        if future is not None:
            return future.result()
        return self._execute(sid, "complete", (rid, receipt))

    def _receipt(self, rid, receipt):
        if self.receipts[rid] != receipt:
            _log.warning("conflicting usage for request %s", rid)
            return None
        return copy.deepcopy(receipt)

    def _reconcile(self, rid, receipt):
        # Only the serialized usage writer touches closed-tree accounting.
        sid = receipt["node_id"]
        if self.unknown.get(rid) != sid and self.receipts.get(rid, {}).get("node_id") != sid:
            return
        journal = self.journal
        counts = receipt["counts"]
        provider = "anthropic" if "cache_read_input_tokens" in counts else None
        try:
            revision, state, ledger = journal.store.reconcile_tree_usage(
                journal.session_id, journal.root, journal.epoch, self.revision, sid, rid, counts, provider)
        except Exception:
            self.pending_reconciliation[rid] = receipt
            _log.exception("usage pending reconciliation for request %s", rid)
            return
        self.revision, self.ledger = revision, ledger
        self.usage, self.unknown = state["usage"], state["unknown"]
        self.receipts, self.usage_conflicts = state["receipts"], state["usage_conflicts"]
        self.pending_reconciliation.pop(rid, None)
        self._project()
        return self._receipt(rid, receipt)

    def tool(self, sid):
        self._submit(sid, "tool", None)
        self.check_send(sid)

    def _execute(self, sid, action, data):
        if action == "complete":
            rid, receipt = data
            owner = self.inflight.get(rid) or self.unknown.get(rid) or self.receipts.get(rid, {}).get("node_id")
            if not sid or owner != sid:
                return
            if receipt is None:
                if rid not in self.inflight:
                    return
                self.unknown[rid] = self.inflight.pop(rid)
                self.ledger.freeze(rid, "usage_unknown")
                self.save("route.failed", rid)
            else:
                before = self.ledger.snapshot()
                kind = apply_usage(self._accounting(), self.ledger, rid, receipt)
                if kind:
                    try:
                        self.save(kind, rid)
                    except Exception:
                        self.pending_reconciliation[rid] = receipt
                        if kind == "request.settled":
                            self.ledger = BudgetLedger.restore(before)
                            if rid not in {e[1] for e in before["events"] if e[0] == "freeze"}:
                                self.ledger.freeze(rid, "usage_unknown")
                            self.unknown[rid] = sid
                            self.receipts.pop(rid)
                            for key in self.usage:
                                self.usage[key] -= receipt["counts"][key]
                            self._project()
                        else:
                            self.usage_conflicts[rid].pop()
                        raise
            self.owner.wakeup.notify()
            return self._receipt(rid, receipt) if receipt else None
        self.check_send(sid)
        if action == "delegate":
            return self._delegate(sid, *data)
        rid = uuid4().hex
        tool = action == "tool"
        vector = {"tools": 1} if tool else dict(rounds=1, tokens=data[0])
        final = (sid == "root" and (tool or not data[1]) and not self.active() and not self.branches
                 and len(self.nodes) > 1)
        try:
            balance = self.ledger.available(sid, final=final)
            for dimension, amount in vector.items():
                if balance[dimension] < amount:
                    raise ValueError(f"insufficient budget: {dimension}")
            self.ledger.begin_request(sid, rid, vector, final=final)
        except ValueError as exc:
            if sid == "root" and not (not tool and data[1]):
                self.owner._expire_budget(f"budget_exhausted: {exc}")
            raise Cancelled(f"budget_exhausted: {exc}", reason="budget_exhausted") from exc
        if tool:
            self.ledger.settle(rid, vector)
        else:
            if data[1]:
                self.owner.collaboration.box.stats["decisions"] += 1
            self.inflight[rid] = sid
            self.nodes[sid]["sent"] = True
            self.peak = max(self.peak, len(self.inflight))
        self.save("tool.charged" if tool else "request.started", rid)
        return rid

    def pump(self):
        if not self.journal or self.closed or self.busy or self.journal.failed:
            return
        self.busy = True
        try:
            if self.revoked.is_set():
                for sid, node in list(self.nodes.items()):
                    if node["depth"] == 1 and node["state"] not in TERMINAL:
                        self.revoke(sid)
                self.revoked.clear()
                self.save("authorization.revoked")
            self._drain()
            self._advance()
        finally:
            self.busy = False

    def _drain(self):
        while not self.requests.empty():
            self.pending.append(self.requests.get_nowait())
        for _ in range(len(self.pending)):
            req = self.pending.popleft()
            sid, action, data, done, result = req
            if done.is_set():
                continue
            if action == "begin" and not self._permit(sid) and not self.owner._closed:
                self.pending.append(req)
                continue
            try:
                if action == "join":
                    self.check_send(sid)
                    batch = next((b for b in self.branches if b["parent"] == sid and b["batch"] == data), None)
                    if not batch:
                        raise Cancelled("unknown tree batch")
                    self.waiting[sid] = req
                    child = self.owner.children[sid]
                    node = self.nodes[sid]
                    node["state"] = "waiting_children"
                    node["continuation"] = dict(batch_id=data, pending=list(batch["nodes"]),
                        task=redact(child.spec.instruction)[:1000], remaining=self.ledger.available(sid),
                        constraints=[redact(s)[:500] for s in self.owner.collaboration.constraints[-4:]])
                    self.save("node.suspended")
                    continue
                result.append(self._execute(sid, action, data))
            except (Cancelled, ValueError, ToolExecutionError) as exc:
                result.append(exc)
            done.set()

    def request_subtasks(self, sid, call_id, args):
        try:
            return self._submit(sid, "delegate", (call_id, args))
        except (ValueError, ToolExecutionError) as exc:
            return {"status": "rejected", "reason": str(exc)[:200]}

    def join(self, sid, batch):
        return self._submit(sid, "join", batch)

    def _delegate(self, sid, call_id, args):
        parent = self.nodes[sid]
        owner = self.owner
        if not (self.nested and parent["can_delegate"] and parent["depth"] == 1 and owner.allowed
                and owner.children[sid].spec.read_only and parent["state"] == "running"):
            raise ValueError("delegation_not_authorized")
        if (sid, call_id) in self.batches:
            return self.batches[sid, call_id]
        if any(parent_id == sid for parent_id, _ in self.batches):
            raise ValueError("branch_already_delegated")
        if any(b["parent"] == sid for b in self.branches):
            raise ValueError("batch_already_open")
        if owner.group.peers and owner.group.peers.involves_wait(sid):
            raise ValueError("wait_conflict")
        tasks = args["tasks"]
        if not 1 <= len(tasks) <= 2 or len(tasks) + len(self.nodes) - 1 > owner.max_agents:
            raise ValueError("node_limit")
        tools = set(parent["effective_tools"]) & {"read_file", "read_files", "code_search", "list_dir"}
        if not tools:
            raise ValueError("empty_permission_intersection")
        balance = self.ledger.available(sid)
        size = len(tasks)
        allocation = dict(rounds=(balance["rounds"] - 1) // size, tools=balance["tools"] // size,
                          tokens=balance["tokens"] // (size + 1))
        if min(allocation.values()) < 1:
            raise ValueError("insufficient_branch_budget")
        batch = uuid4().hex
        specs, allocations, nodes, routes = {}, {}, {}, {}
        candidate = copy.deepcopy(owner.plan_store)
        timeout = min(parent["deadline"] - time.time(), owner.deadline - time.monotonic())
        if timeout <= 0:
            raise ValueError("expired_branch")
        for task in tasks:
            if (set(task) != {"key", "role", "instruction"} or task["role"] not in {"research", "reviewer"}
                    or not re.fullmatch(r"[\w-]{1,48}", task["key"]) or not task["instruction"].strip()):
                raise ValueError("invalid_leaf")
            key = f"{parent['task_id']}:{batch[:10]}:{task['key']}"
            if candidate.get(key):
                raise ValueError("duplicate_task")
            leaf = f"{owner.run_id}-{uuid4().hex[:12]}"
            role = task["role"]
            if redact(task["instruction"]) != task["instruction"]:
                raise ValueError("sensitive_leaf_instruction")
            route = self.route(role, task["instruction"], tools)
            routes[leaf] = route
            allocations[leaf] = allocation.copy()
            nodes[leaf] = self._node(leaf, sid, key, role, route, tools, allocation, timeout, parent["scope"])
            specs[leaf] = dict(instruction=task["instruction"], role=role, max_steps=allocation["rounds"],
                max_tool_calls=allocation["tools"], allowed_tools=sorted(tools), read_only=True, task_id=key,
                file_scope=parent["scope"], _leaf=leaf, context="仅核对分配的只读证据，不得更改工作区。")
            candidate.add(Task(key, redact(task["instruction"]), status="in_progress", execution={
                "executor": "tree_leaf", "owner_node": sid, "child_run_id": leaf, "batch_id": batch}))
        self.check_send(sid)
        self.ledger.reserve_batch(sid, allocations, batch)
        self.nodes.update(nodes)
        self.routes.update(routes)
        group = owner.group
        event = dict(root_run_id=owner.run_id, epoch=self.journal.epoch, message_id=batch,
            event_id=batch + ":plan.revised", attempt_id=sid, task_id=parent["task_id"], kind="plan.revised",
            payload=dict(schema_version=1, reason="只读子任务委派", affected=[n["task_id"] for n in nodes.values()],
                         base_revision=group.revision, revision=group.revision + 1))
        self.save("batch.reserved", batch, candidate=candidate, event=event)
        group.revision += 1
        try:
            owner.plan_store.install_candidate(candidate)
        except Exception:
            owner.cancel.cancel("tree_install_failed")
            owner.plan_store.restore(self.journal.store.load_tasks(self.journal.session_id))
            raise
        self.branches.append(dict(parent=sid, batch=batch, nodes=list(nodes), queue=deque(specs.items())))
        self.batches[sid, call_id] = dict(batch_id=batch, status="accepted")
        return self.batches[sid, call_id]

    def _task_done(self, node, status):
        store = self.owner.plan_store
        if store is not None and store.get(node["task_id"]):
            store.update_status(node["task_id"], "completed" if status == "succeeded" else "blocked",
                                note="只读调查：" + status, evidence=node.get("summary", ""))

    def _advance(self):
        owner = self.owner
        for branch in self.branches:
            sid = branch["parent"]
            c = owner.children[sid]
            if c.done.is_set() or c.token.cancelled or c.closed or owner._closed or sid in self._frozen_branches:
                for leaf in branch["nodes"]:
                    if leaf in owner.children:
                        owner.children[leaf].token.cancel()
                while branch["queue"]:
                    leaf, _ = branch["queue"].popleft()
                    self._finish(leaf, "cancelled")
        for sid in sorted(self.nodes, key=lambda s: -self.nodes[s]["depth"]):
            child = owner.children.get(sid)
            if not child or self.nodes[sid]["state"] in TERMINAL:
                continue
            if not child.done.is_set():
                if child.token.cancelled:
                    self.nodes[sid]["state"] = "cancelling"
                continue
            if any(n["parent_node_id"] == sid and n["state"] not in TERMINAL for n in self.nodes.values()):
                continue
            if sid in self.inflight.values():
                continue
            status = child.result.status
            if child.token.cancelled and status == "succeeded":
                status = child.result.status = "cancelled"
                child.result.output = ""
            if self.nodes[sid]["depth"] == 2:
                self.nodes[sid]["summary"] = redact(child.result.output or child.result.error or "")[:1500]
                owner._delivered.add(sid)
            self._finish(sid, status if status in TERMINAL else "failed")

        for branch in list(self.branches):
            if any(self.nodes[s]["state"] not in TERMINAL for s in branch["nodes"]):
                continue
            parent = branch["parent"]
            req = self.waiting.pop(parent, None)
            if req:
                if self.nodes[parent]["state"] not in TERMINAL:
                    self.nodes[parent]["state"] = "running"
                self.nodes[parent].pop("continuation", None)
                self.nodes[parent].setdefault("result_receipts", {})[branch["batch"]] = branch["nodes"]
                self.save("node.resumed", branch["batch"])
                req[-1].append([dict(node_id=s, role=self.nodes[s]["role"], status=self.nodes[s]["state"],
                    trust="unverified", summary=self.nodes[s].get("summary", "")) for s in branch["nodes"]])
                req[-2].set()
            self.branches.remove(branch)
        if owner._closed or owner.cancel.cancelled or owner.cancel.has_steering:
            return
        for _ in range(len(self.branches)):
            if self.active() >= owner.max_parallel:
                break
            branch = self.branches[0]
            self.branches.rotate(-1)
            if branch["parent"] not in self.waiting or not branch["queue"]:
                continue
            leaf, spec = branch["queue"].popleft()
            try:
                owner.spawn(**spec, timeout_seconds=self.nodes[leaf]["deadline"] - time.time())
            except (ValueError, ToolExecutionError, OSError, RuntimeError) as exc:
                if self.journal.failed:
                    raise
                self.nodes[leaf]["summary"] = "启动失败: " + type(exc).__name__
                self._finish(leaf, "failed")
                owner.wakeup.notify()

    def _finish(self, sid, status):
        node = self.nodes[sid]
        if node["state"] in TERMINAL:
            return
        self.ledger.close_lease(sid)
        node["state"] = status
        if node["depth"] == 2:
            self._task_done(node, status)
        self.save("node." + status, sid)

    def revoke(self, sid):
        for leaf, node in list(self.nodes.items()):
            if (leaf == sid or node["parent_node_id"] == sid) and node["state"] not in TERMINAL:
                self._frozen_branches.add(leaf)
                node["auth_revision"] = node.get("auth_revision", 0) + 1
                if leaf in self.owner.children:
                    self.owner.children[leaf].token.cancel()
        self.owner.wakeup.notify()

    def invalidate(self):
        # The steering producer must not touch SQLite or the owner's node map.
        self.revoked.set()
        self.owner.wakeup.notify()

    def shutdown(self):
        if self.closed or not self.journal or self.journal.failed:
            return
        # Close admission to the root queue before its last drain. Never hold
        # the gate over checkpoint I/O: callbacks may race or re-enter here.
        with self._completion_lock:
            self._closing = True
        self._drain()
        for rid in list(self.inflight):
            self.ledger.freeze(rid, "shutdown")
            self.unknown[rid] = self.inflight.pop(rid)
        self._advance()
        unresolved = [s for s, child in self.owner.children.items() if not child.done.is_set()]
        for sid in unresolved:
            if sid in self.nodes:
                self.nodes[sid]["state"] = "unresolved"
        self.nodes["root"]["state"] = ("unresolved" if unresolved else "cancelled" if self.owner.cancel.cancelled
            else "blocked" if self.owner.unresolved() or self.outcome not in (None, "completed", "succeeded") else "succeeded")
        self.save("tree.closed")
        with self._completion_lock:
            self.closed = True
            pending = [_usage_writer.submit(self._reconcile, rid, receipt) for rid, receipt in self._late]
            self._late.clear()
        for future in pending:
            future.result()
