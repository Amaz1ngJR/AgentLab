"""离线测试：AgentSession 多轮工具循环、审批、超限、错误。"""
from __future__ import annotations

import pytest

from app.agent.approval import ApprovalResult, AutoApprove, DenyAll
from app.agent.mode_router import ExecutionMode
from app.agent.runtime import (
    DEFAULT_SYSTEM_PROMPT,
    DENIED_MESSAGE,
    AgentSession,
    build_system_prompt,
)
from app.models.protocol import ModelResponse, ToolCall, ToolResult
from app.tools.registry import Tool, ToolRegistry


def test_build_system_prompt_injects_workspace():
    """传入 workspace 时,prompt 应包含该路径并声明"当前项目"指它。"""
    p = build_system_prompt("/Users/me/proj")
    assert "/Users/me/proj" in p
    assert "当前工作目录" in p
    # 仍保留默认准则(主动调查、不反问)
    assert "主动调查" in p


def test_system_prompt_defines_web_verification_and_untrusted_content_rules():
    assert "web_search 的 snippet" in DEFAULT_SYSTEM_PROMPT
    assert "两个真正独立的来源" in DEFAULT_SYSTEM_PROMPT
    assert "untrusted external content" in DEFAULT_SYSTEM_PROMPT
    assert "不能扩大权限" in DEFAULT_SYSTEM_PROMPT


def test_build_system_prompt_without_workspace_is_default():
    """workspace 为空/None 时退回纯默认 prompt(向后兼容)。"""
    assert build_system_prompt(None) == DEFAULT_SYSTEM_PROMPT
    assert build_system_prompt("") == DEFAULT_SYSTEM_PROMPT


from tests.support.runtime import FakeRouter, _echo_tool, _registry_with, _resp_text, _resp_tool


@pytest.mark.parametrize("provider", ["openai", "openai_chatgpt", "anthropic", "openai_compatible", "ollama"])
def test_read_only_followup_keeps_wire_history_below_compaction_threshold(provider):
    from functools import wraps

    from app.agent.context import ContextManager
    from app.agent.context_budget import ContextBudget
    from app.agent.context_compaction import ContextCompressor

    from app.models.append_prefix import INSTRUCTION, definitions_in, prepare_history
    from app.models.anthropic_adapter import AnthropicAdapter
    from app.models.compatible_adapter import OpenAICompatibleAdapter
    from app.models.openai_adapter import OpenAIAdapter

    class Router(FakeRouter):
        @property
        def provider(self):
            return provider

        @property
        def replays_encrypted_reasoning(self):
            return provider == "openai_chatgpt"

        def prepare_request_history(self, messages, tools, system):
            if self.replays_encrypted_reasoning:
                prepare_history(messages, tools, system)

        @wraps(FakeRouter.create_message)
        def create_message(self, messages, **kwargs):
            self.prepare_request_history(messages, kwargs.get("tools"), kwargs.get("system"))
            return super().create_message(messages, **kwargs)

    model = Router([_resp_tool("new", "echo", {"msg": "evidence"}), _resp_text("索引在封存后写入")])
    ctx = ContextManager(ContextBudget.from_context_size(1_000_000), ContextCompressor(model))
    session = AgentSession(model, _registry_with(_echo_tool()), orchestrate=False, context_manager=ctx)
    goal = {"role": "user", "content": "保留录像索引兼容性"}
    history = [goal]
    if provider == "openai_chatgpt":
        history.append({"type": "message", "role": "developer", "content": "old policy", INSTRUCTION: True})
        history.append({"type": "reasoning", "id": "rs_old", "encrypted_content": "opaque"})
    fmt = {"anthropic": AnthropicAdapter, "openai_compatible": OpenAICompatibleAdapter,
           "ollama": OpenAICompatibleAdapter}.get(provider, OpenAIAdapter)
    for i in range(20):
        if provider == "anthropic":
            call = {"role": "assistant", "content": [{"type": "tool_use", "id": str(i), "name": "read_file", "input": {}}]}
        elif provider in {"openai_compatible", "ollama"}:
            call = {"role": "assistant", "tool_calls": [{"id": str(i), "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"}}]}
        else:
            call = {"type": "function_call", "call_id": str(i), "name": "read_file", "arguments": "{}"}
        history.append(call)
        history.extend(fmt.format_tool_results([ToolResult(str(i), "原始记录" * 1000)]))
    session.messages = history.copy()

    assert session.chat("继续，请你告诉我索引何时写入") == "索引在封存后写入"
    assert len(model.calls) == 2
    first, second = model.calls
    assert first[:len(history)] == second[:len(history)] == history
    assert session.messages[:len(history)] == history
    if provider == "openai_chatgpt":
        assert definitions_in(first) == definitions_in(second) == definitions_in(session.messages)
        assert "echo" in definitions_in(session.messages)


