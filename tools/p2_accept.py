"""Run the README example and a real worker interruption in disposable Compose projects."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import time
import uuid

from suanlin.log_job import Client
from suanlin.practical import analyze

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / 'examples/office.txt'


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def wait_for(read, timeout=55):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = read()
        if value:
            return value
        time.sleep(.25)
    raise TimeoutError(f'{read.__name__} did not succeed within {timeout}s')


@contextmanager
def cluster(fault=False):
    project = 'suanlin-test-' + uuid.uuid4().hex[:12]
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, SUANLIN_PORT=str(port))
    base = ['docker', 'compose', '-p', project, '-f', 'compose.yaml']
    if fault:
        base.extend(['-f', 'compose.fault.yaml'])

    def compose(*args, capture=False):
        return subprocess.run([*base, *args], cwd=ROOT, env=env, check=True,
                              stdout=subprocess.PIPE if capture else None,
                              timeout=300).stdout

    def inside(*args):
        return compose('exec', '-T', 'coordinator', *args, capture=True).decode().strip()

    print('Fault' if fault else 'Normal', project, flush=True)
    try:
        compose('up', '--build', '-d', '--wait', '--wait-timeout', '100')
        token = inside('cat', '/keys/access_token')
        client = Client(f'http://127.0.0.1:{port}', token)
        nodes = client.call('/api/status')['nodes']
        check(len(nodes) == 2 and all(n['online'] and not n['trusted'] for n in nodes),
              'Expected two untrusted remote workers')
        inside('python', '-m', 'tools.container_runtime', 'trust')
        yield compose, inside, client
    finally:
        # Only this invocation's UUID project owns these volumes and image tag.
        compose('down', '--volumes', '--rmi', 'all', '--timeout', '3')
        label = 'label=com.docker.compose.project=' + project
        for command in (['ps', '-a'], ['volume', 'ls'], ['network', 'ls']):
            left = subprocess.check_output(['docker', *command, '-q', '--filter', label], timeout=30)
            check(not left.strip(), f'Leaked {command} in {project}')


def exercise(compose, client, source, expected):
    def drain(value):
        client.call('/api/nodes/worker-b', {'draining': value})

    drain(True)
    task = client.call('/api/tasks', dict(name='office.txt · 日志分析', policy='smart',
                       privacy='local_only', deadline_ms=120000,
                       workload=dict(kind='log_analysis', input=source)))
    url = '/api/tasks/' + task['id']

    def assigned():
        t = client.call(url)
        return t['status'] == 'running' and t['worker_id'] == 'worker-a'

    def disconnected():
        return any(n['id'] == 'worker-a' and not n['online']
                   for n in client.call('/api/status')['nodes'])

    def completed():
        t = client.call(url)
        check(t['status'] not in ('failed', 'cancelled'), 'Task terminated without recovery')
        return t if t['status'] == 'completed' else None

    wait_for(assigned)
    print('Stopping worker-a during execution', flush=True)
    compose('stop', '--timeout', '2', 'worker-a')
    drain(False)
    wait_for(disconnected)
    result = wait_for(completed)
    trace = client.call(url + '/trace')['trace']
    check([(r['worker'], r['state']) for r in trace] ==
          [('worker-a', 'expired'), ('worker-b', 'completed')], 'Unexpected attempt history')
    check(result['attempts'] == 2 and result['result']['summary'] == expected,
          'Retry count or summary mismatch')
    return dict(task=task['id'], offline_observed=True, summary_equal=True,
                attempts=[{k: r[k] for k in ('attempt', 'worker', 'state', 'actual_ms')}
                          for r in trace])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=Path('tmp/compose.json'))
    args = parser.parse_args()
    source = {'files': [{'name': SAMPLE.name, 'text': SAMPLE.read_text(encoding='utf8')}]}
    expected = analyze(source, lambda *_: None)
    check((expected['records'], expected['abnormal']) == (8, 3), 'Unexpected fixture')
    with cluster() as (compose, inside, client):
        cli = json.loads(inside('python', '-m', 'suanlin.log_job', 'examples/office.txt',
                                '--token-file', '/keys/access_token', '--timeout', '45'))
        check(cli['summary'] == expected and len(cli['shards']) == 1, 'CLI mismatch')
        version = inside('python', '--version')
        task_id = client.call('/api/status')['tasks'][0]['id']
        # SQLite holds the shard. The CLI merges its raw counters and latency samples.
        original = client.call('/api/tasks/' + task_id)
        check(original['status'] == 'completed' and
              original['result']['summary']['shard']['job'] == cli['job'], 'Unexpected shard')
        compose('down', '--timeout', '3')
        compose('up', '-d', '--wait', '--wait-timeout', '100')
        saved = client.call('/api/tasks/' + task_id)
        check(saved['status'] == 'completed' and saved['result'] == original['result'],
              'Lost shard after recreating containers')
    with cluster(fault=True) as (compose, _, client):
        recovery = exercise(compose, client, source, expected)
    report = dict(topology='single-host Compose, 2 x 1 slot, rules', runtime=version,
                  sha256=hashlib.sha256(SAMPLE.read_bytes()).hexdigest(),
                  cli_equal=True, persisted=True, recovery=recovery,
                  summary=expected, cleanup_verified=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    print('PASS', args.output)


if __name__ == '__main__':
    main()
