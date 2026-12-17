"""Shared policy selection. Deadlines are server-clock absolute timestamps."""
import random
from .costs import (cost_key, cost_profile, estimate_ms, reserve, service_ms,
                    text_units, workload_cost)
from .business import features

POLICIES = {"adaptive": "自适应", "shortest": "最短队列", "ai": "Qwen AI 调度", "smart": "联合调度", "fixed": "固定单节点", "round_robin": "轮询分配", "random": "随机分配"}

# P0 10 MiB: (2280.314 - 1299.845) / 54 shards, rounded down.
LOCAL_MARGIN_MS = 18


def simulate_plan(tasks, nodes, now, assignments=None):
    """Replay a whole proposal on independent slot timelines, without live mutation."""
    copies = [dict(n, _slots=list(n['_slots'])) for n in nodes]
    selected, finishes, tardiness = {}, [], []
    unscheduled = 0
    for task in sorted(tasks, key=lambda t: (t['deadline_at'], t['created_at'])):
        if assignments is None:
            node = choose(task, copies, now, 'smart')
        else:
            node = next((n for n in copies if n['id'] == assignments.get(task['id']) and eligible(task, n)), None)
        if node is None:
            unscheduled += 1
            continue
        finish = estimate_ms(task, node, now)
        selected[task['id']] = node['id']
        finishes.append(finish)
        tardiness.append(max(0, finish - (task['deadline_at'] - now) * 1000))
        reserve(task, node, now)
    return selected, {'unscheduled': unscheduled, 'deadline_misses': sum(t > 0 for t in tardiness),
                      'tardiness_ms': sum(tardiness), 'makespan_ms': max(finishes, default=0),
                      'total_finish_ms': sum(finishes)}


def plan_is_worse(proposed, baseline):
    # Prefer deadline feasibility; reject meaningful throughput/latency regressions.
    for key in ('unscheduled', 'deadline_misses'):
        if proposed[key] != baseline[key]:
            return proposed[key] > baseline[key]
    for key, floor, fraction in (('tardiness_ms', 50, .03), ('makespan_ms', 50, .03), ('total_finish_ms', 100, .05)):
        if proposed[key] > baseline[key] + max(floor, baseline[key] * fraction):
            return True
    return False


def optimize_plan(tasks, nodes, now):
    """Bounded whole-batch improvement of greedy placement; never touch live slots."""
    assignments, score = simulate_plan(tasks, nodes, now)
    def rank(value):
        return (value['unscheduled'], value['deadline_misses'], value['tardiness_ms'],
                value['makespan_ms'] + .1 * value['total_finish_ms'] / max(1, len(tasks)))
    # Small batches only: two sweeps, at most four candidate moves per task.
    for _ in range(2):
        improved = False
        for task in tasks:
            options = sorted((n for n in nodes if eligible(task,n)), key=lambda n:service_ms(task,n))[:4]
            for node in options:
                if assignments.get(task['id']) == node['id']: continue
                proposal = dict(assignments, **{task['id']: node['id']})
                _, candidate_score = simulate_plan(tasks, nodes, now, proposal)
                if rank(candidate_score) < rank(score) and candidate_score['total_finish_ms'] <= score['total_finish_ms'] * 1.05 + 100:
                    assignments, score, improved = proposal, candidate_score, True
        if not improved: break
    return assignments, score

def node_block_reason(task, node):
    if not node.get('online',True):
        return 'offline'
    if node.get('draining'):
        return 'paused'
    if task.get('privacy') == 'local_only' and not node.get('trusted',False):
        return 'untrusted'
    spec = task.get('payload',{}).get('workload')
    if spec:
        if 'shard' in spec and not node.get('log_shards'):
            return 'unsupported'
        if spec['kind'] not in node.get('workload_kinds',[]) or ('input' in spec and not node.get('file_workloads')):
            return 'unsupported'
        available = node.get('resources',{}).get('memory_available_gib')
        if available is not None and features(spec)['estimated_memory_mib'] * max(1,node.get('capacity',1)) > max(0,available-1)*1024:
            return 'memory'
    return None


def eligible(task, node):
    return node_block_reason(task, node) is None


def choose(task, nodes, now, policy="smart", turn=0, rng=None):
    if policy == 'ai':
        raise ValueError('AI policy requires coordinator model decisions; use smart for an explicit fallback')
    eligible_nodes = [n for n in nodes if eligible(task,n)]
    if not eligible_nodes:
        return None
    eligible_nodes.sort(key=lambda n: n["id"])
    if policy == "shortest":
        def depth(node):
            return (len(node.get('active_tasks', {})) + node.get('_reserved', 0)) / node.get('capacity', 1), node['id']
        return min(eligible_nodes, key=depth)
    if policy == "adaptive":
        best = min(eligible_nodes, key=lambda n: estimate_ms(task, n, now))
        threshold = min(estimate_ms(task, best, now) + LOCAL_MARGIN_MS,
                        (task['deadline_at'] - now) * 1000)
        idle = [n for n in eligible_nodes if min(n.get('_slots') or [now]) <= now
                and estimate_ms(task, n, now) <= threshold]
        if idle:
            return min(idle, key=lambda n: (n.get('mode') != 'same_host',
                                            estimate_ms(task, n, now), n['id']))
        return best
    if policy == "fixed":
        requested = task.get("fixed_worker_id")
        return next((n for n in eligible_nodes if n["id"] == requested), None) if requested else eligible_nodes[0]
    if policy == "round_robin":
        return eligible_nodes[turn % len(eligible_nodes)]
    if policy == "random":
        return (rng or random).choice(eligible_nodes)
    deadline_ms = max(1, (task["deadline_at"] - now) * 1000)
    def cost(n):
        finish = estimate_ms(task, n, now)
        return finish + 2 * max(0, finish - deadline_ms)
    return min(eligible_nodes, key=lambda n: (cost(n), n["id"]))
