"""No generated UV tiles on CPU, retained Preview, or Live packet edits."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch, Mock
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from reatoon import brush_maps, brush_program, direct_maps, gpu_line_engine, uv_graph


def ramp(end=1.):
    node=dict(op='ramp',attrs=dict(type=1,interpolation=1),inputs={},placement=None,
              entries=[(0.,(0.,0.,0.)),(1.,(end,.3,.7))])
    return dict(root=0,nodes=[node])


class DirectTest(unittest.TestCase):
    def test_sparse_clamp_and_no_generated_image(self):
        graph = ramp()
        with patch.object(uv_graph, 'freeze', return_value=graph):
            tex = direct_maps.capture('n', Mock())
        self.assertNotIn('pixels',tex)
        uv = np.array([[0.,1.],[1.,0.],[.2,.36],[.2,.4],[1.5,0],[.6,.87]])
        with patch.object(uv_graph,'evaluate',wraps=uv_graph.evaluate) as evaluate:
            rgb = brush_maps.sample(tex,uv)
            self.assertLessEqual(len(evaluate.call_args.args[1]),8)
        x = uv[:,0].clip(.5/256,1.-.5/256)
        np.testing.assert_allclose(rgb,x[:,None]*[1.,.3,.7],atol=1e-7)

    def test_refresh_changes_parameters_without_uv_rasterization(self):
        api=Mock()
        api.ls.return_value=['ramp1']
        with patch.object(uv_graph,'freeze',side_effect=[ramp(),ramp(.25)]):
            tex=gpu_line_engine.sample_map('ramp1',api)
            pixels=tex['pixels']
            self.assertEqual(pixels.shape,(1,13,3))
            self.assertEqual(pixels[0,0,0],brush_program.TAG)
            layout=gpu_line_engine.VectorLayout()
            layout.packet=np.zeros(128+pixels.nbytes,np.uint8)
            layout.atlas['uuid']=(128,pixels.shape)
            data=layout.update([],{'uuid'},api,False)
            self.assertEqual(data[124:128].view('<u4')[0],1)
            final=data[128:].view('<f4').reshape(pixels.shape)
            self.assertEqual(final[0,-1,0],.25)
            self.assertEqual(pixels[0,-1,0],1.)

    def test_no_incorrect_vector_for_composite(self):
        graph=ramp()
        graph['nodes'].append(dict(op='reverse'))
        self.assertFalse(brush_program.supported(dict(graph=graph)))
        self.assertFalse(brush_program.supported(dict(sampling='maya-points')))
        with self.assertRaises(ValueError):
            brush_program.encode(graph)

    def test_batch_dg_requests_stay_on_maya_thread(self):
        worker=Mock()
        scene=dict(brush_map_textures={'m':dict(batch=True,sampling='maya-points')})
        self.assertEqual(direct_maps.submit(worker,lambda s:len(s),scene).result(),1)
        worker.submit.assert_not_called()
        scene['brush_map_textures']['m']['batch']=False
        direct_maps.submit(worker,len,scene)
        worker.submit.assert_called_once_with(len,scene)


if __name__=='__main__':
    unittest.main()
