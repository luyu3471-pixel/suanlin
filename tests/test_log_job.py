import copy
from io import BytesIO
from zipfile import ZipFile
from pathlib import Path
import tempfile
import unittest

from suanlin.business import run
from suanlin.log_job import Merge, parts, submit
from suanlin.practical import analyze
from suanlin.store import Store, InputError
from tools.p0_archive import compare, snapshot, verify_zip


class LogJobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'sample.log'
        self.job = 'a' * 32
        self.text = '\n'.join(
            f'服务=服务{i%15} status=503 错误 timeout latency_ms={i*i}' for i in range(57))
        self.path.write_bytes(('\n\n' + self.text + '\n\n末行').encode())

    def test_reversed_duplicate_ties_p95_and_global_lines(self):
        expected = analyze({'files': [{'name': 'sample.log', 'text': self.path.read_text(encoding='utf8')}]},
                           lambda *_: None)
        for size in (80, 900):
            blocks = list(parts(self.path, self.job, size))
            merge = Merge(self.job)
            for spec in reversed(blocks):
                result = run(spec)['summary']
                merge.add(spec['shard'], result)
                merge.add(spec['shard'], result)
            self.assertEqual(merge.finish(len(blocks)), expected)
            self.assertEqual(merge.examples[0]['line'], 3)

    def test_no_partial_success(self):
        spec = next(parts(self.path, self.job, 120))
        merge = Merge(self.job)
        summary = run(spec)['summary']
        merge.add(spec['shard'], summary)
        with self.assertRaises(ValueError):
            merge.finish(2)
        spec['input']['files'][0]['text'] += 'changed'
        with self.assertRaises(ValueError):
            run(spec)

    def test_bad_files(self):
        for raw in (b'', b'\n \n', b'a' * 257, b'\xff'):
            self.path.write_bytes(raw)
            with self.assertRaises(ValueError):
                list(parts(self.path, self.job, 256))

    def test_window_and_abort(self):
        calls = []

        class Fake:
            def call(self, path, data):
                calls.append(path)
                return {'id': str(len(calls))}

        with self.assertRaises(InterruptedError):
            submit(Fake(), self.path, window=2, limit=100, cancelled=lambda: len(calls) >= 2)
        self.assertEqual(calls, ['/api/tasks', '/api/tasks', '/api/tasks/1/cancel', '/api/tasks/2/cancel'])

    def test_idempotence_persists_and_requires_trust_and_capability(self):
        spec = next(parts(self.path, self.job))
        body = {'workload': spec}
        store = Store(self.path.parent)
        try:
            key = store.submit(body)['id']
            store.db.close()
            store = Store(self.path.parent)
            self.assertEqual(store.submit(body)['id'], key)
            with self.assertRaises(InputError):
                store.submit(dict(body, privacy='any'))
            spec['shard']['line'] += 1
            with self.assertRaises(InputError):
                store.submit(body)
            node = dict(workload_kinds=['log_analysis'], file_workloads=True)
            legacy = store.register(dict(node, id='old'), '127.0.0.1')
            remote = store.register(dict(node, id='new', log_shards=True), '192.168.1.2')
            self.assertIsNone(store.poll(legacy)['task'])
            self.assertIsNone(store.poll(remote)['task'])
            store.configure_worker('new', {'trusted': True})
            self.assertEqual(store.poll(remote)['task']['id'], key)
        finally:
            store.db.close()

    def test_archive_content_vs_encoding(self):
        altered = BytesIO()
        with ZipFile(altered, 'w') as archive:
            archive.writestr('redacted.txt', b'phone=13800000000')
        with self.assertRaisesRegex(ValueError, 'Unexpected redaction'):
            verify_zip(altered.getvalue())
        a = snapshot()
        b = copy.deepcopy(a)
        b['synthetic']['archive_sha256'] = '0' * 64
        self.assertFalse(compare(a, b)['synthetic']['bytes_equal'])
        for kind in ('zip', 'synthetic'):
            bad = copy.deepcopy(a)
            bad[kind]['content_sha256'] = '0' * 64
            with self.assertRaisesRegex(ValueError, 'content mismatch'):
                compare(a, bad)
