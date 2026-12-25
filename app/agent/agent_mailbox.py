"""Run-local FIFO. Only the mailbox condition protects question transitions."""
from collections import Counter
from dataclasses import dataclass
from threading import Condition
from time import monotonic
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.agent.cancel import Cancelled


@dataclass(frozen=True)
class Question:
    run_id: str
    child_run_id: str
    question_id: str
    question: str
    evidence: str
    started: float
    deadline: float


@dataclass(frozen=True)
class Reply:
    question_id: str
    status: str
    content: str


class AgentMailbox:
    def __init__(self, run_id, config, clock=monotonic):
        self.run_id = run_id
        self.config = config
        self.clock = clock
        self.condition = Condition()
        self.pending = {}
        self.answering = set()
        self.replies = {}
        self.counts = Counter()
        self.notifications = []
        self.progress = {}
        self.next_report = {}
        self.stats = Counter()
        self.notify = lambda: None
        self.receipts = []

    def submit(self, sid, question, evidence, deadline, call_id=None):
        with self.condition:
            if sid in self.pending:
                raise ValueError("already waiting")
            now = self.clock()
            self.stats["questions"] += 1
            qid = f'q_{self.stats["questions"]}'
            if self.config.durable_messages:
                identity = uuid5(NAMESPACE_URL, f"{self.run_id}:{sid}:{call_id}") if call_id else uuid4()
                qid = "q_" + identity.hex
            q = Question(self.run_id, sid, qid, question, evidence,
                         now, min(deadline, now + self.config.question_timeout_seconds))
            self.pending[sid] = q
            self.notifications.append((q, None, 0))
            self.counts[sid] += 1
            if self.counts[sid] > self.config.max_questions_per_child:
                self.resolve(q, "budget_exhausted", "子级提问次数已用尽")
            self.condition.notify_all()
        self.notify()
        return q

    def acknowledge(self, q):
        with self.condition:
            self.receipts.append(q)
        self.notify()

    def take_receipts(self):
        with self.condition:
            receipts, self.receipts = self.receipts, []
            return receipts

    def claim(self):
        with self.condition:
            for q in list(self.pending.values()):
                if self.clock() >= q.deadline:
                    self.resolve(q, "expired", "等待超时")
                elif q not in self.answering:
                    self.answering.add(q)
                    return q
            return None

    def resolve(self, q, status, content):
        with self.condition:
            if self.pending.get(q.child_run_id) != q:
                return False
            now = self.clock()
            if status != "cancelled" and now >= q.deadline:
                status, content = "expired", "等待超时"
            reply = Reply(q.question_id, status, content)
            del self.pending[q.child_run_id]
            self.answering.discard(q)
            self.replies[q] = reply
            self.stats[status] += 1
            self.stats["wait_seconds"] += now - q.started
            self.notifications.append((q, reply, now - q.started))
            self.condition.notify_all()
            return True

    def receive(self, q, cancel):
        with cancel.callback(lambda: self.resolve(q, "cancelled", "")), self.condition:
            while q not in self.replies:
                left = q.deadline - self.clock()
                if left <= 0:
                    self.resolve(q, "expired", "等待超时")
                else:
                    self.condition.wait(left)
            reply = self.replies.pop(q)
            if reply.status == "cancelled":
                raise Cancelled()
            return reply

    def waiting(self, sid):
        with self.condition:
            return sid in self.pending

    def wake(self):
        with self.condition:
            self.condition.notify_all()
        self.notify()

    def wait(self, seconds=0):
        with self.condition:
            if seconds and not self.pending:
                self.condition.wait(seconds)
            return bool(self.pending)

    def report(self, sid, summary):
        with self.condition:
            count = self.progress.get(sid, ("", 0))[1]
            merged = count > 0 or self.clock() < self.next_report.get(sid, 0)
            self.stats["coalesced"] += int(merged)
            self.progress[sid] = summary, count + 1
            self.condition.notify_all()
        if not count:
            self.notify()
        return "coalesced" if merged else "accepted"

    def drain(self, finished):
        with self.condition:
            notices, self.notifications = self.notifications, []
            reports = {}
            now = self.clock()
            for sid in list(self.progress):
                if sid in finished or now >= self.next_report.get(sid, 0):
                    reports[sid] = self.progress.pop(sid)
                    self.next_report[sid] = now + self.config.progress_interval_seconds
            return notices, reports
