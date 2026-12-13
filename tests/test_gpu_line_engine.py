import unittest
from unittest.mock import patch, Mock
import numpy as np
from reatoon import gpu_line_engine as ink


def graph(**style):
    return [dict(sets=[dict(node="set",settings=style)])]


class GPUStrokeTests(unittest.TestCase):
    def test_routing(self):
        self.assertEqual(ink.routing_key(graph(line_width=3)),ink.routing_key(graph(line_width=1)))
        for s in (dict(line_width=13),dict(relative_line_size=True),dict(brush_preset=2),
                  dict(feature_brushes={"crease":dict(line_pattern=3)})):
            self.assertIsNone(ink.routing_key(graph(**s)))
        self.assertIsNone(ink.routing_key(graph(),dict(relative_line_size=True)))

    def test_uniform_patch(self):
        layout=ink.VectorLayout()
        layout.packet=np.zeros((2,12),'<f4')
        layout.packet.view('<u4')[:,11]=0x83000000
        layout.ranges=[(0,1,("set",None),1,[0]*3),(1,2,("set","crease"),1,[0]*3)]
        out=layout.update(graph(line_width=2,line_color=[1,0,0],feature_brushes={
            'crease':dict(line_width=4,line_color=[0,0,1])}),set(),None)
        np.testing.assert_equal(out[:,7],[2,4])
        np.testing.assert_equal(out.view('<u4')[:,11],[0x830000ff,0x83ff0000])

    @patch.object(ink,'sample_map')
    def test_texture_patch(self,sample):
        layout=ink.VectorLayout()
        layout.packet=np.zeros(160,np.uint8)
        layout.atlas['uuid']=(128,(1,2,3))
        api=Mock()
        api.ls.return_value=['ramp']
        sample.return_value=dict(pixels=np.ones((1,2,3),'<f4'),repeat=False)
        result=layout.update([],{'uuid'},api,False)
        np.testing.assert_equal(result[128:152].view('<f4'),np.ones(6))
        self.assertFalse(result[:128].any())
        self.assertIsNone(layout.update([],{'other'},api,False))
        sample.return_value=dict(pixels=np.ones((2,2,3),'<f4'))
        self.assertIsNone(layout.update([],{'uuid'},api,False))


    def test_lossless_one_axis_maps(self):
        column = np.linspace(0,1,24,dtype=np.float32).reshape(8,1,3)
        for axis in (column,column.transpose(1,0,2)):
            image = np.broadcast_to(axis,(8,8,3)).copy()
            tile = ink.compact_pixels(image)
            self.assertEqual(tile.shape,axis.shape)
            np.testing.assert_equal(np.broadcast_to(tile,image.shape),image)
            image[2,3]=.97
            self.assertEqual(ink.compact_pixels(image).shape,image.shape)

    def test_dx12_entry_points(self):
        from pathlib import Path
        root=Path(__file__).resolve().parents[1]
        for path in ('native/maya_ink.inl','native/live_display.h'):
            code=(root/path).read_text(encoding='utf8')
            self.assertIn('LiveInk ',code)
            self.assertIn('.draw(',code)
        source=(root/'native/live_ink.h').read_text(encoding='utf8')
        self.assertIn('Constants={0,0,40}',source)
