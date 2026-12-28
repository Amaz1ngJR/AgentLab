"""Run-scoped delegation policy. Execution mode and tool approval are independent."""
from __future__ import annotations

import re

POLICIES = frozenset({"off", "explicit", "auto"})

_FENCE = re.compile(r"`{3,}|~{3,}")
_QUOTED = re.compile(r"""`[^`\n]*`|“[^”]*”|「[^」]*」|"[^"]*"|(?<!\w)'[^']*'(?!\w)""")
_DELEGATION_OBJECT = (
    r"(?:(?:子|多个?)\s*(?:agents?|任务|代理)|委派|代理|(?:(?:sub|multi)[ _-]?)?agents?|"
    r"delegation|spawn_agent|resume_agent)")
_QUOTED_OBJECT = re.compile(_DELEGATION_OBJECT, re.I)
_VETO = re.compile(
    r"不要.*(?:agent|委派|代理)|不再?使用.*agent|"
    r"(?:禁止|停止|撤销|取消|不要|请勿|不得|不允许)\s*(?:再)?(?:使用|调用|启动|创建|派发)?\s*"
    + _DELEGATION_OBJECT +
    r"|\b(?:(?:no|without|do not use|don't use)\s+" + _DELEGATION_OBJECT +
    r"|stop delegating|do not delegate|don't delegate)\b", re.I)

_READ_ONLY = re.compile(
    r"只读(?:分析|检查|解释|调查|模式|$|\W)|只(?:需|要)?(?:解释|分析)|"
    r"(?:禁止|不要|不允许|不得|请勿)再?(?:修改|写入|编辑)(?:任何)?(?:代码|文件)?(?:$|\W)|"
    r"\b(?:do not|don't) (?:edit|modify|write)\b|\bread[ -]only analysis\b", re.I)


def instruction_text(text: str, *, veto=False) -> str:
    """Exclude Markdown examples from control checks, preserving the original message."""
    lines = []
    fence = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence) and not stripped[len(fence):].strip(fence[0] + " \t"):
                fence = ""
        elif stripped.startswith(">"):
            continue
        elif match := _FENCE.match(stripped):
            fence = match.group()
        else:
            lines.append(line)

    def mask(match):
        # A quoted noun can narrow permissions, never grant them or trigger a stop.
        noun = match.group()[1:-1].strip()
        return noun if veto and _QUOTED_OBJECT.fullmatch(noun) else "…"

    return _QUOTED.sub(mask, "\n".join(lines))


def delegation_vetoed(text: str) -> bool:
    return bool(_VETO.search(instruction_text(text, veto=True)))


def read_only_requested(text: str) -> bool:
    return bool(_READ_ONLY.search(instruction_text(text.partition("[pasted text")[0])))


def delegation_allowed(policy: str, goal: str, *, workflow: str = "") -> bool:
    if policy not in POLICIES:
        raise ValueError("delegation_policy must be off/explicit/auto")
    if policy == "off":
        return False
    # User veto takes precedence over auto and any applicable local workflow.
    if delegation_vetoed(goal):
        return False
    if policy == "auto":
        return True
    # workflow must come only from enabled, applicable local Skills, never retrieval.
    if workflow and delegation_allowed("explicit", workflow):
        return True
    return bool(re.search(
        r"(?:多[个]?|子|并行|多个)\s*agents?|委派|子代理|多代理|"
        r"\b(?:spawn_agent|subagents?|multi[ -]?agents?|delegate|delegation)\b|"
        r"\b(?:multiple|parallel)\s+agents?\b", instruction_text(goal), re.I,
    ))
