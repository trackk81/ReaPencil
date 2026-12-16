"""Local Arnold integration checks. Requires Maya 2025 + MtoA on Windows.

Set REAPENCIL_TEST_ARNOLD=1 and run python -B tests/test_osl_arnold_worker.py.
Only bundled test shaders are compiled. Arnold's standard license checks apply.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import numpy as np


WORKER = Path(__file__).resolve().parents[1] / 'scripts/reatoon/osl_arnold_worker.py'
MTOA = Path(os.getenv('MTOA_LOCATION') or 'C:/Program Files/Autodesk/Arnold/maya2025')
MAYAPY = Path(os.getenv('MAYA_LOCATION') or 'C:/Program Files/Autodesk/Maya2025') / 'bin/mayapy.exe'
W, H = 32, 16
Y, X = np.indices((H, W), dtype=np.float32)
U, V = (X + .5) / W, (Y + .5) / H
SOURCE = """
float accumulate(float a, int count) {
    float sum = 0;
    for (int i = 0; i < count; ++i) {
        sum += a;
    }
    return sum;
}
shader ReaTest(
    color pigment = 0, int count = 1, float scale = 1, string mode = "test",
    output color result = 0, output float mask = 0, output vector field = 0)
{
    result = pigment + color(accumulate(u, count), v * scale, mode == "on" ? -2 : 0);
    mask = u > .5 ? u * 2 : v;
    field = vector(v, u, noise("perlin", point(u * 4, v * 4, .5)));
}
"""


@unittest.skipUnless(os.getenv('REAPENCIL_TEST_ARNOLD') == '1',
                     'Opt-in Maya 2025 / MtoA rendering tests')
class WorkerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='rp-osl-')
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)

    def bake(self, output='result', expected_error=None, **kwargs):
        data = dict(width=W, height=H, output=output, arnold=str(MTOA), **kwargs)
        if 'filename' not in data:
            data.setdefault('code', SOURCE)
        request = self.path / 'request.json'
        request.write_text(json.dumps(data), encoding='utf-8')
        result = subprocess.run([str(MAYAPY), '-I', '-B', str(WORKER), request.name],
                                cwd=self.path, capture_output=True, timeout=40)
        if expected_error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(expected_error.encode(), result.stderr)
            self.assertFalse((self.path / 'result.npy').exists())
            return
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-1800:])
        pixels = np.load(self.path / 'result.npy', allow_pickle=False)
        self.assertEqual(pixels.dtype, np.float32)
        self.assertEqual(pixels.shape, (H, W, 3))
        self.assertTrue(np.isfinite(pixels).all())
        return pixels

    def test_opaque_color_math_string_loop_and_texture(self):
        self.path = self.path / '작업 폴더'
        self.path.mkdir()
        upstream = np.stack([U, V, .5 * U], axis=2)
        np.save(self.path / 'base.npy', upstream)
        rgb = self.bake(params={'pigment': {'array': 'base.npy'}, 'scale': 2.5,
                                'count': 3, 'mode': 'on'})
        expected = upstream + np.stack([3 * U, 2.5 * V, -2 * np.ones_like(U)], axis=2)
        np.testing.assert_allclose(rgb, expected, atol=2e-6)

    def test_stream_rebinds_every_layer_and_recovers_on_layout_change(self):
        command = [str(MAYAPY), '-I', '-B', str(WORKER), '--stream']
        process = subprocess.Popen(command, cwd=self.path, stdin=subprocess.PIPE,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def stop():
            process.stdin.close()
            try:
                self.assertEqual(process.wait(timeout=8), 0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise

        self.addCleanup(stop)

        def render(job, expected_error=None):
            marker = self.path / 'status.json'
            marker.unlink(missing_ok=True)
            (self.path / 'request.json').write_text(json.dumps(job), encoding='utf-8')
            process.stdin.write(b'run\n')
            process.stdin.flush()
            end = time.monotonic() + 30
            while not marker.exists():
                self.assertIsNone(process.poll())
                self.assertLess(time.monotonic(), end)
                time.sleep(.005)
            status = json.loads(marker.read_text(encoding='utf-8'))
            if expected_error:
                self.assertFalse(status['ok'])
                self.assertIn(expected_error, status['error'])
                return
            self.assertTrue(status['ok'], status)
            return np.load(self.path / 'result.npy', allow_pickle=False)

        code = """
            shader ReaSliders(color pigment=0, color mask=0, float amount=0, int mode=0,
                              vector offset=0, output color paint=0, output vector relief=0,
                              output float weight=0) {
                paint = pigment * amount * mask;
                relief = normalize(vector(N) + amount * offset);
                weight = mode == 1 ? u : v;
            }
        """
        job = dict(arnold=str(MTOA), width=W, height=H, layout='paint', code=code, output='paint',
                   bundle=[dict(output='relief', tangent=True), dict(output='weight')])
        compiled = None
        for amount, mode in ((0., 0), (.5, 1), (1., 0), (.25, 1)):
            tint = [.1, amount, .5]
            light = [.8, .9 - amount * .2, .3]
            utility = dict(utility='ambient_occlusion', params=dict(white=light, black=light, samples=1))
            job['params'] = dict(pigment=tint, amount=amount, mode=mode, mask=utility, offset=[1., 0., 0.])
            rgb = render(job)
            normal = np.load(self.path / 'result_0.npy', allow_pickle=False)
            weight = np.load(self.path / 'result_1.npy', allow_pickle=False)
            expected = np.array(tint) * amount * light
            np.testing.assert_allclose(rgb, np.broadcast_to(expected, rgb.shape), atol=1e-5)
            np.testing.assert_allclose(normal[..., 0], .5 + .5 * amount / np.sqrt(1+amount**2), atol=1e-5)
            np.testing.assert_allclose(weight[..., 0], U if mode else V, atol=1e-5)
            paths = list(self.path.glob('osl_*/*.oso'))
            self.assertEqual(len(paths), 1)
            if compiled is None:
                compiled = paths[0]
            self.assertEqual(compiled, paths[0])
        # Drag, release and another drag must preserve the compiled graph,
        # update all AOV dimensions and retain the correct pixel aspect.
        for w, h in ((256, 256), (96, 96), (256, 256), (120, 60)):
            job.update(width=w, height=h)
            rgb = render(job)
            normal = np.load(self.path / 'result_0.npy', allow_pickle=False)
            weight = np.load(self.path / 'result_1.npy', allow_pickle=False)
            for image in (rgb, normal, weight):
                self.assertEqual(image.shape, (h, w, 3))
            np.testing.assert_allclose(rgb, np.broadcast_to(expected, rgb.shape), atol=1e-5)
            np.testing.assert_allclose(normal[..., 0], .5 + .5 * amount / np.sqrt(1+amount**2), atol=1e-5)
            ramp = (np.arange(w, dtype=np.float32) + .5) / w
            np.testing.assert_allclose(weight[..., 0], np.broadcast_to(ramp, (h, w)), atol=1e-5)
            self.assertEqual(list(self.path.glob('osl_*/*.oso')), [compiled])
        other = dict(arnold=str(MTOA), width=W, height=H, layout='other', code=SOURCE, output='result')
        np.testing.assert_allclose(render(other)[..., 0], U, atol=1e-6)
        self.assertFalse(compiled.exists())
        render(dict(other, layout='bad', output='missing'), expected_error='OSL output not found')
        np.testing.assert_allclose(render(other)[..., 1], V, atol=1e-6)

    def test_external_named_float(self):
        source = self.path / 'test.osl'
        source.write_text(SOURCE, encoding='utf-8')
        obj = self.path / 'compiled.oso'
        subprocess.run([str(MTOA / 'bin/oslc.exe'), '-o', str(obj), str(source)],
                       cwd=self.path, check=True, capture_output=True, timeout=15)
        mask = self.bake('mask', filename=str(obj))
        np.testing.assert_allclose(mask, np.repeat(np.where(U > .5, U * 2, V)[..., None], 3, axis=2),
                                   atol=2e-6)
        # A raw OSO may come from a file slot with a generic Maya output.
        first = self.bake('outValue', filename=str(obj))
        np.testing.assert_allclose(first, np.stack([U, V, 0 * U], axis=2), atol=2e-6)

    def test_direct_links_with_shared_ancestor_and_mixed_textures(self):
        a = np.stack([U, V, U * V], axis=2)
        b = 1 - a
        np.save(self.path / 'a.npy', a)
        np.save(self.path / 'b.npy', b)
        source = self.path / 'node.osl'
        source.write_text(SOURCE, encoding='utf-8')
        programs = [
            dict(filename=str(source), params={'pigment': {'array': 'a.npy'}}),
            dict(code="""shader Mix(color c=0, float amount=0, output color combined=0) {
                            combined = c * amount; }""",
                 params={'c': {'program': 0, 'output': 'result'},
                         'amount': {'program': 0, 'output': 'mask'}})]
        rgb = self.bake(code="""shader End(color base=0, color add=0, output color result=0) {
                            result = base + add; }""",
                        programs=programs,
                        params={'base': {'array': 'b.npy'}, 'add': {'program': 1, 'output': 'combined'}})
        expected = b + (a + np.stack([U, V, 0 * U], axis=2)) * np.where(U > .5, U * 2, V)[..., None]
        np.testing.assert_allclose(rgb, expected, atol=2e-6)

    def test_direct_closure_link(self):
        source = 'shader Source(output closure color lit=0){ lit=color(u,v,2)*emission(); }'
        sink = 'shader End(closure color base=0, output closure color result=0){result=.5*base;}'
        rgb = self.bake(code=sink, programs=[dict(code=source)],
                        params={'base': {'program': 0, 'output': 'lit'}})
        np.testing.assert_allclose(rgb, np.stack([.5 * U, .5 * V, np.ones_like(U)], axis=2), atol=2e-6)

    def test_direct_string_link(self):
        source = 'shader Source(output string label=""){ label="on"; }'
        rgb = self.bake(programs=[dict(code=source)],
                        params={'mode': {'program': 0, 'output': 'label'}})
        np.testing.assert_allclose(rgb[..., 2], -2, atol=2e-6)

    def test_reject_forward_link(self):
        self.bake(params={'pigment': {'program': 0, 'output': 'result'}},
                  expected_error='must reference an earlier program')

    def test_arnold_masks_follow_folded_mesh(self):
        # Reversing the fold should swap convex/concave and remove contact
        # shadows. Check direction, not individual stochastic sample values.
        faces = np.array([[0, 1, 4], [4, 3, 0], [1, 2, 5], [5, 4, 1]], np.uint32)
        uv = np.array([(0, 0), (.5, 0), (1, 0), (0, 1), (.5, 1), (1, 1)], np.float32)
        code = """
            shader ReaFold(color EdgeMap=0, color Contact=0, color Other=0, output color result=0) {
                result = color(EdgeMap[0], Other[0], Contact[0]);
            }
        """
        params = {
            'EdgeMap': dict(utility='curvature', params=dict(output=0, radius=1.4, samples=2, multiply=1.7)),
            'Other': dict(utility='curvature', params=dict(output='concave', radius=1.4, samples=5)),
            'Contact': dict(utility='ambient_occlusion',
                            params=dict(near_clip=0., far_clip=5., samples=4, self_only=True,
                                        black=[.1, .2, .3], white=[.9, .7, .5])),
        }
        for sign in (1, -1):
            points = np.column_stack([2 * uv - 1, sign * np.abs(2 * uv[:, 0] - 1)])
            np.savez(self.path / 'mesh.npz', points=points, faces=faces, uv=uv, uv_faces=faces)
            rgb = self.bake(code=code, params=params, mesh='mesh.npz')
            self.assertGreater(rgb[..., int(sign > 0)].max(), .01)
            self.assertLess(rgb[..., int(sign < 0)].max(), 1e-4)
            if sign > 0:
                self.assertLess(rgb[..., 2].min(), .85)
            else:
                np.testing.assert_allclose(rgb[..., 2], .9, atol=1e-5)

    def test_reject_unknown_utility(self):
        self.bake(params={'pigment': {'utility': 'other'}}, expected_error='Unsupported OSL utility node')

    def test_external_source_named_vector_with_noise(self):
        source = self.path / 'shader.osl'
        source.write_text(SOURCE, encoding='utf-8')
        vector = self.bake('field', filename=str(source))
        np.testing.assert_allclose(vector[..., 0], V, atol=2e-6)
        np.testing.assert_allclose(vector[..., 1], U, atol=2e-6)
        self.assertGreater(np.ptp(vector[..., 2]), .1)

    def test_named_closure(self):
        rgb = self.bake('lit', code="""
            shader ReaTest(output closure color base=0, output closure color lit=0) {
                base = diffuse(N);
                lit = color(u, v, 2) * emission();
            }""")
        np.testing.assert_allclose(rgb, np.stack([U, V, 2 * np.ones_like(U)], axis=2), atol=2e-6)

    def test_file_writes_blocked_after_preprocessing(self):
        for body in ('fprintf("blocked.txt", "test");',
                     'int status = pointcloud_write("blocked.ptc", P, "value", u);'):
            with self.subTest(body=body):
                code = '#define RECORD ' + body + '\nshader Test(output color result=0){RECORD result=1;}'
                self.bake(code=code, expected_error='OSL file writes are disabled')
                self.assertFalse(any(self.path.glob('blocked.*')))

    def test_project_file_reloaded_and_time(self):
        assets = self.path / 'textures'
        assets.mkdir()
        code = """
            #include <stdosl.h>
            shader Test(string file = "test.ppm", output color result=0){
                color c = texture(file, u, v, "interp", "closest", "wrap", "clamp");
                result = color(c[0], c[1], time);
            }
        """
        texture = assets / 'test.ppm'
        for red, green in ((255, 0), (0, 255)):
            texture.write_bytes(b'P6\n2 2\n255\n' + bytes([red, green, 0]) * 4)
            rgb = self.bake(code=code, root=str(assets), time=.25)
            np.testing.assert_allclose(rgb[H//2, W//2], [red/255, green/255, .25], atol=1e-5)
            self.assertEqual(list(assets.iterdir()), [texture])

    def test_mesh_uses_world_position_in_uv_space(self):
        uv = np.array([(0, 0), (1, 0), (1, 1), (0, 1)], np.float32)
        faces = np.array([[0, 1, 2], [2, 3, 0]], np.uint32)
        xyz = np.column_stack([4 * uv - 2, -np.ones(4)])
        np.savez(self.path / 'mesh.npz', points=xyz, faces=faces, uv=uv, uv_faces=faces,
                 normals=np.array([[0., 0., 1.]]), normal_faces=np.zeros_like(faces))
        rgb = self.bake(code='shader Test(output color result=0){result=color(P);}',
                        mesh='mesh.npz', eye=[0, 0, 1])
        np.testing.assert_allclose(rgb, np.stack([4 * U - 2, 4 * V - 2, -np.ones_like(U)], axis=2),
                                   atol=1e-5)
        for eye in ([0, 0, 4], [3, 0, 4]):
            direction = self.bake(code='shader Test(output vector result=0){result=I;}',
                                  mesh='mesh.npz', eye=eye)
            expected = rgb - eye
            expected /= np.linalg.norm(expected, axis=-1, keepdims=True)
            np.testing.assert_allclose(direction, expected, atol=1e-5)

    def test_multiple_outputs_object_transform_and_tangent(self):
        # Local X maps to world Y. Mirroring the V axis makes the frame
        # left-handed and checks the sign of the encoded bitangent.
        uv = np.array([(0, 0), (1, 0), (1, 1), (0, 1)], np.float32)
        faces = np.array([[0, 1, 2], [2, 3, 0]], np.uint32)
        matrix = np.array([[0, 2, 0, 0], [-3, 0, 0, 0], [0, 0, .5, 0],
                           [11, 24, -8, 1]], np.float32)
        points = np.column_stack([2 * uv - 1, np.zeros(4)]) @ matrix[:3, :3] + matrix[3, :3]
        uv[:, 1] = 1 - uv[:, 1]
        np.savez(self.path / 'mesh.npz', points=points, faces=faces, uv=uv, uv_faces=faces,
                 object_matrix=matrix, normals=np.array([[0, 0, 1.]]), normal_faces=np.zeros_like(faces))
        code = """
            shader ReaBundle(output color result=0, output color localPos=0,
                             output float mask=0, output vector brush=0) {
                result = color(P);
                localPos = color(transform("object", P));
                mask = 2*u - v;
                brush = vector(.6, 0, .8);
            }
        """
        bundle = [{'output': 'localPos'}, {'output': 'mask'}, {'output': 'brush', 'tangent': True},
                  {'output': 'brush', 'tangent': [-1, 1, 1]}]
        world = self.bake(code=code, mesh='mesh.npz', eye=[11, 24, 0], bundle=bundle)
        local, mask, normal, flipped = [
            np.load(self.path / f'result_{i}.npy', allow_pickle=False) for i in range(len(bundle))]
        expected = np.stack([2 * U - 1, 1 - 2 * V, np.zeros_like(V)], axis=2)
        np.testing.assert_allclose(world, expected @ matrix[:3, :3] + matrix[3, :3], atol=1e-5)
        np.testing.assert_allclose(local, expected, atol=1e-5)
        np.testing.assert_allclose(mask, np.repeat((2 * U - V)[..., None], 3, axis=2), atol=1e-5)
        np.testing.assert_allclose(normal, np.broadcast_to([.5, .8, .9], normal.shape), atol=1e-5)
        np.testing.assert_allclose(flipped, np.broadcast_to([.5, .2, .9], flipped.shape), atol=1e-5)

    def test_uniform_bundle_layers_fill_uv_holes(self):
        uv = np.array([(0, 0), (1, 0), (1, 1), (0, 1)], np.float32)
        faces = np.array([[0, 1, 2], [2, 3, 0]], np.uint32)
        points = np.column_stack([2 * uv - 1, -np.ones(4)])
        np.savez(self.path / 'mesh.npz', points=points, faces=faces, uv=.25 + .5 * uv, uv_faces=faces)
        code = """
            shader ReaBundle(output color result=0, output float weight=0, output color paint=0) {
                result = color(.1, .2, .3);
                weight = 1;
                paint = color(u, v, 1);
            }
        """
        rgb = self.bake(code=code, mesh='mesh.npz', bundle=[{'output': 'weight'}, {'output': 'paint'}])
        np.testing.assert_allclose(rgb, np.broadcast_to([.1, .2, .3], rgb.shape), atol=1e-6)
        np.testing.assert_array_equal(np.load(self.path / 'result_0.npy'), 1.)
        paint = np.load(self.path / 'result_1.npy')
        np.testing.assert_allclose(paint[H//2, W//4 - 3], paint[H//2, W//4])
        self.assertEqual(paint[H//2, W//4 - 4, 2], 0.)


if __name__ == '__main__':
    unittest.main()
