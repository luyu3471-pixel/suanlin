"""Run identical task streams through an isolated pair or a dedicated LAN coordinator."""
import argparse
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
import json
import math
from pathlib import Path
import platform
import random
from statistics import mean, median
import tempfile
import time

from suanlin.business import run
from suanlin.log_job import Client
from tools.p0_bench import local_pair

MODES = ('fixed', 'round_robin', 'shortest', 'smart', 'ai', 'adaptive')
CASES = ('short', 'heavy', 'mixed')


def inputs(case, seed):
    rng = random.Random(seed)
    for i in range(6):
        short = case == 'short' or (case == 'mixed' and i % 2)
        count = 16 if short else 2100 + rng.randrange(450)
        text = ''.join(f'service=g{rng.randrange(16)} status={rng.choice((200, 504))} '
                       f'latency_ms={rng.randrange(800)} trace={j} 检查\n' for j in range(count))
        deadline = (120 if short else 360) if case == 'mixed' else 5000
        spec = dict(kind='log_analysis', input={'files': [dict(name='fixture.log', text=text)]})
        yield spec, deadline, run(spec)['summary']


def trial(client, tasks, policy, fixed):
    pending, rows = {}, []
    begin = time.perf_counter()
    stop = time.monotonic() + 180
    try:
        for i, (spec, deadline, reference) in enumerate(tasks):
            task = client.call('/api/tasks', dict(name=f'P1 {i}', workload=spec, deadline_ms=deadline,
                               policy=policy, fixed_worker_id=fixed if policy == 'fixed' else None))
            pending[task['id']] = (i, reference)
        while pending:
            if time.monotonic() >= stop:
                raise TimeoutError(f'{policy}: {len(pending)} tasks still active')
            for key, (i, expected) in list(pending.items()):
                item = client.call('/api/tasks/' + key)
                if item['status'] in ('failed', 'cancelled'):
                    raise RuntimeError(f"{policy}: {key} {item['status']}")
                if item['status'] != 'completed':
                    continue
                if item['result']['summary'] != expected:
                    raise ValueError(f'{policy}: output mismatch {i}')
                trace = item['trace'][-1]
                rows.append(dict(index=i, node=trace['worker'], source=trace['source'],
                                 reason=trace['reason'], model_ms=trace['model_ms'],
                                 predicted_ms=trace['predicted_ms'], actual_ms=trace['actual_ms'],
                                 compute_ms=trace['actual_compute_ms'], latency_ms=item['latency_ms'],
                                 wait_ms=round((trace['start'] - item['created_at'])*1000, 3),
                                 bytes=item['payload_bytes'], attempts=item['attempts'],
                                 deadline_ms=item['deadline_ms'], met=item['deadline_met'], equal=True))
                del pending[key]
            if pending:
                time.sleep(.01)
        return dict(policy=policy, elapsed_ms=round((time.perf_counter()-begin)*1000, 3), tasks=rows)
    finally:
        for key in pending:
            client.call('/api/tasks/' + key + '/cancel', {})


def summarize(runs):
    result = {}
    for policy in MODES:
        trials = [r for r in runs if r['policy'] == policy]
        if not trials:
            continue
        rows = [t for r in trials for t in r['tasks']]
        elapsed = [r['elapsed_ms'] for r in trials]
        latencies = sorted(t['latency_ms'] for t in rows)
        n = len(rows)
        result[policy] = dict(median_ms=median(elapsed), range_ms=[min(elapsed), max(elapsed)],
                              p95_ms=latencies[math.ceil(.95*n)-1],
                              met=sum(t['met'] for t in rows), total=n,
                              correct=sum(t['equal'] for t in rows),
                              fallback=sum(t['source'] == 'rules_fallback' for t in rows),
                              sources=dict(Counter(t['source'] for t in rows)),
                              mae_ms=round(mean(abs(t['actual_ms']-t['predicted_ms']) for t in rows), 3))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--seed', type=int, default=94700)
    parser.add_argument('--url')
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--fixed', default='a')
    args = parser.parse_args()
    if args.rounds < 1 or (args.url and not args.token_file):
        parser.error('Supply positive rounds and a token file for external mode')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        pair = (nullcontext((Client(args.url, args.token_file.read_text(encoding='utf-8-sig').strip()), None, None))
                if args.url else local_pair(Path(tmp), False))
        with pair as (client, _, _):
            state = client.call('/api/status')
            nodes = [n for n in state['nodes'] if n['online'] and not n['draining'] and n['trusted']
                     and n.get('file_workloads') and 'log_analysis' in n['workload_kinds']]
            if len(nodes) != 2 or args.fixed not in {n['id'] for n in nodes}:
                raise ValueError('Expected two eligible nodes including --fixed')
            result = dict(system=platform.system(), python=platform.python_version(), cpu=platform.processor(),
                          environment='external' if args.url else 'loopback', ai=state['ai_scheduler']['enabled'],
                          nodes=[{k: n[k] for k in ('id', 'capacity', 'mode', 'bandwidth_mbps')} for n in nodes],
                          warmup=1, cases={})
            for case in CASES:
                trials = []
                for i in range(args.rounds+1):
                    seed = args.seed + i
                    tasks = list(inputs(case, seed))
                    digest = sha256(json.dumps(tasks, sort_keys=True).encode()).hexdigest()
                    start = (i-1) % len(MODES)
                    for policy in MODES[start:] + MODES[:start]:
                        row = trial(client, tasks, policy, args.fixed)
                        if i:
                            trials.append(dict(round=i, seed=seed, digest=digest, **row))
                    print(case, i, flush=True)
                result['cases'][case] = dict(trials=trials, summary=summarize(trials))
                args.output.write_text(json.dumps(result, indent=2)+'\n', encoding='utf8')


if __name__ == '__main__':
    main()
