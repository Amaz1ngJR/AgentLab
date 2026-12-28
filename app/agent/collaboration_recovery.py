"""Owner-only journal and read-only recovery. Never replay tools or answers."""
import sqlite3
import time
from threading import Thread, get_ident

from app.agent.collaboration import display


class JournalError(RuntimeError):
    pass


class CollaborationJournal:
    def __init__(self, manager, store, session_id, checkpoint):
        self.manager = manager
        self.store = store
        self.session_id = session_id
        self.checkpoint = checkpoint
        self.root = manager.run_id
        self.thread = get_ident()
        self.last = {}
        self.seq = 0
        self.failed = False
        self.lease = store.collaboration_lock(session_id)
        try:
            self.lease.acquire(timeout=0)
        except TimeoutError as exc:
            raise JournalError("会话已有活动写入者，不能恢复协作") from exc
        try:
            self.epoch = store.start_collaboration_run(session_id, self.root, lease=self.lease)
            self.seq = store.collaboration_head(session_id, self.root)["last_seq"]
        except Exception as exc:
            self.close()
            raise JournalError("无法取得协作写入版本，未启动子任务") from exc

    def close(self):
        running = [child.done for child in self.manager.children.values() if not child.done.is_set()]
        if not running:
            self.lease.release()
            return

        def release_when_stopped():
            for done in running:
                done.wait()
            self.lease.release()

        Thread(target=release_when_stopped, daemon=True, name="agentlab-release-session").start()

    def current(self, epoch):
        return self.lease.is_locked and not self.failed and self.epoch == epoch

    def projection(self, q):
        kind, seq = self.last[q.question_id]
        return {"event_id": f"{q.question_id}:{kind}", "seq": seq, "epoch": self.epoch}

    def accept(self, q):
        if q.question_id not in self.last:
            self.record(q, "question.accepted", question=display(q.question), summary=True)

    def block(self, q, status):
        previous, _ = self.last[q.question_id]
        if previous not in {"blocked", "reply.invalidated"}:
            kind = "reply.invalidated" if previous == "reply.prepared" else "blocked"
            self.record(q, kind, status=status)

    def record(self, q, kind, **payload):
        self.append(q.question_id, q.child_run_id, kind, payload)

    def append(self, mid, sid, kind, payload, *, candidate=None, event_id=None):
        event = dict(root_run_id=self.root, epoch=self.epoch, message_id=mid,
                     event_id=event_id or f"{mid}:{kind}", attempt_id=sid, kind=kind,
                     task_id=self.manager.collaboration.tasks.get(sid, (None,))[0],
                     payload={"schema_version": 1, **payload})
        self.commit(event, candidate)
        self.last[mid] = kind, self.seq
        return self.seq

    def commit(self, event=None, candidate=None, *, tree_entry=None):
        if get_ident() != self.thread or self.failed or not self.lease.is_locked:
            raise JournalError(f"协作写入已停止，最后提交 seq={self.seq}")
        try:
            records = self.manager.records()
            if not records and candidate is None and self.manager.group and self.manager.group.plan:
                store = self.manager.group.plan.store
                for task in store.turn_tasks():
                    checkpoint = store.get(task.id).execution.get("plan_checkpoint")
                    if checkpoint and checkpoint["parent_run_id"] == self.root:
                        checkpoint["budget"] = self.manager.budget_snapshot()
            for retry in range(3):
                try:
                    options = {"candidate": candidate} if candidate is not None else {}
                    if tree_entry is not None:
                        options["tree_entry"] = tree_entry
                    if event is None:
                        self.checkpoint(records, **options)
                        return
                    seq = self.checkpoint(records, collaboration_event=event, **options)
                    break
                except sqlite3.OperationalError:
                    if retry == 2:
                        raise
                    time.sleep(0.025 * (retry + 1))
            if type(seq) is not int or seq != self.seq + 1:
                raise JournalError("协作事件序号不连续")
            self.seq = seq
        except Exception as exc:
            self.failed = True
            self.manager.cancel.cancel("collaboration_storage_failed")
            raise JournalError(f"协作存储失败，已停止派发，最后提交 seq={self.seq}") from exc


LABELS = {
    "question.accepted": "中断，问题未答",
    "decision.started": "决策结果未知，保留预留额度",
    "decision.escalated": "转交父级后中断，技术问题未答",
    "reply.prepared": "已答复，送达未知",
    "reply.consumed": "子任务已收到答复",
    "reply.invalidated": "答复已失效",
    "blocked": "已阻塞",
    "attempt.resumed": "已创建新尝试",
    "peer.accepted": "同级消息已中断，未确认接收",
    "peer.consumed": "同级消息已接收",
    "peer.undeliverable": "同级消息无法送达",
    "finding.published": "发现已记录，使用前须重新核对",
    "finding.invalidated": "发现已失效",
    "finding.withdrawn": "发现已撤回",
    "plan.proposed": "计划提案待审核",
    "plan.patched": "计划补丁已提交",
    "plan.revised": "编排计划已更新",
    "plan.rejected": "计划补丁已拒绝",
    "plan.superseded": "计划提案已失效",
}


