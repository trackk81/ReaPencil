"""Invariants shared by the original surface brush and its interactive fast path."""
import unittest
import numpy as np

from reatoon import surface_strokes as ink


def reference(points):
    eps = max(1e-8, float(np.max(np.abs(points)))*np.finfo(np.float32).eps*8)
    tolerance = max(eps, float(np.max(np.ptp(points, axis=0)))*1e-5)
    ids = [0]
    for i in range(1, len(points)-1):
        if np.linalg.norm(points[i]-points[ids[-1]]) > tolerance:
            ids.append(i)
    if len(ids)>1 and np.linalg.norm(points[-1]-points[ids[-1]]) <= tolerance:
        ids.pop()
    ids.append(len(points)-1)
    return ids


def reference_neighbors(p):
    eps = max(1e-8, float(np.max(np.abs(p)))*np.finfo(np.float32).eps*8)
    out = []
    for i in range(len(p)-1):
        a, b = max(0,i-1), min(len(p)-1,i+2)
        while a>0 and np.linalg.norm(p[i]-p[a])<=eps:
            a -= 1
        while b<len(p)-1 and np.linalg.norm(p[i+1]-p[b])<=eps:
            b += 1
        out.append([p[a],p[b]])
    return np.array(out)


def stroke(ids=(0, 1, 2)):
    return dict(ids=[list(ids)]*3, weights=[[.2,.3,.5], [.1,.2,.7], [.3,.6,.1]],
                brush=dict(pressure_values=[.1,.9,.3],u=[0.,.4,1.]))


class MotionTests(unittest.TestCase):
    def test_joins_and_original_indices(self):
        rng = np.random.default_rng(497)
        for n in (2, 3, 12, 57, 130):
            for magnitude in (0., 1., 1000.):
                for scale in (0., 1e-8, 1e-6, .0004, 1.):
                    d = rng.normal(size=(n,3))*scale
                    d[::4] = 0.
                    p = d.cumsum(axis=0)+magnitude
                    expected = reference(p)
                    np.testing.assert_array_equal(ink.preview_samples(p),expected)
                    np.testing.assert_array_equal(ink.neighbor_points(p),reference_neighbors(p))
                    pairs, neighbors = ink.preview_geometry(dict(points=p))
                    np.testing.assert_array_equal(pairs,np.array([expected[:-1],expected[1:]]).T)
                    np.testing.assert_array_equal(neighbors,reference_neighbors(p[expected]))

    def test_animation_rewind_and_cache(self):
        strokes = [stroke(),stroke((1,3,2))]
        mesh = dict(_surface_strokes=strokes)
        ink.prepare_bindings(mesh)
        for bend in (0., .5, 1., .125, 0.):
            vertices = np.array([[1,0,0],[1,1,bend],[0,1,2*bend],[0,0,0]],float)
            ink.update(mesh,vertices)
            for s in strokes:
                self.assertNotIn('_preview_geometry',s)
                tri = vertices[s['ids']]
                expected = (tri*s['weights'][:,:,None]).sum(axis=1)
                np.testing.assert_array_equal(s['points'],expected)
                self.assertEqual(s['brush'],stroke()['brush'])
                pairs, neighbors = ink.preview_geometry(s,True)
                self.assertIs(ink.preview_geometry(s,True)[1],neighbors)
                np.testing.assert_array_equal(neighbors,reference_neighbors(expected))
                self.assertFalse(s['ids'].flags.writeable)

    def test_replaced_reordered_and_removed_bindings(self):
        v = np.eye(4,3)
        for change in ("replace","reverse","undo","edit"):
            lines = [stroke(),stroke((1,3,2))]
            mesh = dict(_surface_strokes=lines)
            ink.prepare_bindings(mesh)
            if change == "replace":
                lines[0] = stroke((2,3,0))
            elif change == "reverse":
                lines.reverse()
            elif change == "undo":
                lines.pop()
            else:
                lines[1]['weights'] = [[0,0,1]]*3
            ink.update(mesh,v)
            self.assertNotIn('_surface_batch',mesh)
            for s in lines:
                np.testing.assert_array_equal(s['points'], (v[np.asarray(s['ids'])] *
                                                         np.asarray(s['weights'])[:,:,None]).sum(axis=1))

    def test_bad_coordinates_and_degenerate_normals(self):
        self.assertTrue(ink.valid_binding(stroke(),3))
        for key,value in [('ids',[[0,-1,1]]*3),('ids',[[0,1,3]]*3),
                          ('ids',[[0.,.1,1.]]*3),('weights',[[1,0,np.nan]]*3),
                          ('weights',[[.1,.3,.2]]*3),('weights',[[1.,0.]]*3)]:
            self.assertFalse(ink.valid_binding(dict(stroke(),**{key:value}),3))
        s = stroke()
        ink.update(dict(_surface_strokes=[s]),np.zeros((3,3)))
        np.testing.assert_array_equal(s['normals'],np.zeros((3,3)))

    def test_chunk_boundary_and_duplicate_style_names(self):
        s = dict(ids=[[0,1,2]]*65537,weights=[[.3,.2,.5]]*65537,line='L',style='set')
        mesh = dict(_surface_strokes=[s])
        ink.prepare_bindings(mesh)
        ink.update(mesh,np.eye(3))
        np.testing.assert_allclose(s['points'][-2:],[[.3,.2,.5]]*2)
        self.assertEqual(ink.for_pass(mesh,dict(line='L',style_nodes=['A','set','set']))[0][1],1)