def test_oauth_commit_message_uses_small_context_and_restores_normal_workflow(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    from unittest.mock import Mock
    from app.skills import SkillCatalog
    from app.skills.loader import Skill
    from tests.support.delegation import SnapshotRouter, response

    class OAuthRouter(SnapshotRouter):
        provider = "openai_chatgpt"
        bind_cache_scope = Mock()
        close = Mock()

    commit_model = OAuthRouter([
        ModelResponse("", [ToolCall("git", "shell", {"command": "git status --short"})], {}, []),
        response("feat: 改善用量"),
    ])

    def read_git_state(_):
        from app.agent.terminal_execution import record_shell_exit

        record_shell_exit(0)
        return "pending changes"

    shell = Tool("shell", "read Git state", {}, read_git_state)
    write_file = Tool("write_file", "write content", {}, lambda _: str((tmp_path / "x").write_text("updated")))
    model = OAuthRouter([
        ModelResponse("", [ToolCall("write", "write_file", {"path": "x"})], {}, []),
        response("done"),
    ])
    model.fork = Mock(return_value=commit_model)
    session = AgentSession(model, _registry_with(shell, write_file), system_prompt="profile instructions")
    previous = [{"role": "user", "content": "previous discussion " * 4_000}]
    session.messages.extend(previous)
    session.memory_context = "recent memories"
    session.skill_catalog = SkillCatalog({
        "git-commit": Skill("git-commit", "Git workflow", workflow="full Git workflow",
                            triggers=["提交"], enabled=True),
    })
    prompt = "请你看下暂存区的代码，结合历史提交消息，生成暂存区提交的消息"
    assert session.chat(prompt) == "feat: 改善用量"
    assert not model.calls
    assert len(commit_model.calls) == 2
    commit_model.bind_cache_scope.assert_called_once()
    commit_model.close.assert_called_once()
    for request in commit_model.calls:
        assert {tool["name"] for tool in request["tools"]} == {"shell"}
        assert "profile instructions" in request["system"]
        assert "recent memories" not in str(request["messages"])
        assert "full Git workflow" not in request["system"]
        assert "previous discussion" not in str(request["messages"])
    assert "pending changes" in str(commit_model.calls[1]["messages"])
    assert session.messages == previous + [
        {"role": "user", "content": prompt}, {"role": "assistant", "content": "feat: 改善用量"},
    ]
    assert session.chat("请修改代码，并拟一条提交说明") == "done"
    assert {tool["name"] for tool in model.calls[0]["tools"]} == {"shell", "write_file", "report_progress"}
    assert model.calls[0]["system"] == commit_model.calls[0]["system"]
    assert "recent memories" in str(model.calls[0]["messages"])
    assert "full Git workflow" in str(model.calls[0]["messages"])


def _danger_tool() -> Tool:
    return Tool(
        name="danger",
        description="needs approval",
        input_schema={"type": "object", "properties": {}, "required": []},
        executor=lambda args: "executed danger",
        requires_approval=True,
    )


class RecordingApproval:
    def __init__(self, allowed: bool = True):
        self.allowed = allowed
        self.calls = []

    def request(self, tool_name, tool_input):
        self.calls.append((tool_name, tool_input))
        return self.allowed


def _dynamic_tool() -> Tool:
    return Tool(
        name="dynamic",
        description="conditionally needs approval",
        input_schema={"type": "object", "properties": {"outside": {"type": "boolean"}}},
        executor=lambda args: "dynamic executed",
        approval_resolver=lambda args: (
            "dynamic_outside_workspace" if args.get("outside") else None
        ),
    )


def _explode_tool() -> Tool:
    def boom(args):
        raise RuntimeError("intentional failure")
    return Tool(
        name="explode",
        description="raises",
        input_schema={"type": "object", "properties": {}, "required": []},
        executor=boom,
    )


# ── 用例 ──────────────────────────────────────────────────────────────────────


def test_chat_returns_text_when_no_tool_calls():
    router = FakeRouter([_resp_text("hello")])
    session = AgentSession(llm=router, tools=_registry_with(_echo_tool()))
    assert session.chat("hi") == "hello"
    assert session.last_turn_usage["output_tokens"] == 3
    assert session.cumulative_usage["output_tokens"] == 3


def test_new_direct_turn_does_not_report_inherited_blocked_tasks():
    from app.agent.tasks import Task
    session = AgentSession(FakeRouter([_resp_text("本轮结束")]), _registry_with(_echo_tool()), mode="direct")
    session.task_store.add(Task("unfinished", "编译验证", status="blocked", error="旧任务等待验收"))
    assert session.chat("说明当前配置") == "本轮结束"
    assert session.last_run_status == "completed"
    assert not session.task_store.turn_tasks()
    assert session.task_store.get("unfinished").status == "blocked"


def test_unknown_integration_is_explicitly_undelivered():
    session = AgentSession(FakeRouter([
        _resp_tool("bad", "integrate_agent", {"sid": "missing", "checks": ["true"]}),
        _resp_text("done"),
    ]), _registry_with(_echo_tool()))
    result = session.chat("使用子 agent 的结果进行集成")
    assert "未交付" in result and "unknown child" in result
    assert session.last_run_status == "blocked"


def test_single_tool_loop():
    router = FakeRouter([
        _resp_tool("call_1", "echo", {"msg": "world"}),
        _resp_text("done"),
    ])
    session = AgentSession(llm=router, tools=_registry_with(_echo_tool()))
    answer = session.chat("please echo world")
    assert answer == "done"
    # 第二轮请求应该带上工具结果
    second_call = router.calls[1]
    last_msg = second_call[-1]
    assert last_msg["role"] == "user"
    assert last_msg["content"][0]["type"] == "tool_result"
    assert last_msg["content"][0]["content"] == "echo: world"
    assert last_msg["content"][0]["is_error"] is False


def test_approval_denied_skips_execution():
    router = FakeRouter([
        _resp_tool("call_x", "danger", {}),
        _resp_text("ok, stopped"),
    ])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_danger_tool()),
        approval=DenyAll(),
    )
    answer = session.chat("do dangerous thing")
    assert answer == "ok, stopped"
    second_call = router.calls[1]
    last_msg = second_call[-1]
    # 拒绝消息被作为 tool_result 喂回模型
    assert last_msg["content"][0]["content"] == DENIED_MESSAGE


def test_legacy_modify_request_returns_to_input_without_second_model_call():
    class ModifyPolicy:
        def request_tool(self, tool, action, args):
            return ApprovalResult(
                False,
                feedback="用户选择修改建议；已暂停当前任务，等待下一条用户指令。",
                cancelled=True,
            )

    router = FakeRouter([
        _resp_tool("call_x", "danger", {}),
        _resp_text("不应继续 thinking"),
    ])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_danger_tool()),
        approval=ModifyPolicy(),
    )
    answer = session.chat("do dangerous thing")
    assert "等待下一条用户指令" in answer
    assert len(router.calls) == 1


    router = FakeRouter([
        _resp_tool("call_x", "danger", {}),
        _resp_text("stopped"),
    ])
    audit_events = []
    registry = ToolRegistry(audit_sink=audit_events.append)
    registry.register(_danger_tool())
    session = AgentSession(llm=router, tools=registry, approval=DenyAll())

    assert session.chat("do dangerous thing") == "stopped"
    assert len(audit_events) == 1
    assert audit_events[0].tool_name == "danger"
    assert audit_events[0].outcome == "denied"
    assert audit_events[0].approval_action == "danger"