def recover_collaboration(store, session_id, records, workspace):
    """Fold a verified prefix per root. Summaries are UI data, never model input."""
    children = {r["child_run_id"]: r for r in records}
    summaries, unsafe = [], False
    seen = set()
    for head in store.list_collaboration_runs(session_id):
        root = head["root_run_id"]
        cursor, latest = 0, {}
        try:
            if hasattr(store, "load_run_tree"):
                saved = store.load_run_tree(session_id, root)
                if saved:
                    from app.agent.budget_ledger import BudgetLedger
                    revision, state = saved
                    if state["workspace"] != str(workspace) or state["plan_revision"] != head["plan_revision"]:
                        raise ValueError("tree version mismatch")
                    ledger = BudgetLedger.restore(state["ledger"])
                    for rid in state["inflight"]:
                        ledger.freeze(rid, "interrupted")
                    pending = [n for n in state["nodes"].values() if n["state"] in
                               {"running", "queued", "waiting_children", "cancelling", "unresolved"}]
                    summaries.append(dict(root_run_id=root, seq=revision, tree=True,
                        incomplete=bool(pending or state["inflight"] or state["unknown"]),
                        started=state["started"], budget=state["clock"],
                        label=f"运行树 · {len(state['nodes'])-1} 个节点 · 待复核 {len(pending)} · "
                              f"已用 {ledger.used['tokens']} tokens，冻结 {ledger.frozen['tokens']} tokens"))
                    if ledger.paused:
                        unsafe = True
                elif any(r.get("tree_node") and r.get("parent_run_id") == root for r in records):
                    raise ValueError("missing run tree")
            while cursor < head["last_seq"]:
                page = store.load_collaboration_events(session_id, root, after_seq=cursor)
                if not page:
                    raise ValueError("missing events")
                for event in page:
                    sid, mid = event["attempt_id"], event["message_id"]
                    group = event["kind"].startswith(("peer.", "finding.", "plan."))
                    child = ({"parent_run_id": root, "parent_workspace": store.get_session(session_id)["workspace"]}
                             if group and sid == "parent" else children[sid])
                    prior = latest.get(mid, {})
                    if (event["seq"] != cursor + 1 or event["seq"] > head["last_seq"]
                            or event["payload"]["schema_version"] != 1 or event["kind"] not in LABELS
                            or child["parent_run_id"] != root or child["parent_workspace"] != str(workspace)
                            or (not group and prior.get("attempt_id", sid) != sid)
                            or not 0 < event["epoch"] <= head["epoch"]):
                        raise ValueError("unverified event")
                    cursor += 1
                    seen.add(sid)
                    item = latest.setdefault(mid, dict(root_run_id=root, attempt_id=sid, message_id=mid))
                    item.update(seq=cursor, kind=event["kind"], label=LABELS[event["kind"]])
                    # Preserve the original event. Execution and subsequent acceptance
                    # are separate facts, even when the parent adopted a failed writer.
                    if not group:
                        item.update(execution=child.get("status"), delivery=child.get("delivery_status"))
                    if group:
                        payload = event["payload"]
                        if event["kind"].startswith("plan."):
                            item["label"] += display(f" · {payload.get('reason', '')} · {payload.get('affected', [])}")
                            if event["kind"] in {"plan.patched", "plan.rejected"}:
                                latest.pop(payload.get("proposal_id"), None)
                        elif event["kind"] == "peer.accepted":
                            item["status"] = "interrupted"
                        else:
                            item.pop("status", None)
                    if event["kind"] == "reply.consumed" and child.get("status") == "interrupted":
                        item["label"] += "，无完成证明，请复核交付"
                    for key in ("question", "answer", "previous_attempt_id"):
                        if key in event["payload"]:
                            item[key] = display(event["payload"][key])
                    if (not child.get("spec", {}).get("read_only", True)
                            and child.get("delivery_status") not in {"integrated", "parent_verified", "no_changes"}):
                        item["review"] = child.get("changed_files") or child["spec"].get("file_scope", [])
                        item["workspace"] = child.get("workspace")
            if store.load_collaboration_events(session_id, root, after_seq=cursor, limit=1):
                raise ValueError("unexpected events beyond run head")
        except (KeyError, TypeError, ValueError, AttributeError, IndexError, AssertionError):
            unsafe = True
            summaries.append(dict(root_run_id=root, seq=cursor, label="协作记录异常，仅展示已验证部分，禁止续接"))
        summaries.extend(sorted(latest.values(), key=lambda item: item["seq"]))
    # A writer may have changed files and crashed before its first question.
    for sid, child in children.items():
        if sid in seen or not child.get("durable_messages"):
            continue
        if child.get("parent_workspace") != str(workspace):
            unsafe = True
        if (child.get("status") == "interrupted" or child.get("delivery_status") in
                {"applied_unverified", "pending_review"}):
            summaries.append(dict(root_run_id=child["parent_run_id"], attempt_id=sid, seq=0,
                                  label="未确认交付，请复核执行结果", workspace=child.get("workspace"),
                                  review=child.get("changed_files") or child.get("spec", {}).get("file_scope", [])))
    return summaries, unsafe
