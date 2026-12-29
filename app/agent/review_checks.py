"""Frozen, ordered verification plan for isolated review runs."""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import symtable
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from pathlib import Path

from app.agent.goals import GoalSpec, VerificationCheck
from app.agent.verification_command import PYTEST, parse_invocation
from app.agent.verifier import Verifier
from app.config.loader import use_workspace_root
from app.tools.builtin.shell import _build_argv
from app.util.process import run_process
from app.util.process_sandbox import sandbox_command, sandbox_mode
from app.util.redact import redact_value
from app.workspace.git_review import _safe_text


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def check_ids(goal: GoalSpec) -> list[str]:
    return [digest([i, asdict(check)]) for i, check in enumerate(goal.verification_plan)]


def plan_digest(goal: GoalSpec) -> str:
    if goal.workspace_mode != 'git_worktree' or goal.constraints:
        raise ValueError('unsupported_workspace_or_constraints')
    if goal.budgets.max_cost_usd is not None:
        raise ValueError('unsupported_cost_limit')
    if (goal.validate() or not any(c.type in ('command', 'file_assertion')
                                   for c in goal.verification_plan)):
        raise ValueError('invalid_verification_plan')
    if (redact_value(asdict(goal)) != asdict(goal)
            or not _safe_text(json.dumps(asdict(goal), ensure_ascii=False).encode())):
        raise ValueError('sensitive_plan')
    for check in goal.verification_plan:
        if check.type not in ('command', 'file_assertion', 'human') or check.retry_on_flaky:
            raise ValueError('unsupported_check')
        if type(check.timeout) is not int or check.timeout <= 0:
            raise ValueError('invalid_timeout')
        if check.type == 'command' and (not (check.command or '').strip() or check.expected_exit_code != 0):
            raise ValueError('invalid_command')
        if check.type == 'file_assertion':
            path = Path(check.path or '')
            if (not path.parts or path.is_absolute() or path.drive or '..' in path.parts
                    or any(part.lower() in {'.git', '.agentlab', '.env'} for part in path.parts)
                    or (type(check.exists) is not bool and not check.contains and not check.not_contains)):
                raise ValueError('invalid_file_assertion')
    return digest(check_ids(goal))


def complete_checks(goal: GoalSpec, receipts: list[dict]) -> bool:
    return (bool(receipts) and check_ids(goal) == [c.get('check_id') for c in receipts]
            and all(c.get('type') == spec.type
                    for c, spec in zip(receipts, goal.verification_plan)))


def complete_pass(goal: GoalSpec, receipts: list[dict]) -> bool:
    return complete_checks(goal, receipts) and all(c.get('status') == 'pass' for c in receipts)


def _local_file(root, name):
    path = root / name
    if path.is_relative_to(root) and path.resolve() == path and path.is_file():
        return path.relative_to(root).as_posix()
    return None


def _global_imports(tree, source, assertion):
    """Resolve only unambiguous module imports used from a test's global scope."""
    nested = (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.NamedExpr)
    if any(isinstance(node, nested) for node in ast.walk(assertion.test)):
        return set()
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
              and n.lineno <= assertion.lineno <= n.end_lineno]
    if len(scopes) != 1:
        return set()
    module = symtable.symtable(source, '<review>', 'exec')
    functions = [child for child in module.get_children() if child.get_type() == 'function']
    for cls in module.get_children():
        if cls.get_type() == 'class':
            functions.extend(cls.get_children())
    scope = next((s for s in functions if s.get_name() == scopes[0].name
                  and s.get_lineno() == scopes[0].lineno), None)
    if scope is None:
        return set()

    # Only straight-line, absolute imports at module level are safe to follow.
    imports = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            for name in node.names:
                imports[name] = set()
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        for alias in node.names:
            if alias.name == '*':
                return set()
            name = alias.asname or alias.name.split('.')[0]
            if name in imports or node not in tree.body or getattr(node, 'level', 0):
                imports[name] = set()
            elif isinstance(node, ast.Import):
                imports[name] = {alias.name}
            else:
                imports[name] = {node.module, f'{node.module}.{alias.name}'}
    referenced = {n.id for n in ast.walk(assertion.test) if isinstance(n, ast.Name)}
    paths = set()
    for name in referenced & imports.keys():
        binding = scope.lookup(name)
        if (not imports[name] or not binding.is_global() or binding.is_assigned()
                or binding.is_declared_global() or module.lookup(name).is_assigned()):
            return set()
        paths.update(imports[name])
    return paths


