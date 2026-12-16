"""Run the Preview timer, Live map callbacks and upload contract without Maya."""
from concurrent.futures import Future
import ctypes
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import reatoon
from reatoon import view_scope


def load_module(name):
    path = ROOT / 'scripts' / 'reatoon' / (name + '.py')
    spec = importlib.util.spec_from_file_location('reatoon._test_' + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PreviewTests(unittest.TestCase):
    def use(self, context):
        self.addCleanup(context.stop)
        return context.start()

    def setUp(self):
        self.now = 1.
        self.panel = 'modelPanel4'
        self.cmds = cmds = Mock()
        cmds.getAttr.return_value = 1.5
        cmds.getPanel.return_value = [self.panel]
        cmds.modelEditor.return_value = 'reaPencilPreview'
        cmds.currentTime.return_value = 42.5
        cmds.play.return_value = False
        legacy = Mock()
        legacy.MFileIO.isReadingFile.return_value = False
        api = SimpleNamespace(OpenMaya=Mock(), OpenMayaUI=Mock(), OpenMayaAnim=Mock())
        self.view = view = api.OpenMayaUI.M3dView.getM3dViewFromModelPanel.return_value
        view.portWidth.return_value, view.portHeight.return_value = 36, 24
        self.camera = view.getCamera.return_value
        self.camera.fullPathName.return_value = '|カメラ|camShape'
        self.camera.inclusiveMatrix.return_value = tuple(np.eye(4).flat)
        self.proj = np.diag([2., 3., -1., 1.]).ravel()
        view.projectionMatrix.return_value = self.proj
        qt = SimpleNamespace(QtCore=Mock(), QtWidgets=Mock())
        self.buttons = qt.QtWidgets.QApplication.mouseButtons
        qt.QtCore.Qt.NoButton = self.buttons.return_value = 0
        self.use(patch.dict(sys.modules, {
            'maya': SimpleNamespace(cmds=cmds, api=api, OpenMaya=legacy),
            'maya.api': api, 'PySide6': qt}))
        for name in ('toon_viewport', 'gpu_line_engine', 'line_graph', 'preview_settings',
                     'maya_scene', 'viewport', 'line_parity', 'maya_brush_maps'):
            self.use(patch.object(reatoon, name, Mock(), create=True))
        reatoon.toon_viewport.configure_mock(_TOON_NODE_TYPES=set(), _LIGHT_NODE_TYPES=set(),
                                             _MAYA_LIGHT_TYPES=set(), _PROXY_INST_NODE_TYPES=set(),
                                             _IMAGER_NODE_TYPES=set())
        self.use(patch.object(reatoon, 'live_viewer', load_module('live_viewer'), create=True))
        self.use(patch.object(view_scope, 'active_model_panel', return_value=self.panel))
        self.scope = self.use(patch.object(view_scope, 'snapshots',
                                           return_value={self.panel: (False, True, ())}))
        self.module = module = load_module('rtx_ink')
        module.time = SimpleNamespace(monotonic=lambda: self.now)
        module.toon.NAME = 'reaPencilPreview'
        module.toon.rtx_enabled.return_value = False
        self.vp = vp = module.viewport
        vp._generation = vp._visibility_generation = vp._fast_target_revision = 1
        vp._exiting = vp._watchers_stale = False
        module.maya_scene._camera.side_effect = lambda *a: {'projection': 'perspective', 'near': .5}
        module.maya_scene.load_settings.return_value = {'supersample': 4}
        module.line_graph.snapshot.return_value = []
        module.maya_scene._tagged.return_value = []
        self.parity = module.line_parity
        self.parity.enabled.return_value = True
        self.parity.revision.return_value = 1
        self.parity.snapshot.return_value = ({'meshes': []}, {'supersample': 4})
        self.lib = lib = Mock()
        lib.rp_ink_bound.return_value = True
        lib.rp_ink_stats.return_value = b'0 0 0 0 0'
        self.data = np.arange(36 * 24 * 4, dtype=np.uint8).reshape(24, 36, 4)
        self.uploads = []
        def upload(panel, shader, ptr, size, width, height, eye):
            if panel:
                self.uploads.append((panel, ctypes.string_at(ptr, size), width, height, eye))
        lib.rp_ink_packet.side_effect = upload
        module.install(lib)
        self.addCleanup(module.uninstall)
        self.p = p = module._instance
        p.worker.shutdown()
        p.worker = Mock()
        p.worker.submit.side_effect = lambda *_: Future()
        p._watch_brushes = Mock()

    def tick(self, dt=.01):
        self.now += dt
        self.p.tick()
        self.assertFalse(self.p.error, self.p.error)

    def submit(self):
        self.tick()
        self.tick(.16)
        self.assertIsNotNone(self.p.ink_job)

    def complete(self):
        self.p.ink_job.set_result(self.data)
        self.tick()
        self.assertTrue(self.p.published)

    def test_non_rtx_upload_and_frame_matching(self):
        self.submit()
        self.p.worker.submit.assert_called_once_with(self.parity.render, *self.parity.snapshot.return_value)
        self.complete()
        self.tick(.3)
        self.assertEqual(self.uploads, [(self.panel.encode(), self.data.tobytes(), 36, 24, None)])
        self.assertTrue(self.module.bound(self.panel))
        self.assertFalse(self.module.bound('otherPanel'))
        name, frame, matrices = self.lib.rp_ink_exact_view.call_args.args
        self.assertEqual((name.decode(), frame), ('|カメラ|camShape', 42.5))
        self.assertEqual(tuple(matrices), tuple(np.eye(4).flat) + tuple(self.proj))
        self.view.scheduleRefresh.assert_called_once()
        self.assertEqual(self.p.worker.submit.call_count, 1)

    def test_edit_during_job_never_publishes_old_layer(self):
        self.submit()
        stale = self.p.ink_job
        self.vp._generation += 1
        self.tick()
        stale.set_result(self.data)
        self.tick()
        self.assertFalse(self.uploads)
        self.assertFalse(self.p.published)
        self.tick(.08)
        self.complete()
        self.assertEqual(self.parity.snapshot.call_count, 2)

    def test_pending_navigation_and_playback_do_not_block_retained_strokes(self):
        self.submit()
        self.complete()
        self.buttons.return_value = 1
        self.proj[8:10] = (.25, -.5)
        self.tick()
        self.assertFalse(self.module.bound(self.panel))
        self.lib.rp_ink_packet.assert_called_with(None, None, None, 0, 0, 0, None)
        self.tick(.3)
        self.assertIsNone(self.p.ink_job)
        self.buttons.return_value = 0
        self.tick()
        self.complete()
        self.assertEqual(self.parity.snapshot.call_count, 1)
        camera = self.p.worker.submit.call_args.args[1]['camera']
        np.testing.assert_allclose(camera['render_frustum'], [-.1875, .3125, -.25, 1/12])
        self.cmds.play.return_value = True
        self.tick()
        self.assertFalse(self.p.published)
        self.cmds.currentTime.return_value = 44
        self.tick()
        self.assertIsNone(self.p.ink_job)
        self.cmds.play.return_value = False
        self.submit()
        self.complete()
        self.assertEqual(self.parity.snapshot.call_count, 2)

    def test_isolation_orthographic_pan_and_hidden_polygons(self):
        self.module.maya_scene._camera.side_effect = lambda *a: {'projection': 'orthographic'}
        self.proj[12:14] = (.25, -.5)
        self.p.dag_meshes = lambda: {'|a|mesh': 1, '|b|mesh': 2}
        self.scope.return_value[self.panel] = (True, True, ('|a',))
        self.submit()
        self.complete()
        kwargs = self.parity.snapshot.call_args.kwargs
        self.assertEqual(kwargs['mesh_filter'], ('|a|mesh',))
        np.testing.assert_allclose(kwargs['camera_override']['render_frustum'], [-.625, .375, -1/6, .5])
        self.scope.return_value[self.panel] = (True, False, ())
        self.submit()
        self.assertEqual(self.parity.snapshot.call_args.kwargs['mesh_filter'], ())

    def test_visibility_target_and_map_callbacks_each_refresh(self):
        self.submit()
        self.complete()
        for update in (lambda: setattr(self.vp, '_visibility_generation', 2),
                       lambda: setattr(self.vp, '_fast_target_revision', 2),
                       lambda: setattr(self.parity.revision, 'return_value', 2),
                       lambda: self.p._invalidate_maps({'fileUUID'}),
                       lambda: setattr(self.p, 'ink_signature', None)):
            update()
            self.tick()
            self.assertFalse(self.p.published)
            self.tick(.09)
            self.complete()
        self.assertEqual(self.parity.snapshot.call_count, 6)

    def test_mode_switch_cancels_queued_work(self):
        self.submit()
        job = self.p.ink_job
        self.p.advance = Mock()
        self.parity.enabled.return_value = False
        self.tick()
        self.p.advance.assert_called_once()
        self.assertTrue(job.cancelled())
        self.assertIsNone(self.p._panel_snapshot)
        self.assertFalse(self.module.bound(self.panel))

    def test_new_set_map_replacement_and_undo(self):
        self.submit()
        self.complete()
        style = {'brush_maps': {'color': {'node': 'file1'}}}
        target = {'node': 'newLineSet', 'settings': style}
        self.module.line_graph.snapshot.return_value = [{'sets': [target]}]
        self.vp._watchers_stale = True
        self.vp._fast_target_revision += 1
        self.submit()
        self.vp._watch_scene.assert_called_once()
        self.vp._watchers_stale = False
        self.p._watch_brushes.assert_called_with(
            [{'supersample': 4}, dict(style, supersample=4)], [target])
        self.complete()
        self.p._file_watch = Mock()
        self.p._file_watch.poll.return_value = {'file1'}
        self.p._file_check = 0.
        self.submit()
        self.p._file_watch.poll.assert_called_with(self.cmds)
        self.assertFalse(self.p.published)
        # Undo removes the new set while its replacement texture is in flight.
        self.vp._generation += 1
        self.module.line_graph.snapshot.return_value = []
        self.p.ink_job.set_result(self.data)
        self.tick()
        self.assertFalse(self.p.published)
        self.tick(.09)
        self.p._watch_brushes.assert_called_with([{'supersample': 4}], [])
        self.complete()

    def test_disabling_lines_drops_layer_and_refreshes_panel(self):
        self.submit()
        self.complete()
        self.view.scheduleRefresh.reset_mock()
        self.module.prefs.lines_enabled.return_value = False
        self.tick(.25)
        self.assertFalse(self.module.bound(self.panel))
        self.assertIsNone(self.p._panel_snapshot)
        self.view.scheduleRefresh.assert_called_once()
        self.module.prefs.lines_enabled.return_value = True
        self.submit()
        self.complete()
        self.assertTrue(self.module.bound(self.panel))


if __name__ == '__main__':
    unittest.main()
