"""Compare live point updates with the MPoint * MMatrix operation used by the exporter."""
import sys
import unittest
from pathlib import Path

import numpy as np

try:
    from maya.api import OpenMaya as om
except ImportError:
    om = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))


@unittest.skipIf(om is None, 'Requires Maya Python')
class WorldPointsTests(unittest.TestCase):
    def test_exact_native_coordinates_across_transforms(self):
        from reatoon.gpu_viewport import _world_points

        rng = np.random.default_rng(47)
        local = rng.normal(size=(256, 3))
        matrix = np.eye(4)
        matrix[:3, :3] = [[.73, -.26, 1.03], [.17, -1.34, .07], [-.53, .18, 1.16]]
        for precision in (np.float32, np.float64):
            points = local.astype(precision)
            for offset in ([1e-8, -.42, .61], [315.2, -1.7e7, 283.4]):
                with self.subTest(precision=precision, offset=offset):
                    matrix[3, :3] = offset
                    maya_matrix = om.MMatrix(matrix.reshape(-1).tolist())
                    expected = np.asarray([om.MPoint(*p)*maya_matrix for p in points])[:, :3]
                    np.testing.assert_array_equal(_world_points(points, matrix), expected)


@unittest.skipIf(om is None, 'Requires Maya Python')
class LiveTriangulationTests(unittest.TestCase):
    def setUp(self):
        from reatoon.gpu_viewport import LiveScene
        self.live = LiveScene.__new__(LiveScene)
        self.original = np.array([[0, 1, 2], [0, 2, 3]], np.int32)
        self.flipped = np.array([[0, 1, 3], [1, 2, 3]], np.int32)
        self.faces = np.array([[0, 1, 2, 3]], np.int32)
        self.parents = np.zeros(2, np.int32)
        self.mesh = dict(triangles=self.original.copy(), faces=self.faces,
                         triangle_faces=self.parents, _gpu_topology={}, _has_rigid_edge_template=True)
        self.live.scene = {'meshes': [self.mesh]}
        self.live.retriangulated_meshes = set()
        self.live._pending_triangle_uploads = set()

    def test_changed_quad_diagonal_keeps_face_ids_and_dirties_triangle_caches(self):
        polygon = lambda: ([4], self.faces.ravel())
        self.mesh['_brush_map_uvs'] = {'map1': {}}
        self.mesh['_preview_map_intersector'] = object()
        self.assertTrue(self.live._refresh_triangles(0, self.flipped, self.parents, polygon))
        np.testing.assert_array_equal(self.mesh['triangles'], self.flipped)
        self.assertIs(self.mesh['triangle_faces'], self.parents)
        self.assertNotIn('_gpu_topology', self.mesh)
        self.assertNotIn('_brush_map_uvs', self.mesh)
        self.assertNotIn('_preview_map_intersector', self.mesh)
        self.assertFalse(self.mesh['_has_rigid_edge_template'])
        self.assertEqual(self.live.retriangulated_meshes, {0})
        self.assertEqual(self.live._pending_triangle_uploads, {0})
        self.assertFalse(self.live._refresh_triangles(0, self.flipped, self.parents, polygon))

    def test_replaced_polygon_with_same_counts_requires_a_structural_rebuild(self):
        with self.assertRaisesRegex(ValueError, 'polygon connectivity'):
            self.live._refresh_triangles(0, self.flipped, self.parents, lambda: ([4], [1, 0, 2, 3]))
        np.testing.assert_array_equal(self.mesh['triangles'], self.original)
        self.assertTrue(self.mesh['_has_rigid_edge_template'])
        self.assertFalse(self.live._pending_triangle_uploads)

    def test_active_gpu_alpha_preserves_old_binding_until_rebuilt(self):
        self.mesh['_gpu_alpha'] = {'groups': [{'mask': 1}]}
        with self.assertRaisesRegex(ValueError, 'Alpha contour'):
            self.live._refresh_triangles(0, self.flipped, self.parents, lambda: ([4], self.faces.ravel()))
        np.testing.assert_array_equal(self.mesh['triangles'], self.original)

    def test_cpu_cutout_rebuilds_only_if_bound_source_triangles_change(self):
        import hashlib
        from unittest.mock import Mock
        self.mesh['alpha_boundary'] = True
        self.mesh['_alpha_binding'] = {'source_triangulation': hashlib.sha256(self.original).digest()}
        fn = Mock()
        fn.getTriangles.return_value = ([2], self.original.ravel())
        self.assertFalse(self.live._refresh_maya_triangles(0, fn))
        fn.getTriangles.return_value = ([2], self.flipped.ravel())
        with self.assertRaisesRegex(ValueError, 'Alpha cutout'):
            self.live._refresh_maya_triangles(0, fn)


class DirectPointAnimationTests(unittest.TestCase):
    def test_animated_point_shapes_keep_cold_edge_selection_as_quads_fold(self):
        from reatoon.retained_geometry import candidates
        mesh = dict(faces=[[0, 1, 2, 3]], triangles=[[0, 1, 2], [0, 2, 3]], triangle_faces=[0, 0],
                    _world_matrix=np.eye(4), _deformable=True, _animated_tweaks=True)
        for crease in (True, False):
            style = [dict(outline=True, open_edges=True, crease=crease)]
            cache = dict(evaluate_rigid=None, evaluate=None, evaluate_crease=None)
            for height, expected in ((0., 4), (.4, 5), (0., 4)):
                mesh['vertices'] = np.array([[0., 0., 0.], [1., 0., height], [1., 1., 0.], [0., 1., 0.]])
                reference = candidates(mesh, [0], style)
                actual = candidates(mesh, [0], style, cache=cache)
                self.assertEqual(len(actual['edge_ids']), expected)
                np.testing.assert_array_equal(actual['edge_ids'], reference['edge_ids'])
                np.testing.assert_array_equal(actual['points'], reference['points'])
