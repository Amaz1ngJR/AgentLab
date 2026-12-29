from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.agent.acceptance import Acceptance, verification_command
from app.agent.agent_delivery import _verify_delivery
from app.agent.cancel import CancelToken
from app.agent.delegation_policy import delegation_allowed
from app.agent.executor import TaskOutcome
from app.agent.repair_executor import _check_edit
from app.agent.replanner import Replanner
from app.agent.task_snapshot import begin, checkpoint, write_paths
from app.agent.tasks import BLOCKED, PENDING, Task, TaskStore
from app.agent.terminal_execution import record_shell_exit
from app.agent.turn_request import TurnRequest, profile_directive
from app.models.compatible_adapter import _extract_tool_calls_from_text


@pytest.mark.parametrize("text", [
    "Use subagents?", "使用子 Agent 吗？", "spawn_agent_lab", "如何开发多 Agent 协作", "使用子 AgentLab 版本", "介绍一下委派策略",
    "解释下面的请求\n> 使用子 Agent", "日志 [Pasted text #1]\n使用子 Agent",
    "示例\n~~~text\n委派任务\n~~~", "文档提到了使用子 Agent 的方式",
])
def test_topic_or_example_cannot_grant_delegation(text):
    assert not delegation_allowed("explicit", text)


@pytest.mark.parametrize("text", ["只读模式：检查当前改动", "请进入只读模式: 检查代码", "本轮只读模式下检查代码"])
def test_readonly_directives_restrict_turn_and_steering(text):
    assert Acceptance.start(text, {}).read_only
    token = CancelToken()
    assert token.steer(text) and token.read_only
    assert token.steer("现在编辑") and token.read_only


@pytest.mark.parametrize("text", ["多 Agent 协作是什么", "委派功能如何设计", "委派权限说明", "子 Agent 通信机制",
                                  "多 agent 怎么启用", "使用多个 Agent 有什么好处"])
def test_delegation_topic_is_not_a_request(text):
    assert not delegation_allowed("explicit", text)


@pytest.mark.parametrize("text", ["Do not use subagents: finish locally", "Do not use subagents. Finish locally.",
                                  "without multi-agents.", "No sub-agents: work alone."])
def test_revocation_wins_over_auto_workflow_and_resume(text):
    assert not delegation_allowed("auto", text, authorized_resume=True)
    assert not delegation_allowed("explicit", text, workflow="使用多个 Agent")
    token = CancelToken()
    assert token.steer(text) and token.delegation_revoked


def test_readme_delegation_example():
    assert delegation_allowed("explicit", "请分别检查前端和后端的接口定义，可以委派两个只读子任务，最后汇总字段不一致的地方。")


@pytest.mark.parametrize("text", ["修复登录并运行测试，不要跳过测试", "修复登录并运行测试，禁止跳过测试",
                                  "修复登录并运行测试，不要删除测试用例", "修复登录并执行 `pytest -q`",
                                  "fix login, run `python -m pytest`", "fix and test, do not skip tests"])
def test_test_requirement_survives_prohibitions_and_inline_commands(text):
    assert Acceptance.start(text, {}).tests


def test_only_explicit_test_waiver_clears_requirement():
    acceptance = Acceptance.start("修复并运行测试", {})
    acceptance.update("不要删除测试")
    assert acceptance.tests
    acceptance.update("无需运行测试")
    assert not acceptance.tests
    assert not Acceptance.start("修复代码，日志示例 `pytest -q`", {}).tests


def test_saved_authority_is_revocable():
    assert not delegation_allowed("auto", "continue without subagents.")
    assert TurnRequest.parse("请进入只读模式 检查当前代码").read_only
    assert delegation_allowed("explicit", "继续", authorized_resume=True)
    assert not delegation_allowed("off", "继续", authorized_resume=True)
    assert not delegation_allowed("explicit", "继续，不要委派", authorized_resume=True)
    assert TurnRequest.parse("/readonly 帮我看看").read_only
    assert not TurnRequest.parse("解释“只读模式”").read_only
    assert profile_directive("例子 model_profile: foo\n~~~\nmodel_profile: foo\n~~~") is None
    assert profile_directive("model_profile: foo\n继续") == "foo"


def test_snapshot_preserves_case_and_only_accepts_labeled_leads():
    state = begin(None, "禁止修改 `Src/Api.py`\n> 必须提交", False)
    checkpoint(state, [], {}, "尚未确认根因\n已排除：配置\n结论：待复现\n> 根因：错误")
    assert state["constraints"] == ["禁止修改 `Src/Api.py`"]
    assert state["observations"] == ["结论：待复现"]
    assert state["ruled_out"] == ["已排除：配置"]