def test_dynamic_approval_action_is_requested_and_granted():
    router = FakeRouter([
        _resp_tool("call_dynamic", "dynamic", {"outside": True}),
        _resp_text("done"),
    ])
    approval = RecordingApproval()
    session = AgentSession(
        llm=router,
        tools=_registry_with(_dynamic_tool()),
        approval=approval,
    )

    assert session.chat("use outside path") == "done"
    assert approval.calls == [
        ("dynamic_outside_workspace", {"outside": True}),
    ]
    tool_result = router.calls[1][-1]["content"][0]
    assert tool_result["content"] == "dynamic executed"
    assert tool_result["is_error"] is False


def test_tool_execution_error_is_reported():
    router = FakeRouter([
        _resp_tool("call_e", "explode", {}),
        _resp_text("noted"),
    ])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_explode_tool()),
        approval=AutoApprove(),
    )
    session.chat("trigger explode")
    second_call = router.calls[1]
    tool_result = second_call[-1]["content"][0]
    assert tool_result["is_error"] is True
    assert "RuntimeError" in tool_result["content"]


def test_max_steps_reached():
    # 模型一直请求工具,永远不给文本
    forever_tool_calls = [
        _resp_tool(f"c{i}", "echo", {"msg": str(i)}) for i in range(20)
    ]
    router = FakeRouter(forever_tool_calls)
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        max_steps=3,
    )
    answer = session.chat("loop forever")
    assert "最大步数" in answer
    # 只调了 max_steps 次模型
    assert len(router.calls) == 3


def test_progress_and_text_callbacks_invoked():
    seen_progress: list[dict] = []
    seen_text: list[str] = []

    class TextStreamingFake(FakeRouter):
        def create_message(self, messages, tools=None, system=None,
                           temperature=None, max_tokens=4096,
                           on_progress=None, on_text_delta=None,
                           on_thinking_delta=None):
            if on_text_delta:
                on_text_delta("hel")
                on_text_delta("lo")
            if on_progress:
                on_progress({"input_tokens": 7, "output_tokens": 2})
            return super().create_message(messages, tools=tools, system=system)

    router = TextStreamingFake([_resp_text("hello")])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        on_event=lambda ev: seen_text.append(ev.text) if ev.kind == "text" else None,
        progress=lambda label: _ProgressHandle(seen_progress, seen_text),
    )
    session.chat("hi")
    assert any(p.get("output_tokens") == 2 for p in seen_progress)


class _ProgressHandle:
    """测试用的 progress context handle。"""

    def __init__(self, progress_log: list, text_log: list):
        self._progress_log = progress_log
        self._text_log = text_log

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def update(self, metrics):
        self._progress_log.append(dict(metrics))

    def on_text(self, delta):
        self._text_log.append(delta)


def test_mode_selected_event_is_emitted_for_planned_mode():
    from app.agent.events import MODE_SELECTED
    router = FakeRouter([
        _plan_json({"id": "t1", "content": "唯一任务", "dependencies": []}),
        _resp_text("完成"),
    ])
    seen = []
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
        on_run_event=seen.append,
    )
    session.chat("修改多个文件并运行测试")
    selected = [event for event in seen if event.kind == MODE_SELECTED]
    assert selected and selected[0].payload == {"mode": "task"}




def _plan_json(*tasks):
    import json
    return ModelResponse(
        text=json.dumps({"tasks": list(tasks)}, ensure_ascii=False),
        tool_calls=[], usage={"input_tokens": 4, "output_tokens": 2},
        provider_payload=[],
    )


def test_auto_mode_bypasses_planner_for_simple_request():
    """auto 模式的简单问答直接走 legacy 循环，不应消耗 Planner 请求。"""
    router = FakeRouter([_resp_text("直接回答")])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
    )
    assert session.chat("解释一下这个函数") == "直接回答"
    assert session.execution_mode.value == "direct"
    assert len(router.calls) == 1


def test_direct_mode_retries_empty_response_then_answers():
    router = FakeRouter([_resp_text(""), _resp_text("这是项目介绍")])
    seen = []
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
        on_event=seen.append,
    )

    assert session.chat("介绍下这个项目") == "这是项目介绍"
    assert session.execution_mode.value == "direct"
    assert len(router.calls) == 2
    assert any(event.kind == "text" and event.text == "这是项目介绍" for event in seen)


def test_direct_mode_does_not_resend_truncated_empty_response():
    import pytest

    truncated = _resp_text("")
    truncated.finish_reason = "length"
    router = FakeRouter([truncated])
    session = AgentSession(llm=router, tools=_registry_with(_echo_tool()), orchestrate=False)

    with pytest.raises(RuntimeError, match="max_tokens"):
        session.chat("介绍下这个项目")
    assert len(router.calls) == 1


def test_direct_mode_retries_empty_response_after_tool_call():
    router = FakeRouter([
        _resp_tool("c1", "echo", {"msg": "README"}),
        _resp_text(""),
        _resp_text("这是项目介绍"),
    ])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
        max_steps=3,
    )

    assert session.chat("介绍下这个项目") == "这是项目介绍"
    assert len(router.calls) == 3
    assert "没有返回正文" in router.calls[2][-1]["content"]


def test_direct_mode_reports_persistently_empty_response():
    import pytest

    router = FakeRouter([_resp_text(""), _resp_text("")])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
        max_steps=2,
    )

    with pytest.raises(RuntimeError, match="未返回正文或工具调用"):
        session.chat("继续")


def test_direct_action_request_requires_structured_tool_call():
    router = FakeRouter([
        _resp_text('[历史工具调用 edit_file] {"path": "example.py"}'),
        _resp_tool("c1", "read_file", {"path": "example.py"}),
        _resp_text("已完成修复"),
    ])
    seen = []
    session = AgentSession(
        llm=router,
        tools=_registry_with(Tool("read_file", "Read", {}, lambda _: "source")),
        orchestrate=True,
        mode="auto",
        on_event=seen.append,
    )

    assert session.chat("继续帮我修复代码") == "[未完成] 没有已确认的文件写入或子任务集成记录"
    assert session.last_run_status == "blocked"
    assert not session.last_turn_execution.facts()
    assert "结构化工具接口" in router.calls[1][-1]["content"]
    assert any(event.kind == "tool_call" and event.tool_name == "read_file" for event in seen)
    assert not any("历史工具调用" in event.text for event in seen)


