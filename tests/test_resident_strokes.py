import unittest
import numpy as np
from reatoon.gpu_line_engine import vector_packet, VectorLayout


class ResidentStrokeTests(unittest.TestCase):
    def packet(self, eye, layout=None, **options):
        mesh = dict(name='fold', vertices=[[0,0,0],[1,0,0],[0,1,0],[0,0,1]],
                    faces=[[0,1,2],[1,0,3]], triangles=[[0,1,2],[1,0,3]],
                    triangle_faces=[0,1],material_ids=[0,0])
        cfg = dict(width=128,height=128,outline=True,open_edges=False,
                   crease=False,intersections=False,hard_edges=False,
                   _world_strokes=True,triangle_outlines=True)
        cfg.update(options)
        return vector_packet(dict(camera=dict(position=eye),meshes=[mesh]),cfg,layout)

    def test_both_sides_of_fold_use_identical_packet(self):
        a = self.packet([2,3,4])
        b = self.packet([2,-3,4])
        np.testing.assert_array_equal(a,b)
        self.assertEqual(int(a.view('<u4')[0]),0x42525632)
        self.assertEqual(int(a.view('<u4')[1]),1)
        np.testing.assert_array_equal(a.view('<f4')[4:8],[0,0,0,1])

    def test_open_edges_are_unconditional(self):
        data = self.packet([1,2,3],outline=False,open_edges=True)
        self.assertEqual(int(data.view('<u4')[1]),4)
        self.assertTrue(np.all(data.view('<f4')[4:52:12]==10))


    def test_editable_fold_references_both_incident_triangles(self):
        layout = VectorLayout()
        data = self.packet([2,3,4],layout=layout,_edit_points=True)
        offset,n = layout.point_ranges['fold']
        self.assertEqual(n,4)
        row=data.view('<u4')[4:16]
        self.assertEqual(data.view('<f4')[4],20)
        self.assertEqual(list(row[[4,8,5,9]]),[offset+i*12 for i in range(4)])
        self.assertNotEqual(row[6],row[10])
        self.assertLessEqual(offset+48,data.nbytes)
