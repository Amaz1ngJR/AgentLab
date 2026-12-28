"""User input boundary. Runtime policy consumes typed fields, never rendered history."""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from app.agent.verification_command import parse_invocation
from app.util.text_blocks import Fence

# These are lexical delimiters, not authority rules. Keep quotations out of
# positive instructions, even when a quoted object is the target of a veto.
_QUOTED = re.compile(r"""\x60[^\x60\n]*\x60|“[^”]*”|「[^」]*」|"[^"]*"|(?<!\w)'[^']*'(?!\w)""")
_WORD = re.compile(r"[a-z0-9_]+(?:'[a-z]+)?")
_BOUNDARIES = str.maketrans(dict.fromkeys("，,。；;！!？?\r", "\n"))


class TestDirective(StrEnum):
    UNCHANGED = "unchanged"
    REQUIRED = "required"
    WAIVED = "waived"


class Delegation(StrEnum):
    DEFAULT = "default"
    REQUEST = "request"
    VETO = "veto"


def _compact(text):
    return "".join(text.casefold().split())


def _agent_object(text):
    return _compact(text).replace("-", "").replace("_", "") in {
        "agent", "agents", "subagent", "subagents", "multiagent", "multiagents", "delegation",
        "spawnagent", "resumeagent", "委派", "代理", "子代理", "多代理", "子任务", "多个任务",
        "子agent", "子agents", "多agent", "多个agent", "多agents", "多个agents", "并行agent", "并行agents", "multipleagents", "parallelagents",
    }


def _delegation_subject(text: str) -> str | None:
    """Consume a delegation noun and return its predicate, if any."""
    for noun in ("多代理", "子代理", "子任务", "多个任务"):
        if text.startswith(noun):
            return text[len(noun):].lstrip()
    target = _strip_prefix(text, ("多个", "并行", "多", "子"))
    first = _WORD.match(target)
    if not first:
        return None
    end = first.end()
    if first.group() in {"multi", "sub", "multiple", "parallel"}:
        rest = target[end:].lstrip(" -")
        second = _WORD.match(rest)
        if second is None:
            return None
        end = len(target) - len(rest) + second.end()
    phrase = text[:len(text) - len(target) + end]
    if phrase in {"agent", "agents"} or not _agent_object(phrase):
        return None
    return target[end:].lstrip()


def _prose(text: str) -> str:
    """Extract user prose. Exclude examples, blockquotes and attached paste data."""
    lines, fence = [], Fence()
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence.consume(line) or stripped.startswith((">", "[历史请求]", "[历史工具调用 ")):
            continue
        marker = line.lower().find("[pasted text")
        if marker >= 0:
            lines.append(line[:marker])
            break
        lines.append(line)

    return "\n".join(lines)


def _mask_quotes(prose: str, *, veto=False) -> str:
    def mask(match):
        noun = match.group()[1:-1].strip()
        # Preserve offsets so snapshots retain quoted paths without treating the
        # text of a quotation as an instruction.
        return noun if veto and _agent_object(noun) else "…" * len(match.group())

    return _QUOTED.sub(mask, prose)


def instruction_text(text: str, *, veto=False) -> str:
    return _mask_quotes(_prose(text), veto=veto)


def _strip_prefix(text, prefixes):
    for prefix in prefixes:
        if text.startswith(prefix):
            return text[len(prefix):].lstrip()
    return text


