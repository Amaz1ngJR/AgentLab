"""Runtime 任务上下文、请求预算与断点恢复的回归测试。"""
import pytest

from app.agent.runtime import AgentSession, TurnContextScope
from app.models.protocol import ModelResponse, ToolCall
from app.tools.registry import ToolDescriptor, ToolRegistry


class RecordingRouter:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    @property
    def model(self):
        return "fake-model"

    @property
    def provider(self):
        return "fake"

    @property
    def supports_vision(self):
        return False

    def create_message(self, messages, tools=None, system=None, **kwargs):
        self.calls.append([dict(item) for item in messages])
        if self.responses:
            return self.responses.pop(0)
        return ModelResponse(
            text="完成", tool_calls=[], usage={"input_tokens": 1, "output_tokens": 1},
            provider_payload=[{"type": "text", "text": "完成"}],
        )

    @staticmethod
    def format_tool_results(results):
        return [{
            "role": "user",
            "content": [{
                "type": "tool_result", "tool_use_id": r.tool_call_id,
                "content": r.output, "is_error": r.is_error,
            }],
        } for r in results]


def _tool(name, *, risk="read", output="ok"):
    def execute(args):
        if name == "shell":
            from app.agent.terminal_execution import record_shell_exit

            record_shell_exit(0)
        return output

    return ToolDescriptor(
        name=name,
        description=name,
        input_schema={
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": [],
        },
        executor=execute,
        risk=risk,
    )


def _session(*, responses):
    llm = RecordingRouter(responses)
    tools = ToolRegistry()
    tools.register(_tool("shell", risk="execute", output="staged"))
    tools.register(_tool("read_tool_output", output="output"))
    session = AgentSession(llm, tools)
    session.messages = [{"role": "user", "content": f"old-{i}"} for i in range(700)]
    session.session_id = "test-session"
    session._workspace_fingerprint = lambda: {}
    return session, llm


@pytest.mark.parametrize("prompt", [
    "当前暂存区的改动太多，你帮我拆分成两批吧，先把第一批放入暂存区中。",
    "运行测试并报告退出码",
    "解释 README.md 里的启动命令",
])
def test_ordinary_direct_preserves_long_history_without_an_override(prompt):
    session, llm = _session(responses=[])
    history = [{"role": "user", "content": f"old-{i} " + "previous evidence " * 12}
               for i in range(627)]
    session.messages = list(history)
    session.chat(prompt)

    assert session._turn_scope.scope is TurnContextScope.FULL
    assert llm.calls[0][:627] == history
    assert any(item.get("content") == prompt for item in llm.calls[0])
    assert session.messages[:627] == history
    assert session.messages[627]["content"] == prompt


@pytest.mark.parametrize("over_budget", [False, True])
def test_full_direct_without_manager_checks_budget_without_trimming_history(over_budget):
    session, llm = _session(responses=[])
    llm.context_size = 1024
    session.base_system_prompt = ""
    history = [{"role": "user", "content": "earlier evidence " * (400 if over_budget else 3)}]
    session.messages = list(history)

    result = session.chat("解释启动命令")

    assert session._turn_scope.scope is TurnContextScope.FULL
    assert session.messages[:1] == history
    if over_budget:
        assert llm.calls == []
        assert "预算" in result
        assert session.last_run_status == "blocked"
        assert session.latest_recovery() is None
    else:
        assert llm.calls[0][:1] == history


def test_full_direct_without_manager_saves_recovery_when_a_write_crosses_budget(tmp_path):
    import subprocess
    from dataclasses import replace

    from app.config.loader import use_workspace_root
    from app.tools.builtin.files import WRITE_FILE

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    write = ToolCall("write", "write_file", {"path": "note.txt", "content": "staged evidence"})
    session, llm = _session(responses=[ModelResponse("", [write], {}, [])])
    del session._workspace_fingerprint
    llm.context_size = 1024
    session.messages = []
    session.base_system_prompt = ""
    session.tools = ToolRegistry()

    def write_with_long_output(args):
        WRITE_FILE.executor(args)
        return "write result " * 400

    session.tools.register(replace(WRITE_FILE, executor=write_with_long_output))
    with use_workspace_root(tmp_path):
        result = session.chat("写入 note.txt")

    assert session._turn_scope.scope is TurnContextScope.FULL
    assert len(llm.calls) == 1
    assert (tmp_path / "note.txt").read_text() == "staged evidence"
    assert "恢复记录" in result
    assert session.last_run_status == "budget_exhausted"
    recovery = session.latest_recovery()
    assert recovery["completed_steps"][0]["tool"] == "write_file"
    assert "note.txt" in recovery["workspace_fingerprint"]["untracked_blobs"]


def test_commit_message_sends_no_main_history():
    tool_call = ToolCall(id="c1", name="shell", arguments={"command": "git status"})
    session, llm = _session(responses=[
        ModelResponse(
            text="", tool_calls=[tool_call], usage={"input_tokens": 5, "output_tokens": 1},
            provider_payload=[{"type": "function_call", "name": "shell", "arguments": "{}", "call_id": "c1"}],
        ),
        ModelResponse(
            text="拆分完成", tool_calls=[], usage={"input_tokens": 5, "output_tokens": 2},
            provider_payload=[{"type": "text", "text": "拆分完成"}],
        ),
    ])

    session.chat("根据暂存区生成提交说明")

    assert session.execution_mode.value == "direct"
    assert session._turn_scope.scope.value == "isolated"
    assert session._turn_scope.reason == "commit_message"
    assert llm.calls, "model should be called"
    first = llm.calls[0]
    assert len(first) <= 3
    assert not any(str(item.get("content", "")).startswith("old-") for item in first)
    assert [m.get("role") for m in session.messages[-2:]] == ["user", "assistant"]


def test_first_request_over_budget_is_blocked_without_provider_call():
    session, llm = _session(responses=[])
    session._estimate_request_tokens = lambda messages, tools: 100_000

    result = session.chat("根据暂存区生成提交说明")

    assert "预算" in result
    assert session.last_run_status == "blocked"
    assert session.last_run_error.startswith("context_budget_rejected: before_send")
    assert llm.calls == []
    assert session.latest_recovery() is None