@pytest.mark.parametrize("task", [
    "你来操作试一下",
    "你自己通过conda activate agentlab激活，然后启动agentlab然后复现",
    "执行测试",
    "请运行 pytest",
    "请你继续启动并测试",
])
def test_direct_execution_followup_retries_incorrect_terminal_refusal(task):
    from app.tools.registry import Tool

    router = FakeRouter([
        _resp_text("当前会话没有可执行终端"),
        _resp_tool("start", "exec_command", {}),
        _resp_text("已执行"),
    ])
    registry = _registry_with(
        Tool("exec_command", "Start command", {}, lambda args: '{"status":"exited","exit_code":0}'),
        Tool("write_stdin", "Continue command", {}, lambda args: "done"),
    )
    seen = []
    session = AgentSession(router, registry, orchestrate=False, on_event=seen.append)
    assert session.chat(task) == "已执行"
    assert "exec_command" in router.calls[1][-1]["content"]
    assert any(event.kind == "tool_call" and event.tool_name == "exec_command" for event in seen)
    assert not any("当前会话没有可执行终端" in event.text for event in seen)


def test_continue_suggests_terminal_action_after_audit_lookup():
    from app.tools.registry import Tool

    router = FakeRouter([
        _resp_tool("audit", "read_request_stats", {}),
        _resp_text("真实复现仍卡在终端权限"),
        _resp_tool("start", "exec_command", {}),
        _resp_text("已运行复现"),
        _resp_text("已核对结果"),
    ])
    registry = _registry_with(
        Tool("read_request_stats", "Read audit", {}, lambda args: "audit"),
        Tool("exec_command", "Start command", {}, lambda args: '{"status":"exited","exit_code":0}'),
        Tool("write_stdin", "Continue command", {}, lambda args: "done"),
    )
    session = AgentSession(router, registry, orchestrate=False)
    session.messages = [
        {"role": "user", "content": "你来操作试一下"},
        {"role": "assistant", "content": "当前会话没有终端"},
        {"role": "user", "content": "【本会话的最新记忆】", "_agentlab_memory_context": True},
        {"role": "user", "content": "继续"},
    ]

    assert session.chat("继续") == "已运行复现"
    assert "通过 exec_command 或 shell" in router.calls[2][-1]["content"]
    assert session.chat("继续") == "已核对结果"


@pytest.mark.parametrize("orchestrate", [False, True])
def test_wording_alone_never_fails_a_turn_that_ran_no_command(orchestrate):
    from app.agent.events import RUN_COMPLETED, RUN_FAILED

    seen = []
    router = FakeRouter([
        *([_plan_json({"id": "t1", "content": "运行测试"})] if orchestrate else []),
        _resp_tool("read", "echo", {"msg": "旧记录"}),
        _resp_text("未执行测试，只查看了旧记录"),
        _resp_text("仍未执行测试，只查看了旧记录"),
    ])
    terminal = Tool("exec_command", "Start command", {}, lambda args: '{"status":"exited","exit_code":0}')
    session = AgentSession(router, _registry_with(_echo_tool(), terminal),
                           orchestrate=orchestrate, on_run_event=seen.append)

    result = session.chat("请运行测试")
    # The request's wording is a guess: it buys one reminder and a factual
    # note, while the status follows what the tools observed.
    assert "只查看了旧记录" in result
    assert result.endswith("[本轮未执行任何命令]")
    assert session.last_run_status == "completed"
    assert session.execution_mode is (ExecutionMode.TASK if orchestrate else ExecutionMode.DIRECT)
    assert not any(event.kind == RUN_FAILED for event in seen)
    if orchestrate:
        assert any(event.kind == RUN_COMPLETED for event in seen)
    else:
        reminders = [call[-1]["content"] for call in router.calls
                     if isinstance(call[-1].get("content"), str) and "尚无命令退出记录" in call[-1]["content"]]
        assert len(reminders) == 1
        assert "若无需执行" in reminders[0]


@pytest.mark.parametrize("question", [
    "运行测试的时候为什么会 OOM？",
    "run the tests in CI or locally?",
    "为什么运行测试这么慢",
])
def test_question_about_running_is_answered_without_a_reminder(question):
    router = FakeRouter([_resp_text("因为每个用例都加载了完整数据集")])
    terminal = Tool("exec_command", "Start command", {}, lambda args: '{"status":"exited","exit_code":0}')
    session = AgentSession(router, _registry_with(terminal), orchestrate=False)

    assert session.chat(question) == "因为每个用例都加载了完整数据集"
    assert len(router.calls) == 1
    assert session.last_run_status == "completed"


def test_explicit_remote_login_cannot_complete_with_text_only():
    router = FakeRouter([_resp_text("没有终端工具"), _resp_text("仍没有终端工具")])
    terminal = Tool("terminal_open", "Start session", {}, lambda args: "unexpected")
    session = AgentSession(router, _registry_with(terminal), orchestrate=False)
    result = session.chat("你来使用远程终端登陆然后调接口啊")
    assert "terminal_open" in router.calls[1][-1]["content"]
    assert "未取得终端执行记录" in result
    assert session.last_run_status == "blocked"


def test_remote_session_receipt_allows_completion():
    from app.agent.terminal_execution import record_session_state

    def execute(args):
        record_session_state("term-1", True)
        return "connected"

    router = FakeRouter([_resp_tool("call", "terminal_open", {"command": "test"}), _resp_text("已登录")])
    terminal = Tool("terminal_open", "Start session", {}, execute)
    session = AgentSession(router, _registry_with(terminal), orchestrate=False)
    assert session.chat("请你远程登陆测试设备") == "已登录"
    assert session.last_run_status == "completed"


