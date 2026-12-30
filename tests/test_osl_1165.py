"""ReaPencil 1.1.65 OSL regressions. The renderer checks use the installed SDK."""
from collections import OrderedDict
from pathlib import Path
import math
import queue
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from reatoon import osl_jit as jit, osl_runtime as rt, osl_scene_extract as scene
from reatoon import osl_vm as vm, osl_sources as sources

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / 'plug-ins/2025/ReaPencilOsl.exe'
MATH = """shader MathTest(float a=.5, output color result=0) {
    result=color(erf(a), erfc(a), log10(abs(a)+1.0)); }"""
UV = """shader RuntimeUV(float weight=.5, output color c=0, output float mask=0) {
    c = color(u,v,weight); mask = 1.0-v; }"""
SIMPLE = """shader First(float a=.5, output color result=0){ result=color(a,a*a,1.0-a); }"""


def compile_layer(src, *params):
    return rt.Layer(vm.compile_osl_code_to_oso(src)[0], params)


@unittest.skipUnless(vm.find_oslc(), 'Arnold oslc required')
class TestSource(unittest.TestCase):
    def test_signed_math_and_scalar_cast(self):
        prog = vm.compile_osl_source(MATH)
        self.assertFalse(prog.warnings)
        for a in (-3., -.5, 0., .3, .5, 4.):
            value = vm.eval_program_cpu(prog, {'a': a})['result']
            for got, want in zip(value, (math.erf(a), math.erfc(a), math.log10(abs(a)+1))):
                self.assertAlmostEqual(got, want, delta=3e-6)
        ints = vm.compile_osl_source('shader Cast(float a=-2.9, output int q=0){q=(int)a;}')
        self.assertEqual(vm.eval_program_cpu(ints)['q'][0], -2)

    def test_nested_include_cache(self):
        with tempfile.TemporaryDirectory(prefix='rp include ') as td:
            root = Path(td)
            header = root / 'nested.h'
            src = '#include "outer.h"\nshader Incl(output float q=0){q=rp_f();}'
            (root / 'outer.h').write_text('#include "nested.h"\n')
            results = []
            for v in ('0.125', '0.750', '0.125'):
                header.write_text('float rp_f(){return ' + v + ';}\n')
                oso, key = vm.compile_osl_code_to_oso(src, [td])
                results.append(key)
                self.assertEqual(vm.eval_program_cpu(vm.compile_oso_to_vm(oso))['q'][0], float(v))
            self.assertNotEqual(results[0], results[1])
            self.assertEqual(results[0], results[2])

    def test_unknown_context_does_not_sample_dummy_object(self):
        for src in ('shader S(output color c=0){c=color(P);}',
                    'shader S(output color c=0){c=color(N);}',
                    'shader S(output color c=0){c=color(time);}',
                    'shader S(output color c=0){c=color(raytype("camera"));}',
                    'shader S(output closure color c=0){c=diffuse(N);}',
                    'shader S(output color c=0){int k=getattribute("path:ray_depth",c);}',):
            with self.subTest(src=src):
                layer = compile_layer(src)
                with self.assertRaises(rt.SceneRequired):
                    rt.make_request([layer], [('c', 'color')])

    def test_graph_identity_and_limits(self):
        a = compile_layer(UV, ('weight', 'float', .25))
        b = rt.Layer(a.bytecode, (('weight', 'float', .75),))
        def key(layers=(a,), outputs=(('c', 'color'),), resolution=16, **kw):
            return rt.make_request(layers, outputs, resolution=resolution, **kw).key
        keys = {key(), key((b,)), key(resolution=32), key(outputs=(('c', 'vector'),)),
                key(outputs=(('mask', 'float'),)), key(dependencies=(('asset', 123),)),
                key(searchpath='extra')}
        self.assertEqual(len(keys), 7)
        with self.assertRaises(ValueError):
            key((rt.Layer(a.bytecode, (('weight', 'link', (0, 'mask')),)),))
        with self.assertRaises(rt.SceneRequired):
            key(outputs=(('c', 'color'),)*5, resolution=2048)

    @unittest.skipUnless(WORKER.is_file(), 'built OSL worker required')
    def test_real_arnold_rgb_float_grid_and_osl_link(self):
        a = compile_layer(UV, ('weight', 'float', .25))
        req = rt.make_request([a], [('c','color'), ('mask','float')], resolution=16)
        p = rt.evaluate(req)
        self.assertEqual(p.shape, (2, 16, 16, 3))
        for x, y in [(0,0), (7,11), (15,15)]:
            for actual, expected in zip(p[0,y,x], ((x+.5)/16, (y+.5)/16, .25)):
                self.assertAlmostEqual(actual, expected, places=5)
            self.assertAlmostEqual(p[1,y,x,0], 1-(y+.5)/16, places=5)
        b = compile_layer('shader Mix(color tint=0,output color f=0){f=tint*.5;}',
                          ('tint', 'link', (0, 'c')))
        connected = rt.evaluate(rt.make_request([a,b], [('f','color')], resolution=16))
        self.assertAlmostEqual(connected[0,7,11,2], .125, places=5)
        self.assertAlmostEqual(connected[0,7,11,0], 11.5/32, places=5)

    @unittest.skipUnless(WORKER.is_file(), 'built OSL worker required')
    def test_timeout_and_bad_bytes_never_cached(self):
        req = rt.make_request([compile_layer(SIMPLE)], [('result', 'color')])
        with mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('worker', 45)):
            with self.assertRaises(subprocess.TimeoutExpired):
                rt.request_pixels(req)
        def broken(*a, **kw):
            (Path(kw['cwd'])/'result.bin').write_bytes(b'broken')
            return subprocess.CompletedProcess([], 0, b'', b'')
        with mock.patch.object(subprocess, 'run', side_effect=broken):
            with self.assertRaises(RuntimeError):
                rt.request_pixels(req)
        self.assertNotIn(req.key, rt._cache)

    def test_opacity_matches_the_fast_shadow_probe_contract(self):
        import numpy as np
        req = rt.make_request([compile_layer(UV)], [('c','color'), ('mask','float')], resolution=8)
        pixels = np.zeros((2,8,8,3), dtype='float32')
        pixels[1, :, 4:] = 1
        upload = mock.Mock(return_value=7)
        prog = rt.make_opacity(req, pixels, upload, 'node', 'mask')
        probes = scene._extract_osl_stage_params('node', prog, {})[1]
        self.assertEqual((probes[0]['samples'], probes[0]['type'], probes[0]['flags']), (7,2,0))
        self.assertEqual((prog.instrs[0][0] >> 16) & 255, 0)
        self.assertEqual(vm.eval_program_cpu(prog, {'Mask': (.2, .5, .8)})['mask'], (.2, .5, .8))
        self.assertEqual(upload.call_args.args[0][2,6,0], 1.)
        self.assertEqual(upload.call_args.args[0][2,1,0], 0.)
        with self.assertRaises(rt.SceneRequired):
            rt.make_opacity(req, pixels, upload, 'node', 'unknown')

    def test_mask_slot_is_local_to_probe_and_rebound_each_time(self):
        import numpy as np
        layer = compile_layer('shader M(float p=.5,float q=.3,float t=.2,output color mask=0)'
                              '{mask=color(p+q*u+t*v);}',
                              ('p','float',.5), ('q','float',.3), ('t','float',.2))
        req = rt.make_request([layer], [('mask','color')], resolution=8)
        pixels = np.ones((1,8,8,3), dtype='float32')
        upload = mock.Mock(side_effect=[7,13,7,-1])
        for new_slot in (7,13,7):
            prog = rt.make_opacity(req,pixels,upload,'node','mask')
            pr = prog.runtime_probes[0]
            self.assertEqual(pr['target_param_slot'], prog.params[0].slot)
            self.assertEqual(pr['samples'], new_slot)
            self.assertEqual(len(prog.params),1)
        with self.assertRaises(rt.SceneRequired):
            rt.make_opacity(req,pixels,upload,'node','mask')

    def test_noise_routing_distinguishes_custom_sources_and_inline_brush_headers(self):
        fake = mock.Mock()
        root = ROOT / 'scripts/reatoon/brush_studio/src'
        for path in root.glob('*.osl'):
            src = path.read_text('utf-8-sig')
            inline = src.replace('#include "BrushMarks.h"', (root/'BrushMarks.h').read_text('utf-8-sig'))
            for value in (src, inline):
                prog = vm.compile_osl_source(value)
                fake.cmds.getAttr.return_value = value
                self.assertFalse(prog.warnings, path.name)
                self.assertFalse(sources._arnold_noise(prog,'brush',fake))
        src = 'shader BrushStudio(output color result=0){result=color(noise("perlin",P));}'
        fake.cmds.getAttr.return_value = src
        self.assertTrue(sources._arnold_noise(vm.compile_osl_source(src),'newNoise',fake))
        with self.assertRaises(rt.SceneRequired):
            rt.make_request([compile_layer(src)], [('result','color')])
        uv = src.replace(',P)',',u,v)')
        fake.cmds.getAttr.return_value = uv
        self.assertTrue(sources._arnold_noise(vm.compile_osl_source(uv),'uv',fake))
        self.assertEqual(rt.make_request([compile_layer(uv)],[('result','color')]).width,512)

    def test_exact_uv_noise_does_not_enqueue_a_worker(self):
        fake = mock.Mock()
        fake.cmds.about.return_value = False
        src = 'shader LiveOSL(output float f=0){ f=noise("uperlin",point(2*u-3,4*v,.5)); }'
        fake.cmds.getAttr.return_value = src
        oso = vm.compile_osl_code_to_oso(src)[0]
        node = 'uvNativeTest'
        with mock.patch.object(sources, '_read', return_value=(oso, 'uv-exact', ())), \
             mock.patch.object(sources, '_request', side_effect=AssertionError('unnecessary worker')):
            try:
                program = sources.resolve(node, fake)
                self.assertTrue(sources._native_noise(program))
                self.assertEqual(sources.status()[node][0], 'GPU')
            finally:
                vm._PROGRAM_MEM_CACHE.pop('uv-exact', None)
                sources._status.pop(node, None)

    def test_global_time_is_never_loaded_from_a_zero_filled_gpu_slot(self):
        time_prog = vm.compile_osl_source('shader TT(output float f=0){f=time;}')
        self.assertTrue(any('time' in msg for msg in time_prog.warnings))

    def test_oso_disk_code_and_nested_missing_include(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td)/'shader.oso'
            f.write_text(compile_layer(SIMPLE).bytecode,encoding='utf-8')
            fake = mock.Mock()
            fake.cmds.attributeQuery.side_effect=lambda name, **_:name=='filename'
            fake.cmds.getAttr.return_value=str(f.with_suffix(''))
            fake.cmds.file.return_value=''
            text, key, files = sources._read('node',fake,[],False)
            self.assertEqual(files, [f.resolve()])
            self.assertEqual(vm.eval_program_cpu(vm.compile_oso_to_vm(text,key))['result'], (.5,.25,.5))
            (Path(td)/'outer.h').write_text('#include "missing.h"\n')
            watch = dict(vm.include_files('#include "outer.h"', [td], include_missing=True))
            self.assertIn(Path(td)/'missing.h',watch)
            self.assertIsNone(watch[Path(td)/'missing.h'])

    @unittest.skipUnless(jit.find_dxc(), 'DXC required')
    def test_actual_dxc_with_included_headers(self):
        p = vm.compile_osl_source(MATH)
        _, ordered, key = jit.compute_jit_program_map([{'stages':[{'prog':p}]}])
        with tempfile.TemporaryDirectory() as td, mock.patch.object(jit, '_jit_cache_dir', return_value=Path(td)), \
                mock.patch.object(jit, '_COMPILED_DXIL_MEM_CACHE', {}):
            data = jit.compile_specialized_dxil(ordered, key)
            self.assertEqual(data[:4], b'DXBC')
            self.assertGreater(len(data), 1024)

    def test_gi_follows_bus_after_multiply(self):
        a = vm.compile_osl_source(SIMPLE)
        b = vm.compile_osl_source('shader Mult(color t=0,output color rgb=0){rgb=t*.5;}')
        def stage(prog, outputs, bus=()):
            return dict(mode=0, prog=prog, out_regs=outputs, probes=[], bus_inputs=bus,
                        param_vals=[p.default_rgb for p in prog.params])
        reg0 = a.output_regs['result'][0]
        reg1 = b.output_regs['rgb'][0]
        stages = [stage(a, (255,255,255,255,255,reg0,255,2)),
                  stage(b, (255,255,255,255,reg1,255,255,0), [(0,2)])]
        self.assertEqual(scene.evaluate_pbr_channels({'stages':stages}, {})['emission_color'],
                         (.25,.125,.25))


