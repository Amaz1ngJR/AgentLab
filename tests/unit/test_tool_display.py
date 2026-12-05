import json

import pytest
from prompt_toolkit.utils import get_cwidth

from app.util.tool_display import render_tool_result


def test_shell_shows_command_and_four_output_lines():
    text = render_tool_result("shell", {"command": "date; uptime"}, "first\nsecond\nthird\nfourth\nfifth", elapsed=3.3)
    assert text.splitlines() == ["  ● Bash(date; uptime) · 3.3s", "    ⎿ first", "      second", "      third", "      fourth … +1 行"]


def test_batch_reads_decode_json_instead_of_showing_envelope():
    output = json.dumps({"files": [{"path": "src/test.cpp", "start_line": 10, "end_line": 13,
                                    "content": "int main() {\n  return 0;\n}\n// end\n"}]})
    text = render_tool_result("read_files", {"requests": [{"path": "src/test.cpp"}]}, output)
    assert "ReadFiles(src/test.cpp)" in text
    assert "⎿ src/test.cpp (10-13)" in text
    assert "int main() {" in text
    assert "return 0;" in text
    assert '"files"' not in text
    assert "… +1 行" in text


def test_interactive_terminal_identifies_session_and_sent_command():
    text = render_tool_result("terminal_send", {"session_id": "term-4", "input": "vmstat 1 3"}, "cpu stats")
    assert "Terminal[term-4](vmstat 1 3)" in text
    assert "⎿ cpu stats" in text


@pytest.mark.parametrize("name", ["terminal_open", "terminal_send"])
def test_pty_exit_status_is_visible_above_long_output(name):
    prefix = "[session term-1]\n" if name == "terminal_open" else ""
    output = prefix + "one\ntwo\nthree\nfour\nfive\n[进程已结束，exit_code=7]"
    text = render_tool_result(name, {"session_id": "term-1", "wait_for_exit": True}, output)
    assert "ERR · " in text and "已退出 · exit_code=7" in text
    assert "… +1 行" in text and "five" not in text


def test_pty_open_displays_session_state_before_preview():
    output = "[session term-1]\none\ntwo\nthree\nfour\nfive"
    assert "交互会话已就绪 · term-1" in render_tool_result("terminal_open", {}, output)
    output += "\n[进程仍在运行；可用 terminal_send 空输入继续等待]"
    assert "仍在运行 · term-1" in render_tool_result("terminal_open", {"wait_for_exit": True}, output)


@pytest.mark.parametrize("width", [32, 100])
def test_archive_reference_survives_long_output_without_losing_id(width):
    from app.tools.output_archive import output_reference

    output_id = "out_" + "a123b456" * 8
    output = f"one\ntwo\nthree\nfour\nfive\n[exit code: 0]\n{output_reference(output_id)}"
    text = render_tool_result("shell", {}, output, width=width)
    lines = text.splitlines()
    assert f"output_id={output_id}" in "".join(line.strip() for line in lines)
    assert "… +1 行" in text and "five" not in text
    assert all(get_cwidth(line) <= width for line in lines)


def test_archive_continuation_keeps_offset_and_column():
    output_id = "out_" + "b" * 64
    output = f"one\ntwo\nthree\nfour\nfive\n[继续使用 read_tool_output: output_id={output_id} offset=8 column_offset=12]"
    text = render_tool_result("read_tool_output", {}, output)
    assert f"output_id={output_id}" in text and "offset=8 column_offset=12" in text


def test_archive_reference_in_history_budget_notice_remains_visible():
    from app.tools.output_archive import output_reference
    from app.tools.output_budget import truncate_tool_output

    output_id = "out_" + "d" * 64
    output = truncate_tool_output("one\ntwo\nthree\nfour\n" * 200, 400, reference=output_reference(output_id))
    text = render_tool_result("read_file", {}, output)
    assert f"output_id={output_id}" in text


def test_batch_read_reports_hidden_failures_pagination_and_pending_requests():
    from app.tools.output_archive import output_reference

    output_id = "out_" + "c" * 64
    output = json.dumps({
        "files": [{"path": "first.py", "content": "one\ntwo\nthree\nfour\nfive", "truncated": True},
                  {"path": "second.py", "error": "not found"}],
        "pending_indices": [2],
        "batch_notice": "[本轮探索输出达到共享上限] " + output_reference(output_id),
    })
    text = render_tool_result("read_files", {}, output)
    assert "读取失败：1 项" in text
    assert "文件内容已分页：1 项" in text
    assert "尚未读取 1 个请求" in text
    assert f"output_id={output_id}" in text
    assert "not found" not in text and "… +4 行" in text


def test_multiline_command_wraps_but_does_not_flood_terminal():
    command = "python3 - <<'PY'\n" + "print('hello')\n" * 100 + "PY"
    text = render_tool_result("shell", {"command": command}, "hello", width=60, elapsed=2.3)
    lines = text.splitlines()
    assert len(lines) == 3
    assert "python3 - <<'PY'" in text and "print('hello')" in text
    assert "2.3s" in text and "…" in text
    assert all(get_cwidth(line) <= 60 for line in lines)


def test_long_command_and_result_never_exceed_two_plus_four_lines():
    text = render_tool_result("shell", {"command": "echo " + "长命令" * 100},
                              "\n".join(["较长的结果" * 50] * 20), width=60, elapsed=12.5)
    lines = text.splitlines()
    assert len(lines) == 6
    assert lines[1].endswith(" · 12.5s")
    assert "… +16 行" in lines[-1]
    assert all(get_cwidth(line) <= 60 for line in lines)


def test_unicode_lines_respect_terminal_columns():
    text = render_tool_result("read_file", {"path": "中文文件.txt"}, "内容很长" * 100, width=45)
    assert all(get_cwidth(line) <= 45 for line in text.splitlines())
    assert "…" in text


