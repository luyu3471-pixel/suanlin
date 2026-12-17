"""Run deterministic UI scenes against a temporary coordinator, without a model."""
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from unittest.mock import patch

from suanlin.server import create_server
from suanlin.inference import run_task


def fixture(store):
    base = time.time() - 55
    nodes = {}

    def task(name, worker, start, duration, outcome, policy='fixed', key=None):
        with patch('time.time', return_value=base+start):
            register()
            if not key:
                key = store.submit(dict(name=name, events=['设备运行正常'], deadline_ms=90000,
                                        policy=policy, fixed_worker_id=worker if policy == 'fixed' else None))['id']
            claim = store.poll(nodes[worker])['task']
            assert claim and key == claim['id']
        with patch('time.time', return_value=base+start+duration):
            if outcome == 'expired':
                store.recover(time.time())
            elif outcome != 'running':
                store.complete(dict(nodes[worker], task_id=key, lease=claim['lease'],
                                    result=run_task(claim['payload']) if outcome == 'ok' else None,
                                    error='测试场景：执行中断' if outcome == 'error' else None))
        return key

    def register():
        for node in ('edge-a', 'edge-b', 'edge-c'):
            if node not in nodes:
                nodes[node] = store.register(dict(id=node, name='节点 '+node[-1].upper(), capacity=2), '127.0.0.1')
            store.workers[node]['last_seen'] = time.time()

    key = task('巡检记录 · 恢复演示', 'edge-a', 0, 25, 'expired', 'ai')
    store.configure_worker('edge-a', {'draining': True})
    task('', 'edge-b', 26, 9, 'ok', 'ai', key)
    store.configure_worker('edge-a', {'draining': False})
    failed = None
    for i in range(3):
        failed = task('设备记录 · 重试耗尽', 'edge-c', 28+i*6, 5, 'error', key=failed)
    task('夜间巡检汇总', 'edge-a', 30, 11, 'ok')
    task('消防通道检查', 'edge-b', 37, 8, 'ok')
    for node, start in [('edge-a', 42), ('edge-b', 46), ('edge-a', 48), ('edge-c', 49)]:
        task('巡检批次 '+str(start), node, start, 0, 'running')
    for i in range(2):
        store.submit(dict(events=['异常待确认'], name='待分配批次 '+str(i+1),
                          fixed_worker_id='edge-a', policy='fixed', deadline_ms=90000))


def main():
    os.environ['SUANLIN_AI_SCHEDULER'] = '0'
    with tempfile.TemporaryDirectory() as directory:
        server = create_server(port=0, directory=directory)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            target = Path('reports/p1/screens')
            target.mkdir(parents=True, exist_ok=True)
            for scene in ('empty', 'live'):
                if scene == 'live':
                    fixture(server.store)
                subprocess.run(['node', 'tools/p1_browser.cjs', str(server.server_port), scene, str(target)],
                               check=True, timeout=60)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            server.store.db.close()


if __name__ == '__main__':
    main()