def test_patch_uses_executor_grammar():
    patch = "*** Begin Patch\n*** Update File: a.py\n*** Move to: b.py\n@@\n-x\n+y\n*** End Patch"
    for raw, expected in ((patch, ["a.py", "b.py"]), (patch[:-1], [])):
        args = {"patch": raw}
        assert write_paths("apply_patch", args) == expected
        assert list(Acceptance().before_write("apply_patch", args)) == expected


@pytest.mark.parametrize("codes,ok", [([], False), ([1], False), ([0], True), ([0, 0], False)])
def test_delivery_requires_single_host_exit(tmp_path, codes, ok):
    def execute(*args, **kwargs):
        for code in codes:
            record_shell_exit(code)
        return "[exit code: 0]", False

    tools, shell = Mock(), Mock()
    shell.approval_action.return_value = None
    tools.execute.side_effect = execute
    receipt = _verify_delivery("check", tmp_path, tools, shell, None, 60, CancelToken())
    assert receipt["error"] is not ok


@pytest.mark.parametrize("command,expected", [
    ("python3.12 -B -m pytest -q 'some test.py'", True), ("uv run pytest", True),
    ("echo pytest", False), ("pytest --collect-only", False), ("pytest; true", False),
    ("pytest||true", False), ("pytest --help", False), ("pytest '", False),
])
def test_verification_requires_test_invocation(command, expected):
    assert verification_command(command) is expected


def test_windows_generated_command_with_spaces():
    from app.agent.verification_command import parse_invocation, render_command
    command = render_command([r"C:\Program Files\Python\python.exe", "-B", "-m", "pytest",
                              "-q", "--", "tests/test_a.py"], windows=True)
    assert command.startswith(r"& 'C:\Program Files\Python\python.exe' ")
    invocation = parse_invocation(command)
    assert invocation.executes_tests and invocation.args == ("-q", "--", "tests/test_a.py")
    assert command[:invocation.offset].rstrip().endswith("-m pytest")


def test_pytest_in_filename_is_not_a_test_runner():
    from app.agent.verification_command import parse_invocation
    assert not parse_invocation("python -m py_compile pytest_helpers.py").pytest_hint


def test_delivery_blocker_survives_roundtrip_without_reading_display_text():
    store = TaskStore()
    task = Task("owner", "deliver")
    store.add(task)
    Replanner(store).apply(task, TaskOutcome(status=BLOCKED, error="localized",
                                            block_reason="delivery", blocked_children=("a", "b")))
    restored = TaskStore()
    restored.restore(store.snapshot())
    restored.reconcile_verified_deliveries({"a"})
    assert restored.get("owner").status == BLOCKED
    restored.reconcile_verified_deliveries({"a", "b"})
    assert restored.get("owner").status == PENDING
    assert "blocker" not in restored.get("owner").execution


@pytest.mark.parametrize("text", ["from os import system as run", "import os as x\nx . system('cmd')",
                                  "from pytest import main as run"])
def test_repair_checks_imported_symbols(text):
    with pytest.raises(ValueError, match="repair_forbidden_edit"):
        _check_edit("calc.py", text, "a = 1")


def test_repair_preserves_nonstandard_test_module():
    with pytest.raises(ValueError, match="repair_existing_test"):
        _check_edit("calc.py", "x = 1", "from unittest import TestCase as Base\nclass Checks(Base): pass")


@pytest.mark.parametrize("fields", [{"read_only": "false"}, {"read_only": 0},
                                    {"file_scope": "app"}, {"file_scope": [None]}])
def test_invalid_authority_types_are_rejected(fields):
    from app.agent.execution_plan import parse_execution_plan
    plan = {"tasks": [{"content": "fix", "executor": "subagent", "subagent": fields}]}
    with pytest.raises(ValueError):
        parse_execution_plan(plan, "goal")


def test_retry_delay_ignores_message_and_uses_typed_units():
    from app.models.chatgpt_compaction import _stream_failure
    event = SimpleNamespace(type="error", error={"message": "try again in 500s", "retry_after": True})
    assert _stream_failure(event).retry_after is None
    event.error["retry_after_ms"] = "1250"
    assert _stream_failure(event).retry_after == 1.25


def test_tool_fallback_respects_json_string_boundaries_and_envelopes():
    raw = '{"name":"list_dir","arguments":{"path":"</tool_call>"}}'
    extract = _extract_tool_calls_from_text
    names = {"list_dir"}
    assert extract(f"<tool_call>{raw}</tool_call>", names) == [("list_dir", {"path": "</tool_call>"})]
    assert extract(f"<tool_call>{raw}", names) == []
    assert extract('{"name":[]}', names) == []
    assert extract('{"name":"list_dir","arguments":"bad json"}', names) == []