def test_side_effect_then_over_budget_saves_recovery():
    from types import SimpleNamespace

    from app.agent.context import ContextBudgetExceeded

    tool_call = ToolCall(id="c1", name="shell", arguments={"command": "git add a"})
    session, llm = _session(responses=[
        ModelResponse(
            text="", tool_calls=[tool_call], usage={"input_tokens": 5, "output_tokens": 1},
            provider_payload=[{"type": "function_call", "name": "shell", "arguments": "{}", "call_id": "c1"}],
        ),
    ])
    def compact_before_model_call(*args, **kwargs):
        if llm.calls:
            raise ContextBudgetExceeded("无法压缩当前有效上下文")
        return False

    session.context_manager = SimpleNamespace(compact_before_model_call=compact_before_model_call)
    session._estimate_request_tokens = lambda messages, tools: 1000
    result = session.chat("拆分暂存区")

    assert "恢复记录" in result
    assert session.last_run_status == "budget_exhausted"
    assert len(llm.calls) == 1
    recovery = session.latest_recovery()
    assert recovery is not None
    assert recovery["pause_reason"] == "context_budget"
    assert recovery["completed_steps"][0]["tool"] == "shell"
    assert recovery["scope"] == "full"


def test_context_plan_precedes_model_request():
    from app.agent import events

    tool_call = ToolCall(id="c1", name="shell", arguments={"command": "git status"})
    session, llm = _session(responses=[
        ModelResponse(
            text="", tool_calls=[tool_call], usage={"input_tokens": 5, "output_tokens": 1},
            provider_payload=[{"type": "function_call", "name": "shell", "arguments": "{}", "call_id": "c1"}],
        ),
        ModelResponse(
            text="完成", tool_calls=[], usage={"input_tokens": 5, "output_tokens": 2},
            provider_payload=[{"type": "text", "text": "完成"}],
        ),
    ])
    run_events = []
    persisted = []
    session.subscribe_events(on_run=run_events.append)
    session.context_plan_sink = persisted.append

    session.chat("根据暂存区生成提交说明")

    plans = [event for event in run_events if event.kind == events.CONTEXT_PLAN]
    assert plans
    payload = plans[0].payload
    assert payload["scope"] == "isolated"
    assert payload["reason"] == "commit_message"
    assert payload["source_items"] == 700
    assert payload["planned_items"] <= 3
    assert payload["estimated_input_tokens"] > 0
    assert payload["projection"] == "none"
    assert payload["prefix_hash"].startswith("sha256:")
    assert persisted and persisted[0]["session_id"] == "test-session"
    assert llm.calls


def test_verify_recovery_detects_partial_hunk_by_index_blob():
    session, _ = _session(responses=[])
    session._workspace_fingerprint = lambda: {
        "head": "h1", "index_blobs": {"a.py": "blob1", "b.py": "blob2-new"},
    }
    record = {"workspace_fingerprint": {
        "head": "h1", "index_blobs": {"a.py": "blob1", "b.py": "blob2"},
    }}

    check = session.verify_recovery(record)

    assert check["ready"] is False
    assert check["changed_paths"] == ["b.py"]
    assert "git add" in check["message"]


def test_verify_recovery_accepts_matching_index_blobs():
    session, _ = _session(responses=[])
    fingerprint = {"head": "h1", "index_blobs": {"a.py": "blob1"}}
    session._workspace_fingerprint = lambda: fingerprint

    check = session.verify_recovery({"workspace_fingerprint": fingerprint})

    assert check["ready"] is True
    assert check["reason"] == "ok"


def test_verify_recovery_blocks_unexpected_staged_path():
    session, _ = _session(responses=[])
    session._workspace_fingerprint = lambda: {"head": "h1", "index_blobs": {"a.py": "a", "b.py": "b"}}
    check = session.verify_recovery({"workspace_fingerprint": {"head": "h1", "index_blobs": {"a.py": "a"}}})
    assert not check["ready"]
    assert check["changed_paths"] == ["b.py"]


def test_shell_compound_commands_record_write_side_effects():
    session, _ = _session(responses=[])
    assert not session._tool_has_side_effect("shell", {"command": "git status && git diff --stat"})
    assert session._tool_has_side_effect("shell", {"command": "git diff --stat && git add a.py"})
    assert session._tool_has_side_effect("shell", {"command": "git branch new-branch"})


def test_verify_recovery_blocks_when_head_moved():
    session, _ = _session(responses=[])
    session._workspace_fingerprint = lambda: {"head": "h2", "index_blobs": {"a.py": "blob1"}}
    record = {"workspace_fingerprint": {"head": "h1", "index_blobs": {"a.py": "blob1"}}}

    check = session.verify_recovery(record)

    assert check["ready"] is False
    assert check["reason"] == "head_changed"


def test_resume_recovery_uses_isolated_scope():
    tool_call = ToolCall(id="c1", name="shell", arguments={"command": "git status"})
    session, llm = _session(responses=[
        ModelResponse(
            text="", tool_calls=[tool_call], usage={"input_tokens": 5, "output_tokens": 1},
            provider_payload=[{"type": "function_call", "name": "shell", "arguments": "{}", "call_id": "c1"}],
        ),
        ModelResponse(
            text="完成", tool_calls=[], usage={"input_tokens": 5, "output_tokens": 2},
            provider_payload=[{"type": "text", "text": "完成"}],
        ),
    ])
    session.recovery_records = [{
        "status": "suspended", "scope": "isolated", "task_text": "拆分暂存区",
        "workspace_fingerprint": {},
    }]

    session.chat("继续", resume=True)

    assert session._turn_scope.scope.value == "isolated"
    assert session._turn_scope.reason == "resume_recovery"
    assert llm.calls
    assert not any(str(item.get("content", "")).startswith("old-") for item in llm.calls[0])


def test_resume_enforces_partial_stage_guard_and_settles_original_record():
    denied = ToolCall(id="blocked", name="shell", arguments={"command": "git add a.py"})
    checked = ToolCall(id="check", name="shell", arguments={"command": "git status"})
    session, llm = _session(responses=[
        ModelResponse("", [denied], {}, []),
        ModelResponse("", [checked], {}, []),
        ModelResponse("完成", [], {}, []),
    ])
    snapshot = {"head": "h1", "index_blobs": {"a.py": "first-hunk"}}
    session._workspace_fingerprint = lambda: snapshot
    session.recovery_records = [{
        "recovery_id": 12, "status": "suspended", "task_text": "拆分暂存区",
        "workspace_fingerprint": snapshot,
    }]
    updates = []
    session.recovery_status_sink = lambda record_id, status: updates.append((record_id, status))

    session.chat("继续", resume=True)

    assert "禁止 git add 整文件暂存" in str(llm.calls[1])
    assert session.latest_recovery() is None
    assert updates == [(12, "completed")]


