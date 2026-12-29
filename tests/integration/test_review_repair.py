"""Offline end-to-end command tests with real Git, SQLite, approvals and processes."""
import json
import os
import shutil
import subprocess
import sys
import time
import venv
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.agent.cancel import CancelToken
from app.agent.loop_commands import LoopCommandHandler
from app.agent.review_checks import check_ids, complete_pass
from app.agent.review_commands import parse_options
from app.agent.verification_command import render_command
from app.agent.goals import GoalSpec, VerificationCheck
from app.models.protocol import ModelResponse
from app.storage import Storage
from app.workspace.git_review import assert_unchanged, capture


def git(root, *args):
    return subprocess.check_output(['git', *args], cwd=root)


@pytest.fixture
def project(tmp_path, monkeypatch):
    # Verifiers launched by the CLI must use the same interpreter as this suite.
    monkeypatch.setenv('PATH', str(Path(sys.executable).parent), prepend=os.pathsep)
    root = tmp_path / 'project'
    root.mkdir()
    git(root, 'init', '-q')
    git(root, 'config', 'core.autocrlf', 'false')
    (root / 'a.py').write_text('n = 0\n')
    (root / 'b.py').write_text('b = 0\n')
    git(root, 'add', '.')
    git(root, '-c', 'user.name=test', '-c', 'user.email=test@example.org', 'commit', '-qm', 'base')
    storage = Storage(tmp_path / 'db')
    storage.create_session('s1', 'default', 'fake', 'test')
    storage.create_session('s2', 'default', 'fake', 'test')
    calls, events, approvals = [], [], []
    token = CancelToken()
    p = SimpleNamespace(root=root, calls=calls, events=events, approvals=approvals, token=token,
                        enabled=True, allow=True, respond=lambda batch: reply(batch))

    def create(messages, *, tools, cancel, system, **kwargs):
        assert tools is None and len(messages) == 1 and messages[0]['role'] == 'user'
        prompt = messages[0]['content']
        calls.append(prompt)
        result = p.respond(json.loads(prompt.splitlines()[-1]))
        return ModelResponse(json.dumps(result), [], {}, None, 'stop')

    def approve(name, args):
        approvals.append((name, args))
        return p.allow

    llm = SimpleNamespace(fork=Mock(side_effect=lambda: SimpleNamespace(create_message=create, close=lambda: None)))
    p.session = SimpleNamespace(llm=llm, session_id='s1', approval=SimpleNamespace(request=approve),
                                emit_run_event=events.append)
    p.handler = LoopCommandHandler(storage, lambda: p.session, lambda runner: runner.run(p.token), root)
    p.review = p.handler.handle_review_command
    p.loop = p.handler.handle_loop_command
    p.load = lambda: p.handler._review_store().load_report()
    monkeypatch.setenv('AGENTLAB_PROCESS_SANDBOX', 'approval-only')
    monkeypatch.setattr('app.config.loader.load_yaml', lambda path: {
        'review': {'enabled': p.enabled, 'allow_fix': p.enabled}})
    return p


def reply(batch, severity=None):
    chunks = []
    for c in batch['chunks']:
        findings = []
        if severity and c['path'] == 'a.py':
            findings.append(dict(severity=severity, category='logic', path='a.py', side='new',
                                 line_start=1, line_end=1, symbol='n', title='wrong count', trigger='first use',
                                 evidence='wrong initial count', impact='off by one', suggestion='use two'))
        chunks.append(dict(chunk_id=c['chunk_id'], findings=findings))
    checks = [dict(finding_id=f['finding_id'], verdict='resolved', evidence='now two',
                   path='a.py', line_start=1, line_end=1) for f in batch['rechecks']]
    return dict(schema_version=1, chunks=chunks, rechecks=checks)


