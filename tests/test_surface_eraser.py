"""Surface eraser regression checks using numeric geometry and a disposable Maya stub."""
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import numpy as np


class EraserTests(unittest.TestCase):
    def setUp(self):
        # Avoid importing Maya or installing stubs into reatoon for other tests.
        package = ModuleType('_eraser_test')
        package.__path__ = [str(Path(__file__).resolve().parents[1] / 'scripts' / 'reatoon')]
        self.lines = package.surface_lines = Mock()
        self.viewport = package.viewport = SimpleNamespace(_gpu_scene=None)
        self.cmds, self.om = Mock(), Mock()
        self.matrix, self.width = np.eye(4), 100
        model_view = MagicMock()
        model_view.__mul__.side_effect = lambda projection: projection
        model_view.inverse.return_value = np.eye(4)
        self.view = Mock()
        self.view.modelViewMatrix.return_value = model_view
        self.view.projectionMatrix.side_effect = lambda: self.matrix
        self.view.portWidth.side_effect = lambda: self.width
        self.view.portHeight.return_value = 100
        self.om.MFnCamera.return_value.isOrtho.return_value = False
        ui = Mock()
        ui.M3dView.active3dView.return_value = self.view
        modules = patch.dict(sys.modules, {
            package.__name__: package, 'maya': SimpleNamespace(cmds=self.cmds),
            'maya.api': SimpleNamespace(OpenMaya=self.om, OpenMayaUI=ui),
        })
        modules.start()
        self.addCleanup(modules.stop)
        from _eraser_test import surface_eraser as eraser
        self.e = eraser
        eraser._state.update(shape='mesh', set='ink', radius=10.)
        self.faces = [[0, 1, 2]]
        world = np.array([[-.8, 0, 0], [.8, 0, 0], [0, .8, 0]])
        self.lines._evaluated.return_value = (Mock(), dict(level=0, faces=self.faces, world_points=world))
        self.record = dict(node='stroke', line='line', style='ink', version=2, level=0,
                           topology=eraser.strokes.topology_key(self.faces),
                           ids=[[0, 1, 2], [0, 1, 2]], weights=[[1, 0, 0], [0, 1, 0]],
                           brush=dict(pressure_values=[.1, .9], u=[.2, .8]))
        self.lines.records.return_value = {'mesh': [self.record]}
        self.lines.create.return_value = 'newStroke'
        self.lines._hit.return_value = ([0, 1, 2], [.5, .5, 0.])

    def test_press_hashes_once_and_drag_reuses_projection_until_view_changes(self):
        records = self.lines.records.return_value['mesh']
        records.extend([dict(self.record, node='other'), dict(self.record, style='other'),
                        dict(self.record, level=1), dict(self.record, topology='stale')])
        e = self.e
        with patch.object(e.strokes, 'topology_key', wraps=e.strokes.topology_key) as topology, \
                patch.object(e, '_screen', wraps=e._screen) as screen:
            e._press((0, 0))
            e._drag((90, 0))
            self.assertEqual(topology.call_count, 1)
            self.cmds.getAttr.assert_not_called()
            self.assertEqual(screen.call_count, 2)
            self.width = 200
            e._erase_at((0, 0))
            self.assertEqual(screen.call_count, 4)
            self.matrix[3, 3] = 2.
            e._erase_at((0, 0))
            self.assertEqual(screen.call_count, 6)
        self.lines._hit.assert_not_called()
        self.cmds.setAttr.assert_not_called()
        e._close()
        self.assertTrue(all('projection' not in entry for entry in e._state['entries']))

    def test_visible_split_preserves_pressure_and_undo_and_reprojects_new_fragments(self):
        e = self.e
        e._press((50, 50))
        self.lines.create.assert_called_once()
        records = {call.args[0]: json.loads(call.args[1]) for call in self.cmds.setAttr.call_args_list}
        left, right = records['stroke.bindings'], records['newStroke.bindings']
        for value in (left, right):
            self.assertFalse({'node', 'style', 'line', 'points', 'normals'} & value.keys())
            self.assertTrue(value['brush']['preserve_domain'])
        np.testing.assert_allclose(left['brush']['pressure_values'], [.1, .4])
        np.testing.assert_allclose(right['brush']['pressure_values'], [.6, .9])
        np.testing.assert_allclose(left['brush']['u'], [.2, .425])
        np.testing.assert_allclose(right['brush']['u'], [.575, .8])
        self.assertEqual(self.record['brush'], dict(pressure_values=[.1, .9], u=[.2, .8]))
        with patch.object(e, '_screen', wraps=e._screen) as screen:
            e._erase_at((0, 0))
            e._erase_at((0, 1))
            self.assertEqual(screen.call_count, 2)
        e._close()
        e._close()
        self.assertEqual([call.kwargs for call in self.cmds.undoInfo.call_args_list],
                         [dict(openChunk=True, chunkName='Erase ReaPencil Surface Strokes'),
                          dict(closeChunk=True)])

    def test_visibility_is_not_cached_and_foreground_mesh_protects_stroke(self):
        live = self.viewport._gpu_scene = Mock(empty=False, scene={'meshes': [{'name': 'mesh'}, {'name': 'blocker'}]})
        hit = self.lines._hit.return_value
        self.lines._hit.return_value = None
        self.e._press((50, 50))
        live.gpu.nearest_mesh.assert_not_called()
        self.lines._hit.return_value = hit
        live.gpu.nearest_mesh.return_value = np.array([], dtype=int)
        self.assertEqual(self.e._erase_at((50, 50)), 0)
        live.gpu.nearest_mesh.return_value = np.array([1])
        self.assertEqual(self.e._erase_at((50, 50)), 0)
        self.cmds.setAttr.assert_not_called()
        live.gpu.nearest_mesh.return_value = np.array([0])
        self.assertEqual(self.e._erase_at((50, 50)), 1)
        self.assertEqual(live.gpu.nearest_mesh.call_count, 3)
        self.e._close()

    def test_triangle_counts_expire_at_next_press(self):
        self.om.MPoint.side_effect = lambda *xyz: np.asarray(xyz)
        path, evaluated = self.lines._evaluated.return_value
        path.inclusiveMatrixInverse.return_value = 1.
        fn = evaluated['fn'] = Mock()
        fn.getClosestPoint.return_value = (SimpleNamespace(x=0., y=0., z=0.), 0)
        fn.getTriangles.return_value = ([1], [0, 1, 2])
        fn.getPolygonTriangleVertices.return_value = [0, 1, 2]
        fn.getPoint.side_effect = lambda i: SimpleNamespace(**dict(zip('xyz', evaluated['world_points'][i])))
        for _ in range(2):
            self.e._press((0, 0))
            for _ in range(3):
                ids, weights = self.e._binding((0., 0., 0.))
                self.assertEqual(ids, [0, 1, 2])
                np.testing.assert_allclose(weights, [.5, .5, 0.], atol=1e-12)
            self.e._close()
        self.assertEqual(fn.getTriangles.call_count, 2)


if __name__ == '__main__':
    unittest.main()
