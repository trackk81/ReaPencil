"""Tests for direct UV graph evaluation without a Maya or GPU runtime."""
import json
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import uv_graph as uv
from reatoon import brush_maps, direct_maps


def graph(*nodes):
    return dict(root=len(nodes)-1, nodes=nodes)


def ramp(kind=1, interpolation=1):
    return dict(op='ramp', attrs=dict(type=kind, interpolation=interpolation), inputs={},
                entries=[(0., [0., 0., 0.]), (1., [1., 1., 1.])])


class GraphTests(unittest.TestCase):
    def test_arbitrary_uv_coordinates_are_not_quantized_into_a_tile(self):
        xy = np.array([[.50001, .89], [.50002, .89], [.50003, .89]])
        result = uv.evaluate(graph(ramp()), xy)
        np.testing.assert_allclose(result[:, 0], xy[:, 0], atol=1.e-7)
        self.assertEqual(len(np.unique(result[:, 0])), 3)
        self.assertEqual(result.dtype, np.float32)

    def test_hold_and_smooth_ramps_and_alpha_channel(self):
        xy = [[.25,.2], [.75,.2]]
        n = ramp(interpolation=0)
        n['entries'].insert(1, (.5,[1.,0.,0.]))
        np.testing.assert_array_equal(uv.evaluate(graph(n), xy), [[0.,0.,0.],[1.,0.,0.]])
        n['attrs']['interpolation'] = 4
        self.assertAlmostEqual(float(uv.evaluate(graph(n), xy)[0,0]), .5, places=6)
        flipped = dict(op='reverse', attrs={}, inputs={'input':dict(ref=0, port='outAlpha')})
        self.assertAlmostEqual(float(uv.evaluate(graph(n, flipped), xy)[0,0]), .85, places=6)

    def test_repeat_mirror_and_channel_controls(self):
        n = ramp()
        n['placement'] = dict(repeatUV=[2.,1.], offset=[0.,0.], coverage=[1.,1.],
                              translateFrame=[0.,0.], rotateUV=0., rotateFrame=0.,
                              wrapU=True, wrapV=True, mirrorU=True, mirrorV=False, stagger=False)
        n['attrs']['invert'] = True
        n['inputs'].update(colorGain=(.1,.2,.3), colorOffset=(.2,.3,.4))
        result = uv.evaluate(graph(n), [[.125,.33],[.875,.75]])
        np.testing.assert_allclose(result, [[.275,.45,.625]]*2, atol=1.e-6)

    def test_original_source_file_taps_bottom_row_and_wrap(self):
        image = np.zeros((2, 4, 4), np.float32)
        image[0,:,0] = [.125, .25, .5, .75]
        image[1,:,1] = .5
        image.flags.writeable = False
        f = dict(op='file', pixels=image, attrs={}, inputs={})
        result = uv.evaluate(graph(f), [[.01,.26],[.13,.43],[.37,.4],[.75,.82]])
        np.testing.assert_allclose(result, [[.75,0,0],[.125,0,0],[.125,0,0],[0,.5,0]])

    def test_connected_colors_use_original_uv_and_shared_operands(self):
        n = ramp(0)
        n['entries'][1] = (1., dict(ref=0, port='outColor'))
        mix = dict(op='multiplyDivide', attrs=dict(operation=1),
                   inputs=dict(input1=dict(ref=1,port='outColor'),input2=(1.,.5,.25)))
        restored = json.loads(json.dumps(graph(ramp(), n, mix)))
        result = uv.evaluate(restored, [[.25,.5],[.5,.25]])
        np.testing.assert_allclose(result, [[.125,.0625,.03125]]*2)

    def test_legacy_border_filter_uses_only_requested_probes(self):
        xy = np.array([[-2.,.3],[0.,.4],[.123456,.65],[.8,.3],[1.,1.],[1.2,.1]])
        texture = dict(graph=graph(ramp()), source='r', sampling='direct', resolution=256)
        ref = ((np.arange(256)+.5)/256).astype(np.float32)
        old = dict(pixels=np.broadcast_to(ref[None,:,None], (1,256,3)), repeat=False)
        actual = direct_maps.sample(texture, xy)
        np.testing.assert_allclose(actual, brush_maps.sample(old, xy), atol=1.e-7)
        self.assertNotIn('pixels', texture)

    def test_invalid_or_cyclic_graph_never_calls_a_maya_sampler(self):
        class Fake:
            def nodeType(self, node):
                return 'reverse'
            def listConnections(self, node, **kw):
                return [node+'.input', node+'.output']
        with self.assertRaisesRegex(uv.Unsupported, 'Cyclic'):
            uv.freeze('A', Fake())
        with self.assertRaisesRegex(ValueError, 'finite UV pairs'):
            uv.evaluate(graph(ramp()), [[np.nan, .3]])


if __name__ == '__main__':
    unittest.main()