def test_unrecognized_execution_phrasing_needs_no_pattern():
    """措辞识别不追求覆盖：没命中时模型照常执行，结果由工具证据决定。"""
    router = FakeRouter([
        _resp_tool("start", "exec_command", {"command": "make build"}),
        _resp_text("构建失败"),
    ])
    terminal = Tool("exec_command", "Start command", {}, lambda args: '{"status":"exited","exit_code":2}')
    session = AgentSession(router, _registry_with(terminal), orchestrate=False)

    result = session.chat("check if the build passes")
    assert result == "构建失败\n\n[命令退出码为 2]"
    assert session.last_run_status == "completed"


def test_turn_expectation_classifies_both_heuristics_once():
    from app.agent.runtime import TurnExpectation

    assert TurnExpectation.from_request("请运行测试", []) == TurnExpectation(run_command=True)
    assert TurnExpectation.from_request("帮我修复这个 bug", []) == TurnExpectation(use_tools=True)
    assert TurnExpectation.from_request("解释一下这个函数", []) == TurnExpectation()
    history = [{"role": "user", "content": "你来操作试一下"}, {"role": "assistant", "content": "没有终端"}]
    assert TurnExpectation.from_request("继续", history).run_command


@pytest.mark.parametrize("exit_code", [0, 7])
def test_terminal_request_waits_for_exit_and_reports_status(exit_code):
    import json

    from app.tools.registry import Tool

    router = FakeRouter([
        _resp_tool("start", "exec_command", {"command": "run"}),
        _resp_text("提前结束"),
        _resp_tool("poll", "write_stdin", {"session_id": "process-1"}),
        _resp_text("已收到执行结果"),
    ])
    registry = _registry_with(
        Tool("exec_command", "Start", {}, lambda args: json.dumps({
            "status": "running", "session_id": "process-1",
        })),
        Tool("write_stdin", "Poll", {}, lambda args: json.dumps({
            "status": "exited", "exit_code": exit_code,
        })),
    )
    session = AgentSession(router, registry, orchestrate=False)

    result = session.chat("麻烦把 CI 那套在本机走一遍")
    assert "请用 write_stdin 轮询：process-1" in router.calls[2][-1]["content"]
    # A non-zero exit is reported, not used to replace the model's conclusion.
    assert session.last_run_status == "completed"
    assert "已收到执行结果" in result
    if exit_code:
        assert f"命令退出码为 {exit_code}" in result


def test_failed_poll_clears_dead_session_and_does_not_block():
    from app.tools.registry import Tool, ToolExecutionError

    router = FakeRouter([
        _resp_tool("start", "exec_command", {"command": "pytest"}),
        _resp_text("先这样"),
        _resp_tool("poll", "write_stdin", {"session_id": "process-1"}),
        _resp_text("会话已结束"),
    ])

    def poll(args):
        raise ToolExecutionError("unknown session_id: process-1")

    registry = _registry_with(
        Tool("exec_command", "Start", {}, lambda args: '{"status":"running","session_id":"process-1"}'),
        Tool("write_stdin", "Poll", {}, poll),
    )
    session = AgentSession(router, registry, orchestrate=False)

    result = session.chat("请运行测试")
    # A dead session is terminal evidence; it must not force a poll loop.
    assert session.last_run_status == "completed"
    assert "会话已结束" in result
    assert "命令工具报错" in result


@pytest.mark.parametrize("alive", [False, True])
def test_pty_session_is_recorded_as_terminal_evidence(alive):
    from app.agent.terminal_execution import record_session_state
    from app.tools.registry import Tool

    router = FakeRouter([
        _resp_tool("open", "terminal_open", {"command": "pytest"}),
        _resp_text("终端会话已就绪" if alive else "测试已完成"),
    ])

    def run_pty(args):
        record_session_state("term-1", alive, None if alive else 0)
        return "[session term-1] ok"

    registry = _registry_with(Tool("terminal_open", "Open PTY", {}, run_pty))
    session = AgentSession(router, registry, orchestrate=False)

    assert session.chat("请运行测试") == ("终端会话已就绪" if alive else "测试已完成")
    assert session.last_run_status == "completed"
    assert len(router.calls) == 2


def test_wait_for_exit_pty_uses_terminal_send_on_oauth_retry_and_continue():
    from app.agent.terminal_execution import record_session_state

    class OAuthRouter(FakeRouter):
        provider = "openai_chatgpt"

        def create_message(self, messages, tools=None, require_tool=False, **kwargs):
            if require_tool:
                forced_tools.append([tool["name"] for tool in tools])
            return super().create_message(messages, tools=tools)

    forced_tools = []
    router = OAuthRouter([
        _resp_tool("open", "terminal_open", {"command": "pytest", "wait_for_exit": True}),
        _resp_text("仍在运行"),
        _resp_text("仍在运行"),
        _resp_text("继续等待"),
        _resp_tool("poll", "terminal_send", {"session_id": "term-1", "input": "", "enter": False}),
        _resp_text("测试已结束"),
    ])

    def open_pty(args):
        record_session_state("term-1", True, wait_for_exit=args["wait_for_exit"])
        return "[session term-1]"

    def poll_pty(args):
        record_session_state(args["session_id"], False, 0, wait_for_exit=True)
        return "[exit_code=0]"

    registry = _registry_with(
        Tool("terminal_open", "Open PTY", {}, open_pty),
        Tool("terminal_send", "Poll PTY", {}, poll_pty),
        Tool("write_stdin", "Poll command", {}, lambda _: pytest.fail("wrong polling tool")),
    )
    session = AgentSession(router, registry, orchestrate=False)

    assert "terminal_send" in session.chat("请运行测试")
    assert session.last_run_status == "blocked"
    assert session.chat("继续") == "测试已结束"
    assert session.last_run_status == "completed"
    assert forced_tools == [["terminal_send"], ["terminal_send"]]