def test_direct_recovery_does_not_use_unrelated_child_budget(tmp_path):
    from dataclasses import asdict

    from app.agent.subagents import SubagentSpec
    from app.config.loader import use_workspace_root

    session, llm = _session(responses=[
        ModelResponse("", [ToolCall("check", "shell", {"command": "git status"})], {}, []),
        ModelResponse("完成", [], {}, []),
    ])
    session.recovery_records = [{"status": "suspended", "task_text": "恢复本地暂存操作"}]
    session.child_records = [{
        "child_run_id": "unrelated", "parent_run_id": "old",
        "parent_workspace": str(tmp_path.resolve()), "delegation_allowed": True,
        "execution_status": "succeeded", "delivery_status": "none",
        "spec": asdict(SubagentSpec("unrelated", "之前的只读查询", read_only=True)),
        "budget": {"seconds_left": 0},
    }]
    with use_workspace_root(tmp_path):
        assert session.chat("继续", resume=True) == "完成"
    assert len(llm.calls) == 2
    assert session.latest_recovery() is None


def test_recovery_detects_changed_content_at_same_untracked_path(tmp_path):
    import subprocess

    from app.config.loader import use_workspace_root

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    path = tmp_path / "untracked.txt"
    path.write_text("first", encoding="utf-8")
    session, _ = _session(responses=[])
    del session._workspace_fingerprint
    with use_workspace_root(tmp_path):
        fingerprint = session._workspace_fingerprint()
        recovery = {"workspace_fingerprint": fingerprint}
        assert session.verify_recovery(recovery)["ready"]
        path.write_text("other", encoding="utf-8")
        assert session.verify_recovery(recovery)["reason"] == "untracked_changed"


@pytest.fixture
def local_submodule(tmp_path):
    import subprocess

    def git(cwd, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=cwd, check=True, capture_output=True, text=True,
        ).stdout.strip()

    source, parent = tmp_path / "source", tmp_path / "parent"
    for repo in (source, parent):
        repo.mkdir()
        git(repo, "init", "-q")
    (source / "tracked.txt").write_text("original")
    git(source, "add", "tracked.txt")
    git(source, "commit", "-qm", "initial")
    git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(source), "module")
    git(parent, "commit", "-qm", "add module")
    return parent, parent / "module", git


@pytest.mark.parametrize("change", ["unchanged", "worktree", "ignored_worktree", "index", "untracked"])
def test_resume_compares_submodule_content(local_submodule, change):
    from app.agent.recovery_git import RecoveryScope, checkpoint_matches_scope, recovery_snapshot
    from app.config.loader import use_workspace_root

    parent, module, git = local_submodule
    target = module / ("extra.txt" if change == "untracked" else "tracked.txt")
    target.write_text("A")
    if change == "ignored_worktree":
        git(parent, "config", "submodule.module.ignore", "all")
    if change == "index":
        git(module, "add", target.name)
    head = git(module, "rev-parse", "HEAD")
    check = ToolCall("check", "shell", {"command": "git status --short"})
    session, llm = _session(responses=[
        ModelResponse("", [check], {}, []), ModelResponse("完成", [], {}, []),
    ])
    del session._workspace_fingerprint
    with use_workspace_root(parent):
        before = session._workspace_fingerprint()
        session.recovery_records = [{
            "status": "suspended", "task_text": "整理暂存区",
            "workspace_fingerprint": recovery_snapshot(before),
        }]
        assert not before["unreadable"]
        if change != "unchanged":
            target.write_text("B")
        if change == "index":
            git(module, "add", target.name)
        assert git(module, "rev-parse", "HEAD") == head
        after = session._workspace_fingerprint()
        assert not after["unreadable"]
        assert checkpoint_matches_scope(before, after, RecoveryScope(), {}, {}, {}) == (change == "unchanged")
        session.chat("继续", resume=True)

    if change == "unchanged":
        assert session.last_run_status == "completed"
        assert llm.calls
    else:
        assert session.last_run_error == "recovery_conflict: submodule_changed"
        assert llm.calls == []


def test_submodule_uninitialized_missing_and_unreadable_are_distinct(local_submodule):
    from app.agent.recovery_git import recovery_snapshot, recovery_write_scope, workspace_fingerprint
    from app.config.loader import use_workspace_root

    parent, module, git = local_submodule
    session, _ = _session(responses=[])
    git(parent, "submodule", "deinit", "--", "module")
    with use_workspace_root(parent):
        uninitialized = workspace_fingerprint()
        assert not uninitialized["unreadable"]
        assert uninitialized["submodules"]["module"]["state"] == "uninitialized"
        snapshot = recovery_snapshot(uninitialized)
        legacy = {key: value for key, value in snapshot.items() if key != "submodules"}
        assert session.verify_recovery({"workspace_fingerprint": legacy}, current=uninitialized)["reason"] == "submodule_changed"
        scope, denial = recovery_write_scope("write_file", {"path": "module/file"}, set(), snapshot)
        assert denial and not scope.writes

        module.rmdir()
        missing = workspace_fingerprint()
        assert not missing["unreadable"]
        assert missing["submodules"]["module"]["state"] == "missing"
        assert not session.verify_recovery({"workspace_fingerprint": snapshot}, current=missing)["ready"]

        module.mkdir()
        (module / ".git").write_text("gitdir: missing-metadata")
        unreadable = workspace_fingerprint()
        assert unreadable["unreadable"]
        assert session.verify_recovery({"workspace_fingerprint": snapshot}, current=unreadable)["reason"] == "git_state_unavailable"