def test_snapshot_final_versions_and_drift(project):
    root = project.root
    (root / 'a.py').write_text('staged\n')
    git(root, 'add', 'a.py')
    (root / 'a.py').write_text('final\n')
    (root / 'b.py').rename(root / 'moved.py')
    index = (root / '.git/index').read_bytes()
    c = capture(root)
    assert set(c.paths) == {'a.py', 'b.py', 'moved.py'}
    assert not c.gaps and git(root, 'show', c.tree + ':a.py') == (root / 'a.py').read_bytes()
    assert (root / '.git/index').read_bytes() == index
    assert 'clean' in project.review('/review')
    assert 'staged' not in project.calls[0] and 'final' in project.calls[0]
    assert not project.approvals
    (root / 'a.py').write_text('new\n')
    with pytest.raises(ValueError, match='workspace_changed'):
        assert_unchanged(c)


def test_disabled_invalid_empty_and_incomplete(project):
    p = project
    p.enabled = False
    assert '未启用' in p.review('/review')
    assert '未启用' in p.review('/review fix :: python -V')
    assert '--review' in p.loop('/loop start --threshold P1')
    p.enabled = True
    for args in ('', '::', '--max-fixes 0 :: true', '--threshold P3 :: true',
                 '--bad :: true', '--max-fixes 2 --max-fixes 1 :: true'):
        assert '未启动' in p.review('/review fix ' + args)
    assert parse_options(':: echo "::"  --threshold x')[0] == 'echo "::"  --threshold x'
    assert 'no_changes' in p.review('/review')
    assert not p.calls and not (p.root / 'data').exists()
    (p.root / 'a.py').write_text('n = 1\n')
    (p.root / '.env').write_text('private value')
    p.respond = lambda batch: {}
    result = p.review('/review')
    assert 'incomplete' in result and '.env' in result and len(p.calls) == 2
    assert 'private value' not in str(p.calls)
    assert 'review_incomplete' in p.review('/review fix :: python -V')
    assert not p.approvals and not (p.root / 'data').exists()


def test_fix_verify_recheck_and_history(project):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    (p.root / 'b.py').write_text('b = 4\n')
    git(p.root, 'add', 'b.py')
    before = capture(p.root)
    index = (p.root / '.git/index').read_bytes()

    def respond(data):
        if 'files' in data:
            return dict(edits=[dict(path='a.py', content='n = 2\n')])
        result = reply(data, 'P2' if data['rechecks'] else 'P1')
        if data['rechecks']:
            for chunk in result['chunks']:
                for finding in chunk['findings']:
                    finding.update(category='diagnostics', trigger='logging', title='missing log')
        return result

    p.respond = respond
    output = p.review('/review fix --max-fixes 1 :: python -c "import pathlib; assert pathlib.Path(\'b.py\').exists()"')
    state = p.load()
    assert state['status'] == 'succeeded', output
    assert len(state['rounds']) == 2 and state['budget']['fixes'] == 1
    assert state['history'][0]['state'] == 'resolved'
    assert state['history'][1]['severity'] == 'P2' and 'missing log' in output
    assert state['delivery']['paths'] == ['a.py']
    assert p.session.llm.fork.call_count == state['budget']['requests'] == 3
    assert [a[0] for a in p.approvals] == ['verifier_command', 'write_file', 'verifier_command']
    assert p.approvals[0][1]['cwd'] == state['worktree']
    assert (Path(state['worktree']) / 'a.py').read_text() == 'n = 2\n'
    assert_unchanged(before)
    assert (p.root / '.git/index').read_bytes() == index
    p.enabled = False
    assert state['review_id'] in p.review('/review show ' + state['review_id'])
    assert state['review_id'] in p.loop('/loop status')
    assert state['delivery']['sha256'] in p.loop('/loop diff ' + state['loop_id'])
    p.session.session_id = 's2'
    assert '不存在' in p.review('/review show ' + state['review_id'])
    assert state['review_id'] not in p.loop('/loop evidence ' + state['loop_id'])


