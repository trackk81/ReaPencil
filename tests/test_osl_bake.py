"""Host-independent checks for cache boundaries and Maya deferred delivery."""
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import osl_bake as bake
from reatoon import osl_interactive as interactive


class BakeTests(unittest.TestCase):
    def setUp(self):
        self.baker = bake.Baker()
        self.callbacks = Queue()
        self.notified = []
        self.source = SimpleNamespace(code='demo', path='', inputs={'x': 'float'},
                                      output='A', output_type='color')

    def job(self, value=1, **kwargs):
        return bake.prepare('mayapy', 'arnold', 'project', self.source, {'x':value}, 64, 64, **kwargs)

    def request(self, job, name='a'):
        return self.baker.request(job, name, lambda *args: self.callbacks.put(args),
                                  lambda *args: self.notified.append(args))

    def tick(self):
        func, *args = self.callbacks.get(timeout=3)
        func(*args)

    def test_snapshot_and_keys(self):
        tex = np.ones((4, 6, 3), dtype=np.float32)
        first = self.job(tex)
        self.assertEqual(first.digest, self.job(tex.copy()).digest)
        tex[:] = 0
        np.testing.assert_array_equal(first.arrays['input0.npy'], 1)
        self.assertNotEqual(first.digest, self.job(tex).digest)
        mesh = {'points': tex}
        before = self.job(mesh=mesh, eye=[1,2,3]).digest
        self.assertNotEqual(before, self.job(mesh=mesh, eye=[1,2,4]).digest)
        self.source.output = 'B'
        self.assertNotEqual(before, self.job(mesh=mesh, eye=[1,2,3]).digest)
        with self.assertRaises(ValueError):
            self.job(float('nan'))

    def test_drag_layout_reuse(self):
        self.assertEqual(self.job(1).layout, self.job(.2).layout)
        self.assertNotEqual(self.job('oak').layout, self.job('ash').layout)
        def utility(x):
            return {'utility': 'curvature', 'params': {'radius': x}}
        self.assertEqual(self.job(utility(.1)).layout, self.job(utility(.7)).layout)
        self.assertNotEqual(self.job(utility(.1)).digest, self.job(utility(.7)).digest)
        mesh = {'points': np.ones((3,3), np.float32)}
        a = self.job(mesh=mesh)
        mesh['points'][0,1] = .4
        self.assertNotEqual(a.layout, self.job(mesh=mesh).layout)
        self.assertNotEqual(self.job(programs=[(self.source, {'x': 1})]).layout,
                            self.job(programs=[(self.source, {'x': 2})]).layout)

    def test_replace_pending_drag_and_refine_on_release(self):
        drafts = interactive.Drafts(1)
        stub = SimpleNamespace(busy=False, slot=None, inbox=Queue(), close=lambda: None)
        def request(value, moving=True):
            job = bake.prepare('mayapy', 'arnold', 'project', self.source, {'x': value}, 1024, 1024)
            return drafts.request(job, 'slot', None, lambda *x: self.notified.append(x), moving)
        def finish(value, expected, result):
            job, side, _, done = stub.inbox.get_nowait()
            self.assertEqual((job.data['params']['x'], side), (value, expected))
            done(result)
        with patch.object(interactive, '_Channel', return_value=stub):
            for i in range(1, 36):
                request(i)
            self.assertEqual(len(drafts.waiting), 1)
            finish(1, 96, 'start')
            self.assertEqual(request(35), ('start', False))
            finish(35, 96, 'last')
            self.assertEqual(request(35, False), ('last', False))
            finish(35, 256, 'sharper')
            self.assertEqual(request(35, False), ('sharper', True))
            self.assertEqual(request(36), ('sharper', False))
            drafts.clear()
            finish(36, 96, 'old scene')
            self.assertEqual(len(drafts.cache), 0)
            self.assertEqual(len(self.notified), 3)

    def test_cancel_queued_full_bake(self):
        with patch.object(bake, 'run', return_value=np.zeros((1,1,3),np.float32)) as run:
            self.request(self.job(), 'first')
            self.request(self.job(2), 'edited')
            self.baker.cancel('edited')
            self.tick()
            self.assertFalse(self.baker.waiting)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(self.notified, [({'first'}, None)])

    def test_external_shader_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'pattern.oso'
            self.source.code = ''
            self.source.path = str(path)
            path.write_bytes(b'first')
            before = self.job()
            path.write_bytes(b'second')
            self.assertNotEqual(before.digest, self.job().digest)

    def test_async_dedup_and_stale_parameter_change(self):
        pixels = np.ones((64,64,3), dtype=np.float32)
        with patch.object(bake, 'run', return_value=pixels) as run:
            self.request(self.job())
            self.request(self.job(), 'b')
            self.request(self.job(2))
            self.request(self.job(3))
            self.tick()
            self.tick()
            self.assertIs(self.request(self.job(3)), pixels)
            self.assertEqual(self.notified, [({'b'}, None), ({'a'}, None)])
            self.assertEqual(run.call_count, 2)

    def test_new_scene_cannot_receive_old_worker_result(self):
        pixels = np.ones((64,64,3), dtype=np.float32)
        with patch.object(bake, 'run', return_value=pixels) as run:
            self.request(self.job())
            self.baker.clear()
            self.request(self.job())
            self.tick()
            self.assertFalse(self.notified)
            self.tick()
            self.assertEqual(run.call_count, 2)
            self.assertEqual(self.notified, [({'a'}, None)])

    def test_keep_previous_result_during_edit(self):
        a = np.ones((64,64,3), dtype=np.float32)
        b = a * 2
        with patch.object(bake, 'run', side_effect=[a,b]):
            self.assertIsNone(self.request(self.job()))
            self.tick()
            self.assertIs(self.request(self.job()), a)
            self.assertIs(self.request(self.job(2)), a)
            self.assertIs(self.request(self.job(2)), a)
            self.tick()
            self.assertIs(self.request(self.job(2)), b)

    def test_file_parameter_freshness(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'grain.exr'
            path.write_bytes(b'map')
            old = self.job(str(path))
            path.write_bytes(b'new map')
            self.assertNotEqual(old.digest, self.job(str(path)).digest)

    def test_output_bundle_and_memory_accounting(self):
        maps = bake.OutputMaps()
        image = np.ones((64, 64, 3), np.float32)
        maps.add({'output': 'toggle'}, image)
        image[1] = .125
        maps.add({'output': 'scalar'}, image)
        maps.add({'output': 'N', 'tangent': True}, image)
        np.testing.assert_array_equal(maps.rgb('scalar'), image)
        self.assertEqual(maps.rgb('toggle').shape, (1, 1, 3))
        self.assertIsNone(maps.rgb('N'))
        np.testing.assert_array_equal(maps.rgb('N', (1., 1., 1.)), image)
        self.baker.cache['test'] = maps
        self.assertEqual(self.baker.cache.bytes_used, 4 + 2 * 64 * 64 * 4)
        self.assertNotEqual(self.job().digest, self.job(bundle=[{'output': 'extra'}]).digest)
        with self.assertRaises(ValueError):
            self.job(bundle=[{'output': 'extra'}] * 8)

    def test_parallel_delivery_and_deduplication(self):
        self.baker = bake.Baker(workers=2)
        with patch.object(bake, 'run', return_value=np.ones((64, 64, 3), np.float32)) as run:
            self.request(self.job(), 'shader1')
            self.request(self.job(), 'shader2')
            self.request(self.job(2), 'shader3')
            self.request(self.job(3), 'shader4')
            self.assertEqual(len(self.baker.running), 2)
            self.assertEqual(len(self.baker.waiting), 1)
            for _ in range(3):
                self.tick()
            self.assertEqual(run.call_count, 3)
            self.assertCountEqual(self.notified, [({'shader1', 'shader2'}, None),
                                                  ({'shader3'}, None), ({'shader4'}, None)])
            self.assertFalse(self.baker.running)
            self.assertFalse(self.baker.waiting)

    def test_error_caching_and_retry(self):
        with patch.object(bake, 'run', side_effect=RuntimeError('compile failed')) as run:
            self.request(self.job())
            self.tick()
            self.request(self.job())
            self.assertEqual(self.notified, [({'a'}, 'compile failed')])
            self.baker.clear()
            self.request(self.job())
            self.tick()
            self.assertEqual(run.call_count, 2)


if __name__ == '__main__':
    unittest.main()