@pytest.mark.parametrize("exit_code", [0, 1])
def test_recovery_checkpoints_confirmed_writes_before_cancellation(tmp_path, exit_code):
    import subprocess
    from dataclasses import replace

    from app.agent.cancel import CancelToken
    from app.agent.terminal_execution import record_shell_exit
    from app.config.loader import use_workspace_root
    from app.storage import Storage

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("keep", encoding="utf-8")
    (tmp_path / "b.txt").write_text("stage", encoding="utf-8")
    stage_b = ToolCall("stage", "shell", {"command": "git add -- b.txt"})
    session, llm = _session(responses=[ModelResponse("", [stage_b], {}, [])])
    del session._workspace_fingerprint
    token = CancelToken()
    session.subscribe_events(on_turn=lambda event: token.cancel() if event.kind == "tool_result" else None)

    def stage(_):
        subprocess.run(["git", "add", "--", "b.txt"], cwd=tmp_path, check=True)
        record_shell_exit(exit_code)
        return "staged b.txt"

    session.tools.register(replace(_tool("shell", risk="execute"), executor=stage))
    store = Storage(tmp_path / "state.db")
    try:
        subprocess.run(["git", "add", "--", "a.txt"], cwd=tmp_path, check=True)
        # Keep the test database outside the worktree fingerprint.
        (tmp_path / ".git" / "info" / "exclude").write_text("state.db*\n", encoding="utf-8")
        store.create_session(session.session_id, "default", "codex", workspace=str(tmp_path))
        with use_workspace_root(tmp_path):
            recovery_id = store.save_turn_recovery({
                "session_id": session.session_id, "scope": "full", "task_text": "整理暂存区",
                "workspace_fingerprint": session._workspace_fingerprint(),
            })
            session.recovery_records = store.load_turn_recoveries(session.session_id)
            session.recovery_checkpoint_sink = store.checkpoint_turn_recovery
            session.chat("继续", resume=True, cancel=token)
            assert session.last_run_status == "cancelled"
            saved, = store.load_turn_recoveries(session.session_id)
            assert saved["recovery_id"] == recovery_id
            assert saved["status"] == "suspended"
            reloaded, _ = _session(responses=[])
            del reloaded._workspace_fingerprint
            if exit_code == 0:
                assert saved["completed_steps"][-1]["args"]["command"] == "git add -- b.txt"
                assert set(saved["workspace_fingerprint"]["index_blobs"]) == {"a.txt", "b.txt"}
                assert reloaded.verify_recovery(saved)["ready"]
            else:
                assert saved["completed_steps"] == []
                assert set(saved["workspace_fingerprint"]["index_blobs"]) == {"a.txt"}
                assert not reloaded.verify_recovery(saved)["ready"]
        assert len(llm.calls) == 1
    finally:
        store.close()


@pytest.mark.parametrize(("name", "args"), [
    ("shell", {"command": "git add a.py"}),
    ("shell", {"command": "git --no-pager add a.py"}),
    ("shell", {"command": "git stage a.py"}),
    ("shell", {"command": "git.exe add a.py"}),
    ("shell", {"command": "git add -A"}),
    ("shell", {"command": "git -C . add a.py"}),
    ("shell", {"command": "git update-index a.py"}),
    ("exec_command", {"cmd": "git add a.py"}),
    ("write_stdin", {"chars": "git add a.py\n"}),
    ("terminal_open", {"command": "git add a.py"}),
    ("terminal_send", {"input": "git add a.py"}),
])
def test_resume_denies_unscoped_or_protected_stage_commands(name, args):
    from app.agent.recovery_git import recovery_read_only, recovery_write_scope

    assert not recovery_read_only(name, args)
    scope, denial = recovery_write_scope(name, args, {"a.py"}, {})
    assert denial
    assert not scope.writes


@pytest.mark.parametrize("subdirectory", [False, True])
def test_resume_allows_exact_paths_and_cached_patch(tmp_path, monkeypatch, subdirectory):
    import subprocess

    from app.agent.recovery_git import recovery_write_scope, use_recovery_shell, workspace_fingerprint
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import _run_shell

    monkeypatch.setenv("AGENTLAB_PROCESS_SANDBOX", "workspace" if subdirectory else "approval-only")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    workspace = tmp_path / "engine" if subdirectory else tmp_path
    workspace.mkdir(exist_ok=True)
    a = (workspace / "a.py").relative_to(tmp_path).as_posix()
    b = (workspace / "b.py").relative_to(tmp_path).as_posix()
    (workspace / "a.py").write_bytes(b"original\n")
    subprocess.run(["git", "add", "--", a], cwd=tmp_path, check=True)
    (workspace / "a.py").write_bytes(b"new\n")
    patch = subprocess.check_output(["git", "diff", "--", a], cwd=tmp_path)
    patch_file = workspace / "my patch.diff"
    patch_file.write_bytes(patch)
    (workspace / "b.py").write_bytes(b"new file\n")
    with use_workspace_root(workspace):
        snapshot = workspace_fingerprint()
        args = {"command": 'git apply --cached -- "my patch.diff"'}
        scope, denial = recovery_write_scope("shell", args, {a}, snapshot)
        assert not denial
        assert scope.index == {a}
        # The file may change while waiting for approval. Use the checked bytes.
        patch_file.write_text("changed after scope check")
        with use_recovery_shell(scope):
            assert "[exit code: 0]" in _run_shell(args)
        assert subprocess.check_output(["git", "show", ":" + a], cwd=tmp_path) == b"new\n"
        args = {"command": "git --no-pager stage -- b.py"}
        scope, denial = recovery_write_scope("shell", args, {a}, snapshot)
        assert not denial
        with use_recovery_shell(scope):
            assert "[exit code: 0]" in _run_shell(args)
        assert subprocess.check_output(["git", "show", ":" + b], cwd=tmp_path) == b"new file\n"
        if subdirectory:
            patch_file.write_bytes(patch.replace(b"engine/a.py", b"outside.py"))
            scope, denial = recovery_write_scope(
                "shell", {"command": 'git apply --cached -- "my patch.diff"'}, {a}, snapshot,
            )
            assert denial and not scope.writes
            patch_file.write_bytes(
                b"diff --git a/engine/a.py b/engine/renamed.py\n"
                b"similarity index 100%\nrename from engine/a.py\nrename to engine/renamed.py\n",
            )
            args = {"command": 'git apply --cached -- "my patch.diff"'}
            scope, denial = recovery_write_scope("shell", args, {a}, snapshot)
            assert not denial and scope.index == {a, "engine/renamed.py"}
            with use_recovery_shell(scope):
                assert "[exit code: 0]" in _run_shell(args)
            assert subprocess.check_output(["git", "show", ":engine/renamed.py"], cwd=tmp_path) == b"new\n"