def _assertion_source(root, test, line, sources, *, function_line=None):
    """Only attribute a test to a single changed, directly imported module."""
    name = _local_file(root, test)
    if not name or name in sources or (root / name).stat().st_size > 256_000:
        return None
    try:
        source = (root / name).read_bytes()
        tree = ast.parse(source)
        assertions = [n for n in ast.walk(tree) if isinstance(n, ast.Assert)
                      and n.lineno <= line <= n.end_lineno]
        if len(assertions) != 1:
            return None
        if function_line is not None and not any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and min([node.lineno, *(d.lineno for d in node.decorator_list)]) == function_line
                and node.lineno <= line <= node.end_lineno for node in ast.walk(tree)):
            return None
        imports = _global_imports(tree, source, assertions[0])
    except (KeyError, SyntaxError, ValueError, RecursionError):
        return None
    modules = {module.replace('.', '/') + '.py' for module in imports}
    targets = set(sources) & (modules | {'src/' + module for module in modules})
    return next(iter(targets)) if len(targets) == 1 else None


def _code_failure(command, result, root, sources, report=None):
    """Only a typed compiler diagnostic or a matching pytest case can authorize a repair."""
    invocation = parse_invocation(command)
    if result.returncode != 1 or not sources or invocation.wrapped:
        return None
    if invocation.program == 'py_compile':
        # Reproduce a syntax error without importing or executing the candidate.
        for arg in invocation.args:
            path = _local_file(root, arg)
            if not path or not path.endswith('.py') or (root / path).stat().st_size > 256_000:
                return None
            try:
                compile((root / path).read_bytes(), path, 'exec', dont_inherit=True)
            except SyntaxError as exc:
                if path not in sources or not exc.lineno:
                    return None
                return dict(path=path, reason='compile_error',
                            summary=f'{type(exc).__name__} at line {exc.lineno}')
            except (ValueError, RecursionError):
                return None
        return None
    if invocation.program not in PYTEST or not invocation.executes_tests or report is None:
        return None
    cases = _test_cases(report)
    failures = [(case, failure) for case in cases for failure in case.findall('failure')]
    targets = set()
    for case, failure in failures:
        # xunit1 supplies the test path and function location. Cross-check
        # pytest's failing frame against the same file and an actual AST assertion.
        path = case.get('file')
        frame = (failure.text or '').rstrip().splitlines()[-1:]
        if not path or not frame or case.find('skipped') is not None:
            return None
        parts = frame[0].rsplit(':', 2)
        if (len(parts) != 3 or Path(parts[0]) != Path(path) or len(parts[1]) > 9 or not parts[1].isdecimal()
                or parts[2].strip() != 'AssertionError' or len(case.get('line', '')) > 9
                or not case.get('line', '').isdecimal()):
            return None
        targets.add(_assertion_source(root, path, int(parts[1]), sources,
                                      function_line=int(case.get('line')) + 1))
    if len(targets) != 1 or None in targets:
        return None
    return dict(path=targets.pop(), reason='test_assertion',
                summary=f'{len(failures)} pytest assertion(s) failed')


def _test_cases(report):
    """Validate case totals in memory. Never persist raw reports or failure text."""
    limit = 8 * 1024 * 1024
    try:
        if report.resolve() != report or not report.is_file():
            return []
        with report.open('rb') as stream:
            data = stream.read(limit + 1)
        if len(data) > limit or b'<!DOCTYPE' in data:
            return []
        suites = ET.fromstring(data)
    except (OSError, RuntimeError, ValueError, LookupError, ET.ParseError):
        return []
    if suites.tag not in ('testsuites', 'testsuite') or suites.find('.//error') is not None:
        return []
    cases = []
    for suite in suites.iter('testsuite'):
        tests = suite.findall('testcase')
        counts = dict(tests=len(tests), failures=sum(t.find('failure') is not None for t in tests),
                      errors=0, skipped=sum(t.find('skipped') is not None for t in tests))
        if any(suite.get(key, str(value)) != str(value) for key, value in counts.items()):
            return []
        cases.extend(tests)
    return cases


