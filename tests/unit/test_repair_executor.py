import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.agent.repair_executor import allowed_paths, execute, is_regression_path
from app.agent.tasks import COMPLETED, Task, TaskStore


pytestmark = pytest.mark.unit
TEST_PATH = "tests/unit/test_math.py"
TEST_TEXT = "from calc import answer\n\ndef test_answer():\n    assert answer == 42\n"


def edits(*items):
    return json.dumps({"edits": [{"path": path, "content": content} for path, content in items]})


@pytest.fixture
def run(tmp_path):
    root = tmp_path / "isolated"
    root.mkdir()
    (root / "calc.py").write_text("answer = 41\n")
    store = TaskStore()
    store.add(Task("original", "user task", COMPLETED))
    session = SimpleNamespace(task_store=store, approval=Mock())
    session.approval.request.return_value = True
    batch = {"mode": "fix", "batch_id": "b7", "round_no": 2, "allowed_paths": ["calc.py"],
             "objective": "correct result", "findings": [{"path": "calc.py", "title": "wrong answer"}],
             "checks": [{"check_id": "c", "command": "do-not-send", "summary": "failed"}]}
    return dict(root=root, batch=batch, session=session, before=Mock(return_value=30.0), cancel=None,
                ask=Mock(return_value=edits(("calc.py", "answer = 42\n"))))


def test_batch_executes_once_with_own_tasks_and_new_test(run):
    panel = run["session"].task_store.snapshot()
    run["ask"].return_value = edits(("calc.py", "answer = 42\n"), (TEST_PATH, TEST_TEXT))
    receipt = execute(**run)
    run["ask"].assert_called_once()
    prompt = run["ask"].call_args.args[0]
    assert "answer = 41" in prompt and "wrong answer" in prompt and "do-not-send" not in prompt
    assert (run["root"] / "calc.py").read_text() == "answer = 42\n"
    assert (run["root"] / TEST_PATH).read_text() == TEST_TEXT
    assert receipt["paths"] == ["calc.py", TEST_PATH] and receipt["tests"] == [TEST_PATH]
    task, = receipt["tasks"]
    assert task["id"] == "b7:1" and task["status"] == COMPLETED and TEST_PATH in task["evidence"]
    assert panel == run["session"].task_store.snapshot()
    calls = run["session"].approval.request.call_args_list
    assert [c.args[0] for c in calls] == ["write_file", "write_file"]
    assert calls[1].args[1] == {"path": str(run["root"] / TEST_PATH), "content": TEST_TEXT}


def test_only_files_targeted_by_findings_are_sent(run):
    run["batch"]["allowed_paths"].append("other.py")
    (run["root"] / "other.py").write_text("unrelated")
    execute(**run)
    assert "unrelated" not in run["ask"].call_args.args[0]


def test_cannot_remove_embedded_tests_by_overwriting_source(run):
    (run["root"] / "calc.py").write_text("def test_old():\n    assert answer == 42\n")
    with pytest.raises(ValueError, match="repair_existing_test"):
        execute(**run)
    run["session"].approval.request.assert_not_called()


@pytest.mark.parametrize("path", [
    "../out.py", "src/../out.py", "./calc.py", "src//calc.py", "/tmp/out.py", "C:\\out.py",
    ".git/hooks/run.py", "src/.env.py", "secrets.py", "config/ci.py", "setup.py", "test_x.py",
    "tests/unit/a.py", "src/x.test.ts", "foo_test.go", "conftest.py", "src/approval.py",
    "AUX.py", "src/CON/file.py", "LPT1.py", "migrations/001.py", "pyproject.toml", "package.json", "README.md", "foo.py\n", "a.sh",
])
def test_never_authorize_protected_paths(path):
    candidate = SimpleNamespace(paths=(path, "src/code.py", TEST_PATH))
    assert allowed_paths(candidate) == ["src/code.py"]
    assert is_regression_path(TEST_PATH) and not is_regression_path(path)


@pytest.mark.parametrize("response", [
    '{"command":"shell"}', '{"edits":[],"edits":[{"path":"calc.py","content":"new"}]}',
    '{"edits":[{"path":"calc.py","content":"new","tool":"shell"}]}',
    '{"read":["../key.py"]}', '```json\n{}\n```', '{"edits":[]}',
    edits(("calc.py", "x"), ("calc.py", "y")), edits(("calc.py", "answer = 41\n")),
    edits(("calc.py", "")), edits(("calc.py", "import os; os.system('touch /tmp/evil')")),
    edits(("calc.py", "new"), ("other.py", "x")), edits(("calc.py", "new"), ("../escape.py", "x")),
    edits((TEST_PATH, "def test_nothing():\n    assert True")),
    edits((TEST_PATH, "import pytest\npytest.skip()\n" + TEST_TEXT)),
    edits((TEST_PATH, "run_on_collection()\n" + TEST_TEXT)),
])
def test_invalid_batch_is_rejected_before_any_approval_or_write(run, response):
    run["ask"].return_value = response
    with pytest.raises(ValueError, match="^repair_"):
        execute(**run)
    run["session"].approval.request.assert_not_called()
    assert (run["root"] / "calc.py").read_text() == "answer = 41\n"


@pytest.mark.parametrize("original, proposed", [("\r\n", "\n"), ("\n", "\r\n")])
def test_line_ending_only_change_is_rejected_before_approval(run, original, proposed):
    path = run["root"] / "calc.py"
    source = ("answer = 41" + original).encode()
    path.write_bytes(source)
    run["ask"].return_value = edits(("calc.py", "answer = 41" + proposed))
    with pytest.raises(ValueError, match="^repair_no_change$"):
        execute(**run)
    run["session"].approval.request.assert_not_called()
    assert path.read_bytes() == source