def test_resume_exposes_scoped_file_writes_and_saves_their_progress(tmp_path):
    import subprocess

    from app.agent.cancel import CancelToken
    from app.config.loader import use_workspace_root
    from app.tools.builtin.files import WRITE_FILE

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    write = ToolCall("write", "write_file", {"path": "note.txt", "content": "resumed"})
    session, _ = _session(responses=[ModelResponse("", [write], {}, [])])
    del session._workspace_fingerprint
    session.tools.register(WRITE_FILE)
    token = CancelToken()
    session.subscribe_events(on_turn=lambda event: token.cancel() if event.kind == "tool_result" else None)
    with use_workspace_root(tmp_path):
        record = {
            "status": "suspended", "task_text": "补充说明",
            "workspace_fingerprint": session._workspace_fingerprint(),
        }
        session.recovery_records = [record]
        session.chat("继续", resume=True, cancel=token)
        assert (tmp_path / "note.txt").read_text() == "resumed"
        assert record["completed_steps"][0]["tool"] == "write_file"
        assert session.verify_recovery(record)["ready"]


def test_resume_does_not_checkpoint_concurrent_edit_to_same_file(tmp_path):
    import subprocess
    from dataclasses import replace

    from app.config.loader import use_workspace_root
    from app.tools.builtin.files import EDIT_FILE

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    target = tmp_path / "note.txt"
    target.write_text("original\n")
    call = ToolCall("edit", "edit_file", {"path": target.name, "old_str": "original", "new_str": "edited"})
    session, llm = _session(responses=[ModelResponse("", [call], {}, [])])
    del session._workspace_fingerprint

    def edit_then_change(args):
        result = EDIT_FILE.executor(args)
        with target.open("a") as handle:
            handle.write("external line\n")
        return result

    session.tools.register(replace(EDIT_FILE, executor=edit_then_change))
    with use_workspace_root(tmp_path):
        before = session._workspace_fingerprint()
        record = {"status": "suspended", "task_text": "补充说明", "workspace_fingerprint": before}
        session.recovery_records = [record]
        session.chat("继续", resume=True)
        assert session.last_run_status == "blocked"
        assert record["workspace_fingerprint"] == before
        assert target.read_text() == "edited\nexternal line\n"
        assert len(llm.calls) == 1


def test_resume_retries_failed_git_patch_when_state_is_unchanged(tmp_path, monkeypatch):
    import subprocess

    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import SHELL

    monkeypatch.setenv("AGENTLAB_PROCESS_SANDBOX", "approval-only")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    target = tmp_path / "note.txt"
    target.write_bytes(b"original\n")
    subprocess.run(["git", "add", "--", target.name], cwd=tmp_path, check=True)
    target.write_bytes(b"edited\n")
    patch = subprocess.check_output(["git", "diff", "--", target.name], cwd=tmp_path)
    (tmp_path / "good.diff").write_bytes(patch)
    (tmp_path / "bad.diff").write_bytes(patch.replace(b"-original", b"-different"))
    calls = [
        ModelResponse("", [ToolCall(name, "shell", {"command": f"git apply --cached -- {name}.diff"})], {}, [])
        for name in ("bad", "good")
    ]
    session, llm = _session(responses=[*calls, ModelResponse("完成", [], {}, [])])
    session.tools.register(SHELL)
    del session._workspace_fingerprint
    with use_workspace_root(tmp_path):
        before = session._workspace_fingerprint()
        record = {"status": "suspended", "task_text": "继续暂存改动", "workspace_fingerprint": before}
        session.recovery_records = [record]
        session.chat("继续", resume=True)
        assert session.last_run_status == "completed"
        assert "'is_error': True" in str(llm.calls[1])
        assert [step["args"]["command"] for step in record["completed_steps"]] == [
            "git apply --cached -- good.diff",
        ]
        assert subprocess.check_output(["git", "show", ":note.txt"], cwd=tmp_path) == b"edited\n"


@pytest.mark.parametrize("external", ["worktree", "index", "intent-to-add", "same-path-index"])
def test_resume_does_not_checkpoint_unrelated_changes(tmp_path, external):
    import subprocess
    from dataclasses import replace

    from app.agent.terminal_execution import record_shell_exit
    from app.config.loader import use_workspace_root
    from app.storage import Storage

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)

    git("init", "-q")
    (tmp_path / "expected.txt").write_text("stage me")
    other = tmp_path / "other.txt"
    other.write_text("old")
    if external != "intent-to-add":
        git("add", "--", "other.txt")
    (tmp_path / ".git" / "info" / "exclude").write_text("state.db*\n")
    stage = ToolCall("stage", "shell", {"command": "git add -- expected.txt"})
    session, llm = _session(responses=[ModelResponse("", [stage], {}, []), ModelResponse("完成", [], {}, [])])
    del session._workspace_fingerprint

    def stage_and_edit(_):
        git("add", "--", "expected.txt")
        if external == "intent-to-add":
            git("add", "-N", "--", other.name)
        elif external == "same-path-index":
            blob = subprocess.check_output(
                ["git", "hash-object", "-w", "--stdin"], cwd=tmp_path, input=b"external staging",
            ).decode().strip()
            git("update-index", "--cacheinfo", "100644", blob, "expected.txt")
        else:
            other.write_text("changed by a different process")
        if external == "index":
            git("add", "--", other.name)
        record_shell_exit(0)
        return "ok"

    session.tools.register(replace(_tool("shell", risk="execute"), executor=stage_and_edit))
    store = Storage(tmp_path / "state.db")
    try:
        store.create_session(session.session_id, "default", "codex", workspace=str(tmp_path))
        with use_workspace_root(tmp_path):
            before = session._workspace_fingerprint()
            store.save_turn_recovery({
                "session_id": session.session_id, "task_text": "整理暂存区", "workspace_fingerprint": before,
            })
            session.recovery_records = store.load_turn_recoveries(session.session_id)
            session.recovery_checkpoint_sink = store.checkpoint_turn_recovery
            session.chat("继续", resume=True)
            assert session.last_run_status == "blocked"
            saved, = store.load_turn_recoveries(session.session_id)
            assert saved["workspace_fingerprint"] == before
            assert saved["completed_steps"] == []
            assert not session.verify_recovery(saved)["ready"]
            assert len(llm.calls) == 1
    finally:
        store.close()


