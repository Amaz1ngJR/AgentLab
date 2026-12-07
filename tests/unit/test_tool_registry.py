"""ToolDescriptor、分级审批和统一审计的离线测试。"""

from unittest.mock import patch

import pytest

from app.tools.builtin import default_tools
from app.tools.registry import Tool, ToolDescriptor, ToolRegistry


def _descriptor(**overrides):
    values = {
        "name": "sample",
        "description": "sample tool",
        "input_schema": {"type": "object", "properties": {}},
        "executor": lambda args: f"ok:{args.get('value', '')}",
    }
    values.update(overrides)
    return ToolDescriptor(**values)


def test_tool_is_backward_compatible_alias():
    assert Tool is ToolDescriptor
    assert isinstance(_descriptor(), Tool)


def test_legacy_positional_approval_arguments_remain_compatible():
    tool = Tool(
        "legacy",
        "legacy tool",
        {"type": "object", "properties": {}},
        lambda _: "ok",
        True,
        lambda args: "legacy_external" if args.get("external") else None,
    )
    assert tool.approval_action({}) == "legacy"
    assert tool.approval_action({"external": True}) == "legacy_external"


def test_risk_drives_default_approval():
    assert _descriptor(risk="read").approval_action({}) is None
    assert _descriptor(risk="network").approval_action({}) == "sample"
    assert _descriptor(risk="execute").approval_action({}) == "sample"


def test_explicit_approval_override_wins_over_risk_default():
    tool = _descriptor(risk="network", requires_approval=False)
    assert tool.approval_action({}) is None


def test_unknown_risk_is_rejected():
    with pytest.raises(ValueError, match="unknown tool risk"):
        _descriptor(risk="superuser")


def test_builtin_tools_declare_risk_and_target_metadata():
    tools = {tool.name: tool for tool in default_tools()}
    assert tools["read_file"].risk == "read"
    assert tools["write_file"].risk == "write"
    assert tools["code_search"].target_type == "filesystem"
    assert tools["shell"].risk == "execute"
    assert tools["web_search"].risk == "network"
    assert tools["web_fetch"].scope == "public_web"
    assert all(tool.origin == "builtin" for tool in tools.values())


def test_file_audit_summaries_do_not_store_file_contents():
    tools = {tool.name: tool for tool in default_tools()}
    write_args, _ = tools["write_file"].audit_summary(
        {"path": "note.txt", "content": "private file body"},
        "wrote note.txt",
    )
    _, read_result = tools["read_file"].audit_summary(
        {"path": "note.txt"},
        "private file body",
    )

    assert "private file body" not in write_args
    assert '"content_chars": 17' in write_args
    assert read_result == "returned_chars=17"


def test_registry_emits_structured_success_audit():
    events = []
    tool = _descriptor(
        risk="write",
        target_type="filesystem",
        scope="workspace",
        origin="builtin",
        host="local",
        requires_observation=True,
    )
    registry = ToolRegistry(audit_sink=events.append)
    registry.register(tool)

    output, is_error = registry.execute(
        "sample",
        {"value": "done"},
        approved_action="sample",
    )

    assert (output, is_error) == ("ok:done", False)
    assert len(events) == 1
    event = events[0]
    assert event.tool_name == "sample"
    assert event.risk == "write"
    assert event.target_type == "filesystem"
    assert event.scope == "workspace"
    assert event.origin == "builtin"
    assert event.host == "local"
    assert event.requires_observation is True
    assert event.approval_action == "sample"
    assert event.outcome == "completed"
    assert '"value": "done"' in event.args_summary


def test_registry_audits_missing_approval_and_user_denial():
    events = []
    registry = ToolRegistry(audit_sink=events.append)
    registry.register(_descriptor(risk="execute"))

    output, is_error = registry.execute("sample", {})
    registry.record_denied("sample", {"value": "no"}, approval_action="sample")

    assert is_error is True
    assert output == "approval required: sample"
    assert [event.outcome for event in events] == ["approval_required", "denied"]


def test_registry_audits_executor_error():
    events = []

    def explode(_):
        raise RuntimeError("boom")

    registry = ToolRegistry(audit_sink=events.append)
    registry.register(_descriptor(executor=explode))

    output, is_error = registry.execute("sample", {})

    assert is_error is True
    assert output == "RuntimeError: boom"
    assert events[0].outcome == "error"
    assert events[0].is_error is True