def test_empty_output_and_errors_stay_explicit():
    text = render_tool_result("shell", {"command": "false"}, "", error=True)
    assert "ERR" in text and "Bash(false)" in text and "(无输出)" in text


def test_safe_header_does_not_dump_written_file_contents():
    text = render_tool_result("write_file", {"path": "main.py", "content": "huge private content"}, "written")
    assert "Write(main.py)" in text
    assert "huge private content" not in text


@pytest.mark.parametrize("requests", [None, 42, "invalid", {"path": "a.py"}])
def test_invalid_batch_read_arguments_do_not_break_rendering(requests):
    from app.util.tool_display import activity_label

    args = {"requests": requests}
    assert activity_label("read_files", args) == "ReadFiles()"
    text = render_tool_result("read_files", args, "invalid requests", error=True)
    assert "ERR · ReadFiles()" in text and "invalid requests" in text


def test_cli_turn_can_recover_from_invalid_batch_read_arguments(capsys):
    from app import cli
    from app.agent.runtime import AgentSession
    from app.tools.builtin.read_batch import READ_FILES
    from tests.support.runtime import FakeRouter, _registry_with, _resp_text, _resp_tool

    router = FakeRouter([_resp_tool("bad", "read_files", {"requests": None}), _resp_text("recovered")])
    session = AgentSession(router, _registry_with(READ_FILES), orchestrate=False, on_event=cli._print_event)
    assert session.chat("读取文件") == "recovered"
    assert "ERR · ReadFiles()" in capsys.readouterr().out


def test_strip_terminal_escapes_and_redact_before_rendering():
    text = render_tool_result("shell", {"command": "curl -H 'Authorization: Bearer secret123'"},
                              "\x1b[31merror\x1b[0m\napi_key=secret456")
    assert "\x1b" not in text
    assert "secret123" not in text and "secret456" not in text
    assert "error" in text


@pytest.mark.parametrize("legacy", [False, True])
def test_both_cli_execution_paths_render_invocations(capsys, legacy):
    from app import cli
    from app.agent.runtime import TurnEvent
    from app.agent.events import RunEvent, TOOL_COMPLETED
    kwargs = dict(tool_name="shell", tool_input={"command": "printf test"}, tool_output="test", elapsed_seconds=.2)
    if legacy:
        cli._print_event(TurnEvent(kind="tool_result", **kwargs))
    else:
        cli._print_run_event(RunEvent(kind=TOOL_COMPLETED, **kwargs))
    text = capsys.readouterr().out
    assert "Bash(printf test)" in text and "⎿ test" in text


def test_read_only_shell_has_no_no_changes_noise(monkeypatch, capsys):
    from app import cli
    import app.util.diff as diff
    monkeypatch.setattr(cli, "_SHELL_TREE_BEFORE", {})
    monkeypatch.setattr(diff, "snapshot_tree", lambda root: {})
    monkeypatch.setattr(diff, "diff_snapshots", lambda before, after: [])
    cli._render_shell_diff()
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(("output", "failed"), [
    ("ok\n[exit code: 0]", False),
    ("boom\n[exit code: 2]", True),
])
def test_shell_nonzero_exit_is_displayed_as_failure(output, failed, monkeypatch, capsys):
    """shell 非零退出不再是工具错误，但展示层仍要标成失败。"""
    from app import cli
    from app.agent.runtime import TurnEvent
    monkeypatch.setattr(cli, "_render_shell_diff", lambda: None)
    cli._print_event(TurnEvent(kind="tool_result", tool_name="shell",
                               tool_input={"command": "make test"}, tool_output=output))
    text = capsys.readouterr().out
    assert ("ERR · " in text) is failed


@pytest.mark.parametrize(("name", "status", "label", "failed"), [
    ("shell", 0, "已退出 · exit_code=0", False),
    ("exec_command", {"status": "exited", "exit_code": 7}, "已退出 · exit_code=7", True),
    ("write_stdin", {"status": "exited", "exit_code": 2}, "已退出 · exit_code=2", True),
    ("write_stdin", {"status": "running", "session_id": "term-1"}, "仍在运行 · term-1", False),
])
def test_command_status_survives_output_preview_truncation(name, status, label, failed):
    body = "one\ntwo\nthree\nfour\nfive"
    output = f"{body}\n[exit code: {status}]" if name == "shell" else json.dumps({**status, "output": body})
    text = render_tool_result(name, {}, output, width=45)
    assert label in text and "… +1 行" in text and "five" not in text
    assert ("ERR · " in text) is failed
    assert all(get_cwidth(line) <= 45 for line in text.splitlines())


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("outcome", ["success", "error", "denied", "cancelled"])
def test_cli_releases_edit_preview_on_terminal_events(legacy, outcome, monkeypatch):
    from app import cli
    from app.agent import events
    from app.agent.runtime import TurnEvent
    from app.util import diff

    handle = object()
    closed = []
    monkeypatch.setattr(cli, "_ACTIVE_VSCODE_DIFFS", [handle])
    monkeypatch.setattr(diff, "close_vscode_diff", closed.append)
    completed = "tool_result" if legacy else events.TOOL_COMPLETED
    denied = "tool_denied" if legacy else events.TOOL_DENIED
    kind = {"success": completed, "error": completed, "denied": denied, "cancelled": "tool_cancelled"}[outcome]
    event_type, render = (TurnEvent, cli._print_event) if legacy else (events.RunEvent, cli._print_run_event)
    render(event_type(kind=kind, tool_name="edit_file", tool_error=outcome == "error"))
    assert closed == [handle]
    assert not cli._ACTIVE_VSCODE_DIFFS