def test_new_task_supersedes_old_recovery_across_session_reload(tmp_path):
    from app.storage import Storage

    store = Storage(tmp_path / "state.db")
    try:
        session, _ = _session(responses=[])
        store.create_session(session.session_id, "default", "codex")
        for task in ("更早的任务", "旧的暂存任务"):
            store.save_turn_recovery({"session_id": session.session_id, "task_text": task})
        session.recovery_records = store.load_turn_recoveries(session.session_id)
        session.recovery_status_sink = store.mark_turn_recovery
        assert session.chat("告诉我刚才哪些文件已经暂存") == "完成"
        assert session.chat("刚才已经暂存了哪些文件？") == "完成"
        assert session.latest_recovery()["task_text"] == "旧的暂存任务"
        assert store.load_turn_recoveries(session.session_id)[-1]["status"] == "suspended"
        session.chat("新任务：解释 README.md 里的启动命令")
        assert session.latest_recovery() is None

        reloaded, llm = _session(responses=[])
        reloaded.recovery_records = store.load_turn_recoveries(session.session_id)
        assert [record["status"] for record in reloaded.recovery_records] == ["superseded", "superseded"]
        assert reloaded.latest_recovery() is None
        reloaded.chat("继续解释 README.md", resume=True)
        assert "旧的暂存任务" not in str(llm.calls)
    finally:
        store.close()


@pytest.mark.parametrize("target", ["继续", "term-7"])
def test_resume_distinguishes_checkpoint_from_explicit_terminal(target):
    call = ToolCall("check", "shell", {"command": "git status"})
    session, llm = _session(responses=[
        ModelResponse("", [call], {}, []), ModelResponse("完成", [], {}, []),
    ])
    session.recovery_records = [{"status": "suspended", "task_text": "核对上轮暂存进度"}]
    session._pending_terminal_sessions["term-7"] = "terminal_send"

    session.chat(target, resume=True)

    if target == "继续":
        assert session._turn_scope.reason == "resume_recovery"
        assert "恢复原任务：核对上轮暂存进度" in str(llm.calls[0])
    else:
        assert session._turn_scope.reason == "continuing_process"
        assert session.latest_recovery()["status"] == "suspended"
    assert "term-7" in session.pending_terminal_sessions


def test_scoped_stage_wont_replace_an_index_changed_after_preparation(tmp_path):
    import subprocess

    from app.agent.recovery_git import recovery_write_scope, use_recovery_shell, workspace_fingerprint
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import _run_shell
    from app.tools.registry import ToolExecutionError

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "planned.txt").write_text("planned")
    (tmp_path / "external.txt").write_text("external")
    args = {"command": "git add -- planned.txt"}
    with use_workspace_root(tmp_path):
        before = workspace_fingerprint()
        scope, denial = recovery_write_scope("shell", args, set(), before)
        assert not denial
        with use_recovery_shell(scope, before):
            subprocess.run(["git", "add", "--", "external.txt"], cwd=tmp_path, check=True)
            with pytest.raises(ToolExecutionError, match="已变化"):
                _run_shell(args)
    assert subprocess.check_output(["git", "ls-files"], cwd=tmp_path) == b"external.txt\n"
    assert not (tmp_path / ".git" / "index.lock").exists()


def test_workspace_sandbox_staging_requires_its_own_approval(tmp_path, monkeypatch):
    import subprocess
    from unittest.mock import Mock

    from app.agent.approval import ApprovalResult
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import SHELL

    monkeypatch.setenv("AGENTLAB_PROCESS_SANDBOX", "workspace")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "planned.txt").write_text("planned")
    call = ToolCall("stage", "shell", {"command": "git add -- planned.txt"})
    session, _ = _session(responses=[
        ModelResponse("", [call], {}, []), ModelResponse("审批未通过。", [], {}, []),
    ])
    del session._workspace_fingerprint
    session.tools.register(SHELL)
    session.approval = Mock()
    session.approval.request_tool.return_value = ApprovalResult(approved=False)
    session.enable_auto_execute()
    with use_workspace_root(tmp_path):
        session.recovery_records = [{
            "status": "suspended", "task_text": "整理暂存区",
            "workspace_fingerprint": session._workspace_fingerprint(),
        }]
        session.chat("继续", resume=True)
    assert session.approval.request_tool.call_args.args[1] == "recovery_stage_index"
    assert subprocess.check_output(["git", "ls-files"], cwd=tmp_path) == b""


def test_scoped_stage_respects_repository_excludes(tmp_path):
    import subprocess

    from app.agent.recovery_git import recovery_write_scope, use_recovery_shell, workspace_fingerprint
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import _run_shell

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".git" / "info" / "exclude").write_text("ignored.txt\n")
    (tmp_path / "ignored.txt").write_text("ignored")
    args = {"command": "git add -- ignored.txt"}
    with use_workspace_root(tmp_path):
        before = workspace_fingerprint()
        scope, denial = recovery_write_scope("shell", args, set(), before)
        assert not denial
        with use_recovery_shell(scope, before):
            assert "[exit code: 1]" in _run_shell(args)
    assert subprocess.check_output(["git", "ls-files"], cwd=tmp_path) == b""


def test_scoped_stage_reads_the_verified_copy_during_a_concurrent_edit(tmp_path, monkeypatch):
    import subprocess

    from app.agent import recovery_git_index
    from app.agent.recovery_git import recovery_write_scope, use_recovery_shell, workspace_fingerprint
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import _run_shell

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    path = tmp_path / "target.txt"
    path.write_bytes(b"verified\n")
    git = recovery_git_index._git

    def edit_during_staging(cwd, *args, **kwargs):
        if "--literal-pathspecs" not in args:
            return git(cwd, *args, **kwargs)
        assert cwd != tmp_path
        path.write_bytes(b"concurrent edit\n")
        try:
            return git(cwd, *args, **kwargs)
        finally:
            path.write_bytes(b"verified\n")

    monkeypatch.setattr(recovery_git_index, "_git", edit_during_staging)
    args = {"command": "git add -- target.txt"}
    with use_workspace_root(tmp_path):
        before = workspace_fingerprint()
        scope, denial = recovery_write_scope("shell", args, set(), before)
        assert not denial
        with use_recovery_shell(scope, before):
            assert "[exit code: 0]" in _run_shell(args)
    assert subprocess.check_output(["git", "show", ":target.txt"], cwd=tmp_path) == b"verified\n"


