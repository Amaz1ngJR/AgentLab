"""Run-local peer mail and wait graph, owned exclusively by the parent pump."""
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4


KINDS = ("note", "question", "answer")


@dataclass
class _Peer:
    ref: str
    role: str
    task_id: str
    deadline: float
    closed: bool = False
    parent: str = "root"


@dataclass
class _Message:
    mid: str
    sender: str
    recipient: str
    kind: str
    text: str
    reply_to: str
    accepted_at: float
    answer: str = ""
    consumed: bool = False
    failed: bool = False
    timed_out: bool = False
    offered: bool = False

    @property
    def pending(self):
        return self.kind == "question" and not self.answer and not self.failed


@dataclass(frozen=True)
class _Wait:
    mid: str
    target: str
    deadline: float
    start: int


def _reject(reason):
    return {"status": "rejected", "reason": reason}


class PeerRouter:
    def __init__(self, config, max_parallel, emit):
        self.config = config
        self.max_parallel = max_parallel
        self.emit = emit
        self._peers = {}
        self._refs = {}
        # The bounded log gives stable cursors even for non-prefix receipts.
        self._messages = {}
        self._waits = {}
        self.previous_sends = 0

    def register(self, sid, role, task_id, deadline, *, parent="root"):
        if sid in self._peers:
            raise ValueError("duplicate peer attempt")
        ref = "peer_" + uuid4().hex
        self._peers[sid] = _Peer(ref, role, task_id, deadline, parent=parent)
        self._refs[ref] = sid
        return ref

    def _active(self, sid):
        peer = self._peers.get(sid)
        return peer is not None and not peer.closed and monotonic() < peer.deadline

    def close(self, sid):
        if sid not in self._peers:
            return
        self._peers[sid].closed = True
        for source, wait in list(self._waits.items()):
            if sid in (source, wait.target):
                self.cancel_wait(source)
        for msg in self._messages.values():
            unread = msg.recipient == sid and not msg.consumed
            unresolved = msg.pending and sid in (msg.sender, msg.recipient)
            if not msg.failed and (unread or unresolved):
                reason = "target_closed" if msg.recipient == sid else "sender_closed"
                self.emit(msg.recipient, msg.mid, "peer.undeliverable", {"reason": reason})
                msg.failed = True

    def execute(self, sid, name, args):
        if not self._active(sid):
            return _reject("inactive_peer")
        if name == "list_peers" and not args:
            return {"status": "ok", "peers": [
                {"peer_ref": p.ref, "role": p.role, "task_id": p.task_id,
                 "status": "waiting" if other in self._waits else "active",
                 "allowed_kinds": list(KINDS)}
                for other, p in self._peers.items() if other != sid and self._active(other)
                and p.parent == self._peers[sid].parent
            ]}
        if name == "send_peer_message" and args.keys() <= {"peer_ref", "kind", "text", "reply_to"}:
            return self._send(sid, args)
        if name == "read_peer_messages" and args.keys() <= {"cursor", "limit"}:
            cursor, limit = args.get("cursor", 0), args.get("limit", 5)
            if type(cursor) is not int or cursor < 0 or type(limit) is not int or limit < 1:
                return _reject("invalid_page")
            inbox = [m for m in self._messages.values() if m.recipient == sid]
            page = inbox[cursor:cursor + min(limit, 10)]
            return self._result(page, next_cursor=cursor + len(page), has_more=cursor + len(page) < len(inbox))
        return _reject("invalid_request")

    def _send(self, sid, args):
        ref, kind, text = args.get("peer_ref"), args.get("kind"), args.get("text")
        target = self._refs.get(ref) if isinstance(ref, str) else None
        if target == sid or not self._active(target) or self._peers[sid].parent != self._peers[target].parent:
            return _reject("invalid_target")
        if kind not in KINDS or not isinstance(text, str) or not text.strip() or len(text) > 1500:
            return _reject("invalid_message")
        reply_to = args.get("reply_to", "")
        if kind == "answer":
            question = self._messages.get(reply_to) if isinstance(reply_to, str) else None
            if not question or not question.pending or (question.sender, question.recipient) != (target, sid):
                return _reject("invalid_reply")
        else:
            if "reply_to" in args:
                return _reject("invalid_reply")
            pending = [m for m in self._messages.values() if m.pending]
            if kind == "question" and sum(m.sender == sid for m in pending) >= 2:
                return _reject("too_many_questions")
            # Each open question owns a send slot; answers bypass the ordinary inbox.
            cost = 2 if kind == "question" else 1
            if self.previous_sends + len(self._messages) + len(pending) + cost > 100:
                return _reject("send_limit")
            unread = sum(m.recipient == target and m.kind != "answer" and not m.consumed and not m.failed
                         for m in self._messages.values())
            if unread >= self.config.max_unread_per_peer:
                return _reject("inbox_full")
        mid = uuid4().hex
        self.emit(sid, mid, "peer.accepted", {
            "recipient_id": target, "peer_ref": ref, "message_kind": kind,
            "text": text, "reply_to": reply_to,
        })
        self._messages[mid] = _Message(mid, sid, target, kind, text, reply_to, monotonic())
        if kind == "answer":
            question.answer = mid
        return {"status": "accepted", "message_id": mid}

    def _result(self, messages=(), status="ok", **extra):
        return {"status": status, "trust": "low", "messages": [
            {"message_id": m.mid, "peer_ref": self._peers[m.sender].ref, "kind": m.kind,
             "text": m.text, "reply_to": m.reply_to, "consumed": m.consumed,
             "undeliverable": m.failed} for m in messages
        ], **extra}

    def before_model(self, sid):
        page = []
        if self._active(sid):
            for msg in self._messages.values():
                if msg.recipient != sid or msg.failed or msg.consumed or msg.offered:
                    continue
                if msg.reply_to and (self._messages[msg.reply_to].timed_out or
                                     (sid in self._waits and self._waits[sid].mid == msg.reply_to)):
                    continue
                msg.offered = True
                page.append(msg)
                if len(page) == 5:
                    break
        return self._result(page)

    def consume(self, sid, ids):
        for mid in ids:
            msg = self._messages.get(mid)
            if msg and msg.recipient == sid and not msg.consumed and not msg.failed:
                self.emit(sid, mid, "peer.consumed", {"status": "consumed"})
                msg.consumed = True

    def cancel_wait(self, sid):
        self._waits.pop(sid, None)

    def involves_wait(self, sid):
        return sid in self._waits or any(wait.target == sid for wait in self._waits.values())

    def poll(self, sid, message_id, deadline, parent_waiting):
        keep = False
        try:
            result = self._poll(sid, message_id, deadline, parent_waiting)
            keep = result is None
            return result
        finally:
            if not keep:
                self.cancel_wait(sid)

    def _poll(self, sid, mid, deadline, parent_waiting):
        question = self._messages.get(mid) if isinstance(mid, str) else None
        wait = self._waits.get(sid)
        if not self._active(sid):
            return self._result(status="cancelled")
        if not question or question.sender != sid or question.kind != "question" or (wait and wait.mid != mid):
            return self._result(status="invalid_question")
        target = question.recipient
        now = monotonic()
        end = wait.deadline if wait else min(deadline, now + self.config.peer_wait_seconds,
                                             self._peers[sid].deadline, self._peers[target].deadline)
        answer = self._messages.get(question.answer)
        if answer and answer.consumed:
            return self._result(status="already_consumed", message_id=answer.mid)
        if not question.timed_out and answer and answer.accepted_at <= end:
            answer.offered = True
            return self._result([answer], "answer")
        if question.failed or not self._active(target):
            return self._result(status="target_closed")
        if question.timed_out or now >= end:
            question.timed_out = True
            return self._result(status="timeout")
        if wait:
            for msg in list(self._messages.values())[wait.start:]:
                if msg.recipient == sid and msg.pending and not msg.consumed:
                    msg.offered = True
                    return self._result([msg], "incoming_question", message_id=mid)

        path = [sid, target]
        while True:
            node = path[-1]
            if node == sid:
                return self._result(status="wait_cycle", path=[self._peers[n].ref for n in path])
            if node in parent_waiting:
                return self._result(status="parent_waiting")
            if node not in self._waits:
                break
            path.append(self._waits[node].target)
        if not wait:
            if len(set(self._waits) | parent_waiting | {sid}) >= self.max_parallel:
                return self._result(status="no_slots")
            self._waits[sid] = _Wait(mid, target, end, len(self._messages))
        return None