def test_goal_develop_before_review(project):
    p = project
    p.loop('/loop status')
    assert '已创建' in p.handler.handle_goal_command('/goal new set n to three :: python -V')
    p.respond = lambda data: (dict(edits=[dict(path='a.py', content='n = 3\n')])
                              if 'files' in data else reply(data))
    result = p.loop('/loop start --review')
    assert 'succeeded' in result, result
    assert p.load()['delivery']['paths'] == ['a.py']
    assert p.load()['budget']['fixes'] == 0
    assert (p.root / 'a.py').read_text() == 'n = 0\n'


def test_denied_and_mutating_checks_do_not_review(project):
    p = project
    (p.root / 'a.py').write_text('n = 9\n')
    p.allow = False
    assert 'approval_denied' in p.review('/review fix :: python -V')
    p.allow = True
    result = p.review('/review fix :: python -c "open(\'a.py\',\'w\').close()"')
    assert 'workspace_changed' in result, result
    assert not p.calls and (p.root / 'a.py').read_text() == 'n = 9\n'


def test_cancelled_verification_rebinds_without_recreating(project):
    p = project
    (p.root / 'a.py').write_text('n = 9\n')
    approve = p.session.approval.request
    p.session.approval.request = lambda *args: p.token.cancel() or True
    assert 'cancelled' in p.review('/review fix :: python -V')
    state = p.load()
    p.session.approval.request = approve
    p.token = CancelToken()
    result = p.loop('/loop resume ' + state['loop_id'])
    assert 'succeeded' in result, result
    assert p.load()['worktree'] == state['worktree'] and p.load()['budget']['tools'] == 2
    assert len(p.approvals) == 1


def test_duplicate_and_missing_receipts():
    goal = GoalSpec('g', 'objective', ['ok'], [VerificationCheck(type='command', command='true')] * 2)
    ids = check_ids(goal)
    rows = [dict(check_id=i, type='command', status='pass') for i in ids]
    assert complete_pass(goal, rows)
    assert not complete_pass(goal, rows[:1]) and not complete_pass(goal, [rows[0]] * 2)


@pytest.mark.parametrize("content,deletion", [
    ('n = 1\n# comment only\n', False),
    ('n = 1\n# comment only\n', True),
    ('n = 1  # updated\n', False),
    ('n=(1)\n', False),
    ('n=1  # updated\nother = 2\n', False),
    ('n=1  # updated\nif n:\n    other = 2\n', False),
])
def test_comment_only_change_cannot_close_issue(project, content, deletion):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')

    def respond(data):
        if 'files' in data:
            return dict(edits=[dict(path='a.py', content=content)])
        if not data['rechecks']:
            return reply(data, 'P1')
        result = reply(data)
        if deletion:
            result['rechecks'] = [dict(finding_id=data['rechecks'][0]['finding_id'],
                                       verdict='resolved', evidence='gone', deletion='deleted file')]
        return result

    p.respond = respond
    assert 'review_incomplete' in p.review('/review fix :: python -V')
    assert p.load()['history'][0]['state'] != 'resolved' and 'delivery' not in p.load()


def test_resume_preserves_reviewed_p1_until_repaired(project):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    p.respond = lambda data: reply(data, 'P1')
    p.session.emit_run_event = lambda e: p.token.cancel() if e.kind == 'review_round_completed' else None
    assert 'cancelled' in p.review('/review fix :: python -V')
    before = p.load()
    assert before['phase'] == 'reviewed'
    fid = before['history'][0]['finding_id']
    p.session.emit_run_event = p.events.append
    approve = p.session.approval.request
    p.session.approval.request = lambda *args: p.token.cancel() or True
    p.token = CancelToken()
    assert 'cancelled' in p.loop('/loop resume ' + before['loop_id'])
    assert p.load()['phase'] == 'reviewed' and p.load()['history'][0]['finding_id'] == fid
    p.session.approval.request = approve
    p.token = CancelToken()

    def respond(data):
        if 'files' in data:
            assert data['findings'][0]['finding_id'] == fid
            return dict(edits=[dict(path='a.py', content='n = 2\n')])
        return reply(data)

    p.respond = respond
    assert 'succeeded' in p.loop('/loop resume ' + before['loop_id'])
    state = p.load()
    assert state['budget']['fixes'] == 1 and len(state['rounds']) == 2
    assert state['history'][0]['finding_id'] == fid and state['history'][0]['state'] == 'resolved'
    assert state['rounds'][1]['rechecks'][0]['finding_id'] == fid


