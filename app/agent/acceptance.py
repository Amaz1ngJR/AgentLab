"""Task-scoped acceptance. Only runtime receipts can satisfy requirements."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from app.agent.turn_request import TestDirective, TurnRequest, clauses
from app.agent.task_snapshot import _version, write_paths
from app.agent.verification_command import parse_invocation


def verification_command(command: str) -> bool:
    return parse_invocation(command).executes_tests


def assess(*, blocked=(), checks=(), expected=0):
    """An empty or incomplete verifier report cannot satisfy a required check."""
    reasons = [item for item in blocked if item]
    if len(checks) < expected:
        reasons.append("缺少验证结果")
    if any(status != "pass" for status in checks):
        reasons.append("验证未通过")
    return "；".join(reasons) or None


@dataclass
class Acceptance:
    change: bool = False
    tests: bool = False
    read_only: bool = False
    files: dict = field(default_factory=dict)
    tested: dict = field(default_factory=dict)
    test_status: str = ""
    test_exit: int | None = None
    pending: dict = field(default_factory=dict)
    original: dict = field(default_factory=dict)
    failed_checks: list[str] = field(default_factory=list)
    revision: int = 0
    attempted_correction: bool = False

    @classmethod
    def start(cls, request, snapshot, *, continuing=False, commit_only=False):
        saved = snapshot.get("acceptance", {}) if continuing else {}
        current = cls(**{key: value for key, value in saved.items() if key in cls.__dataclass_fields__})
        if current.test_status == "pass" and not current.files:
            current.test_status = "stale"
        if commit_only:
            return cls(read_only=True)
        current.update(request)
        return current

    def snapshot(self):
        return {k: v for k, v in vars(self).items() if k != "attempted_correction"}

    def restrict_to_read_only(self):
        self.read_only = True
        self.change = self.tests = False

    def update(self, request):
        request = request if isinstance(request, TurnRequest) else TurnRequest.parse(request)
        if request.read_only:
            self.restrict_to_read_only()
            return
        if self.read_only or not request.clauses or request.clauses[0].question:
            return
        active = [c for c in request.clauses if not c.negative and not c.question]
        change = any(c.has("修复", "实现功能", "编辑文件") or
                     ("修改" in c.text and c.has("代码", "文件")) or
                     c.has_words("fix", "modify", "implement", "refactor") for c in active)
        self.change |= change
        directives = {c.test_directive for c in request.clauses}
        if TestDirective.WAIVED in directives:
            self.tests = False
        elif TestDirective.REQUIRED in directives:
            self.tests |= self.change or any(
                c.has("确保测试通过", "直到测试通过") or c.has_words("tests must pass", "test must pass")
                for c in active)

    def before_write(self, name, args):
        return {path: _version(path) for path in write_paths(name, args)}

    def changed(self, before, *, integrated=False):
        changed = {path: now for path, old in before.items() if (now := _version(path)) != old}
        if not changed and not integrated:
            return
        for path, version in changed.items():
            self.original.setdefault(path, before[path])
            if self.original[path] == version:
                self.files.pop(path, None)
            else:
                self.files[path] = version
        self.revision += 1
        if self.test_status:
            self.test_status = "stale"

    def delivery(self, receipt):
        if receipt.get("status") not in {"integrated", "parent_verified"} or receipt.get("already_integrated"):
            return False
        paths = receipt.get("changed_files") or []
        if not paths:
            return False
        self.changed({}, integrated=True)
        self.files.update({p: _version(p) for p in paths})
        for check in receipt.get("verification", []):
            self.command("shell", check, check.get("exit_code"), set(), check.get("error"))
        return True

    def command(self, name, args, exit_code, sessions, error):
        sid = args.get("session_id")
        if sid is not None and not isinstance(sid, str):
            return
        pending = self.pending.get(sid)
        if name in {"exec_command", "shell", "terminal_open"}:
            command = str(args.get("command") or args.get("cmd") or "")
            if not verification_command(command):
                return
            identity = f"{args.get('cwd') or '.'}\n{command}"
            pending = (self.revision, hashlib.sha256(identity.encode()).hexdigest())
        if not pending:
            return
        version, key = pending
        if sessions:
            self.pending.update(dict.fromkeys(sessions, pending))
        if exit_code is not None or error:
            self.pending.pop(sid, None)
        self.test_exit = exit_code
        self.test_status = ("stale" if version != self.revision else "fail" if error else
                            "unknown" if exit_code is None else "pass" if exit_code == 0 else "fail")
        self.tested = dict(self.files)
        if self.test_status == "fail" and key not in self.failed_checks:
            self.failed_checks.append(key)
        elif self.test_status == "pass" and key in self.failed_checks:
            self.failed_checks.remove(key)
        if self.test_status == "pass" and self.failed_checks:
            self.test_status = "unresolved"

    def problem(self, answer=""):
        if self.read_only:
            return None
        if any(_version(p) != v for p, v in self.tested.items()):
            self.test_status = "stale"
        changed = bool(self.files) and all(_version(p) == v for p, v in self.files.items())
        statements = clauses(answer)
        no_repro = (self.test_status == "pass"
                    and any(c.has("未复现", "无法复现", "已不存在") or c.has_words("not reproducible") for c in statements)
                    and any(c.has("复现条件", "复现步骤", "回归用例") or
                            c.has_words("pytest", "unittest", "reproduction", "test") for c in statements))
        claims_pass = any(("测试" in c.text and "通过" in c.text.partition("测试")[2]
                           and not c.has("未通过", "没有通过", "不通过"))
                          or c.has_words("tests passed", "test passed", "tests all passed", "test all passed")
                          for c in statements)
        reasons = []
        if self.change and not changed and not no_repro:
            reasons.append("没有已确认的文件写入或子任务集成记录")
        if (self.tests or claims_pass) and self.test_status != "pass":
            failed = "测试失败" + (f"，命令退出码为 {self.test_exit}" if self.test_exit is not None else "")
            reasons.append({"fail": failed, "stale": "验证后代码已变化，需重新测试",
                            "unresolved": "先前失败的测试尚未重新通过"}.get(
                self.test_status, "缺少可核对的测试退出结果"))
        if reasons and changed:
            reasons.insert(0, "已有变更")
        return assess(blocked=reasons)

    def correction(self, problem, can_retry, tools):
        if not can_retry or self.attempted_correction or not (self.change or self.tests):
            return None
        names = {t["name"] for t in tools or ()}
        if not names.intersection({"shell", "exec_command", "apply_patch", "edit_file", "write_file"}):
            return None
        self.attempted_correction = True
        return {"role": "user", "_agentlab_turn_guidance": True,
                "content": f"验收未通过：{problem}。只在原授权范围内补齐证据，不重复写入；"
                           "若问题已不存在，提供复现条件和实际检查结果。无法继续请说明阻塞原因。"}