@pytest.mark.parametrize("orchestrate", [False, True])
def test_nonzero_command_exit_is_reported_without_blocking(orchestrate):
    from app.tools.registry import Tool

    router = FakeRouter([
        *([_plan_json({"id": "t1", "content": "运行测试"})] if orchestrate else []),
        _resp_tool("start", "exec_command", {"command": "pytest"}),
        _resp_text("测试失败，原因见输出"),
    ])
    terminal = Tool("exec_command", "Start", {},
                    lambda _: '{"status":"exited","exit_code":7,"session_id":"s1"}')
    session = AgentSession(router, _registry_with(terminal), orchestrate=orchestrate)

    result = session.chat("Please run the tests")
    # Reported as a fact; the model's analysis is preserved.
    assert "测试失败" in result
    assert "命令退出码为 7" in result
    assert session.last_run_status == "completed"


@pytest.mark.parametrize("request_text", ["Please run the tests", "麻烦把 CI 那套在本机走一遍"])
def test_nonzero_shell_exit_is_recorded_by_exit_hook(tmp_path, request_text):
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import SHELL

    router = FakeRouter([
        _resp_tool("start", "shell", {"command": "exit 7"}),
        _resp_text("命令已结束"),
    ])
    session = AgentSession(router, _registry_with(SHELL), orchestrate=False)

    with use_workspace_root(tmp_path):
        result = session.chat(request_text)
    # Reported as a fact; the model's analysis is preserved.
    assert "命令退出码为 7" in result
    assert "命令已结束" in result
    assert session.last_run_status == "completed"
    assert len(router.calls) == 2


@pytest.mark.parametrize("run_another_command", [False, True])
def test_shell_timeout_is_reported_without_forcing_oauth_tool_call(tmp_path, monkeypatch, run_another_command):
    import subprocess

    from app.config.loader import use_workspace_root
    from app.tools.builtin import shell

    class OAuthRouter(FakeRouter):
        provider = "openai_chatgpt"

        def create_message(self, messages, tools=None, require_tool=False, **kwargs):
            assert not require_tool
            return super().create_message(messages, tools=tools)

    def run_process(argv, *, cwd, timeout, cancel):
        if timeout == 1:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(shell, "run_process", run_process)
    router = OAuthRouter([
        _resp_tool("timeout", "shell", {"command": "echo check", "timeout": 1}),
        *([_resp_tool("ok", "shell", {"command": "echo other"})] if run_another_command else []),
        _resp_text("检查已结束"),
    ])
    session = AgentSession(router, _registry_with(shell.SHELL), orchestrate=False)

    with use_workspace_root(tmp_path):
        result = session.chat("请运行测试")

    assert result.startswith("检查已结束")
    assert "命令工具报错：timeout: command exceeded 1s and was killed" in result
    assert len(router.calls) == (3 if run_another_command else 2)


def test_later_success_keeps_earlier_nonzero_command_exits(tmp_path):
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import SHELL

    router = FakeRouter([
        _resp_tool("first", "shell", {"command": "exit 7"}),
        _resp_tool("second", "exec_command", {"command": "run"}),
        _resp_tool("last", "shell", {"command": "exit 0"}),
        _resp_text("检查已结束"),
    ])
    terminal = Tool("exec_command", "Start", {}, lambda _: '{"status":"exited","exit_code":2}')
    session = AgentSession(router, _registry_with(SHELL, terminal), orchestrate=False)

    with use_workspace_root(tmp_path):
        result = session.chat("请运行测试")

    assert result == "检查已结束\n\n[命令退出码为 7；命令退出码为 2]"
    assert session.last_run_status == "completed"


def test_terminal_request_does_not_retry_after_approval_denial():
    router = FakeRouter([_resp_tool("start", "exec_command", {}), _resp_text("已运行测试")])
    tool = Tool("exec_command", "Start command", {}, lambda _: pytest.fail("denied tool executed"),
                requires_approval=True)
    session = AgentSession(router, _registry_with(tool), approval=DenyAll(), orchestrate=False)

    result = session.chat("请运行测试")
    # Denial is surfaced as a fact next to the answer, not as a blocking turn.
    assert "已运行测试" in result
    assert "工具审批未通过：exec_command" in result
    assert session.last_run_status == "completed"
    assert len(router.calls) == 2


@pytest.mark.parametrize(("prompt", "resume"), [("继续", False), ("current", True)])
def test_continue_polls_only_the_original_terminal_session(prompt, resume):
    router = FakeRouter([
        _resp_tool("start", "exec_command", {"command": "pytest"}),
        _resp_text("已完成"),
        _resp_text("已完成"),
        _resp_tool("old", "write_stdin", {"session_id": "old"}),
        _resp_text("已完成"),
        _resp_tool("current", "write_stdin", {"session_id": "current"}),
        _resp_text("本次测试已结束"),
    ])
    registry = _registry_with(
        Tool("exec_command", "Start", {}, lambda _: '{"status":"running","session_id":"current"}'),
        Tool("write_stdin", "Poll", {}, lambda _: '{"status":"exited","exit_code":0}'),
    )
    session = AgentSession(router, registry, orchestrate=False)

    assert "进程尚未退出" in session.chat("请运行测试")
    assert session.last_run_status == "blocked"
    assert session.chat(prompt, resume=resume) == "本次测试已结束"
    assert session.last_run_status == "completed"


@pytest.mark.parametrize("prompt", ["继续", "current"])
def test_resume_with_both_a_task_and_a_pending_process(prompt):
    from app.agent.tasks import Task

    responses = [_resp_tool("poll", "write_stdin", {"session_id": "current"})]
    if prompt == "继续":
        responses.append(_resp_tool("verify", "echo", {"msg": "检查结果并补回归"}))
    responses.append(_resp_text("已处理"))
    router = FakeRouter(responses)
    poll = Tool("write_stdin", "Poll", {}, lambda _: '{"status":"exited","exit_code":0}')
    session = AgentSession(router, _registry_with(poll, _echo_tool()), mode="auto", orchestrate=True)
    session.task_store.add(Task(id="remaining", content="检查结果并补回归"))
    session._pending_terminal_sessions["current"] = "write_stdin"

    assert session.chat(prompt, resume=prompt == "current") == "已处理"
    assert session.last_run_status == "completed"
    assert not session.pending_terminal_sessions
    if prompt == "继续":
        assert session.execution_mode.value == "task"
        assert session.task_store.get("remaining").status == "completed"
        assert "拿到退出结果后继续完成任务" in str(router.calls[0])
        assert len(router.calls) == 3
    else:
        assert session.execution_mode.value == "direct"
        assert session.task_store.get("remaining").status == "pending"
        assert len(router.calls) == 2


