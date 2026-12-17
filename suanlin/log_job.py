"""Submit bounded, idempotent UTF-8 log shards to an existing coordinator."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import time
from urllib import request, error
import uuid

from .practical import MAX_INPUT_BYTES, log_summary, analyze


class Client:
    def __init__(self, url, token):
        self.url = url.rstrip('/')
        self.headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}
        self.opener = request.build_opener(request.ProxyHandler({}))

    def call(self, path, data=None):
        body = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        if body and len(body) > 1024 * 1024:
            raise ValueError('请求超过 1 MiB')
        req = request.Request(self.url + path, body, self.headers)
        try:
            with self.opener.open(req, timeout=10) as response:
                return json.load(response)
        except error.HTTPError as exc:
            raise RuntimeError(f'{path} HTTP {exc.code}: {exc.read(512).decode(errors="replace")}') from exc


def parts(path, job, limit=192 * 1024):
    """Read one bounded line ahead. Skip empty blocks but preserve line offsets."""
    if not 1 <= limit <= MAX_INPUT_BYTES or path.suffix.lower() not in ('.txt', '.log'):
        raise ValueError('需要 .txt 或 .log 文件及 1–262144 字节分片')
    with path.open('rb') as stream:
        index, line, start = 0, 1, 1
        block = bytearray()
        while True:
            raw = stream.readline(limit + 1)
            if len(raw) > limit:
                raise ValueError(f'第 {line} 行超过分片上限 {limit} 字节')
            if not raw or len(block) + len(raw) > limit:
                text = block.decode('utf-8-sig')
                if text.strip():
                    meta = dict(job=job, index=index, line=start,
                                sha256=hashlib.sha256(text.encode()).hexdigest())
                    yield {'kind': 'log_analysis', 'shard': meta,
                           'input': {'files': [{'name': 'part.log', 'text': text}]}}
                    index += 1
                if not raw:
                    break
                start = line
                block.clear()
            block.extend(raw)
            line += len(raw.decode('utf-8').splitlines())
        if not index:
            raise ValueError('文件里没有可以分析的日志记录')


class Merge:
    """Consume in input order so tied counters retain their first occurrence."""
    def __init__(self, job):
        self.job = job
        self.seen, self.buffer = {}, {}
        self.next = self.records = self.abnormal = 0
        self.counts, self.alerts, self.groups = Counter(), Counter(), Counter()
        self.latencies, self.examples = [], []

    def add(self, meta, summary):
        i = meta['index']
        if meta['job'] != self.job or summary['shard'] != meta:
            raise ValueError(f'分片 {i} 标识或摘要不匹配')
        if i in self.seen:
            if self.seen[i] != meta:
                raise ValueError(f'分片 {i} 冲突')
            return
        self.seen[i] = meta
        self.buffer[i] = summary
        while self.next in self.buffer:
            part = self.buffer.pop(self.next)
            self.records += part['records']
            self.abnormal += part['abnormal']
            self.counts.update(part['status_counts'])
            self.alerts.update(part['alerts'])
            self.groups.update(part['groups'])
            self.latencies.extend(part['latencies'])
            offset = part['shard']['line'] - 1
            for example in part['examples'][:20 - len(self.examples)]:
                self.examples.append(dict(example, line=offset + example['line']))
            self.next += 1

    def finish(self, total):
        if not total or self.next != total or self.buffer:
            raise ValueError(f'分片不完整，下一序号 {self.next}，预期 {total} 片')
        return log_summary(self.records, self.abnormal, self.counts, self.alerts,
                           self.groups, self.latencies, self.examples)


def submit(client, path, *, policy='smart', window=6, limit=192 * 1024, timeout=600,
           progress=None, cancelled=None, fixed=None):
    if not 1 <= window <= 32 or not 0 < timeout <= 86400:
        raise ValueError('窗口范围 1–32，超时范围 0–86400 秒（不含 0）')
    job = uuid.uuid4().hex
    source = parts(path, job, limit)
    merge = Merge(job)
    deadline = time.monotonic() + timeout
    pending, trace = {}, []
    total, eof = 0, False

    def check():
        if cancelled and cancelled():
            raise InterruptedError(f'{job} 已取消')
        if time.monotonic() >= deadline:
            raise TimeoutError(f'{job} 超时，待处理分片 {[m["index"] for m in pending.values()]}')

    try:
        while pending or not eof:
            check()
            while not eof and len(pending) + len(merge.buffer) < window:
                check()
                spec = next(source, None)
                if spec is None:
                    eof = True
                    break
                meta = spec['shard']
                data = dict(name=f'日志 {job} #{total}', workload=spec, policy=policy,
                            deadline_ms=120000, privacy='local_only', fixed_worker_id=fixed)
                try:
                    task = client.call('/api/tasks', data)
                except OSError:
                    # Safe even when only the response was lost.
                    task = client.call('/api/tasks', data)
                pending[task['id']] = meta
                total += 1
                if progress:
                    progress(job, len(trace), total)
            completed = False
            for key, meta in list(pending.items()):
                check()
                task = client.call('/api/tasks/' + key)
                if task['status'] in ('failed', 'cancelled'):
                    raise RuntimeError(f"{job} 分片 {meta['index']} 行 {meta['line']} ({key}) "
                                       f"{task['status']} {task.get('error')}")
                if task['status'] == 'completed':
                    merge.add(meta, task['result']['summary'])
                    decision = task.get('scheduler_decision') or {}
                    trace.append(dict(index=meta['index'], node=task['worker_id'],
                                      attempts=task['attempts'], latency_ms=task['latency_ms'],
                                      bytes=task['payload_bytes'], on_time=task['deadline_met'],
                                      source=decision.get('source', policy)))
                    del pending[key]
                    completed = True
                    if progress:
                        progress(job, len(trace), total)
            if pending and not completed:
                time.sleep(.04)
        return dict(job=job, summary=merge.finish(total), shards=trace)
    finally:
        source.close()
        for key in pending:
            try:
                client.call(f'/api/tasks/{key}/cancel', {})
            except (OSError, RuntimeError) as exc:
                print(f'取消失败 {key}: {exc}', file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path)
    parser.add_argument('--url', default='http://127.0.0.1:8765')
    parser.add_argument('--token-file', type=Path, default=Path('.local/access_token'))
    parser.add_argument('--policy', choices=['smart', 'round_robin', 'ai', 'shortest', 'adaptive'], default='smart')
    parser.add_argument('--window', type=int, default=6)
    parser.add_argument('--timeout', type=float, default=600)
    parser.add_argument('--kib', type=int, default=192)
    args = parser.parse_args()

    def show(job, done, sent):
        print(f'{job} 已完成 {done} / 已发送 {sent}', file=sys.stderr)

    try:
        if args.policy == 'adaptive' and args.file.stat().st_size <= 10 * 1024**2:
            if args.file.suffix.lower() not in ('.txt', '.log'):
                raise ValueError('仅支持 .txt 和 .log')
            source = {'files': [{'name': 'input.log', 'text': args.file.read_text(encoding='utf-8-sig')}]}
            report = dict(job=uuid.uuid4().hex, route='local_scan', shards=[],
                          summary=analyze(source, lambda *_: None))
        else:
            client = Client(args.url, args.token_file.read_text(encoding='utf-8-sig').strip())
            report = submit(client, args.file, policy=args.policy, window=args.window,
                            limit=args.kib * 1024, timeout=args.timeout, progress=show)
    except KeyboardInterrupt:
        sys.exit('已请求取消在途任务')
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
