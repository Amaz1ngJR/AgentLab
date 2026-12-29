"""Review-only and isolated review Loop. Never enters the normal commit/merge path."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

from app.agent import events, repair_executor
from app.agent.approval import use_approval_cancel
from app.agent.cancel import Cancelled, CancelToken
from app.agent.goals import GoalBudgets, GoalSpec, VerificationCheck
from app.agent.review_checks import complete_checks, complete_pass, digest, plan_digest, verify
from app.agent.review_commands import ReviewPolicy, render
from app.agent.verification_command import render_command
from app.agent.review_model import ReviewModel
from app.agent.review_protocol import blockers, reconcile, review
from app.config.loader import review_enabled, use_workspace_root
from app.util.redact import redact_value
from app.workspace.git_review import assert_unchanged, build_chunks, capture, delivery
from app.workspace.worktree import WorktreeManager


def new_review(mode, policy, goal=None):
    return dict(schema_version=1, review_id='rv_' + uuid.uuid4().hex[:16], mode=mode,
                loop_id='loop_' + uuid.uuid4().hex[:16] if goal else None,
                started_at=datetime.now(timezone.utc).isoformat(), policy=asdict(policy), base={},
                phase='preflight', status='running', reason='', round_no=0,
                goal=asdict(goal) if goal else None, plan_digest=plan_digest(goal) if goal else None,
                budget=dict(requests=0, tools=0, fixes=0, seconds=0), history=[], rounds=[], batches=[])


def _identity(candidate):
    return dict(head=candidate.head, index=candidate.index, tree=candidate.tree, base=candidate.base)


class ReviewRunner:
    def __init__(self, store, session, workspace, state):
        from app.agent.loop_commands import _dict_to_goal

        self.store = store
        self.session = session
        self.workspace = Path(workspace).resolve()
        self.state = state
        self.policy = ReviewPolicy(**state['policy'])
        self.goal = _dict_to_goal(state['goal']) if state['goal'] else None
        self.limits = self.goal.budgets if self.goal else GoalBudgets()
        self.max_fixes = min(self.policy.max_fixes, self.limits.max_iterations - 1)
        self.used = state['budget']

    def _remaining(self):
        self.cancel.raise_if_cancelled()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Cancelled(reason='budget_exhausted')
        return remaining

    def _save(self, phase=None, *, outstanding=0):
        if phase:
            self.state['phase'] = phase
        self.used['seconds'] = self.limits.max_runtime_minutes * 60 - (self.deadline - time.monotonic())
        self.used['reserved_seconds'] = outstanding
        self.store.save_checkpoint(self.state)

    def _reserve(self, kind='tools'):
        self._remaining()
        limit = 24 if kind == 'requests' else self.limits.max_tool_calls
        if self.used[kind] >= limit:
            raise Cancelled(reason='budget_exhausted')
        if not review_enabled(write=bool(self.goal)):
            raise Cancelled(reason='review_disabled')
        self.used[kind] += 1
        # An interrupted external call consumes its reservation on recovery.
        self._save(outstanding=min(self._remaining(), 120 if kind == 'requests' else 30))
        return self._remaining()

    def _model(self, repair=False):
        return ReviewModel(self.session, self.state, lambda: self._reserve('requests'),
                           self.cancel, repair=repair)

    def _emit(self, kind):
        s = self.state
        payload = dict(review_id=s['review_id'], loop_id=s['loop_id'], round_no=s['round_no'],
                       candidate=s.get('expected_digest', '')[:12], status=s['status'], reason=s['reason'],
                       findings=len(s['history']), fixes=self.used['fixes'], elapsed=self.used['seconds'])
        text = (f"{s['review_id']} · {kind} · 第 {s['round_no']} 轮 · 问题 {len(s['history'])}"
                f" · 修复 {self.used['fixes']}/{self.max_fixes} · {s['reason'] or s['status']}")
        if kind == events.REVIEW_STARTED:
            text += (f' · 上限 {self.limits.max_iterations} 轮 / {self.limits.max_tool_calls} 次工具'
                     f' / 24 次模型请求 / {self.limits.max_runtime_minutes} 分钟')
        self.session.emit_run_event(events.RunEvent(kind, text=text, payload=payload))

    def run(self, cancel=None):
        self.cancel = cancel or CancelToken()
        s = self.state
        self.deadline = (time.monotonic() + self.limits.max_runtime_minutes * 60
                         - self.used['seconds'] - self.used.get('reserved_seconds', 0))
        with self.store.claim(s), use_approval_cancel(self.cancel):
            self._emit(events.REVIEW_STARTED)
            try:
                status, reason = self._run()
                self._remaining()
            except Cancelled as exc:
                reason = exc.reason or 'cancelled'
                status = 'budget_exhausted' if reason == 'budget_exhausted' else 'cancelled'
            except ValueError as exc:
                reason = str(exc) if re.fullmatch('[a-z_]{1,80}', str(exc)) else 'invalid_evidence'
                status = 'blocked'
            except (OSError, subprocess.SubprocessError):
                status, reason = 'blocked', 'workspace_unavailable'
            except Exception:
                status, reason = 'failed', 'execution_failed' if s['phase'] == 'repairing' else 'review_failed'
            if self.cancel.cancelled:
                reason = self.cancel.reason or 'cancelled'
                status = 'budget_exhausted' if reason == 'budget_exhausted' else 'cancelled'
            if not self.goal and status not in ('clean', 'findings', 'no_changes'):
                status = 'incomplete'
            if status != 'succeeded':
                s.pop('delivery', None)
            s.update(status=status, reason=reason)
            self._save(None if status == 'cancelled' else 'stopped')
            self._emit(events.REVIEW_STOPPED)
        return render(s)

    def _check_parent(self):
        assert_unchanged(self.parent)
        if self.state['base'] != _identity(self.parent):
            raise ValueError('workspace_changed')

    def _worktree(self):
        s = self.state
        path = self.workspace / 'data' / 'worktrees' / s['loop_id']
        if path.resolve() != path:
            raise ValueError('unsafe_worktree')
        if s['phase'] == 'preflight':
            self._remaining()
            manager = WorktreeManager(self.workspace)
            info = manager.create(s['loop_id'], detached=True, include_uncommitted=s['mode'] == 'fix',
                                  frozen_tree=self.parent.tree)
            s.update(worktree=str(info.path), worktree_head=info.base_commit,
                     expected_digest=self.parent.tree)
        if str(path) != s.get('worktree') or not (path / '.git').is_file() or (path / '.git').is_symlink():
            raise ValueError('worktree_missing')
        manager = WorktreeManager(path)
        def git_dir(repo):
            return repo._run_git('rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
        if git_dir(manager) != git_dir(WorktreeManager(self.workspace)):
            raise ValueError('worktree_mismatch')
        admin = manager._run_git('rev-parse', '--absolute-git-dir').stdout.strip()
        if (admin != s.setdefault('git_dir', admin)
                or manager._run_git('rev-parse', '--abbrev-ref', 'HEAD').stdout.strip() != 'HEAD'):
            raise ValueError('worktree_mismatch')
        candidate = capture(path, self.parent.base)
        if (candidate.tree != s['expected_digest'] or candidate.head != s['worktree_head']
                or candidate.index != s.setdefault('worktree_index', candidate.index)):
            raise ValueError('workspace_changed')
        self._check_parent()
        return candidate

    def _run(self):
        s = self.state
        self._remaining()
        if s['phase'] == 'repairing':
            if s.get('worktree'):
                # No trusted receipt: show only names, never promote the interrupted diff.
                current = self._worktree_diff()
                s['unconfirmed_paths'] = current
            return 'blocked', 'unknown_write_result'
        if self.goal and plan_digest(self.goal) != s['plan_digest']:
            return 'blocked', 'plan_changed'
        self.parent = capture(self.workspace)
        if s['phase'] == 'preflight' and not s['base']:
            s.update(base=_identity(self.parent), gaps=list(self.parent.gaps))
            self._save()
        self._check_parent()
        if s['mode'] != 'goal' and not self.parent.paths and not self.parent.gaps:
            return 'no_changes', 'no_changes'
        if not self.goal:
            s.update(round_no=1, expected_digest=self.parent.tree)
            self._round(self.parent)
            if s['rounds'][-1]['coverage']['gaps']:
                return 'incomplete', 'review_incomplete'
            return ('findings' if s['history'] else 'clean'), 'reviewed'
        if s['phase'] != 'preflight' and any(
                b['status'] == 'completed' and digest(b.get('receipt')) != b.get('receipt_ref')
                for b in s['batches']):
            raise ValueError('invalid_receipt')
        if self.parent.gaps:
            return 'blocked', 'review_incomplete'
        if s['mode'] == 'goal' and (self.parent.paths or WorktreeManager(self.workspace)._run_git(
                'diff', '--cached', '--name-only').stdout):
            return 'blocked', 'dirty_workspace_use_review_fix'
        candidate = self._worktree()
        resume_decision = s['phase'] == 'reviewed'
        if s['phase'] == 'repair_planned':
            candidate = self._execute(candidate, s['batches'][-1])
        elif s['mode'] == 'goal' and s['phase'] == 'preflight':
            candidate = self._plan(candidate, [], [], develop=True)
        else:
            s['round_no'] = max(1, s['round_no'])
        while True:
            self._remaining()
            if candidate.gaps:
                s['gaps'] = list(candidate.gaps)
                return 'blocked', 'review_incomplete'
            if resume_decision:
                # The round is committed. Keep its findings and repeat only
                # objective checks, even if cancelled again during verification.
                resume_decision = False
                if not s['rounds'] or s['rounds'][-1]['candidate_id'] != candidate.tree:
                    raise ValueError('invalid_checkpoint')
                row = s['rounds'][-1]
                plan, checks = self._verification(candidate, resume_decision=True)
                if (not complete_checks(plan, checks)
                        or digest([candidate.tree, checks]) != row.get('verification_ref')):
                    raise ValueError('verification_changed')
                issues = blockers(s['history'], self.policy.threshold)
                failed = [c for c in checks if c['status'] != 'pass']
                if row['decision'] == 'accepted' and (issues or failed or row['coverage']['gaps']):
                    raise ValueError('invalid_checkpoint')
            elif candidate.tree in {row['candidate_id'] for row in s['rounds']}:
                return 'blocked', 'no_progress'
            else:
                issues, failed = self._round(candidate)
            row = s['rounds'][-1]
            if row['decision'] == 'accepted':
                result = delivery(candidate, self.parent.tree)
                assert_unchanged(candidate)
                self._check_parent()
                s['delivery'] = result
                return 'succeeded', 'verified_in_scope'
            if row['decision'] != 'repair':
                return 'blocked', row['decision']
            candidate = self._plan(candidate, issues, failed)

    def _worktree_diff(self):
        path = self.workspace / 'data' / 'worktrees' / self.state['loop_id']
        if (path.resolve() != path or str(path) != self.state['worktree']
                or not (path / '.git').is_file() or (path / '.git').is_symlink()):
            return []
        tree = capture(path, self.state['expected_digest'])
        return list(tree.paths) + list(tree.gaps)

    def _verification(self, candidate, *, resume_decision=False):
        s = self.state
        if not resume_decision:
            self._save('verifying')
        extra = [VerificationCheck(type='command', command=render_command(
                    [sys.executable, '-B', '-m', 'pytest', '-q', '--', path]))
                 for batch in s['batches'] for path in batch['receipt']['tests']]
        goal = replace(self.goal, verification_plan=self.goal.verification_plan + extra)
        def check_snapshot():
            assert_unchanged(candidate)
            self._check_parent()

        checks = verify(goal, candidate.root, self.session, self._reserve, self.cancel,
                        self._remaining, check_snapshot, sources=repair_executor.allowed_paths(candidate))
        if plan_digest(self.goal) != s['plan_digest']:
            raise ValueError('plan_changed')
        return goal, checks

    def _round(self, candidate):
        s = self.state
        number = s['round_no']
        row = dict(round_no=number, candidate_id=candidate.tree, plan_digest=s['plan_digest'],
                   manifest={c.chunk_id: c.path for c in candidate.chunks}, checks=[], findings=[],
                   rechecks=[], coverage={'covered': [], 'gaps': list(candidate.paths)})
        issues, failed = [], []
        if self.goal:
            plan, checks = self._verification(candidate)
            row.update(checks=checks, verification_ref=digest([candidate.tree, checks]))
            if not complete_pass(plan, checks):
                failed = [c for c in checks if c['status'] != 'pass']
                if (failed and complete_checks(plan, checks)
                        and all(c['status'] == 'fail' and c.get('path') and
                                (c['type'] == 'file_assertion' or c['reason'] in ('test_assertion', 'compile_error'))
                                for c in failed)):
                    row['decision'] = 'repair'
                else:
                    row['decision'] = 'verification_blocked'
        if 'decision' not in row:
            self._save('reviewing')
            scope = candidate
            extra = ()
            if s['batches']:
                # A repair can revert a whole file back to HEAD. Supply the repair
                # delta too, so historical rechecks still see the current evidence.
                # Several test-driven repairs may precede the next full review.
                previous = next((r['candidate_id'] for r in reversed(s['rounds'])
                                 if r['decision'] == 'repair' and not r['coverage']['gaps']
                                 and r['findings']), s['batches'][-1]['input_digest'])
                gaps = list(candidate.gaps)
                paths = delivery(candidate, previous)['paths']
                extra = tuple(build_chunks(candidate.root, previous, candidate.tree, paths, gaps))
                chunks = {c.chunk_id: c for c in candidate.chunks}
                chunks.update((c.chunk_id, c) for c in extra)
                scope = replace(candidate, chunks=tuple(chunks.values()), gaps=tuple(gaps),
                                paths=tuple(dict.fromkeys([*candidate.paths, *paths])))
                row['manifest'] = {c.chunk_id: c.path for c in scope.chunks}
            model = self._model()
            row['profile'] = model.route.actual_profile
            context = json.dumps(dict(goal=self.goal.objective, criteria=self.goal.success_criteria,
                                      checks=row['checks']) if self.goal else {}, ensure_ascii=False)
            report = redact_value(review(scope, s['history'], context, model.ask, max_chars=model.window,
                                         repair_chunks=extra))
            assert_unchanged(candidate)
            self._check_parent()
            self._remaining()
            covered = report['covered']
            gaps = report['gaps']
            if sorted(covered) != sorted(row['manifest']):
                gaps.extend(path for key, path in row['manifest'].items() if key not in covered)
                gaps.append('coverage_mismatch')
            expected = sorted(f['finding_id'] for f in s['history'] if f['state'] != 'resolved')
            if sorted(check['finding_id'] for check in report['rechecks']) != expected:
                gaps.append('recheck_mismatch')
            report['verified'] = bool(self.goal) and not gaps
            history = reconcile(s['history'], report, number)
            issues = blockers(history, self.policy.threshold)
            row.update(coverage=dict(covered=covered, gaps=gaps), rechecks=report['rechecks'],
                       findings=[dict(f) for f in history if f.get('last_round') == number],
                       added=len(history) - len(s['history']),
                       resolved=sum(f['state'] == 'resolved' and f.get('last_round') == number for f in history))
            s['history'] = history
            if gaps:
                row['decision'] = 'review_incomplete'
            elif not self.goal:
                row['decision'] = 'reviewed'
            elif any(f['state'] == 'needs_human' or f['severity'] == 'P0' for f in issues):
                row['decision'] = 'needs_human'
            else:
                row['decision'] = 'repair' if issues else 'accepted'
        row['pending'] = sorted([f['finding_id'] for f in issues] + [c['check_id'] for c in failed])
        s['rounds'].append(row)
        self._save('reviewed')
        self._emit(events.REVIEW_ROUND_COMPLETED)
        return issues, failed

    def _plan(self, candidate, issues, failed, *, develop=False):
        s = self.state
        self._remaining()
        allowed = repair_executor.allowed_paths(candidate)
        if not develop:
            if any(item['path'] not in allowed for item in issues + failed):
                raise ValueError('repair_out_of_scope')
            if len(s['rounds']) >= 3:
                first, second, last = (set(r['pending']) for r in s['rounds'][-3:])
                if first and first <= second <= last:
                    raise ValueError('no_progress')
            checks = len(self.goal.verification_plan) + sum(len(b['receipt']['tests']) for b in s['batches'])
            # At minimum: read source, propose, approve, write and rerun all checks.
            if (self.used['fixes'] >= self.max_fixes or self.used['requests'] >= 23
                    or self.used['tools'] + checks + 4 > self.limits.max_tool_calls):
                raise Cancelled(reason='budget_exhausted')
            self.used['fixes'] += 1
        batch = dict(batch_id='batch_' + uuid.uuid4().hex[:16], round_no=s['round_no'],
                     mode='develop' if develop else s['mode'], input_digest=candidate.tree,
                     plan_digest=s['plan_digest'], allowed_paths=allowed, objective=self.goal.objective,
                     findings=sorted(issues, key=lambda f: f['severity']), checks=failed,
                     finding_ids=[f['finding_id'] for f in issues],
                     failed_check_ids=[c['check_id'] for c in failed], status='planned')
        for item in issues:
            item['state'] = 'repair_planned'
        s['batches'].append(batch)
        self._save('repair_planned')
        return self._execute(candidate, batch)

    def _execute(self, candidate, batch):
        s = self.state
        self._remaining()
        if (batch['input_digest'] != candidate.tree or batch['plan_digest'] != s['plan_digest']
                or batch['status'] != 'planned' or candidate.gaps
                or batch['allowed_paths'] != repair_executor.allowed_paths(candidate)):
            raise ValueError('invalid_repair_batch')
        self._check_parent()
        assert_unchanged(candidate)
        # A proposal or approval can be repeated after cancellation. Only
        # cross the no-replay boundary immediately before the first write.
        def begin_write():
            self._remaining()
            self._check_parent()
            assert_unchanged(candidate)
            self._remaining()
            batch['status'] = 'repairing'
            self._save('repairing')

        self._emit(events.REPAIR_BATCH_STARTED)
        with use_workspace_root(candidate.root):
            receipt = repair_executor.execute(batch, candidate.root, self.session,
                                              self._model(repair=True).ask, self._reserve, self.cancel,
                                              before_write=begin_write)
        output = capture(candidate.root, candidate.base)
        self._check_parent()
        if output.head != candidate.head or output.index != candidate.index:
            raise ValueError('workspace_changed')
        changed = set(delivery(output, candidate.tree)['paths'])
        if not changed:
            raise ValueError('no_progress')
        permitted = set(batch['allowed_paths'])
        if batch['mode'] == 'develop':
            permitted.update(repair_executor.allowed_paths(output))
        permitted.update(p for p in receipt['tests'] if repair_executor.is_regression_path(p))
        if output.gaps or changed != set(receipt['paths']) or not changed <= permitted:
            raise ValueError('repair_out_of_scope')
        batch.update(status='completed', output_digest=output.tree, receipt=receipt, receipt_ref=digest(receipt))
        for item in s['history']:
            if item['finding_id'] in batch['finding_ids']:
                item.update(state='pending_recheck', fix_count=item['fix_count'] + 1)
        s.update(round_no=s['round_no'] + 1, expected_digest=output.tree)
        self._save('candidate_ready')
        self._emit(events.REPAIR_BATCH_COMPLETED)
        return output