def _passed_tests(report):
    cases = _test_cases(report)
    if any(case.find('failure') is not None for case in cases):
        return 0
    return sum(case.find('skipped') is None for case in cases)


def _command(check: VerificationCheck, root, approval, cancel, remaining, sources, row):
    command = check.command
    invocation = parse_invocation(command)
    args, offset = invocation.args, invocation.offset
    if invocation.program not in PYTEST or invocation.wrapped:
        if invocation.program in PYTEST or invocation.pytest_hint:
            return 'blocked', 'unsupported_pytest_command'
        return _run_command(check, root, approval, cancel, remaining, sources, row)
    if not invocation.executes_tests:
        return 'blocked', 'no_tests'
    if any(arg.startswith(('--junitxml', '--junit-xml')) for arg in args):
        return 'blocked', 'conflicting_pytest_report'
    with tempfile.TemporaryDirectory(dir=root, prefix='.agentlab-verify-') as folder:
        report = Path(folder) / 'results.xml'
        # Preserve the original quoting, globbing and "--" separator. Only
        # the approved execution copy needs the ephemeral path, not the plan.
        command = command[:offset].rstrip() + f' -o junit_family=xunit1 --junitxml={report.relative_to(root).as_posix()} ' + command[offset:]
        return _run_command(replace(check, command=command), root, approval, cancel, remaining,
                            sources, row, report=report)


def _run_command(check, root, approval, cancel, remaining, sources, row, *, report=None):
    # Worktrees isolate Git state, not processes. Respect the configured host policy.
    args = {'command': check.command, 'cwd': str(root), 'timeout': check.timeout,
            'purpose': 'review_verification', 'sandbox': sandbox_mode()}
    if not approval or not approval.request('verifier_command', args):
        return 'blocked', 'approval_denied'
    cancel.raise_if_cancelled()
    with use_workspace_root(root):
        argv = sandbox_command(_build_argv(check.command), cwd=root)
        try:
            result = run_process(argv, cwd=str(root), timeout=min(check.timeout, remaining()), cancel=cancel)
        except subprocess.TimeoutExpired:
            return 'blocked', 'timeout'
    if result.returncode:
        failure = _code_failure(check.command, result, root, sources, report)
        if failure:
            row.update(failure)
            return 'fail', failure['reason']
        return 'blocked', f'exit_{result.returncode}'
    if report is not None:
        row['passed_tests'] = _passed_tests(report)
        if not row['passed_tests']:
            return 'blocked', 'no_tests'
    elif any(marker in ((result.stdout or '') + '\n' + (result.stderr or '')).lower()
             for marker in ('no tests ran', 'no tests collected', 'collected 0 items', 'ran 0 tests')):
        return 'blocked', 'no_tests'
    return 'pass', 'exit_0'


def verify(goal, root, session, before, cancel, remaining, check_snapshot, *, sources=()):
    approval = session.approval
    verifier = Verifier(str(root), approval, human_confirm=lambda prompt: approval.request(
        'verifier_human', {'prompt': prompt, 'goal_id': goal.goal_id}))
    receipts = []
    for check_id, spec in zip(check_ids(goal), goal.verification_plan):
        check = replace(spec, timeout=min(spec.timeout, before()))
        row = {'check_id': check_id, 'type': spec.type}
        if check.type == 'command':
            status, reason = _command(check, root, approval, cancel, remaining, sources, row)
        else:
            if check.type == 'file_assertion':
                path = root / check.path
                if path.resolve() != path or not path.is_relative_to(root):
                    raise ValueError('invalid_file_assertion')
                row['path'] = check.path
            result = verifier.verify([check], cancel=cancel)
            status = result.status if len(result.checks) == 1 and result.checks[0].status == result.status else 'blocked'
            reason = check.type
            if status == 'fail' and check.type == 'human':
                status, reason = 'blocked', 'approval_denied'
        check_snapshot()
        receipts.append(dict(row, status=status, reason=reason))
        if status not in ('pass', 'fail'):
            break
    return receipts