@pytest.mark.parametrize("mode", ["fix", "goal", "develop"])
def test_existing_tests_are_immutable(run, mode):
    run["batch"]["mode"] = mode
    path = run["root"] / TEST_PATH
    path.parent.mkdir(parents=True)
    path.write_text("original")
    run["ask"].return_value = edits((TEST_PATH, TEST_TEXT))
    with pytest.raises(ValueError, match="repair_existing_test"):
        execute(**run)
    assert path.read_text() == "original"


def test_develop_can_request_source_and_add_source(run):
    run["batch"].update(mode="develop", allowed_paths=[])
    run["ask"].side_effect = ['{"read":["calc.py"]}', edits(("calc.py", "answer = 42"), ("src/new.py", "x=1"))]
    assert execute(**run)["paths"] == ["calc.py", "src/new.py"]
    assert "answer = 41" not in run["ask"].call_args_list[0].args[0]
    assert "answer = 41" in run["ask"].call_args_list[1].args[0]
    assert (run["root"] / "src/new.py").read_text() == "x=1"


def directory_link(path, target):
    if os.name == "nt":
        # Junctions are reparse points even on Python versions without Path.is_junction.
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)], check=True)
    else:
        path.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("link", ["symlink", "directory", "hardlink"])
def test_links_blocked_before_model(run, tmp_path, link):
    outside = tmp_path / "out.py"
    outside.write_text("do not send")
    path = run["root"] / "link.py"
    if link == "directory":
        directory_link(run["root"] / "src", tmp_path)
        run["batch"]["allowed_paths"] = ["src/out.py"]
    else:
        (path.symlink_to if link == "symlink" else path.hardlink_to)(outside)
        run["batch"]["allowed_paths"] = ["link.py"]
    with pytest.raises(ValueError, match="repair_unsafe_path"):
        execute(**run)
    run["ask"].assert_not_called()


@pytest.mark.parametrize("value", ["api_key='value'", "PASSWORD = 'secret'", "-----BEGIN RSA PRIVATE KEY-----"])
def test_sensitive_input_does_not_reach_model(run, value):
    (run["root"] / "calc.py").write_text(value)
    with pytest.raises(ValueError, match="repair_sensitive"):
        execute(**run)
    run["ask"].assert_not_called()


def test_token_constructor_and_request_counter_are_ordinary_code(run):
    src = run["root"] / "calc.py"
    src.write_text("token: CancelToken = field(default_factory=CancelToken)\nrequests = 1\n")
    run["ask"].return_value = edits(("calc.py", "token = CancelToken()\nrequests = 2\n"))
    execute(**run)
    assert "requests = 2" in src.read_text()


@pytest.mark.parametrize("value", ["token = 'CancelToken()'", "access_token = 'privatevalue'",
                                    "import requests", "requests.get(url)"])
def test_token_literals_and_network_access_still_rejected(run, value):
    run["ask"].return_value = edits(("calc.py", value))
    with pytest.raises(ValueError, match="repair_sensitive|repair_forbidden_edit"):
        execute(**run)


def test_last_denial_prevents_earlier_writes(run):
    run["session"].approval.request.side_effect = [True, False]
    run["ask"].return_value = edits(("calc.py", "answer = 42"), (TEST_PATH, TEST_TEXT))
    with pytest.raises(ValueError, match="repair_approval_denied"):
        execute(**run)
    assert (run["root"] / "calc.py").read_text() == "answer = 41\n"


def test_revalidate_after_approval(run):
    def change(*args):
        (run["root"] / "calc.py").write_text("concurrent")
        return True

    run["session"].approval.request.side_effect = change
    with pytest.raises(ValueError, match="repair_source_changed"):
        execute(**run)
    assert (run["root"] / "calc.py").read_text() == "concurrent"


def test_symlink_swapped_after_approval_is_not_followed(run, tmp_path):
    def swap(*args):
        directory_link(run["root"] / "tests", tmp_path)
        return True

    run["session"].approval.request.side_effect = swap
    run["ask"].return_value = edits((TEST_PATH, TEST_TEXT))
    with pytest.raises(ValueError, match="repair_write_failed"):
        execute(**run)
    assert not (tmp_path / "unit").exists()


def test_nested_repository_is_not_a_repair_target(run):
    nested = run["root"] / "library"
    nested.mkdir()
    (nested / ".git").write_text("gitdir: ../../elsewhere")
    (nested / "calc.py").write_text("answer = 41")
    run["batch"]["allowed_paths"] = ["library/calc.py"]
    with pytest.raises(ValueError, match="repair_unsafe_path"):
        execute(**run)
    run["ask"].assert_not_called()


def test_racing_new_test_not_overwritten(run):
    path = run["root"] / TEST_PATH
    path.parent.mkdir(parents=True)
    run["ask"].return_value = edits((TEST_PATH, TEST_TEXT))
    run["session"].approval.request.side_effect = lambda *_: bool(path.write_text("concurrent"))
    with pytest.raises(ValueError, match="repair_write_failed"):
        execute(**run)
    assert path.read_text() == "concurrent"


def test_before_exception_propagates_after_approval(run):
    error = OSError("parent budget")
    run["before"].side_effect = [30.0, 30.0, 30.0, error]
    with pytest.raises(OSError) as exc:
        execute(**run)
    assert exc.value is error
    assert (run["root"] / "calc.py").read_text() == "answer = 41\n"
