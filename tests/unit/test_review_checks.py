from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from app.agent.goals import VerificationCheck
from app.agent.review_checks import _assertion_source, _code_failure, _command, _passed_tests


@pytest.mark.parametrize('command', [
    'pytest -q', 'py.test', '"/path with spaces/python3.11" -B -m pytest -q -- tests/test_n.py',
])
def test_exit_zero_and_terminal_text_cannot_replace_pytest_report(tmp_path, monkeypatch, command):
    process = Mock(return_value=CompletedProcess([], 0, '1 passed in 0.1s', ''))
    monkeypatch.setattr('app.agent.review_checks.run_process', process)
    monkeypatch.setenv('AGENTLAB_PROCESS_SANDBOX', 'approval-only')
    approval = Mock()
    check = VerificationCheck(type='command', command=command)
    assert _command(check, tmp_path, approval, Mock(), lambda: 30, [], {}) == ('blocked', 'no_tests')
    approved = approval.request.call_args.args[1]['command']
    assert process.call_args.args[0][-1] == approved
    assert '--junitxml=' in approved and check.command == command
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('code', [
    'def test_n():\n    n = 7\n    assert n == 8',
    'def test_n(n):\n    assert n == 8',
    'n = 7\ndef test_n():\n    assert n == 8',
    'def setup_module():\n    global n\n    n = 7\ndef test_n():\n    assert n == 8',
    'def test_outer():\n    n = 7\n    def inner():\n        assert n == 8',
    'def test_n():\n    assert all(n == 8 for n in [7])',
    'def test_n():\n    assert (n := 7) == 8',
    'from b import n\ndef test_n():\n    assert n == 8',
])
def test_shadowed_or_ambiguous_import_is_not_repair_evidence(tmp_path, code):
    source = 'from a import n\n' + code
    (tmp_path / 'test_n.py').write_text(source)
    assert _assertion_source(tmp_path, 'test_n.py', len(source.splitlines()), ['a.py']) is None


@pytest.mark.parametrize('command', [
    r'.\.venv\Scripts\pytest.exe --collect-only',
    r'& ".\.venv\Scripts\pytest.exe" --collect-only',
    r'& "C:\Program Files\Python\python.exe" -m pytest --co',
    r'.\.venv\Scripts\PYTEST.EXE --fixtures',
    r'.\.venv\Scripts\pytest.exe -q; exit 0',
    r'& "$env:VIRTUAL_ENV\Scripts\pytest.exe" -q',
])
def test_windows_pytest_cannot_fall_back_to_exit_status(tmp_path, monkeypatch, command):
    process = Mock(return_value=CompletedProcess([], 0, '1 test collected', ''))
    monkeypatch.setattr('app.agent.review_checks.run_process', process)
    check = VerificationCheck(type='command', command=command)
    assert _command(check, tmp_path, Mock(), Mock(), lambda: 30, [], {})[0] == 'blocked'
    process.assert_not_called()


@pytest.mark.parametrize('command', [
    r'.\.venv\Scripts\python.exe -B -m pytest -q',
    r'& "C:\Program Files\Python\python.exe" -m pytest -q',
    r'.\.venv\Scripts\pytest.exe -q',
])
def test_windows_pytest_paths_require_report(tmp_path, monkeypatch, command):
    process = Mock(return_value=CompletedProcess([], 0, '1 passed', ''))
    monkeypatch.setattr('app.agent.review_checks.run_process', process)
    monkeypatch.setenv('AGENTLAB_PROCESS_SANDBOX', 'approval-only')
    check = VerificationCheck(type='command', command=command)
    assert _command(check, tmp_path, Mock(), Mock(), lambda: 30, [], {}) == ('blocked', 'no_tests')
    dispatched = process.call_args.args[0][-1]
    assert dispatched.startswith(command[:-2] + '-o junit_family=xunit1 --junitxml=')
    assert dispatched.endswith(' -q')


def test_module_alias_in_test_method(tmp_path):
    (tmp_path / 'test_n.py').write_text('import a as mod\nclass TestA:\n    def test_n(self):\n        assert mod.n == 8')
    assert _assertion_source(tmp_path, 'test_n.py', 4, ['a.py']) == 'a.py'


@pytest.mark.parametrize('report', [
    None, '<testsuites>', '<testsuite/>', '<testsuite><testcase><skipped/></testcase></testsuite>',
    '<testsuite><testcase/><testcase><error/></testcase></testsuite>',
])
def test_missing_or_inconclusive_pytest_report(tmp_path, report):
    path = tmp_path / 'results.xml'
    if report is not None:
        path.write_text(report)
    assert _passed_tests(path) == 0


def test_compile_failure_requires_a_changed_source(tmp_path):
    (tmp_path / 'a.py').write_text('n =\n')
    command = 'python -m py_compile a.py'
    result = CompletedProcess([], 1, '', '  File "a.py", line 1\nSyntaxError: invalid syntax')
    assert _code_failure(command, result, tmp_path, ['a.py'])['reason'] == 'compile_error'
    assert _code_failure(command, result, tmp_path, ['other.py']) is None


@pytest.mark.parametrize('assertion, sources', [
    ('assert x == y', ['a.py', 'b.py']),
    ('assert False', ['a.py']),
    ('assert x == 0', ['b.py']),
])
def test_unattributed_assertions_stay_blocked(tmp_path, assertion, sources):
    (tmp_path / 'test_n.py').write_text('from a import x\nfrom b import y\ndef test_n():\n    ' + assertion)
    output = 'test_n.py:4: AssertionError\nFAILED test_n.py::test_n - assert 1 == 0\n1 failed in 1s'
    report = tmp_path / 'result.xml'
    report.write_text('<testsuite><testcase file="test_n.py" line="2"><failure>'
                      'test_n.py:4: AssertionError</failure></testcase></testsuite>')
    assert _code_failure('pytest -q', CompletedProcess([], 1, output, ''), tmp_path, sources, report) is None


def test_env_errors_and_compound_shell_commands_stay_blocked(tmp_path):
    (tmp_path / 'test_n.py').write_text('from a import n\ndef test_n():\n    assert n == 0')
    output = 'test_n.py:3: AssertionError\nFAILED test_n.py::test_n - assert 1 == 0\n1 failed in 1s'
    result = CompletedProcess([], 1, output, '')
    assert _code_failure('pytest -q', result, tmp_path, ['a.py']) is None
    report = tmp_path / 'result.xml'
    case = '<testcase file="test_n.py" line="1"><failure>test_n.py:3: AssertionError</failure></testcase>'
    report.write_text(f'<testsuite>{case}</testsuite>')
    assert _code_failure('pytest -q', result, tmp_path, ['a.py'], report)['path'] == 'a.py'
    assert _code_failure('pytest -q && echo done', result, tmp_path, ['a.py'], report) is None
    report.write_text(f'<testsuite>{case}<testcase><error/></testcase></testsuite>')
    assert _code_failure('pytest -q', result, tmp_path, ['a.py'], report) is None
