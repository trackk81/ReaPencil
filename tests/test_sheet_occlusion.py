import unittest

import numpy as np

from reatoon.sheet_occlusion import make_sheet, pack_sheets


def grid_mesh(cells):
    keys = sorted({(x + dx, y + dy) for x, y in cells
                   for dx, dy in ((0, 0), (1, 0), (1, 1), (0, 1))})
    vertices = np.array([(x, y, 0.) for x, y in keys])
    indices = {key: index for index, key in enumerate(keys)}
    triangles = []
    for x, y in cells:
        a, b, c, d = (indices[x + dx, y + dy] for dx, dy in ((0, 0), (1, 0), (1, 1), (0, 1)))
        triangles.extend(((a, b, c), (a, c, d)))
    return vertices, np.array(triangles, dtype=np.int32)


def covered_in_xy(sheet, point):
    local = np.array(point) - sheet.center[:2]
    winding = 0
    for u0, v0, u1, v1 in sheet.edges:
        side = (u1 - u0) * (local[1] - v0) - (v1 - v0) * (local[0] - u0)
        if v0 <= local[1] < v1 and side > 0:
            winding += 1
        elif v1 <= local[1] < v0 and side < 0:
            winding -= 1
    return winding != 0


class SheetOcclusionTests(unittest.TestCase):
    def test_hole_and_concavity_survive_boundary_extraction(self):
        ring = {(x, y) for x in range(3) for y in range(3)} - {(1, 1)}
        for cells in (ring, {(0, 0), (0, 1), (1, 0)}):
            vertices, triangles = grid_mesh(cells)
            for order in (triangles, triangles[:, ::-1]):
                sheet = make_sheet(vertices, order, 7)
                self.assertIsNotNone(sheet)
                self.assertEqual(sheet.axis, 2)
                self.assertTrue(covered_in_xy(sheet, (.5, .5)))
                self.assertTrue(covered_in_xy(sheet, (.5, 1.5)))
                self.assertFalse(covered_in_xy(sheet, (1.5, 1.5)))
                self.assertFalse(covered_in_xy(sheet, (4., 4.)))

    def test_invalid_nonmanifold_and_curved_inputs_are_skipped(self):
        vertices, triangles = grid_mesh({(0, 0)})
        cases = [(vertices, triangles.astype(float)),
                 (vertices, np.array([[0, 1, 4]])),
                 (vertices, np.vstack((triangles, triangles[0]))),
                 (vertices, np.vstack((triangles, triangles[:, ::-1])))]
        bad = vertices.copy()
        bad[0, 1] = np.nan
        cases.append((bad, triangles))
        bent = vertices.copy()
        bent[0, 2] = .1
        cases.append((bent, triangles))
        for points, faces in cases:
            self.assertIsNone(make_sheet(points, faces, 0))

    def test_rebuild_uses_current_world_positions_and_measured_thickness(self):
        vertices, triangles = grid_mesh({(0, 0)})
        initial = make_sheet(vertices, triangles, 3)
        vertices[:, 0] += 40
        vertices[0, 2] += 2e-6
        updated = make_sheet(vertices, triangles, 3)
        self.assertIsNotNone(updated)
        self.assertNotEqual(initial.center[0], updated.center[0])
        np.testing.assert_array_less(updated.lo, vertices.min(axis=0))
        np.testing.assert_array_less(vertices.max(axis=0), updated.hi)
        signed = (vertices - updated.center) @ updated.normal
        self.assertGreaterEqual(updated.error, np.abs(signed).max())
        np.testing.assert_array_equal(initial.center, [.5, .5, 0])
        vertices[0, 2] = .3
        self.assertIsNone(make_sheet(vertices, triangles, 3))

    def test_stackless_atlas_layout_and_empty_reset(self):
        vertices, triangles = grid_mesh({(0, 0)})
        owners = [7, 0, 29]
        sheets = [make_sheet(vertices + [4. * i, 0, 0], triangles, owner)
                  for i, owner in enumerate(owners)]
        nodes, planes, edges = pack_sheets(sheets)
        self.assertEqual(nodes.shape, (5, 2, 4))
        self.assertEqual(planes.shape, (3, 3, 4))
        self.assertEqual(edges.shape, (12, 4))
        self.assertEqual(int(nodes[0, 0, 3]), len(nodes))
        np.testing.assert_array_equal(planes[:, 0, 3], owners)
        for buf in (nodes, planes, edges):
            self.assertTrue(buf.flags.c_contiguous)
            self.assertEqual(buf.dtype, np.float32)
        for s in sheets:
            node = 0
            hits = []
            while node < len(nodes):
                low, high = nodes[node]
                if np.any(s.center < low[:3]) or np.any(s.center > high[:3]):
                    self.assertGreater(int(low[3]), node)
                    node = int(low[3])
                    continue
                leaf = int(high[3]) - 1
                if leaf >= 0:
                    hits.append(int(planes[leaf, 0, 3]))
                    start, count, axis, tol = planes[leaf, 2]
                    np.testing.assert_array_equal(edges[int(start):int(start + count)], s.edges)
                    self.assertEqual(int(axis), 2)
                    self.assertGreater(tol, 0)
                node += 1
            self.assertEqual(hits, [s.owner])
        self.assertEqual([a.shape for a in pack_sheets([None])], [(0, 2, 4), (0, 3, 4), (0, 4)])
        with self.assertRaises(ValueError):
            pack_sheets([sheets[0], sheets[0]])


if __name__ == '__main__':
    unittest.main()