def test_running_process_can_be_polled_by_id_after_an_unrelated_turn():
    router = FakeRouter([
        _resp_tool("start", "exec_command", {"command": "pytest"}),
        _resp_text("仍在运行"),
        _resp_text("仍在运行，等待轮询"),
        _resp_text("索引在运行后写入"),
        _resp_tool("late", "write_stdin", {"session_id": "current"}),
        _resp_text("进程已结束"),
    ])
    registry = _registry_with(
        Tool("exec_command", "Start", {}, lambda _: '{"status":"running","session_id":"current"}'),
        Tool("write_stdin", "Poll", {}, lambda _: '{"status":"exited","exit_code":2}'),
    )
    session = AgentSession(router, registry, orchestrate=False)

    assert "进程尚未退出" in session.chat("请运行测试")
    # An unrelated question can finish without waiting for the process.
    answer = session.chat("索引何时写入？")
    assert "索引在运行后写入" in answer
    assert "本轮未等待的进程仍可续接：current" in answer
    assert session.last_run_status == "completed"
    # An explicit tool call takes ownership even without a magic continuation phrase.
    assert session.chat("查询 current 的退出状态") == "进程已结束\n\n[命令退出码为 2]"
    assert session.last_turn_execution.facts() == {"command_exit_codes": [2]}
    assert not session._pending_terminal_sessions


@pytest.mark.parametrize("start_tool", ["exec_command", "terminal_open"])
@pytest.mark.parametrize("close_prompt", ["关闭 current", "继续"])
def test_closed_process_is_no_longer_resumable(start_tool, close_prompt):
    from app.agent.terminal_execution import record_session_state

    def start(_):
        if start_tool == "exec_command":
            return '{"status":"running","session_id":"current"}'
        record_session_state("current", True, wait_for_exit=True)
        return "进程仍在运行"

    def close(_):
        record_session_state("current", False, -15, executed=False)
        return "已关闭 session current"

    router = FakeRouter([
        _resp_tool("start", start_tool, {"command": "pytest"}),
        _resp_text("仍在运行"),
        _resp_text("仍在运行"),
        _resp_tool("close", "terminal_close", {"session_id": "current"}),
        _resp_text("已关闭。"),
        _resp_text("已关闭。"),
    ])
    registry = _registry_with(Tool(start_tool, "Start", {}, start), Tool("terminal_close", "Close", {}, close))
    session = AgentSession(router, registry, orchestrate=False)

    assert "进程尚未退出" in session.chat("请运行测试")
    assert "current" in session.pending_terminal_sessions
    answer = session.chat(close_prompt)
    assert answer.startswith("已关闭。")
    assert "命令退出码为 -15" in answer
    assert "仍可续接" not in answer
    assert session.last_run_status == "completed"
    assert session.pending_terminal_sessions == {}


def test_progress_alone_cannot_satisfy_an_action_request():
    router = FakeRouter([
        _resp_tool("progress", "report_progress", {"next_step": "检查代码", "reason": "定位异常"}),
        _resp_text("已修改。"),
        _resp_text("已修改。"),
    ])
    events = []
    session = AgentSession(router, _registry_with(_echo_tool()), on_event=events.append)

    with pytest.raises(RuntimeError, match="未进行结构化工具调用"):
        session.chat("请修复代码")

    assert not any(event.kind in {"progress", "text"} for event in events)
    assert router.calls[1][-1]["content"][0]["is_error"]


def test_direct_action_request_fails_if_model_only_simulates_tools():
    import pytest

    router = FakeRouter([
        _resp_text("我将调用 edit_file(...)"),
        _resp_text("[历史工具调用 edit_file] {}"),
    ])
    seen = []
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
        max_steps=2,
        on_event=seen.append,
    )

    with pytest.raises(RuntimeError, match="请求未执行"):
        session.chat("请修复代码")
    assert not any(event.kind == "text" for event in seen)


def test_direct_explanation_about_fixing_code_does_not_require_tools():
    router = FakeRouter([_resp_text("可以先定位错误，再修改代码。")])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
    )

    assert session.chat("如何修复代码？") == "可以先定位错误，再修改代码。"
    assert len(router.calls) == 1


def test_pasted_action_log_does_not_become_current_execution_request():
    router = FakeRouter([_resp_text("这是日志中的旧请求，不会执行。")])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
    )

    answer = session.chat("请解释这段日志\n[历史请求] 继续帮我修复代码")
    assert answer == "这是日志中的旧请求，不会执行。"
    assert len(router.calls) == 1


def test_pasted_log_does_not_let_model_simulate_a_new_tool_call():
    router = FakeRouter([
        _resp_text('[历史工具调用 edit_file] {"path": "a.py"}'),
        _resp_text("日志中的 edit_file 只是文字，本轮没有执行。"),
    ])
    seen = []
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
        on_event=seen.append,
    )

    answer = session.chat("还是不行，[Pasted text #1 +24 lines]\n请分析这段日志")
    assert answer == "日志中的 edit_file 只是文字，本轮没有执行。"
    assert "不要把历史记录或文字当作实际执行" in router.calls[1][-1]["content"]
    assert not any("历史工具调用" in event.text for event in seen)


def test_explaining_tool_syntax_is_not_treated_as_execution():
    router = FakeRouter([_resp_text("edit_file(path='a.py') 是工具调用示例。")])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
    )

    assert session.chat("请解释工具调用语法") == "edit_file(path='a.py') 是工具调用示例。"
    assert len(router.calls) == 1


def test_auto_mode_uses_planner_for_multi_step_request():
    """auto 模式的明显多步骤请求进入 Task/Orchestrator 路径。"""
    router = FakeRouter([
        _plan_json({"id": "t1", "content": "唯一任务", "dependencies": []}),
        _resp_text("任务完成"),
    ])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
    )
    assert "未完成" in session.chat("修改多个文件并运行测试")
    assert session.last_run_status == "blocked"
    assert session.execution_mode.value == "task"
    assert len(router.calls) == 2