@pytest.mark.parametrize('body,options', [
    ('pytest.skip("no database")', ''),
    ('pytest.xfail("pending")', ''),
    ('assert True', '--collect-only'),
    ('n = 7\n    assert n == 8', ''),
])
def test_pytest_without_pass_or_attribution_blocks_repairs(project, body, options):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    (p.root / 'test_a.py').write_text(f'import pytest\nfrom a import n\ndef test_n():\n    {body}\n')
    result = p.review(f'/review fix :: python -B -m pytest -q -p no:cacheprovider {options} test_a.py')
    state = p.load()
    assert 'verification_blocked' in result, result
    assert not p.calls and not state['batches']
    assert not list(Path(state['worktree']).glob('.agentlab-verify-*'))


def test_real_venv_in_path_with_spaces_requires_executed_test(project, tmp_path):
    env = tmp_path / 'review environment'
    venv.EnvBuilder(system_site_packages=True, symlinks=os.name != 'nt').create(env)
    interpreter = env / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    (project.root / 'test_count.py').write_text('def test_count():\n    assert 1 + 1 == 2\n')
    command = render_command([str(interpreter), '-B', '-m', 'pytest', '-q', '-p', 'no:cacheprovider'])
    result = project.review(f'/review fix :: {command} --collect-only test_count.py')
    assert 'verification_blocked' in result, result
    assert not project.approvals and not project.calls
    result = project.review(f'/review fix :: {command} test_count.py')
    assert 'succeeded' in result, result
    assert project.load()['rounds'][0]['checks'][0]['passed_tests'] == 1


def test_frozen_tree_preserves_lf_when_git_converts_line_endings(project):
    git(project.root, 'config', 'core.autocrlf', 'true')
    (project.root / 'a.py').write_bytes(b'n = 1\n')
    output = project.review('/review fix :: python -V')
    assert 'succeeded' in output, output
    assert (Path(project.load()['worktree']) / 'a.py').read_bytes() == b'n = 1\n'


def test_pytest_failure_repairs_only_imported_source(project):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    (p.root / 'b.py').write_text('b = 8\n')
    (p.root / 'test_a.py').write_text('from a import n\ndef test_count():\n    assert n == 2\n'
                                    'def test_other():\n    import pytest\n    pytest.skip()\n')

    def respond(data):
        if 'files' in data:
            assert list(data['files']) == ['a.py']
            assert data['checks'][0]['reason'] == 'test_assertion'
            return dict(edits=[dict(path='a.py', content='n = 2\n')])
        return reply(data)

    p.respond = respond
    result = p.review(f'/review fix :: {render_command([sys.executable])} -B -m pytest -q -p no:cacheprovider test_a.py')
    assert 'succeeded' in result, result
    state = p.load()
    assert [row['checks'][0]['status'] for row in state['rounds']] == ['fail', 'pass']
    assert state['rounds'][-1]['checks'][0]['passed_tests'] == 1
    assert state['budget']['fixes'] == 1 and state['delivery']['paths'] == ['a.py']
    assert (p.root / 'a.py').read_text() == 'n = 1\n'


