"""Whitelisted dispatch telemetry. No payloads, credentials or worker error text."""
from .costs import components, estimate_ms, service_ms
from .scheduler import LOCAL_MARGIN_MS, eligible, node_block_reason


def needs_model(task, nodes, model_seconds, now):
    if task['policy'] == 'ai':
        return True
    if task['policy'] != 'adaptive':
        return False
    options = [n for n in nodes if eligible(task, n)]
    if len(options) < 2:
        return False
    budget = model_seconds * 1000 + LOCAL_MARGIN_MS
    return (min(service_ms(task, n) for n in options) > budget and
            min(estimate_ms(task, n, now) for n in options) + budget <
            (task['deadline_at'] - now) * 1000)


def preview(task, nodes, now):
    rows = []
    for n in nodes:
        reason = node_block_reason(task, n)
        if task['policy'] == 'fixed' and task.get('fixed_worker_id') not in (None, n['id']):
            reason = 'not_fixed'
        row = dict(node=n['id'], excluded=reason, mode=n['mode'],
                   bandwidth_mbps=n['bandwidth_mbps'], rtt_ms=round(n['rtt_ms'], 3))
        if not reason:
            compute, transfer, overhead = components(task, n)
            finish = estimate_ms(task, n, now)
            row.update(compute_ms=round(compute, 3), transfer_ms=round(transfer, 3),
                       overhead_ms=round(overhead, 3), finish_ms=round(finish, 3),
                       queue_ms=round(max(0, finish - service_ms(task, n)), 3))
        rows.append(row)
    return rows


def begin_attempt(task, nodes, worker, now, tasks):
    used = {tasks[k]['trace'][-1]['slot'] for k in worker['active_tasks']
            if tasks.get(k, {}).get('trace')}
    slot = next(i for i in range(worker['capacity']) if i not in used)
    decision = task.get('scheduler_decision') or {}
    reason = decision.get('reason', task['policy'])
    if reason == 'low_overhead':
        best = min((n for n in nodes if eligible(task, n)), key=lambda n: estimate_ms(task, n, now))
        if worker['id'] != best['id']:
            reason = 'idle_within_margin'
    attempt = dict(attempt=task['attempts'], worker=worker['id'], slot=slot, start=now,
                   state='running', end=None, predicted_ms=round(task['predicted_ms'], 3),
                   source=decision.get('source', task['policy']),
                   reason=reason,
                   model_ms=decision.get('model_ms', 0),
                   candidates=preview(task, nodes, now))
    for key in ('baseline_ms', 'proposal_ms', 'model_worker_id'):
        if key in decision:
            attempt[key] = decision[key]
    task.setdefault('trace', []).append(attempt)


def close_attempt(task, state, now, compute=None):
    if task.get('trace') and task['trace'][-1]['state'] == 'running':
        entry = task['trace'][-1]
        entry.update(state=state, end=now, actual_ms=round(max(0, now-entry['start'])*1000, 3))
        if compute is not None:
            entry.update(actual_compute_ms=compute, error_ms=round(entry['actual_ms']-entry['predicted_ms'], 3))


def recent_activity(tasks):
    active, past, waiting, issues = [], [], [], []
    for t in tasks:
        if t['status'] == 'queued':
            waiting.append(t)
        if t['status'] == 'failed' or t['attempts'] > 1 or t.get('error'):
            issues.append(t)
        for row in t.get('trace', []):
            brief = {k: row[k] for k in ('worker', 'slot', 'attempt', 'start', 'end', 'state')}
            (active if row['state'] == 'running' else past).append(dict(brief, id=t['id']))
    def item(t):
        return {k: t[k] for k in ('id', 'status', 'policy', 'created_at', 'attempts')}

    return dict(timeline=active + sorted(past, key=lambda r: r['end'], reverse=True)[:80],
                waiting=[item(t) for t in waiting[-8:][::-1]],
                issues=[item(t) for t in issues[:8]], issue_count=len(issues))