def test_scoped_patch_matches_repository_whitespace_policy(tmp_path):
    import subprocess

    from app.agent.recovery_git import recovery_write_scope, use_recovery_shell, workspace_fingerprint
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import _run_shell

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init", "-q")
    (tmp_path / "target.txt").write_bytes(b"original\n")
    git("add", "target.txt")
    (tmp_path / "target.txt").write_bytes(b"trailing space \n")
    (tmp_path / "change.diff").write_bytes(git("diff", "--", "target.txt"))
    args = {"command": "git apply --cached -- change.diff"}
    with use_workspace_root(tmp_path):
        for policy in ("error", "fix"):
            git("config", "apply.whitespace", policy)
            status = subprocess.run(
                ["git", "apply", "--cached", "--check", "--", "change.diff"],
                cwd=tmp_path, capture_output=True,
            ).returncode
            assert bool(status) is (policy == "error")
            before = workspace_fingerprint()
            scope, denial = recovery_write_scope("shell", args, set(), before)
            assert not denial
            with use_recovery_shell(scope, before):
                assert f"[exit code: {status}]" in _run_shell(args)
            expected = b"original\n" if status else b"trailing space\n"
            assert git("show", ":target.txt") == expected


@pytest.mark.parametrize("sparse_index", ["--no-sparse-index", "--sparse-index"])
def test_scoped_stage_respects_sparse_checkout(tmp_path, sparse_index):
    import subprocess

    from app.agent.recovery_git import recovery_write_scope, use_recovery_shell, workspace_fingerprint
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import _run_shell

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init", "-q")
    for name in ("kept", "excluded"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "tracked.txt").write_text("original")
    git("add", ".")
    git("-c", "user.name=Tester", "-c", "user.email=test@example.com", "commit", "-qm", "setup")
    git("sparse-checkout", "set", "--cone", sparse_index, "kept")
    (tmp_path / "excluded").mkdir(exist_ok=True)
    with use_workspace_root(tmp_path):
        for name, status in [("excluded", 1), ("kept", 0)]:
            target = f"{name}/new.txt"
            (tmp_path / target).write_bytes(b"new\n")
            args = {"command": f"git add -- {target}"}
            before = workspace_fingerprint()
            scope, denial = recovery_write_scope("shell", args, set(), before)
            assert not denial
            with use_recovery_shell(scope, before):
                assert f"[exit code: {status}]" in _run_shell(args)
            assert bool(git("ls-files", "--", target)) is (status == 0)


@pytest.mark.parametrize("interrupt", [False, True])
def test_resume_persists_its_inherited_task_plan(tmp_path, interrupt):
    from app.agent.cancel import CancelToken
    from app.agent.tasks import Task
    from app.storage import Storage
    from app.tools.builtin.todo import make_todo_write_tool

    checked = ToolCall("check", "shell", {"command": "git status"})
    todo = ToolCall("todo", "todo_write", {"tasks": [
        {"id": "verify", "content": "核对上一轮暂存结果", "status": "completed"},
    ]})
    session, llm = _session(responses=[
        ModelResponse("", [checked], {}, []),
        ModelResponse("", [todo], {}, []),
        ModelResponse("完成", [], {}, []),
    ])
    session.task_store.add(Task(id="verify", content="核对上一轮暂存结果"))
    session.tools.register(make_todo_write_tool(session.task_store))
    store = Storage(tmp_path / "state.db")
    try:
        store.create_session(session.session_id, "default", "codex")
        store.save_turn_recovery({
            "session_id": session.session_id, "task_text": "确认暂存结果",
            "remaining_steps": ["核对上一轮暂存结果"],
        })
        session.recovery_records = store.load_turn_recoveries(session.session_id)
        session.recovery_checkpoint_sink = store.checkpoint_turn_recovery
        session.recovery_status_sink = store.mark_turn_recovery

        token = CancelToken()
        if interrupt:
            session.subscribe_events(on_turn=lambda event: token.cancel()
                                     if event.kind == "tool_result" and event.tool_name == "todo_write" else None)
        session.chat("继续", resume=True, cancel=token)

        assert "todo_write" in session._turn_allowed_tools
        assert "verify" in str(llm.calls[0])
        assert session.last_run_status == ("cancelled" if interrupt else "completed")
        assert session.task_store.get("verify").status == "completed"
        saved, = store.load_turn_recoveries(session.session_id)
        assert saved["status"] == ("suspended" if interrupt else "completed")
        assert saved["remaining_steps"] == []
        assert saved["task_plan"][0]["status"] == "completed"
    finally:
        store.close()


def test_resume_uses_its_saved_plan_and_preserves_another_live_plan(tmp_path):
    from app.agent.tasks import Task
    from app.storage import Storage
    from app.tools.builtin.todo import make_todo_write_tool

    old = Task(id="original", content="核对 Git 暂存")
    other = Task(id="other", content="审阅界面文案")
    store = Storage(tmp_path / "state.db")
    try:
        session, _ = _session(responses=[])
        session.task_store.add(old)
        store.create_session(session.session_id, "default", "codex")
        session.recovery_sink = store.save_turn_recovery
        session._save_turn_recovery("恢复 Git 任务", "context_budget", {})
        session.task_store.replace_all([other])
        store.save_tasks(session.session_id, session.task_store.snapshot())

        checked = ToolCall("check", "shell", {"command": "git status"})
        todo = ToolCall("todo", "todo_write", {"tasks": [
            {"id": old.id, "content": old.content, "status": "completed"},
        ]})
        reloaded, llm = _session(responses=[
            ModelResponse("", [checked], {}, []),
            ModelResponse("", [todo], {}, []),
            ModelResponse("完成", [], {}, []),
        ])
        reloaded.task_store.restore(store.load_tasks(reloaded.session_id))
        reloaded.recovery_records = store.load_turn_recoveries(reloaded.session_id)
        reloaded.recovery_checkpoint_sink = store.checkpoint_turn_recovery
        reloaded.recovery_status_sink = store.mark_turn_recovery
        reloaded.tools.register(make_todo_write_tool(reloaded.task_store))
        assert reloaded.chat("继续", resume=True) == "完成"
        assert old.content in str(llm.calls[0])
        assert other.content not in str(llm.calls[0])
        # 恢复轮结束后合并回会话计划：更早的任务保留，恢复任务及本轮更新一并留下。
        assert [task.id for task in reloaded.task_store.all()] == ["other", "original"]
        assert reloaded.task_store.get("other").content == other.content
        assert reloaded.task_store.get("original").status == "completed"
        saved, = store.load_turn_recoveries(reloaded.session_id)
        assert saved["task_plan"][0]["id"] == old.id
        assert saved["task_plan"][0]["status"] == "completed"
    finally:
        store.close()