def test_generated_regression_uses_current_interpreter_without_python_on_path(project, tmp_path, monkeypatch):
    p = project
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    if os.name == 'nt':
        directories = [str(Path(shutil.which(tool)).parent) for tool in ('git', 'powershell')]
        monkeypatch.setenv('PATH', os.pathsep.join(directories))
    else:
        for tool in ('git', 'bash'):
            (binaries / tool).symlink_to(shutil.which(tool))
        monkeypatch.setenv('PATH', str(binaries))
    assert shutil.which('python') is None
    (p.root / '.gitignore').write_text('__pycache__/\n.pytest_cache/\n')
    (p.root / 'a.py').write_text('n = 1\n')

    def respond(data):
        if 'files' in data:
            return dict(edits=[dict(path='a.py', content='n = 2\n'),
                               dict(path='tests/test_n.py', content='from a import n\ndef test_n():\n    assert n == 2\n')])
        return reply(data, None if data['rechecks'] else 'P1')

    p.respond = respond
    result = p.review(f'/review fix :: {render_command([sys.executable])} -V')
    assert 'succeeded' in result, result
    assert p.approvals[-1][1]['command'].startswith(render_command([sys.executable]) + ' -B -m pytest ')
    assert p.load()['rounds'][-1]['checks'][-1]['passed_tests'] == 1


def test_second_repair_uses_most_recent_review_anchor(project):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    changes = iter(['n = 3\n', 'n = 2\n'])

    def respond(data):
        if 'files' in data:
            return dict(edits=[dict(path='a.py', content=next(changes))])
        if not data['rechecks']:
            return reply(data, 'P1')
        result = reply(data)
        if any('+n = 3' in chunk['text'] for chunk in data['chunks']):
            result['rechecks'][0].update(verdict='persists', evidence='still wrong')
        return result

    p.respond = respond
    result = p.review('/review fix :: python -V')
    assert 'succeeded' in result, result
    assert p.load()['budget']['fixes'] == 2 and p.load()['history'][0]['state'] == 'resolved'


def test_unknown_command_failure_does_not_authorize_repairs(project):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    assert 'verification_blocked' in p.review('/review fix :: python -c "raise SystemExit(1)"')
    assert not p.calls and p.load()['budget']['fixes'] == 0


@pytest.mark.skipif(not hasattr(time, 'tzset'), reason='requires local TZ selection')
def test_status_compares_review_and_local_loop_as_instants(project, monkeypatch):
    from app.storage.loop_store import save_loop_run
    from app.agent.review_runner import new_review
    from app.agent.review_commands import ReviewPolicy

    p = project
    try:
        with monkeypatch.context() as env:
            env.setenv('TZ', 'Asia/Shanghai')
            time.tzset()
            now = datetime.now(timezone.utc)
            old = datetime.fromtimestamp((now - timedelta(hours=1)).timestamp()).isoformat()
            save_loop_run(p.handler.storage.conn, dict(id='loop-old', goal_id='goal-old',
                          session_id='s1', status='succeeded', started_at=old))
            for stamp in [now.replace(tzinfo=None).isoformat(), now.isoformat()]:
                state = new_review('fix', ReviewPolicy())
                state.update(loop_id='loop_' + state['review_id'], started_at=stamp)
                p.handler._review_store().create(state)
                assert state['review_id'] in p.loop('/loop status')
    finally:
        time.tzset()


def test_snapshot_blocks_external_link_and_hidden_index(project, tmp_path):
    target = tmp_path / 'outside'
    target.write_text('outside text')
    try:
        (project.root / 'link.py').symlink_to(target)
    except OSError:
        pytest.skip('links unavailable')
    output = project.review('/review')
    assert 'incomplete' in output and 'link.py' in output
    assert not project.calls and 'outside text' not in output
    git(project.root, 'update-index', '--assume-unchanged', 'a.py')
    assert 'hidden_index_entries' in project.review('/review')


def test_cancelled_review_rejects_external_changes(project):
    p = project
    (p.root / 'a.py').write_text('n = 9\n')
    p.session.approval.request = lambda *args: p.token.cancel() or True
    assert 'cancelled' in p.review('/review fix :: python -V')
    state = p.load()
    (Path(state['worktree']) / 'a.py').write_text('external edit\n')
    p.token = CancelToken()
    result = p.loop('/loop resume ' + state['loop_id'])
    assert 'workspace_changed' in result and not p.calls
    assert (Path(state['worktree']) / 'a.py').read_text() == 'external edit\n'