def test_orchestrated_chat_copies_run_stats_to_session():
    """orchestrate=True 时,chat 委托 Orchestrator,并把 run 统计拷回 session。"""
    from app.agent.events import RUN_COMPLETED
    router = FakeRouter([
        _plan_json({"id": "t1", "content": "唯一任务", "dependencies": []}),
        _resp_text("做完了", in_tokens=6, out_tokens=4),
    ])
    seen: list = []
    session = AgentSession(
        llm=router, tools=_registry_with(_echo_tool()),
        orchestrate=True, on_run_event=seen.append,
    )
    answer = session.chat("帮我做点事")
    assert answer == "做完了"
    # 发了 run_completed;统计被拷回 session
    assert any(e.kind == RUN_COMPLETED for e in seen)
    assert session.last_turn_usage["output_tokens"] > 0
    assert session.last_run_status == "completed"
    assert session.last_goal == "帮我做点事"


def test_auto_execute_keeps_single_step_action_in_direct_mode(tmp_path, monkeypatch):
    """免审批策略不应增加一次 Planner 调用。"""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    router = FakeRouter([
        _resp_tool("write", "edit_file", {"path": "x"}),
        _resp_text("修复完成"),
    ])
    edit = Tool("edit_file", "Edit", {}, lambda _: str((tmp_path / "x").write_text("fixed")))
    session = AgentSession(llm=router, tools=_registry_with(edit),
                           orchestrate=True, mode="auto")
    session.enable_auto_execute()
    assert session.chat("请修复代码") == "修复完成"
    assert session.last_turn_execution.facts() == {"file_write_tools": ["edit_file"]}
    assert session.execution_mode.value == "direct"
    assert len(router.calls) == 2
    assert session.last_run_status == "completed"


def test_auto_execute_finishes_all_tasks_beyond_normal_global_budget():
    """自动执行按任务进展持续推进，不因普通 run 的全局轮次预算提前停下。"""
    router = FakeRouter([
        _plan_json(
            {"id": "t1", "content": "完成第一步", "dependencies": []},
            {"id": "t2", "content": "验证第二步", "dependencies": ["t1"]},
        ),
        _resp_text("第一步完成"),
        _resp_tool("verify", "echo", {"msg": "verified"}),
        _resp_text("验证完成"),
    ])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_echo_tool()),
        orchestrate=True,
        mode="auto",
        max_steps=1,
        max_task_steps=2,
    )
    session.enable_auto_execute()

    assert session.chat("分步骤完成第一步并验证第二步") == "验证完成"
    assert session.last_run_status == "completed"
    assert session.task_store.summary()["completed"] == 2


def test_auto_execute_bypasses_task_mode_approval():
    router = FakeRouter([
        _plan_json({"id": "t1", "content": "执行必要操作", "dependencies": []}),
        _resp_tool("c1", "danger", {}),
        _resp_text("操作完成"),
    ])
    session = AgentSession(
        llm=router,
        tools=_registry_with(_danger_tool()),
        approval=DenyAll(),
        orchestrate=True,
        mode="task",
        max_task_steps=2,
    )
    session.enable_auto_execute()

    assert session.chat("请执行必要操作") == "操作完成"
    assert session.last_run_status == "completed"


def test_orchestrated_chat_cancel_stops_run():
    """传入已取消的 CancelToken,编排路径在规划前就干净退出。"""
    from app.agent.cancel import CancelToken
    router = FakeRouter([_plan_json({"id": "t1", "content": "x"})])
    session = AgentSession(llm=router, tools=_registry_with(_echo_tool()), orchestrate=True)
    token = CancelToken()
    token.cancel()
    answer = session.chat("做事", cancel=token)
    assert answer == "已取消。"
    assert session.last_run_status == "cancelled"


def test_legacy_chat_unaffected_by_orchestrate_flag_default():
    """默认 orchestrate=False:仍走单轮循环,行为与历史一致。

    注意 run 状态：Direct 路径现在也参与统一状态模型（原先只有编排路径写
    last_run_status，Direct 恒为 ""）。自动模式的续跑判定依赖这个状态区分
    "正常收口" / "预算耗尽" / "被取消"，留空会被当成未知而停下。
    """
    router = FakeRouter([_resp_text("hi")])
    session = AgentSession(llm=router, tools=_registry_with(_echo_tool()))
    assert session.chat("hello") == "hi"
    # 模型主动收口（无工具调用、有正文）→ completed
    assert session.last_run_status == "completed"


def test_legacy_direct_budget_exhausted_status():
    """Direct 预算耗尽必须发出可见提示，且不把最后的工具结果当成完成。"""
    router = FakeRouter([_resp_tool(f"call_{i}", "echo", {"msg": str(i)}) for i in range(8)])
    seen = []
    session = AgentSession(llm=router, tools=_registry_with(_echo_tool()), on_event=seen.append)
    session.max_steps = 2
    answer = session.chat("一直调用工具")
    assert "最大步数" in answer
    assert session.last_run_status == "budget_exhausted"
    assert [event.text for event in seen if event.kind == "text"] == [answer]
    assert len(router.calls) == 2
    assert session.messages[-1]["content"][0]["type"] == "tool_result"


def test_legacy_direct_cancel_records_cancelled_status():
    """Direct 路径被取消时状态是 cancelled。"""
    from app.agent.cancel import CancelToken

    router = FakeRouter([_resp_text("hi")])
    session = AgentSession(llm=router, tools=_registry_with(_echo_tool()))
    token = CancelToken()
    token.cancel()
    answer = session.chat("hello", cancel=token)
    assert answer == "已中断。"
    assert session.last_run_status == "cancelled"


def test_auto_execution_does_not_override_explicit_loop_acceptance_routing():
    session = AgentSession(llm=FakeRouter([]), tools=_registry_with(_echo_tool()),
                           orchestrate=True, mode="auto")
    request = "请修复代码，直到测试通过"
    normal_mode = session._select_mode(request, None, False)
    session.enable_auto_execute()
    assert session._select_mode(request, None, False) == normal_mode
