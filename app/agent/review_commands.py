"""Parse review-only options before starting any work; render persisted evidence."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.util.redact import redact


@dataclass(frozen=True)
class ReviewPolicy:
    threshold: str = 'P1'
    max_fixes: int = 3

    def __post_init__(self):
        if self.threshold not in ('P0', 'P1', 'P2') or not 1 <= self.max_fixes <= 5:
            raise ValueError('阈值须为 P0/P1/P2，修复次数须为 1–5。')


def parse_options(args: str, *, goal=False):
    if goal:
        tokens = args.split()
        value = tokens.pop(0) if tokens and not tokens[0].startswith('-') else None
        if tokens.count('--review') != 1:
            raise ValueError('审查参数需要且仅允许一个 --review。')
        tokens.remove('--review')
    else:
        tokens = []
        rest = args.strip()
        while rest:
            word, *tail = rest.split(maxsplit=1)
            rest = tail[0] if tail else ""
            if word == "::":
                break
            tokens.append(word)
        if not rest:
            raise ValueError('用法: /review fix [--threshold P1] [--max-fixes 3] :: <验证命令>')
        value = rest
    options = {}
    while tokens:
        key = tokens.pop(0)
        if key not in ('--threshold', '--max-fixes') or key in options or not tokens:
            raise ValueError('未知、重复或缺少值的审查参数。')
        options[key] = tokens.pop(0)
    fixes = options.get('--max-fixes', '3')
    if fixes not in {'1', '2', '3', '4', '5'}:
        raise ValueError('修复次数须为 1–5。')
    return value, ReviewPolicy(options.get('--threshold', 'P1'), int(fixes))


def render(state: dict) -> str:
    base = state['base']
    pending = [f for f in state['history'] if f['state'] != 'resolved']
    preexisting = [f for f in pending if f.get('attribution') == 'preexisting']
    lines = [f"审查 {state['review_id']} · Loop {state['loop_id'] or '-'} · {state['mode']}",
             f"状态: {state['status']} / {state['phase']} · 终止原因: {state['reason'] or '-'}",
             f"基线: {base.get('head', '-')} · 初始树: {base.get('tree', '-')}",
             f"问题 {len(state['history'])} · 未解决 {len(pending)}（含历史问题 {len(preexisting)}）",
             f"策略: {state['policy']} · 预算消耗: {state['budget']}"]
    if state['status'] == 'succeeded':
        lines.append(f"记录的检查已通过，本轮审查范围内无未解决的 {state['policy']['threshold']} 及以上阻断项。")
    if preexisting:
        lines.append('历史问题，不自动修复: ' + ', '.join(f['finding_id'] for f in preexisting))
    if state['mode'] != 'goal':
        lines.append('按最终工作文件审查，未独立检查暂存版本。')
    if state['mode'] == 'read':
        lines.append('只读审查，未运行测试。')
    if state.get('gaps'):
        lines.append('未覆盖: ' + ', '.join(state['gaps']))
    details = []
    for row in state['rounds']:
        coverage = row['coverage']
        lines.append(f"第 {row['round_no']} 轮 {row['candidate_id'][:12]} · {row['decision']} · "
                     f"已审 {len(coverage['covered'])}/{len(row['manifest'])} · "
                     f"新增 {row.get('added', 0)} 解决 {row.get('resolved', 0)}")
        for check in row['checks']:
            lines.append(f"  检查 {check['check_id'][:10]} {check['type']} {check['status']} {check['reason']}")
        if coverage['gaps']:
            lines.append('  未覆盖: ' + ', '.join(coverage['gaps']))
        for finding in row['findings']:
            details.append(f"  第 {row['round_no']} 轮 {finding['finding_id']} {finding['severity']} {finding['state']} "
                           f"{finding['path']}:{finding['line_start']} ({finding['side']}) "
                           f"{finding['title'][:160]} · {finding['evidence'][:320]}\n"
                           f"    触发: {finding['trigger'][:160]} · 影响: {finding['impact'][:160]} · "
                           f"建议: {finding['suggestion'][:240]}")
        for check in row['rechecks']:
            lines.append(f"  复核 {check['finding_id']} {check['verdict']} · {check['evidence'][:320]}")
    for batch in state['batches']:
        lines.append(f"批次 {batch['batch_id']} {batch['status']} · {batch['finding_ids']} · "
                     f"{batch.get('receipt', {}).get('paths', [])}")
    if state.get('worktree'):
        lines.append(f"Worktree: {state['worktree']} · 未应用到原工作区")
        if 'unconfirmed_paths' in state:
            lines.append(f"写入结果未知，需人工检查: {state['unconfirmed_paths']}")
        if not Path(state['worktree']).is_dir():
            lines.append('隔离目录缺失，交付证据不可用。')
        elif state.get('delivery'):
            lines.append(f"交付增量: {state['delivery']}")
        else:
            lines.append('现场仅供人工检查，无已验证交付。')
    text = redact('\n'.join(lines + details))
    text = ''.join(c for c in text if c.isprintable() or c == '\n')
    return text if len(text) <= 24000 else text[:24000] + '\n（展示已截断）'