class TestTransientState(unittest.TestCase):
    def test_worker_supersession_reset_and_dedup(self):
        fake_timer = mock.Mock()
        with mock.patch.multiple(rt, _epoch=1, _waiting={'a':'new', 'b':'new'}, _errors={},
                               _cache=OrderedDict(), _done=queue.Queue(), _timer=fake_timer,
                               _jobs=OrderedDict(), _running={(0,'new'),(1,'old'),(1,'new')}):
            from reatoon import toon_viewport
            with mock.patch.object(toon_viewport, '_invalidate_osl_nodes') as touch:
                rt._done.put((0, 'new', mock.Mock(nbytes=8), None))
                rt._done.put((1, 'old', mock.Mock(nbytes=8), None))
                rt._poll()
                touch.assert_not_called()
                self.assertNotIn('new', rt._cache)
                rt.cancel('b')
                rt._done.put((1, 'new', mock.Mock(nbytes=8), None))
                rt._poll()
                touch.assert_called_once_with({'a'})
                self.assertFalse(rt._running)
                self.assertFalse(rt._waiting)
                self.assertIn('new', rt._cache)
                rt.reset()
                self.assertNotIn('new', rt._cache)

    def test_bus_is_consecutive_for_interleaved_consumers(self):
        def make(name, links=()):
            prog = mock.Mock(runtime_key='', params=[], output_regs={'x':(1,'float'), 'y':(2,'float'),
                                                                     'z':(3,'float')})
            return dict(osl_node=name, prog=prog, bus_outputs={}, synthetic_bus_links=links)
        stages = [make('A'), make('B'), make(None,[('p','A','x'),('q','B','x'),('r','A','y')])]
        lut = scene._build_osl_bus(stages)
        self.assertEqual(lut[('A','x')]+1, lut[('A','y')])
        self.assertEqual(lut[('B','x')], 2)
        stages[-1]['synthetic_bus_links'].append(('s','A','z'))
        with self.assertRaises(rt.SceneRequired):
            scene._build_osl_bus(stages)

    def test_file_watcher_invalidates_only_active_consumers(self):
        from reatoon import toon_viewport
        with tempfile.TemporaryDirectory() as td:
            asset = Path(td) / 'image.png'
            asset.write_bytes(b'old')
            files = {n:{asset:sources._stamp(asset)} for n in ('current','removed')}
            with mock.patch.object(sources, '_files', files), \
                    mock.patch.object(toon_viewport, '_node_to_sgs', {'current':{'sg'}}), \
                    mock.patch.object(toon_viewport, '_invalidate_osl_nodes') as touch:
                asset.write_bytes(b'changed')
                sources._poll_files()
                sources._poll_files()
                self.assertNotIn('removed', files)
                touch.assert_called_once_with({'current'})


