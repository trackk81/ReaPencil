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

    def test_point_sources_rebind_only_object_space(self):
        from reatoon import osl_objects
        self.tv._IDENTITY_MAT16 = tuple(float(i % 5 == 0) for i in range(16))
        obj = self.graph('samplerInfo','pointObjY',0)[0]
        world = self.graph('samplerInfo','pointWorldZ',0)[0]
        self.assertEqual(obj[6] >> 24,9)
        self.assertEqual(obj[6] >> 20 & 7,2)
        self.assertEqual(world[6] >> 20 & 7,3)
        self.assertEqual(list(osl_objects.matrix_slots([obj,world])),[(0,0)])
        inv = tuple(range(16))
        spec = osl_objects.rebind({'rtx_proj_layers':(obj,world)}, (inv,None))
        self.assertEqual(spec['rtx_proj_layers'][0][0],inv)
        self.assertEqual(spec['rtx_proj_layers'][1],world)

    def test_planar_prefix_keeps_procedural_knots_and_only_one_destination(self):
        ramp = self.graph(dst=0)
        self.tv.values.update({'r.wrap':True,'r.projType':1})
        self.tv.links['r.image'] = ('image','outColor')
        self.tv._gpu_chain = lambda *args: list(ramp)
        self.tv.getAttr = lambda attr: tuple(range(16))
        program = self.graph('projection',dst=14)
        self.assertEqual(program[0][6],38<<24)
        self.assertEqual(program[0][0],tuple(range(16)))
        self.assertEqual(program[2:],ramp[1:])
        flags = program[1][6]
        self.assertEqual((flags >> 8 & 7) | (flags >> 4 & 8),14)
        self.tv.values['r.projType'] = 3
        with patch.object(gpu.direct_settings, 'unsupported'):
            self.assertEqual(self.graph('projection'), [])

    def test_projection_repeats_before_uv_wrap(self):
        identity = tuple(float(i % 5 == 0) for i in range(16))
        # Fractional U repeat and a five-degree rotation must remain
        # continuous at the boundary between projected UV tiles.
        angle = math.radians(5)
        c, s = math.cos(angle), math.sin(angle)
        place = gpu._row((.5, 1., 0., 0., 1., 0., c, s, 0., 0., 1., 1., 3.))
        folded, uv = gpu._projected_placement(identity, place)
        self.assertEqual(uv[0][:2], (1., 1.))
        for x in (-1.1, .99, 1.01, 2.):
            u = .5*(x*folded[0]+folded[12])+.5
            v = .5*(x*folded[1]+folded[13])+.5
            self.assertAlmostEqual(u, .5+c*(.25*(x+1)-.5))
            self.assertAlmostEqual(v, .5+s*(.25*(x+1)-.5))
        mirror = gpu._row((*place[0][:12], 7.))
        self.assertEqual(gpu._projected_placement(identity, mirror), (identity, mirror))

    def test_signed_normal_dot_without_lookup_texture(self):
        def extract(node,out_plug,parameters_only):
            self.assertTrue(parameters_only)
            return {'mat16':(0.,-1.,0.,0.)*4, 'dyn_flags':131072}
        self.tv._extract_world_proj_chain = extract
        row, = self.graph('aiDot','outValue',0)
        self.assertEqual(row[6],(9<<24)|131072)
        self.assertEqual(row[0][1],-1.)
        self.assertEqual(row[3:6],(-1,-1,-1))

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
