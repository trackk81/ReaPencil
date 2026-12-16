"""Host-independent regression tests for raw procedural GPU parameters."""
import math
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import procedural_gpu as gpu


class Inputs:
    def __init__(self):
        self.cmds = self
        self._graph_records = {}
        self.values = {'r.colorEntryList[0].position': .75, 'r.colorEntryList[0].color': (0.,1.,0.),
                       'r.colorEntryList[1].position': .1, 'r.colorEntryList[1].color': (1.,0.,0.),
                       'r.interpolation': 4, 'uv.stagger': True}
        self.count = 2
        self.links = {'r.uvCoord': ('uv','outUV')}

    def _source_node(self,node,attr):
        return self.links.get(node+'.'+attr,(None,None))

    def _get_float(self,node,attr,default):
        return self.values.get(node+'.'+attr,default)

    _get_rgb = _get_bool = _get_float

    def _get_place2d_params(self,node):
        return (2.,3.,0.,.1,90.,0.,True,False)

    def getAttr(self,attr,multiIndices):
        return list(range(self.count))

    def _is_facing_ratio_ramp(self,node):
        return False

    def _om_type(self,node):
        return 'place2dTexture' if node=='uv' else 'checker'

    def _subgraph_uses_uv1(self,node,uv1):
        return bool(uv1)


class ProgramTests(unittest.TestCase):
    def setUp(self):
        self.tv = Inputs()
        option = patch.object(gpu.direct_settings,'allow_bake',return_value=False)
        self.compatibility = option.start()
        self.addCleanup(option.stop)

    def graph(self,kind='ramp',port='outColor',dst=1):
        return gpu.compile_node(self.tv,'r',kind,port,dst,True,0,0)

    def test_sorted_raw_ramp_knots_placement_and_interpolation(self):
        result = self.graph()
        self.assertEqual(len(result),5)
        self.assertEqual(result[3][0][:4],(.1,1.,0.,0.))
        self.assertEqual(result[4][0][:4],(.75,0.,1.,0.))
        self.assertEqual(result[3][2],4.)
        self.assertEqual(result[1][0][:4],(2.,3.,0.,.1))
        self.assertAlmostEqual(result[1][0][6],math.cos(math.pi/2))
        self.assertEqual(result[1][0][12],17)
        self.assertTrue(all(r[3:6]==(-1,-1,-1) for r in result))

    def test_header_and_target_survive_alpha_swizzle_and_uv1(self):
        for kind,expected in [('ramp',1),('checker',2),('grid',3),('cloth',4),('fractal',5),('noise',5)]:
            graph = self.graph(kind,'outAlpha',13)
            flags = graph[0][6]
            self.assertEqual(flags>>24,32)
            self.assertEqual(flags&127,expected)
            self.assertEqual(flags>>12&255,len(graph)-1)
            self.assertEqual(flags>>20&7,4)
            self.assertEqual((flags>>8&7)|(flags>>4&8),13)
            self.assertTrue(flags & 1<<23)
            self.assertTrue(all(p[6]>>24==33 for p in graph[1:]))

    def test_edit_and_oversized_graph(self):
        a = self.graph()
        self.tv.values['r.colorEntryList[0].color'] = (.5,.7,.1)
        b = self.graph()
        self.assertEqual(a[:-1],b[:-1])
        self.assertNotEqual(a[-1],b[-1])
        self.tv.count=254
        with patch.object(gpu.direct_settings,'unsupported') as notice:
            self.assertEqual(self.graph(),[])
            notice.assert_called_once()

    def test_compatibility_and_custom_inputs(self):
        self.compatibility.return_value=True
        self.assertTrue(self.graph(), 'Compatibility mode should still prefer the direct graph')
        self.tv.links['r.uvCoord']=('custom','outUV')
        self.assertIsNone(self.graph(), 'Only unsupported connections may opt into legacy baking')
        self.compatibility.return_value=False
        with patch.object(gpu.direct_settings,'unsupported') as notice:
            self.assertEqual(self.graph(),[])
            notice.assert_called_once()


if __name__=='__main__':
    unittest.main()