class TestJitOrdering(unittest.TestCase):
    def setUp(self):
        self.lib = mock.Mock()
        self.keys = {n:n*24 for n in 'abc'}
        def order(chain):
            key = self.keys[chain]
            return {key:1}, [chain], key
        state = mock.patch.multiple(jit, _FAILED_KEYS={}, _COMPILED_DXIL_MEM_CACHE={},
                                    _REQUESTED_LIBRARY=None, _INFLIGHT_KEYS=set(),
                                    _REQUESTED_JIT_KEY=None, _ACTIVE_JIT_KEY=None, _NEXT_JIT=None,
                                    _LAST_DIAGNOSTIC='', compute_jit_program_map=order)
        state.start()
        self.addCleanup(state.stop)

    def wait_idle(self):
        until = time.monotonic()+5
        while time.monotonic()<until:
            with jit._INFLIGHT_LOCK:
                if not jit._INFLIGHT_KEYS:
                    return
            time.sleep(.005)
        self.fail("JIT did not stop")

    def submit(self, value):
        jit.ensure_jit_for_chains(value, self.lib)

    def slow_job(self, next_actions):
        started = threading.Event()
        release = threading.Event()
        seen = []
        def compile_delay(ordered,key):
            seen.append(key[0])
            started.set()
            if not release.wait(5):
                raise RuntimeError('timeout')
            return b'DXBC'+b'X'*128
        with mock.patch.object(jit, 'compile_specialized_dxil', side_effect=compile_delay):
            self.submit('a')
            try:
                self.assertTrue(started.wait(5))
                next_actions()
            finally:
                release.set()
                self.wait_idle()
        return seen

    def test_latest_set_only(self):
        seen = self.slow_job(lambda:(self.submit('b'), self.submit('c')))
        self.assertEqual(seen, ['a','c'])
        self.assertEqual(jit._ACTIVE_JIT_KEY,self.keys['c'])
        self.lib.rp_toon_set_osl_jit_dxil.assert_called_once()
        self.submit([])
        self.assertIsNone(jit._ACTIVE_JIT_KEY)
        self.assertIsNone(self.lib.rp_toon_set_osl_jit_dxil.call_args.args[0])

    def test_a_b_a_uses_only_outstanding_program(self):
        seen = self.slow_job(lambda:(self.submit('b'), self.submit('a')))
        self.assertEqual(seen, ['a'])
        self.assertEqual(jit._ACTIVE_JIT_KEY,self.keys['a'])

    def test_reset_does_not_use_unloaded_library(self):
        self.slow_job(jit.reset_active_jit)
        self.lib.rp_toon_set_osl_jit_dxil.assert_not_called()
        self.assertIsNone(jit._REQUESTED_LIBRARY)

    def test_reloaded_library_takes_matching_result(self):
        new_lib = mock.Mock()
        def reload():
            jit.reset_active_jit()
            jit.ensure_jit_for_chains('a', new_lib)
        self.slow_job(reload)
        self.lib.rp_toon_set_osl_jit_dxil.assert_not_called()
        new_lib.rp_toon_set_osl_jit_dxil.assert_called_once()

    def test_failure_backs_off_and_can_recover(self):
        with mock.patch.object(jit, 'compile_specialized_dxil', side_effect=[None,b'DXBC'+b'X'*128]) as compile:
            self.submit('a')
            self.wait_idle()
            self.assertIn('DXC unavailable', jit._LAST_DIAGNOSTIC)
            self.submit('a')
            self.assertEqual(compile.call_count,1)
            jit._FAILED_KEYS[self.keys['a']] = (0., 'expired')
            self.submit('a')
            self.wait_idle()
            self.assertEqual(compile.call_count,2)
            self.assertEqual(jit._ACTIVE_JIT_KEY,self.keys['a'])
            self.assertFalse(jit._LAST_DIAGNOSTIC)


if __name__ == '__main__':
    unittest.main()