@pytest.mark.parametrize('stage', ['proposal', 'approval'])
def test_cancel_before_first_write_resumes_same_batch(project, stage):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    approve = p.session.approval.request

    def respond(data):
        if 'files' in data:
            if stage == 'proposal':
                p.token.cancel()
            return dict(edits=[dict(path='a.py', content='n = 2\n')])
        return reply(data, None if data['rechecks'] else 'P1')

    def cancel_approval(name, args):
        if stage == 'approval' and name == 'write_file':
            p.token.cancel()
        return approve(name, args)

    p.respond = respond
    p.session.approval.request = cancel_approval
    assert 'cancelled' in p.review('/review fix --max-fixes 1 :: python -V')
    before = p.load()
    assert before['phase'] == 'repair_planned' and before['batches'][0]['status'] == 'planned'
    assert (Path(before['worktree']) / 'a.py').read_text() == 'n = 1\n'
    stage = 'resume'
    p.token = CancelToken()
    p.approvals.clear()
    result = p.loop('/loop resume ' + before['loop_id'])
    assert 'succeeded' in result, result
    state = p.load()
    assert state['budget']['fixes'] == 1
    assert [b['batch_id'] for b in state['batches']] == [before['batches'][0]['batch_id']]
    assert [name for name, _ in p.approvals].count('write_file') == 1


def test_interrupted_writer_never_replayed(project, monkeypatch):
    from app.agent import repair_executor

    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    p.respond = lambda data: (dict(edits=[dict(path='a.py', content='n = 42\n')])
                              if 'files' in data else reply(data, 'P1'))
    write = repair_executor._write

    def interrupted(*args):
        write(*args)
        raise KeyboardInterrupt

    writer = Mock(side_effect=interrupted)
    monkeypatch.setattr(repair_executor, '_write', writer)
    with pytest.raises(KeyboardInterrupt):
        p.review('/review fix :: python -V')
    state = p.load()
    assert state['phase'] == 'repairing' and state['budget']['fixes'] == 1
    result = p.loop('/loop resume ' + state['loop_id'])
    assert 'unknown_write_result' in result and 'a.py' in result
    assert writer.call_count == 1 and 'delivery' not in p.load()


@pytest.mark.parametrize('limit,reason', [(1, 'budget_exhausted'), (3, 'no_progress')])
def test_persistent_finding_and_candidate_cycle(project, limit, reason):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    changes = iter(['n = 2\n', (p.root / 'a.py').read_bytes().decode()])

    def respond(data):
        if 'files' in data:
            return dict(edits=[dict(path='a.py', content=next(changes))])
        if not data['rechecks']:
            return reply(data, 'P1')
        result = reply(data)
        result['rechecks'][0]['verdict'] = 'persists'
        return result

    p.respond = respond
    result = p.review(f'/review fix --max-fixes {limit} :: python -V')
    assert reason in result, result
    assert len(p.load()['rounds']) == 2 and 'delivery' not in p.load()
    assert p.load()['history'][0]['state'] != 'resolved'


def test_audit_charges_each_attempt_and_isolates_context(project):
    from app.models.request_audit import observe_model_requests, start_request

    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    records = []

    def respond(data):
        records.extend([start_request(), start_request()])
        return reply(data)

    p.respond = respond
    with observe_model_requests(lambda *args: None):
        assert 'clean' in p.review('/review')
        assert 'review_id' not in start_request()
    assert len(records) == 2 and all(r['purpose'] == 'code_review' for r in records)
    assert records[0]['agent_role'] == 'reviewer'
    assert p.handler._review_store().load_report(records[0]['review_id'])['budget']['requests'] == 2


def test_unavailable_route_does_not_fall_back(project):
    p = project
    (p.root / 'a.py').write_text('n = 1\n')
    p.session.llm.collaboration_config = SimpleNamespace(role_routing=True, role_profiles={'reviewer': []})
    result = p.review('/review')
    assert 'incomplete' in result and 'no_candidates' in result and not p.calls
