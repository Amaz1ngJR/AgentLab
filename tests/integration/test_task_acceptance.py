import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.agent.acceptance import Acceptance, verification_command
from app.agent.approval import AutoApprove
from app.agent.runtime import AgentSession
from app.models.router import ModelRouter
from app.tools.registry import Tool
from tests.support.runtime import FakeRouter, _registry_with, _resp_text, _resp_tool


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    def write(args):
        (tmp_path / args["path"]).write_text(args["content"])
        return "written"

    def run(args):
        code = 1 if "failing" in args["command"] else 0
        return json.dumps({"status": "exited", "exit_code": code, "output": "tests passed"})

    return _registry_with(Tool("read_file", "read", {}, lambda _: "source"),
                          Tool("write_file", "write", {}, write), Tool("exec_command", "run", {}, run))


def make_session(registry, replies, task=False):
    if task:
        replies = [_resp_text(json.dumps({"tasks": [{"id": "t1", "content": "修改文件并运行测试"}]})), *replies]
    return AgentSession(FakeRouter(replies), registry, approval=AutoApprove(), orchestrate=task)


def write(text):
    return _resp_tool(text, "write_file", {"path": "login.py", "content": text})


def command(cmd):
    return _resp_tool(cmd, "exec_command", {"command": cmd})


@pytest.mark.parametrize("task", [False, True])
@pytest.mark.parametrize("steps,reason", [
    ([_resp_tool("read", "read_file", {"path": "login.py"})], "没有已确认"),
    ([write("v1"), command("pytest failing"), command("git status")], "测试失败"),
    ([write("v1"), command("pytest"), write("v2")], "重新测试"),
    ([write("v1"), command("echo pytest")], "缺少"),
])
def test_false_success_is_blocked(registry, task, steps, reason):
    session = make_session(registry, [*steps, _resp_text("已修复，测试通过"), _resp_text("测试通过")], task)
    answer = session.chat("修复登录并运行测试")
    assert session.last_run_status == "blocked"
    assert reason in answer and "测试通过" not in answer
    assert len(session.llm.calls) <= len(steps) + 2 + int(task)


@pytest.mark.parametrize("task", [False, True])
def test_bounded_correction_can_complete(registry, task):
    session = make_session(registry, [write("v1"), _resp_text("已完成"), command("python -m pytest"),
                                      _resp_text("测试通过")], task)
    answer = session.chat("修复登录并测试")
    assert session.last_run_status == "completed" and "测试通过" in answer
    assert session.task_snapshot["acceptance"]["test_status"] == "pass"


def test_read_only_does_not_require_or_allow_writes(registry, tmp_path):
    session = make_session(registry, [write("bad"), _resp_tool("read", "read_file", {"path": "login.py"}),
                                      _resp_text("原因：配置错误")])
    assert "配置错误" in session.chat("只分析登录失败原因，不要修改代码")
    assert not (tmp_path / "login.py").exists()


@pytest.mark.parametrize("request_text", ["修复登录并运行测试，不要跳过测试", "修复登录并运行测试，不要删除测试用例",
                                          "修复登录并执行 `pytest -q`"])
def test_write_without_requested_test_cannot_complete(registry, request_text):
    session = make_session(registry, [write("v1"), _resp_text("已修复"), _resp_text("已修复")])
    assert "缺少可核对的测试退出结果" in session.chat(request_text)
    assert session.last_run_status == "blocked"


def test_no_reproduction_requires_real_check(registry, tmp_path):
    session = make_session(registry, [command("pytest tests/test_login.py"),
                                      _resp_text("pytest tests/test_login.py 未复现，测试通过")])
    session.chat("修复登录并运行测试")
    assert session.last_run_status == "completed" and not (tmp_path / "login.py").exists()


def test_switch_and_external_edit(registry, tmp_path):
    session = make_session(registry, [write("v1"), _resp_text("还没测试"), _resp_text("等待验证")])
    session.chat("修复登录并测试")
    assert session.last_run_status == "blocked"
    session.switch_model(FakeRouter([command("pytest"), _resp_text("测试通过")]))
    session.chat("继续验证")
    assert session.last_run_status == "completed"
    (tmp_path / "login.py").write_text("external")
    session.switch_model(FakeRouter([_resp_text("测试通过"), _resp_text("测试通过")]))
    assert "重新测试" in session.chat("继续")
    assert session.last_run_status == "blocked"


def test_running_verification_cannot_verify_later_revision(registry):
    evidence = Acceptance(tests=True)
    evidence.command("exec_command", {"command": "pytest"}, None, {"p1"}, False)
    evidence.changed({}, integrated=True)
    evidence.command("write_stdin", {"session_id": "p1"}, 0, set(), False)
    assert "重新测试" in evidence.problem()


@pytest.mark.parametrize("cmd", ["echo pytest", "pytest || true", "pytest --collect-only", "python -m pytest --help"])
def test_non_verification_commands(cmd):
    assert not verification_command(cmd)


def test_disabled_tools_block_before_model_claim(registry):
    adapter = SimpleNamespace(provider="anthropic", model="fake", create_message=Mock(),
                              _cfg=SimpleNamespace(disabled_capabilities=["tools"]))
    session = AgentSession(ModelRouter(adapter), registry, orchestrate=False)
    assert "未启用工具" in session.chat("修复登录并运行测试")
    assert session.last_run_status == "blocked"
    adapter.create_message.assert_not_called()


def test_unrelated_green_suite_does_not_clear_failure():
    evidence = Acceptance(tests=True)
    evidence.command("shell", {"command": "pytest login"}, 1, set(), False)
    evidence.command("shell", {"command": "pytest other"}, 0, set(), False)
    assert "先前失败" in evidence.problem()
    evidence.command("shell", {"command": "pytest login"}, 0, set(), False)
    assert evidence.problem() is None


def test_reverted_file_is_not_a_delivered_change(registry, tmp_path):
    (tmp_path / "login.py").write_text("original")
    session = make_session(registry, [write("v1"), write("original"), command("pytest"),
                                      _resp_text("已修复"), _resp_text("已修复")])
    assert "没有已确认" in session.chat("修复登录并运行测试")
    assert session.last_run_status == "blocked"


def test_child_verification_is_not_delivery(registry, tmp_path):
    evidence = Acceptance(change=True, tests=True)
    report = {"status": "verification_failed", "changed_files": ["login.py"],
              "verification": [{"command": "pytest", "exit_code": 0}]}
    assert not evidence.delivery(report)
    assert evidence.problem()
    (tmp_path / "login.py").write_text("integrated")
    report["status"] = "integrated"
    assert evidence.delivery(report)
    assert evidence.problem() is None
    (tmp_path / "login.py").write_text("later edit")
    assert "重新测试" in evidence.problem()
