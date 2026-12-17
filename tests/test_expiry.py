import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from suanlin.inference import run_task
from suanlin.store import Store, MAX_ATTEMPTS, InputError


class ExpiryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.s = Store(folder.name)
        self.addCleanup(lambda: self.s.db.close())
        self.w = self.s.register({'id': 'a'}, '127.0.0.1')
        self.key = self.s.submit({'events': ['text']})['id']
        self.task = self.s.tasks[self.key]
        self.claim()

    def claim(self):
        claim = self.s.poll(self.w)['task']
        self.end = self.task['lease_until']
        self.reply = dict(self.w, task_id=self.key, lease=claim['lease'], result=run_task(claim['payload']))

    def test_just_in_time_and_duplicate(self):
        with patch('suanlin.store.time.time', return_value=self.end - 0.001):
            self.assertTrue(self.s.complete(self.reply)['accepted'])
            self.assertFalse(self.s.complete(self.reply)['accepted'])
        self.assertEqual(self.s.workers['a']['completed'], 1)

    def test_expiry_inclusive_with_or_without_snapshot(self):
        for snapshot in (False, True):
            with patch('suanlin.store.time.time', return_value=self.end):
                if snapshot:
                    self.s.snapshot()
                self.assertFalse(self.s.complete(self.reply)['accepted'])
                self.assertEqual(self.task['status'], 'queued')
                self.assertEqual(self.s.workers['a']['active_tasks'], {})
                self.claim()

    def test_late_heartbeat_and_old_completion(self):
        old = self.reply
        with patch('suanlin.store.time.time', return_value=self.end + 1):
            self.s.heartbeat(dict(self.w, active_task=self.key, lease=old['lease']))
            self.assertEqual(self.task['status'], 'queued')
            self.claim()
            self.assertFalse(self.s.complete(old)['accepted'])
            self.assertTrue(self.s.complete(self.reply)['accepted'])

    def test_repeated_expiry_exhausts_budget(self):
        for i in range(MAX_ATTEMPTS):
            with patch('suanlin.store.time.time', return_value=self.end):
                self.assertFalse(self.s.complete(self.reply)['accepted'])
                if i + 1 < MAX_ATTEMPTS:
                    self.claim()
        self.assertEqual(self.task['status'], 'failed')
        self.assertFalse(self.s.workers['a']['active_tasks'])

    def test_one_heartbeat_only_renews_live_slots(self):
        self.s.workers['a']['capacity'] = 2
        other = self.s.submit({'events': ['other']})['id']
        claim = self.s.poll(self.w)['task']
        second = self.s.tasks[other]
        second['lease_until'] = self.end + 1
        with patch('suanlin.store.time.time', return_value=self.end):
            self.s.heartbeat(dict(self.w, active_tasks=[
                dict(id=self.key, lease=self.reply['lease']), dict(id=other, lease=claim['lease'])]))
        self.assertEqual(self.task['status'], 'queued')
        self.assertGreater(second['lease_until'], self.end + 1)
        self.assertEqual(set(self.s.workers['a']['active_tasks']), {other})

    def test_last_attempt_restart(self):
        self.task['attempts'] = MAX_ATTEMPTS
        self.s.save('tasks', self.task)
        self.s.db.close()
        self.s = Store(self.s.directory)
        self.assertEqual(self.s.task(self.key)['status'], 'failed')
        with self.assertRaises(InputError):
            self.s.complete(self.reply)

    def test_cancel_racing_result(self):
        barrier = threading.Barrier(2, timeout=5)

        def race(fn, arg):
            barrier.wait()
            return fn(arg)

        with ThreadPoolExecutor(2) as pool:
            result = pool.submit(race, self.s.complete, self.reply)
            pool.submit(race, self.s.cancel, self.key).result()
        expected = 'completed' if result.result()['accepted'] else 'cancelled'
        self.assertEqual(self.task['status'], expected)
        self.assertFalse(self.s.workers['a']['active_tasks'])
        self.assertFalse(self.s.complete(self.reply)['accepted'])
