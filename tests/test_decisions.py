import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from suanlin.ai_scheduler import AIScheduler
from suanlin.costs import workload_cost
from suanlin.inference import run_task
from suanlin.log_job import Client
from suanlin.planning import compare_batch
from suanlin.scheduler import choose
from suanlin.server import create_server
from suanlin.store import Store


class DecisionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.addCleanup(lambda: self.store.db.close())
        self.a = self.store.register({'id': 'a'}, '127.0.0.1')
        self.b = self.store.register({'id': 'b'}, '192.168.1.2')
        self.store.configure_worker('b', {'trusted': True})

    def task(self, **opts):
        return self.store.submit({'policy': 'adaptive', 'events': ['private-example'],
                                  'deadline_ms': 90000, **opts})['id']

    def test_retry_is_durable_and_safe(self):
        key = self.task(policy='ai')
        self.store.poll(self.a)
        self.store.tasks[key]['lease_until'] = 0
        self.store.configure_worker('a', {'draining': True})
        claim = self.store.poll(self.b)['task']
        self.store.complete(dict(self.b, task_id=key, lease=claim['lease'], result=run_task(claim['payload'])))
        self.store.db.close()
        self.store = Store(self.store.directory)
        trace = self.store.task(key)['trace']
        self.assertEqual([row['state'] for row in trace], ['expired', 'completed'])
        self.assertEqual(trace[0]['reason'], 'model_disabled')
        self.assertEqual(trace[1]['candidates'][0]['excluded'], 'paused')
        self.assertIn('actual_compute_ms', trace[1])
        for private in [self.a['session'], self.b['session'], claim['lease'], 'private-example']:
            self.assertNotIn(private, json.dumps(trace))
        self.assertEqual(self.store.snapshot()['activity']['issues'][0]['id'], key)

    def test_short_task_does_not_invoke_model(self):
        self.store.ai = AIScheduler(self.store)
        key = self.task()
        with patch('suanlin.ai_scheduler.plan') as model:
            self.store.ai.cycle()
            model.assert_not_called()
        self.assertEqual(self.store.poll(self.a)['task']['id'], key)
        self.assertEqual(self.store.task(key)['trace'][0]['source'], 'adaptive')

    def test_trust_and_pause(self):
        self.store.configure_worker('a', {'draining': True})
        self.store.configure_worker('b', {'trusted': False})
        key = self.task()
        self.assertIsNone(self.store.poll(self.b)['task'])
        info = self.store.task(key)['dispatch']
        self.assertEqual(info['eligible'], 0)
        self.assertEqual([r['excluded'] for r in info['candidates']], ['paused', 'untrusted'])

    def test_queue_and_heterogeneous_heavy_job(self):
        self.store.workers['a']['hash_ms_per_unit'] = 300
        self.store.workers['b']['hash_ms_per_unit'] = 30
        key = self.task(compute_loops=1500000)
        task = self.store.tasks[key]
        now = time.time()
        nodes = self.store.candidates(now)
        self.assertEqual(choose(task, nodes, now, 'adaptive')['id'], 'b')
        nodes[1]['_reserved'] = 1
        self.assertEqual(choose(task, nodes, now, 'shortest')['id'], 'a')
        nodes[1]['_slots'] = [now+50]
        self.assertEqual(choose(task, nodes, now, 'adaptive')['id'], 'a')

    def heavy(self):
        self.store.ai = AIScheduler(self.store)
        for node in self.store.workers.values():
            node['hash_ms_per_unit'] = 120
        return self.task(compute_loops=2000000)

    def test_timeout_fallback(self):
        key = self.heavy()
        with patch('suanlin.ai_scheduler.plan', side_effect=TimeoutError()):
            self.store.ai.cycle()
        d = self.store.task(key)['scheduler_decision']
        self.assertEqual((d['source'], d['reason']), ('rules_fallback', 'TimeoutError'))

    def test_ineligible_after_inference(self):
        key = self.heavy()

        def pause(*args, **kwargs):
            self.store.configure_worker('b', {'draining': True})
            return {key: 'b'}

        with patch('suanlin.ai_scheduler.plan', side_effect=pause):
            self.store.ai.cycle()
        d = self.store.task(key)['scheduler_decision']
        self.assertEqual((d['reason'], d['worker_id']), ('snapshot_changed', 'a'))

    def test_cost_of_inference_and_deadline_ranking(self):
        for n in self.store.workers.values():
            n['workload_kinds'] = ['document_search', 'log_analysis']
        self.store.workers['a']['business_ms_per_unit'] = dict(document_search=.1, log_analysis=.1)
        self.store.workers['b']['business_ms_per_unit'] = dict(document_search=.2, log_analysis=1)
        keys = [self.task(workload=dict(kind=k, units=u)) for k, u in
                [('document_search', 10000), ('log_analysis', 100000)]]
        tasks = [self.store.tasks[k] for k in keys]
        now = time.time()
        nodes = self.store.candidates(now)
        proposal = {keys[0]: 'b', keys[1]: 'a'}
        self.assertIsNone(compare_batch(tasks, nodes, now, proposal, 50)[1])
        self.assertEqual(compare_batch(tasks, nodes, now, proposal, 1500)[1], 'insufficient_gain')
        self.assertEqual(compare_batch(tasks, nodes, now, {}, 0)[1], 'invalid_proposal')
        for deadline in (now+.1, now+100):
            task = dict(tasks[0], deadline_at=deadline)
            self.assertEqual(choose(task, nodes, now, 'smart')['id'], 'a')

    def test_http_contract(self):
        with tempfile.TemporaryDirectory() as folder:
            server = create_server(port=0, directory=folder)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = Client(f'http://127.0.0.1:{server.server_port}', server.store.token)
                task = client.call('/api/tasks', dict(events=['private-example'], policy='shortest'))
                path = '/api/tasks/' + task['id']
                self.assertIn('payload', client.call(path))
                view = client.call(path + '/trace')
                self.assertEqual(view['id'], task['id'])
                self.assertEqual(view['trace'], [])
                self.assertNotIn('private-example', json.dumps(view))
                self.assertIn('activity', client.call('/api/status'))
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
                server.store.db.close()

    def test_short_log_calibration_does_not_scale_to_large_file(self):
        def cost(size):
            return workload_cost(dict(payload_bytes=size, payload=dict(
                workload={'kind': 'log_analysis', 'input': {}})))

        self.assertNotEqual(cost(1024)[0], cost(120*1024)[0])
        self.assertEqual(cost(16384)[0], cost(1024)[0])
        self.assertEqual(cost(16385)[0], cost(120*1024)[0])