@dataclass(frozen=True)
class Clause:
    text: str
    words: tuple[str, ...]
    body: str
    raw: str
    interrogative: bool = False

    @classmethod
    def parse(cls, raw, *, original=None, interrogative=False):
        text = raw.strip().casefold()
        body = _strip_prefix(text, ("请你", "请", "please "))
        return cls(text, tuple(_WORD.findall(text)), body,
                   (original if original is not None else raw).strip(), interrogative)

    @property
    def negative(self):
        return self.body.startswith(("不要", "不用", "无需", "不必", "不需要", "请勿", "禁止", "不得",
                                     "不允许", "不修改", "不提交", "不推送", "do not ", "don't ", "without "))

    @property
    def question(self):
        return self.body.startswith(("如何", "怎么", "为什么", "是否", "解释", "how ", "why ", "what ",
                                     "check if ", "check whether "))

    def has(self, *literals):
        return any(term in self.text for term in literals)

    def has_words(self, *phrases):
        words = " " + " ".join(self.words) + " "
        return any(" " + phrase + " " in words for phrase in phrases)

    @property
    def action(self):
        body = _strip_prefix(self.body, ("你自己", "你来", "帮我", "直接"))
        return _strip_prefix(body, ("继续", "接着"))

    @property
    def edit(self):
        return not (self.negative or self.question) and (
            self.has("帮我修复", "请修复", "直接修复", "修复代码", "帮我修改", "请修改", "直接修改",
                     "修改代码", "帮我完善", "请完善", "直接完善", "更新代码", "重构代码", "优化代码",
                     "编辑文件", "创建文件", "删除文件", "实现功能", "添加功能", "增加功能", "开发功能")
            or self.has_words("fix", "edit", "modify", "implement", "update", "refactor", "optimize", "add", "build"))

    @property
    def remote(self):
        if self.question or self.negative or self.has("怎么", "如何", "为什么", "仅说明", "只解释"):
            return False
        if self.action.startswith(("远程登录", "远程登陆", "在设备上调用", "在设备上执行", "在设备上运行")):
            return True
        target = _strip_prefix(self.action, ("使用", "用", "通过", "打开"))
        verb = _strip_prefix(target, ("远程终端", "terminal_open", "vsmd"))
        return target != self.action and verb != target and verb.startswith(("登录", "登陆", "连接", "执行", "运行", "调"))

    @property
    def terminal(self):
        if self.question or self.negative:
            return False
        if self.action.startswith(("执行测试", "执行命令", "运行测试", "运行一下测试", "跑测试", "跑一下测试",
                                   "启动并测试", "启动并复现", "复现一下")):
            return True
        if self.action != self.body and self.action.startswith(("操作", "跑一下", "复现")):
            return True
        verb, _, tail = self.action.partition(" ")
        if verb in {"执行", "运行", "跑"}:
            return tail.strip().startswith(("pytest", "python -m pytest", "npm test"))
        tail = _strip_prefix(tail.strip(), ("the ", "this "))
        return ((verb == "run" and tail.split()[:1] in (["test"], ["tests"], ["pytest"]))
                or (verb in {"run", "execute"} and tail.split()[:1] == ["command"]))

    @property
    def read_only(self):
        if self.has_words("do not edit", "don't edit", "do not modify", "don't modify",
                          "do not write", "don't write", "read only analysis"):
            return True
        body = _strip_prefix(self.body, ("本次", "本轮", "这次", "接下来"))
        directive = _strip_prefix(body, ("进入", "切换到", "使用", "保持"))
        for mode in ("只读模式", "只读"):
            if directive.startswith(mode):
                tail = directive[len(mode):]
                if not tail or tail[0].isspace() or tail.startswith((":", "：", "下")):
                    return True
                break
        if self.has("只读分析", "只读检查", "只读解释", "只读调查", "只解释", "只分析",
                    "只需解释", "只需分析", "只要解释", "只要分析") or body.endswith("只读"):
            return True
        for prohibition in ("禁止", "不要", "不允许", "不得", "请勿"):
            _, marker, target = self.text.partition(prohibition)
            if marker and target.strip().removeprefix("再").startswith(("修改", "写入", "编辑")):
                return True
        return False

    @property
    def stop(self):
        action = _strip_prefix(self.body, ("立即", "马上", "先")).removesuffix(".")
        return action in {"停止", "停止执行", "停止运行", "暂停执行", "stop", "stop execution"}

    @property
    def veto(self):
        if self.has_words("stop delegating", "do not delegate", "don't delegate"):
            return True
        # Compare lexical units. Punctuation following a target cannot undo a veto.
        for start, word in enumerate(self.words):
            if word not in {"no", "without", "do", "don't"}:
                continue
            for prefix in (("no",), ("without",), ("do", "not", "use"), ("don't", "use")):
                end = start + len(prefix)
                if self.words[start:end] != prefix:
                    continue
                if any(_agent_object("".join(self.words[end:end + n])) for n in (1, 2)):
                    return True
        # A prohibition is scoped to its clause; examples cannot revoke authority.
        for prohibition in ("不要", "不使用", "不再使用", "禁止", "停止", "撤销", "取消", "请勿", "不得", "不允许"):
            tail = self.text.partition(prohibition)[2]
            if tail and any(noun in _compact(tail) for noun in
                            ("agent", "委派", "代理", "子任务", "多任务", "多个任务", "delegation")):
                return True
        return False

    @property
    def delegates(self):
        if (self.interrogative or self.question or self.negative or self.text.endswith("吗")
                or self.has("如何", "怎么", "什么", "是否", "为什么", "能否")):
            return False
        action = _strip_prefix(self.action, ("本轮", "本次", "这次"))
        action = _strip_prefix(action, ("可以", "允许"))
        if action.startswith(("delegate ", "spawn_agent ")) or action in {"delegate", "spawn_agent"}:
            return True
        if action.startswith("委派"):
            target = action.removeprefix("委派").lstrip()
            return (not target or target.startswith(("给", "任务", "一个", "两个", "多个", "只读", "并行", "以下"))
                    or _delegation_subject(target) is not None)
        target = _strip_prefix(action, ("使用", "调用", "启用", "启动", "创建", "派发", "安排",
                                        "让", "用", "通过", "use ", "spawn ", "launch "))
        # A bare subject needs a task predicate. A subject alone, such as
        # “子 Agent 通信机制”, describes a topic, not an instruction.
        task = _delegation_subject(target)
        if task is None:
            return False
        return target != action or task.startswith((
            "并行", "分别", "调查", "总结", "实现", "创建", "分析", "检查", "审查",
            "修复", "执行", "验证", "开发", "处理", "协助"))

    @property
    def test_directive(self):
        # Only a direct waiver of test execution can clear earlier requirements.
        # A prohibition on deleting or skipping tests is not a waiver.
        if self.question:
            return TestDirective.UNCHANGED
        if self.has("不要跳过测试", "禁止跳过测试", "不得跳过测试") or self.has_words(
                "do not skip tests", "don't skip tests", "never skip tests"):
            return TestDirective.REQUIRED
        if self.body in {"skip tests", "skip the tests", "do not run tests", "don't run tests",
                         "do not run the tests", "don't run the tests"}:
            return TestDirective.WAIVED
        if self.negative:
            target = _strip_prefix(self.body, ("无需", "不用", "不必", "不需要", "不要", "禁止", "不得"))
            if target != self.body and _strip_prefix(target, ("运行", "执行", "跑")) == "测试":
                return TestDirective.WAIVED
            return TestDirective.UNCHANGED
        if self.has("测试") or self.has_words("pytest", "test", "tests"):
            return TestDirective.REQUIRED
        for match in _QUOTED.finditer(self.raw):
            prefix = self.raw[:match.start()].casefold().rstrip(" ：:")
            if prefix.endswith(("运行", "执行", "跑", "run", "execute")):
                if parse_invocation(match.group()[1:-1]).executes_tests:
                    return TestDirective.REQUIRED
        return TestDirective.UNCHANGED