def test_scoped_stage_uses_captured_attributes_when_live_attributes_change(tmp_path, monkeypatch):
    import subprocess

    from app.agent import recovery_git_index
    from app.agent.recovery_git import recovery_write_scope, use_recovery_shell, workspace_fingerprint
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import _run_shell

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    rule = tmp_path / ".gitattributes"
    rule.write_bytes(b"*.txt -text\n")
    (tmp_path / "target.txt").write_bytes(b"verified\r\n")
    copy = recovery_git_index._snapshot_worktree

    def concurrent_attributes(root, destination, files, rules):
        rule.write_bytes(b"*.txt text eol=lf\n")
        try:
            return copy(root, destination, files, rules)
        finally:
            rule.write_bytes(b"*.txt -text\n")

    monkeypatch.setattr(recovery_git_index, "_snapshot_worktree", concurrent_attributes)
    args = {"command": "git add -- target.txt"}
    with use_workspace_root(tmp_path):
        before = workspace_fingerprint()
        scope, denial = recovery_write_scope("shell", args, set(), before)
        assert not denial
        with use_recovery_shell(scope, before):
            assert "[exit code: 0]" in _run_shell(args)
    assert subprocess.check_output(["git", "show", ":target.txt"], cwd=tmp_path) == b"verified\r\n"


def test_scoped_patch_uses_info_attributes_and_checks_them_before_publish(tmp_path):
    import subprocess

    from app.agent.recovery_git import recovery_write_scope, use_recovery_shell, workspace_fingerprint
    from app.config.loader import use_workspace_root
    from app.tools.builtin.shell import _run_shell
    from app.tools.registry import ToolExecutionError

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init", "-q")
    (tmp_path / "target.txt").write_bytes(b"original\n")
    git("add", "target.txt")
    (tmp_path / "target.txt").write_bytes(b"trailing space \n")
    (tmp_path / "change.diff").write_bytes(git("diff", "--", "target.txt"))
    attrs = tmp_path / ".git/info/attributes"
    attrs.write_bytes(b"target.txt whitespace=-blank-at-eol\n")
    git("config", "apply.whitespace", "fix")
    args = {"command": "git apply --cached -- change.diff"}
    with use_workspace_root(tmp_path):
        before = workspace_fingerprint()
        scope, denial = recovery_write_scope("shell", args, set(), before)
        assert not denial
        with use_recovery_shell(scope, before):
            attrs.write_bytes(b"target.txt whitespace=blank-at-eol\n")
            with pytest.raises(ToolExecutionError, match="规则.*已变化"):
                _run_shell(args)
        assert git("show", ":target.txt") == b"original\n"
        attrs.write_bytes(b"target.txt whitespace=-blank-at-eol\n")
        with use_recovery_shell(scope, before):
            assert "[exit code: 0]" in _run_shell(args)
    assert git("show", ":target.txt") == b"trailing space \n"


def test_steering_keeps_isolated_context():
    from app.agent.cancel import CancelToken

    tool_call = ToolCall(id="c1", name="shell", arguments={"command": "git status"})
    session, llm = _session(responses=[
        ModelResponse(
            text="", tool_calls=[tool_call], usage={"input_tokens": 5, "output_tokens": 1},
            provider_payload=[{"type": "function_call", "name": "shell", "arguments": "{}", "call_id": "c1"}],
        ),
        ModelResponse(
            text="完成", tool_calls=[], usage={"input_tokens": 5, "output_tokens": 2},
            provider_payload=[{"type": "text", "text": "完成"}],
        ),
    ])
    token = CancelToken()
    token.steer("顺便看下分支")

    session.chat("根据暂存区生成提交说明", cancel=token)

    assert session._turn_scope.scope.value == "isolated"
    assert llm.calls
    assert not any(str(item.get("content", "")).startswith("old-") for item in llm.calls[0])


def test_recovery_steps_are_summarized_and_bounded():
    from app.agent import runtime as runtime_module

    session, _ = _session(responses=[])
    huge = "x" * 200_000
    for index in range(runtime_module.RECOVERY_STEP_LIMIT + 5):
        session._turn_completed_steps.append({
            "tool": "write_file",
            "args": {"path": f"f{index}.py", "content": huge},
            "output": "ok",
        })

    record = session._save_turn_recovery("写文件", "context_budget", {})

    steps = record["completed_steps"]
    assert len(steps) == runtime_module.RECOVERY_STEP_LIMIT
    assert max(len(step["args"]["content"]) for step in steps) < 400
    prompt = runtime_module._format_completed_steps(steps)
    assert "write_file" in prompt
    assert len(prompt) <= runtime_module.RECOVERY_PROMPT_CHAR_LIMIT
    # 旧记录里未截断的参数在注入恢复提示词前同样被压缩。
    legacy = runtime_module._format_completed_steps(
        [{"tool": "apply_patch", "args": {"patch": huge}}])
    assert len(legacy) <= runtime_module.RECOVERY_PROMPT_CHAR_LIMIT


def test_saving_recovery_supersedes_older_suspended_record():
    session, _ = _session(responses=[])

    first = session._save_turn_recovery("任务一", "context_budget", {})
    second = session._save_turn_recovery("任务二", "context_budget", {})

    assert first["status"] == "superseded"
    assert second["status"] == "suspended"
    assert session.latest_recovery() is second


def test_latest_recovery_skips_finished_records():
    session, _ = _session(responses=[])
    session.recovery_records = [
        {"recovery_id": 1, "status": "suspended"},
        {"recovery_id": 2, "status": "completed"},
    ]
    assert session.latest_recovery()["recovery_id"] == 1

    session.recovery_records[0]["status"] = "completed"
    assert session.latest_recovery() is None


def test_format_record_time_accepts_epoch_and_iso():
    from app.agent.runtime import format_record_time

    rendered = format_record_time(1_700_000_000)
    assert rendered.startswith("20") and ":" in rendered
    iso = "2026-01-01T00:00:00+00:00"
    assert format_record_time(iso) == iso
    assert format_record_time(None) == ""
