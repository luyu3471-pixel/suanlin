"""Verify log summaries over HTTP with isolated workers or a dedicated pair."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import tempfile
import threading
import time

from suanlin.log_job import Client, submit
from suanlin.practical import analyze
from suanlin.server import create_server


def fixture(path, size):
    h = hashlib.sha256()
    with path.open('wb') as stream:
        for i in range(size * 1024):
            prefix = (f"service=s{i % 17} status={200 if i % 3 else 504} "
                      f"latency_ms={(i * 79) % 10007} 日志 {i} ").encode()
            line = prefix.ljust(1023, b'.') + b'\n'
            h.update(line)
            stream.write(line)
    return h.hexdigest()


def direct(path):
    return analyze({'files': [{'name': 'all.log', 'text': path.read_text(encoding='utf8')}]},
                   lambda *_: None)


def wait_for(check, timeout=15):
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            raise TimeoutError('Worker state timeout')
        time.sleep(.05)


@contextmanager
def local_pair(root, fault):
    os.environ['SUANLIN_AI_SCHEDULER'] = '0'
    server = create_server(port=0, directory=root)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{server.server_port}'
    client = Client(url, server.store.token)
    procs = []
    stop = root / 'stop'

    def start(node, crash=False):
        module = 'tools.fault_worker' if crash else 'suanlin.worker'
        cmd = [sys.executable, '-B', '-m', module, '--id', node, '--name', node,
               '--coordinator', url, '--token-file', str(root / 'access_token')]
        if not crash:
            cmd.extend(['--stop-file', str(stop)])
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        procs.append(proc)
        wait_for(lambda: any(n['id'] == node and n['online'] for n in client.call('/api/status')['nodes']))
        return proc

    try:
        if fault:
            broken = start('fault', True)
            yield client, broken, start
        else:
            start('a')
            start('b')
            yield client, None, start
    finally:
        stop.touch()
        for proc in procs:
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=5)
        server.shutdown()
        thread.join()
        server.server_close()
        server.store.db.close()


def fault_demo(folder, path):
    expected = direct(path)
    timeline = []
    with local_pair(folder, True) as (client, broken, start):
        begin = time.monotonic()

        def event(name):
            timeline.append([round(time.monotonic() - begin, 3), name])

        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(submit, client, path, window=1, timeout=75)
            if broken.wait(timeout=12) != 73:
                raise RuntimeError('Unexpected worker exit')
            event('worker exited on claim')
            wait_for(lambda: not client.call('/api/status')['nodes'][0]['online'])
            event('offline')
            start('survivor')
            result = future.result(timeout=60)
        if result['summary'] != expected or sum(r['attempts'] - 1 for r in result['shards']) != 1:
            raise ValueError('Recovery mismatch')
        events = list(reversed(client.call('/api/status')['events']))
        first = next(e for e in events if e['kind'] == 'dispatch')
        job_id = first['message'].split()[1]
        lease_events = [[round(e['at'] - first['at'], 3), e['kind']] for e in events
                        if job_id in e['message']]
        if [e[1] for e in lease_events if e[1] != 'task'] != ['dispatch','recovery','dispatch','complete']:
            raise ValueError(lease_events)
        event('recovered and matched')
        start('spare')
        client.call('/api/nodes/survivor', {'draining': True})
        paused = submit(client, path, timeout=45)
        if paused['summary'] != expected or any(r['node'] != 'spare' or r['attempts'] != 1
                                                for r in paused['shards']):
            raise ValueError('Drain mismatch')
        event('drained survivor, spare matched without retry')
        return dict(timeline_s=timeline, first_shard_from_dispatch_s=lease_events,
                    parts=len(result['shards']), retries=1, pause_retries=0, equal=True)


def measure(client, path, mode, fixed, reference):
    before = time.perf_counter()
    if mode == 'direct':
        summary, trace = direct(path), []
    else:
        result = submit(client, path, policy=mode, fixed=fixed if mode == 'fixed' else None,
                        timeout=1800)
        summary, trace = result['summary'], result['shards']
    elapsed = time.perf_counter() - before
    if reference != summary:
        raise ValueError(f'{mode}: unequal fields {[k for k in reference if reference[k] != summary[k]]}')
    return dict(mode=mode, seconds=round(elapsed, 6), equal=True, parts=len(trace),
                attempts=sum(r['attempts'] for r in trace),
                payload_bytes=sum(r['bytes'] * r['attempts'] for r in trace),
                nodes=dict(Counter(r['node'] for r in trace)),
                sources=dict(Counter(r['source'] for r in trace)),
                on_time=sum(r['on_time'] for r in trace),
                latency_ms=[r['latency_ms'] for r in trace])


def summarize(rows):
    summary = {}
    for mode in sorted({r['mode'] for r in rows}):
        trials = [r for r in rows if r['mode'] == mode]
        times = [r['seconds'] for r in trials]
        latencies = sorted(v for r in trials for v in r['latency_ms'])
        summary[mode] = dict(median_s=median(times), range_s=[min(times), max(times)],
                             shard_p95_ms=latencies[math.ceil(.95 * len(latencies))-1] if latencies else None)
    return summary


def bench(args, folder, client, report):
    state = client.call('/api/status')
    nodes = [n for n in state['nodes'] if n['online'] and not n['draining'] and n['trusted']
             and n.get('log_shards')]
    if len(nodes) != 2 or not any(n['id'] == args.fixed for n in nodes):
        raise ValueError('Require exactly two eligible workers including --fixed')
    report['nodes'] = [{k: n[k] for k in ('id', 'capacity', 'mode')} for n in nodes]
    modes = ['smart'] if args.check_only else ['direct', 'fixed', 'round_robin', 'smart']
    if args.ai:
        if not state['ai_scheduler']['enabled']:
            raise ValueError('AI scheduler disabled')
        modes.append('ai')
    for size in args.sizes:
        path = folder / 'corpus.log'
        digest = fixture(path, size)
        reference = direct(path)
        rows = []
        group = dict(mib=size, sha256=digest, records=reference['records'], trials=rows)
        report['sizes'].append(group)
        for i in ([1] if args.check_only else range(args.rounds + 1)):
            order = (i - 1) % len(modes)
            for mode in modes[order:] + modes[:order]:
                row = measure(client, path, mode, args.fixed, reference)
                print(size, i, mode, row['seconds'], flush=True)
                if i:
                    rows.append(dict(round=i, **row))
            group['summary'] = summarize(rows)
            args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sizes', type=int, nargs='+', choices=[1,10,100], default=[1])
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--fault', action='store_true')
    parser.add_argument('--check-only', action='store_true',
                        help='One smart run vs direct for correctness, no timing claims')
    parser.add_argument('--url', help='Dedicated two-node coordinator instead of isolated local processes')
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--fixed', default='a')
    parser.add_argument('--ai', action='store_true')
    args = parser.parse_args()
    if args.rounds < 1 or (args.url and not args.token_file) or (args.ai and not args.url):
        parser.error('Use positive rounds, --url with --token-file, and a configured server for --ai')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    report = dict(python=platform.python_version(), platform=platform.system(), cpu=platform.processor(),
                  cpu_count=os.cpu_count(), environment='external' if args.url else 'loopback',
                  warmup=0 if args.check_only else 1, check_only=args.check_only,
                  window=6, shard_kib=192, deadline_ms=120000, sizes=[])
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        if args.url:
            bench(args, folder, Client(args.url, args.token_file.read_text(encoding='utf-8-sig').strip()), report)
        else:
            with local_pair(folder / 'normal', False) as (client, _, _):
                bench(args, folder, client, report)
        if args.fault:
            path = folder / 'fault.log'
            fixture(path, 1)
            report['local_fault'] = fault_demo(folder / 'failure', path)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf8')


if __name__ == '__main__':
    main()