def clauses(text, *, original=None):
    parts = []
    start = 0
    for segment in text.translate(_BOUNDARIES).splitlines(keepends=True):
        end = start + len(segment)
        if segment.strip():
            raw = segment.rstrip("\n")
            source = original[start:start + len(raw)] if original is not None else None
            parts.append(Clause.parse(raw, original=source, interrogative=text[end - 1] in "?？"))
        start = end
    return tuple(parts)


def is_continuation(text):
    return text.strip().casefold().removeprefix("请").strip().rstrip("。！.!") in {
        "继续", "继续执行", "继续操作", "继续复现", "接着做", "continue"}


def read_only_command(text):
    return text.split(maxsplit=1)[:1] == ["/readonly"]


def profile_directive(text):
    """Only a named directive can pin a role. Do not mine arbitrary prose for model names."""
    for line in instruction_text(text).splitlines():
        key, sep, value = line.replace("：", ":").replace("=", ":").partition(":")
        if sep and key.strip() in {"指定模型", "使用模型", "model_profile"}:
            return value.strip().split(maxsplit=1)[0] if value.strip() else None
    return None


@dataclass(frozen=True)
class TurnRequest:
    clauses: tuple[Clause, ...]
    delegation: Delegation
    read_only: bool
    stop: bool
    continuation: bool
    new_task: bool

    @property
    def commit_message(self):
        active = [c for c in self.clauses if not c.negative]
        labels = ("提交消息", "提交的消息", "提交说明", "提交的说明", "提交信息", "提交的信息", "commit message")
        if not (any(c.has(*labels) for c in active)
                and any(c.has_words("git", "commit message") or c.has("仓库", "代码", "改动", "变更", "历史提交", "暂存") for c in active)
                and any(c.has("拟", "建议", "生成", "写", "起草", "给出") or c.has_words("draft", "suggest", "generate", "write") for c in active)):
            return False
        for c in active:
            text = c.text
            for label in labels:
                text = text.replace(label, "")
            other = Clause.parse(text)
            if (c.edit or c.has("git-commit", "load_skill", "推送", "暂存这些", "暂存改动", "暂存文件",
                                "修改代码", "修改文件", "修复", "审查代码", "代码审查")
                    or other.has("提交") or other.has_words("stage", "push", "deploy", "commit", "git add",
                        "git rebase", "git reset", "git merge", "review code", "review the code",
                        "review changes", "review the changes")):
                return False
        return True

    @property
    def inspection(self):
        if not self.clauses:
            return False
        first = self.clauses[0]
        if first.body == "继续" and len(self.clauses) > 1:
            first = self.clauses[1]
        opening = first.action.lstrip("：: ")
        if not opening.startswith(("告诉我", "解释", "分析", "看下", "看一下", "查看", "检查", "梳理",
                                   "如何", "怎么", "为什么", "是否", "能否", "what ", "why ", "how ",
                                   "explain ", "inspect ", "show ")):
            return False
        for c in self.clauses:
            if c.negative:
                continue
            if (c.edit or c.delegates or c.has("继续上一轮", "继续未完成", "交付状态", "验收状态", "子任务")
                    or c.has_words("resume", "adopt_current")):
                return False
            for link in ("继续", "接着", "并且", "并", "然后", "再", "现在", "直接", "and", "then", "also", "now"):
                if c.text.partition(link)[2].lstrip().startswith((
                        "开发", "修改", "修复", "迁移", "实现", "部署", "集成", "交付", "接管", "写入", "提交",
                        "验证", "验收", "运行测试", "run", "test", "write", "deploy", "commit", "push", "integrate")):
                    return False
        return True

    @classmethod
    def parse(cls, text: str):
        original = _prose(text)
        prose = _mask_quotes(original)
        parts = clauses(prose, original=original)
        veto_parts = parts if prose == original else clauses(_mask_quotes(original, veto=True))
        action = Delegation.DEFAULT
        if any(c.veto for c in veto_parts):
            action = Delegation.VETO
        elif any(c.delegates for c in parts):
            action = Delegation.REQUEST
        title, sep, _ = text.strip().replace("：", ":", 1).partition(":")
        return cls(parts, action, read_only_command(text) or any(c.read_only for c in parts),
                   any(c.stop for c in parts), is_continuation(text),
                   bool(sep and title.strip().casefold() in {"新任务", "new task"}))
