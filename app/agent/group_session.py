"""One run, one owner. Child threads only enqueue requests and await their own receipt."""
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.agent.events import RunEvent
from app.agent.group_tools import FINDINGS, PLAN, bind_tools


@dataclass
class Request:
    sid: str
    name: str
    args: dict
    deadline: float
    done: threading.Event = field(default_factory=threading.Event)
    result: dict = field(default_factory=dict)


class GroupSession:
    def __init__(self, owner, config):
        self.owner, self.config = owner, config
        self.queue = queue.SimpleQueue()
        self.waits = {}
        self.members = {}
        self.incoming = {}
        self.peers = self.findings = self.plan = None
        self.revision = 0
        self.journal = None
        self.publication_id = None
        if config.peer_messages:
            from app.agent.peer_router import PeerRouter
            self.peers = PeerRouter(config, owner.max_parallel, self.emit)
        if config.shared_findings:
            from app.agent.findings import Findings
            self.findings = Findings(self.emit, self.resolve)
            self.findings.register("parent", None, owner.workspace)
        if config.dynamic_plan and owner.plan_store is not None:
            from app.agent.plan_patch import PlanController
            self.plan = PlanController(self, owner.plan_store)

    def start(self, journal):
        self.journal = journal
        store, session, root = journal.store, journal.session_id, journal.root
        self.revision = store.collaboration_head(session, root)["plan_revision"]
        if self.findings:
            store.rebuild_findings(session, root)
        cursor = 0
        while cursor < journal.seq:
            rows = store.load_collaboration_events(session, root, after_seq=cursor)
            if not rows:
                raise ValueError("missing collaboration events")
            for row in rows:
                if row["seq"] != cursor + 1 or row["payload"].get("schema_version") != 1:
                    raise ValueError("invalid collaboration history")
                cursor += 1
                if self.peers and row["kind"] == "peer.accepted":
                    self.peers.previous_sends += 1
                if self.plan and row["kind"].startswith("plan."):
                    self.plan.restore(row)
                if self.findings and row["kind"].startswith("finding."):
                    self.findings.restore(row["attempt_id"], row["message_id"], row["kind"],
                                          row["payload"], cursor, row["task_id"])

    def resolve(self, sid, path):
        from app.config.loader import use_workspace_root
        from app.tools.builtin.files import WorkspacePathError, _resolve_within_workspace

        child = self.owner.children.get(sid)
        root = child.worktree.path if child and child.worktree else self.owner.workspace
        available = set(child.spec.tools) if child else {t.name for t in self.owner.tools.all()}
        if Path(path).is_absolute() or path.startswith("~"):
            raise ValueError("unreadable evidence")
        with use_workspace_root(root):
            try:
                target = _resolve_within_workspace(path)
            except (OSError, RuntimeError, ValueError, WorkspacePathError) as exc:
                raise ValueError("outside workspace") from exc
            if any(p.casefold() == ".git" for p in target.relative_to(root).parts):
                raise ValueError("metadata path")
            for name in available.intersection({"read_file", "read_files"}):
                tool = self.owner.tools.get(name)
                request = {"path": path, "offset": 1, "limit": 1, "column_offset": 0}
                args = request if name == "read_file" else {"requests": [request]}
                if tool and not tool.approval_action(args):
                    return target
        raise ValueError("read approval required")

    def register(self, channel, child, task_id):
        sid = channel.sid
        self.members[sid] = channel
        self.incoming[sid] = threading.Event()
        if self.peers:
            parent = self.owner.tree.nodes[sid]["parent_node_id"] if self.owner.tree else "root"
            self.peers.register(sid, child.spec.role, task_id, channel.deadline, parent=parent)
        if self.findings:
            self.findings.register(sid, task_id, child.worktree.path if child.worktree else self.owner.workspace)

    def emit(self, sid, mid, kind, payload):
        seq = self.journal.append(mid, sid, kind, payload)
        if kind == "peer.accepted":
            self.incoming[payload["recipient_id"]].set()
        if kind.startswith(("peer.", "plan.")):
            self._notify(sid, mid, kind, seq)
        return seq

    def _notify(self, sid, mid, kind, seq):
        self.owner._emit(RunEvent("collaboration_update", payload={"transition": kind, "seq": seq,
            "task_id": self.owner.collaboration.tasks.get(sid, (None,))[0], "message_id": mid}))

    def request(self, channel, name, args, *, asynchronous=False):
        # Worker side. Never hold a channel lock across a checkpoint or a model call.
        deadline = channel.deadline
        if name == "wait_peer_reply":
            cap = self.config.peer_wait_seconds
            deadline = min(deadline, time.monotonic() + min(args.get("timeout_seconds", cap), cap))
        req = Request(channel.sid, name, args, deadline)
        self.queue.put(req)
        self.owner.wakeup.notify()
        if asynchronous:
            return
        with channel.token.callback(req.done.set):
            # Zero is a nonblocking inbox check on the owner, not a skipped check.
            until = channel.deadline if name == "wait_peer_reply" and args.get("timeout_seconds") == 0 else deadline
            if not req.done.wait(max(0, until - time.monotonic())):
                # An uninterruptible parent SDK call must not extend a child wait.
                # Leave the request for the next owner pump to clear its edge.
                self.owner.wakeup.notify()
                return {"status": "timeout"}
        channel.token.raise_if_cancelled()
        return req.result

    def parent_tools(self):
        def execute(name, args):
            self.owner.charge_parent_tool()
            self.owner.start_collaboration()
            if name in PLAN:
                return self.plan.execute(name, args)
            return self.findings.execute("parent", name, args, self.revision, call_id=self.publication_id)
        return bind_tools(self.config, execute, parent=True, planned=self.plan is not None)

    def _execute(self, req):
        sid, name, args = req.sid, req.name, req.args
        if name == "_consume":
            self.peers.consume(sid, args["ids"])
            return {}
        if sid not in self.members or self.members[sid].token.cancelled:
            return {"status": "cancelled"}
        if name != "wait_peer_reply" and time.monotonic() >= req.deadline:
            return {"status": "timeout"}
        if name == "_incoming":
            self.incoming[sid].clear()
            page = self.peers.before_model(sid)
            if len(page["messages"]) == 5:
                self.incoming[sid].set()
            return page
        if name in FINDINGS:
            return self.findings.execute(sid, name, args, self.revision)
        if name == "propose_plan_change":
            if not self.plan or not self.owner.collaboration.tasks[sid][0]:
                return {"status": "plan_unavailable"}
            return self.plan.propose(sid, args)
        if name == "wait_peer_reply":
            self.waits[sid] = req
            return None
        return self.peers.execute(sid, name, args)

    def _close(self, sid):
        if self.members.pop(sid, None) and self.peers:
            self.peers.close(sid)

    def pump(self):
        if not self.journal or self.journal.failed or not self.journal.lease.is_locked:
            return
        # Drain receipts before closing the corresponding inbox. A completed
        # target is removed before validating a new send, never retargeted.
        batch = []
        for _ in range(64):
            try:
                batch.append(self.queue.get_nowait())
            except queue.Empty:
                break
        if not self.queue.empty():
            self.owner.wakeup.notify()
        for req in batch:
            if req.name == "_consume":
                self._execute(req)
        for sid, channel in list(self.members.items()):
            child = self.owner.children.get(sid)
            if not child or child.done.is_set() or child.closed or channel.token.cancelled or time.monotonic() >= channel.deadline:
                self._close(sid)
        for req in batch:
            if req.name == "_consume":
                continue
            try:
                if req.name == "wait_peer_reply" and req.sid in self.waits:
                    self.peers.cancel_wait(req.sid)
                    self.waits.pop(req.sid)
                result = self._execute(req)
            except (ValueError, KeyError, TypeError, OSError):
                result = {"status": "invalid_request"}
            if result is not None:
                req.result = result
                req.done.set()
        with self.owner.collaboration.box.condition:
            waiting = set(self.owner.collaboration.box.pending)
        if self.owner.tree:
            waiting.update(self.owner.tree.waiting)
        for sid, req in list(self.waits.items()):
            if sid not in self.members or self.owner.cancel.has_steering or self.members[sid].token.has_steering:
                result = {"status": "cancelled"}
            else:
                result = self.peers.poll(sid, req.args["message_id"], req.deadline, waiting)
                if result is None and not req.result:
                    req.result = {"status": "waiting"}
                    self._notify(sid, req.args["message_id"], "peer.waiting", self.journal.seq)
            if result is not None:
                self.peers.cancel_wait(sid)
                del self.waits[sid]
                if req.result:
                    self._notify(sid, req.args["message_id"], "peer.wait_ended", self.journal.seq)
                req.result = result
                req.done.set()

    def next_deadline(self, deadline):
        if not self.waits:
            return deadline
        return min(deadline, *(r.deadline for r in self.waits.values()),
                   *(c.deadline for c in self.members.values()))
