import unittest

import numpy as np

from reatoon.retained_geometry import candidates, prepare_retained_topology


class WorkerMatrix(np.ndarray):
    """Fail if the rigid template sends a vertex or normal array through matmul."""

    def __matmul__(self, other):
        raise AssertionError("Rigid candidate dispatched a matrix product to BLAS")

    def __rmatmul__(self, other):
        raise AssertionError("Rigid candidate dispatched a matrix product to BLAS")


class RigidCandidateWorkerTests(unittest.TestCase):
    def setUp(self):
        self.vertices = np.array([[0., 0., 0.], [1., -.1, .2], [0., 1., 0.],
                                  [.2, 0., 1.], [1., 1., .15]])
        self.faces = np.array([[0, 1, 2], [0, 3, 1], [1, 4, 2]], np.int32)
        self.owners = np.array([0, 0, 0], np.int32)
        self.style = dict(wireframe=True, outline=True, selected_edges=True)

    def mesh(self, basis):
        matrix = np.eye(4)
        matrix[:3, :3] = basis
        matrix[3, :3] = [131.75, -238.5, .125]
        vertices = self.vertices @ basis + matrix[3, :3]
        return dict(vertices=vertices, faces=self.faces, triangles=self.faces,
                    triangle_faces=np.arange(len(self.faces), dtype=np.int32),
                    _world_matrix=matrix.view(WorkerMatrix), _deformable=False)

    def test_templates_match_float64_products_and_keep_edge_order(self):
        rotation = np.array([[.6, .8, 0.], [-.8, .6, 0.], [0., 0., 1.]])
        for basis in (rotation, np.diag([-2., 2., 2.]) @ rotation,
                      np.array([[2., .2, -.1], [.4, 1., .3], [0., -.1, .75]])):
            for warm in (False, True):
                with self.subTest(basis=basis.tolist(), warm=warm):
                    mesh = self.mesh(basis)
                    if warm:
                        prepare_retained_topology(mesh)
                    chosen = {0: [[0, 1]]}
                    ref = candidates(mesh, self.owners, [self.style], chosen)
                    cache = dict(evaluate_rigid=None)
                    data = candidates(mesh, self.owners, [self.style], chosen, cache)
                    self.assertIs(cache['rigid_template'], data)
                    for key in ('edge_ids', 'owners', 'dynamic', 'static_flags', 'outline_eligible', 'points'):
                        np.testing.assert_array_equal(data[key], ref[key])
                    self.assertEqual(data['local_points'].dtype, np.float64)
                    self.assertEqual(data['local_params'].dtype, np.float32)
                    self.assertTrue(data['local_points'].flags.c_contiguous)
                    self.assertTrue(data['local_params'].flags.c_contiguous)
                    translation = np.asarray(mesh['_world_matrix'])[3, :3]
                    points = (ref['points'] - translation) @ np.linalg.inv(basis)
                    np.testing.assert_allclose(data['local_points'], points, atol=2e-13, rtol=2e-13)
                    normal_matrix = basis.T * np.sign(np.linalg.det(basis))
                    for side in (0, 1):
                        normals = ref[f'normal{side}'].astype(np.float64) @ normal_matrix
                        lengths = np.linalg.norm(normals, axis=1, keepdims=True)
                        normalized = np.divide(normals, lengths, out=np.zeros_like(normals), where=lengths>1e-12)
                        np.testing.assert_allclose(data['local_params'][:,side,:3], normalized.astype(np.float32),
                                                   atol=2e-7, rtol=2e-7)

    def test_determinant_and_uniform_scale_cutoffs(self):
        for z in (0., 1e-12*(1.-1e-8), 1e-12, 1e-12*(1.+1e-8), -1.):
            basis = np.diag([1., 1., z])
            with self.subTest(z=z):
                expected = bool(abs(np.linalg.det(basis)) > 1e-12)
                data = candidates(self.mesh(basis), self.owners, [self.style], cache={'evaluate_rigid': None})
                self.assertEqual('local_points' in data, expected)

    def test_edited_rigid_mesh_reselects_flattened_and_folded_edges(self):
        points = np.array([[-1., -1., 0.], [0., -1., 0.], [1., -1., 0.],
                           [-1., 1., 0.], [0., 1., 0.], [1., 1., 0.]])
        faces = [[0, 1, 4, 3], [1, 2, 5, 4]]
        triangles = [[0, 1, 4], [0, 4, 3], [1, 2, 5], [1, 5, 4]]
        owners = [0, 0]
        for crease in (False, True):
            with self.subTest(crease=crease):
                style = [dict(outline=True, open_edges=True, crease=crease, crease_angle=25.)]
                mesh = dict(vertices=points.copy(), faces=faces, triangles=triangles,
                            triangle_faces=[0, 0, 1, 1], _world_matrix=np.eye(4), _deformable=False)
                cache = dict(evaluate_rigid=None, evaluate=None, evaluate_crease=None)
                initial = candidates(mesh, owners, style, cache=cache)
                self.assertIn('rigid_template', cache)
                self.assertEqual(len(initial['edge_ids']), 6)
                mesh['_deformable'] = True
                for height, expected in ((0., 6), (1., 7), (0., 6), (-1., 7)):
                    mesh['vertices'] = points.copy()
                    mesh['vertices'][[2, 5], 2] = height
                    reference = candidates(mesh, owners, style)
                    actual = candidates(mesh, owners, style, cache=cache)
                    self.assertEqual(len(actual['edge_ids']), expected)
                    for field in ('edge_ids', 'points', 'owners', 'dynamic', 'static_flags'):
                        np.testing.assert_array_equal(actual[field], reference[field])
        for y, expected in ((1.+4.9e-5, True), (1.+5.1e-5, False)):
            with self.subTest(y=y):
                basis = np.diag([1., y, 1.])
                data = candidates(self.mesh(basis), self.owners, [dict(self.style, crease=True)],
                                  cache={'evaluate_rigid': None})
                self.assertEqual('local_points' in data, expected)


if __name__ == '__main__':
    unittest.main()