def test_only_process_failures_are_fatal():
    """普通工具错误可回灌给模型;超时/进程异常才标记为任务级失败。"""
    from app.tools.registry import ProcessFailure

    def ordinary(_):
        raise ValueError("bad input")

    def broken_process(_):
        raise ProcessFailure("timeout: command exceeded 30s")

    registry = ToolRegistry()
    registry.register(_descriptor(name="ordinary", executor=ordinary))
    registry.register(_descriptor(name="broken", executor=broken_process))

    ordinary_outcome = registry.execute("ordinary", {})
    broken_outcome = registry.execute("broken", {})
    missing = registry.execute("nope", {})

    assert ordinary_outcome.is_error and not ordinary_outcome.fatal
    assert broken_outcome.is_error and broken_outcome.fatal
    assert missing.is_error and not missing.fatal
    # 仍是二元组:解包、下标、比较都不变。
    assert ordinary_outcome == ("ValueError: bad input", True)
    assert broken_outcome[0].startswith("timeout:")




def test_registry_filters_visible_schemas_without_restricting_execution():
    registry = ToolRegistry()
    registry.register(_descriptor(name="inspect", capabilities={"inspect"}))
    registry.register(_descriptor(name="verify", capabilities={"verify"}))

    assert [item["name"] for item in registry.schemas(capabilities={"inspect"})] == ["inspect"]
    assert [item["name"] for item in registry.schemas(exclude={"verify"})] == ["inspect"]
    output, is_error = registry.execute("verify", {})
    assert (output, is_error) == ("ok:", False)


def test_registry_assigns_default_capabilities_to_builtin_tools():
    tools = {tool.name: tool for tool in default_tools()}
    assert "inspect" in tools["read_file"].capabilities
    assert "filesystem_write" in tools["edit_file"].capabilities
    assert "verify" in tools["shell"].capabilities
    assert "network" in tools["web_search"].capabilities


LOCAL_TOOL_NAMES = {
    "read_file", "write_file", "list_dir", "edit_file", "code_search", "shell",
}


def _registry_with_defaults() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in default_tools():
        registry.register(tool)
    return registry


def test_tool_surface_is_static_across_task_text():
    """工具面静态：不随任务措辞增删，联网/浏览器工具始终可见。"""
    registry = _registry_with_defaults()
    baseline = {item["name"] for item in registry.schemas_for_task("解释这个函数")}
    assert LOCAL_TOOL_NAMES <= baseline
    assert {"web_search", "web_fetch"} <= baseline

    for task in (
        "查一下最新的官方 changelog",
        "不要联网，只根据本地代码解释",
        "请读取 https://example.com/a 并总结",
        "看下当前改动",
    ):
        names = {item["name"] for item in registry.schemas_for_task(task)}
        assert names == baseline, task


def test_web_tools_require_approval_by_default():
    """联网风险交给 ApprovalPolicy：没有 approved_action 就不执行。"""
    registry = _registry_with_defaults()
    result, error = registry.execute("web_search", {"query": "x"})
    assert error is True
    assert result == "approval required: web_search"

    # 审批通过后才允许真正执行（离线下两个搜索后端都返回空结果）。
    with (
        patch("app.tools.builtin.web_search._search_duckduckgo", return_value=([], None)),
        patch("app.tools.builtin.web_search._search_with_requests", return_value=([], None)),
    ):
        assert registry.execute(
            "web_search", {"query": "x"}, approved_action="web_search",
        )[1] is False


def test_web_fetch_requires_approval_by_default():
    registry = _registry_with_defaults()
    result, error = registry.execute("web_fetch", {"url": "https://example.com/a"})
    assert error is True
    assert result == "approval required: web_fetch"


def test_schemas_for_stage_can_explicitly_include_a_tool():
    registry = ToolRegistry()
    registry.register(_descriptor(name="custom", capabilities={"custom"}))
    assert [item["name"] for item in registry.schemas_for_stage(
        "inspect", include={"custom"}
    )] == ["custom"]


def test_custom_audit_redactor_hides_payload():
    events = []

    def summarize(args, result):
        return f"value_length={len(args.get('value', ''))}", f"result_length={len(result)}"

    registry = ToolRegistry(audit_sink=events.append)
    registry.register(_descriptor(audit_redactor=summarize))
    registry.execute("sample", {"value": "private text"})

    assert events[0].args_summary == "value_length=12"
    assert events[0].result_summary == "result_length=15"
