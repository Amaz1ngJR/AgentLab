"""Task-scoped acceptance. Only runtime receipts can satisfy requirements."""
from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from app.agent.delegation_policy import read_only_requested
from app.agent.task_snapshot import _version


def verification_command(command: str) -> bool:
    """Reject echoed commands and compound commands whose final status can mask failure."""
    if not command or re.search(r"[;&|`\n]|\$\(", command):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if not words:
        return False
    if words[:2] in (["uv", "run"], ["poetry", "run"]):
        words = words[2:]
    if not words:
        return False
    exe = Path(words[0]).name.lower()
    if set(words[1:]) & {"--version", "--help", "-h", "--collect-only", "--co"}:
        return False
    if re.fullmatch(r"python[\d.]*", exe) and words[1:2] == ["-m"]:
        return words[2:3] in (["pytest"], ["unittest"])
    if exe in {"pytest", "py.test", "jest", "vitest"}:
        return True
    return (exe in {"npm", "pnpm", "yarn", "bun", "cargo", "go", "mvn", "gradle", "make", "dotnet"}
            and (words[1:2] == ["test"] or words[1:3] == ["run", "test"]))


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
        text = request.strip().lower().partition("```")[0].partition("[pasted text")[0]
        if read_only_requested(request):
            self.restrict_to_read_only()
            return
        if self.read_only or text.startswith(("如何", "怎么", "为什么", "解释", "how ", "why ", "请解释")):
            return
        clauses = [part for part in re.split(r"[，,。；;\n]", text)
                   if not re.match(r"\s*(?:请)?(?:不要|不用|无需|不必|禁止|do not|don't|without)", part)]
        intent = " ".join(clauses)
        wants_test = bool(re.search(r"测试|pytest|\btests?\b", intent))
        self.change |= bool(re.search(r"修复|修改(?:多个|这些|以下)?(?:代码|文件)|实现功能|编辑文件|"
                                     r"\b(?:fix|modify|implement|refactor)\b", intent))
        self.tests |= bool((self.change and wants_test) or re.search(r"确保测试通过|直到测试通过|tests? must pass", intent))
        if re.search(r"(?:无需|不要|不用|不必)(?:运行|执行|跑)?测试|skip tests", text):
            self.tests = False

    def before_write(self, name, args):
        if name == "apply_patch":
            paths = re.findall(r"^\*\*\* (?:Update File|Add File|Delete File|Move to): (.+)$",
                               str(args.get("patch", "")), re.M)
        else:
            paths = [args.get("path")]
        return {p: _version(p) for p in paths if isinstance(p, str) and p}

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
        no_repro = (self.test_status == "pass" and re.search(r"未复现|无法复现|已不存在|not reproducible", answer, re.I)
                    and re.search(r"pytest|unittest|复现条件|复现步骤|回归用例|reproduction|\btest\b", answer, re.I))
        claims_pass = re.search(r"测试(?:已|全部|均|都|成功)*通过|\btests? (?:all )?passed\b", answer, re.I)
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
