"""Exercise the Live Viewer transport and caches without starting Maya or DXR."""
import importlib.util
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import reatoon
from reatoon import post_process as pp, view_scope


class LiveEditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.cmds = cmds = Mock()
        cmds.ls.side_effect = lambda type: ['time1'] if type == 'time' else []
        cmds.listConnections.return_value = []
        cmds.currentTime.return_value = 160
        cmds.getAttr.return_value = 1.75
        cmds.undoInfo.return_value = True
        cmds.about.return_value = '2025'
        cmds.allNodeTypes.return_value = []
        self.views = Mock()
        api = SimpleNamespace(OpenMaya=Mock(), OpenMayaAnim=Mock(),
                              OpenMayaUI=SimpleNamespace(M3dView=self.views))
        self.vp = vp = Mock(_last_proxy_sig=(('proxy', 'aiStandIn', 'city.ass', False),),
                            _dirty=False, _drag_nodes=set(), _watchers_stale=False,
                            _TOON_NODE_TYPES=set(), _LIGHT_NODE_TYPES=set(), _MAYA_LIGHT_TYPES=set(),
                            _PROXY_INST_NODE_TYPES=set(), _IMAGER_NODE_TYPES=set(),
                            _last_include_maya_std=True, _scene_extras_synced=True)
        vp.dof_enabled.return_value = vp.lines_before_effects.return_value = False
        mods = {'maya': SimpleNamespace(cmds=cmds, api=api), 'maya.api': api,
                'PySide6': SimpleNamespace(QtCore=Mock(), QtWidgets=Mock())}
        for context in (patch.dict(sys.modules, mods), patch.object(reatoon, 'toon_viewport', vp, create=True),
                        patch.object(reatoon, 'maya_scene', Mock(load_settings=lambda: {}), create=True)):
            context.start()
            self.addCleanup(context.stop)
        spec = importlib.util.spec_from_file_location('reatoon._test_live', ROOT/'scripts/reatoon/live_viewer.py')
        self.live = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.live)
        self.session = s = self.live.Session('modelPanel4', '|camera|shape', 101, 1102, 640, 360)
        self.addCleanup(s.worker.shutdown)
        s.folder = self.folder
        s.process = Mock()
        s.process.poll.return_value = None

    @staticmethod
    def packet(vertices=0, instances=1, edges=0):
        return (struct.pack('<IQ', 0x52505604, 1) + bytes(960) +
                struct.pack('<QQ', vertices, instances) + bytes(60 * instances) +
                struct.pack('<Q', edges))

    def test_ass_shot_samples_once_and_keeps_original_when_first_frame_is_replaced(self):
        s = self.session
        def send(phase, index):
            root = s.scene_dir or s.folder
            if phase == 0:
                (root/'lineLayout').write_text('960')
            if phase == 1:
                (root/f'frame{index}').write_bytes(self.packet())
        s.send = Mock(side_effect=send)
        s.capture()
        self.vp.sync.assert_called_once_with(False)
        self.assertEqual(s.send.call_count, 2)
        self.assertFalse(s.still_stream)
        self.assertEqual((self.folder/'still').read_text(), '160')
        self.assertFalse((self.folder/'frame102').exists())
        (self.folder/'frame101').write_bytes(b'pose')
        self.assertEqual((self.folder/'instanceHold').read_bytes(), self.packet())
        self.cmds.refresh.assert_called_with(suspend=False)
        self.cmds.undoInfo.assert_called_with(stateWithoutFlush=True)
        s.scene_dir = self.folder/'scene1'
        s.scene_dir.mkdir()
        s.capture()
        self.vp.sync.assert_called_with(True)
        self.assertTrue((s.scene_dir/'instanceHold').is_file())

    def test_time_drivers_and_malformed_or_deforming_streams_do_not_share(self):
        s = self.session
        self.cmds.listConnections.return_value = ['driver']
        self.assertFalse(s._clock_free())
        (self.folder/'lineLayout').write_text('960')
        path = self.folder/'frame101'
        for data in (self.packet(vertices=1), self.packet(edges=1), self.packet(instances=2),
                     self.packet()[:-1], self.packet()+b'x'):
            path.write_bytes(data)
            self.assertFalse(s._hold_instances(self.folder))
        path.write_bytes(self.packet())
        for row in (('cache', 'gpuCache', 'city.abc'), ('proxy', 'aiStandIn', 'f.ass', True),
                    ('particles', 'instancer', ())):
            self.vp._last_proxy_sig = (row,)
            self.assertFalse(s._hold_instances(self.folder))

    def test_follow_while_playing_does_not_collect_geometry(self):
        s = self.session
        self.cmds.play.return_value = True
        s.check_drafts = Mock()
        settings = self.folder/'settings'
        seek = self.folder/'followFrame'
        settings.write_text('1 1 1')
        s.tick()
        self.assertEqual(seek.read_text(), '1 160')
        self.cmds.currentTime.return_value = 183
        s.seek_dirty = True
        s.tick()
        s.tick()
        self.assertEqual(seek.read_text(), '2 183')
        settings.write_text('1 1 0')
        s.seek_dirty = True
        s.tick()
        self.assertEqual(seek.read_text(), '2 183')
        s.check_drafts.assert_not_called()

    def test_viewer_backlog_preserves_last_camera_and_deduplicates_lens(self):
        s = self.session
        s.focus_dirty = False
        s.camera_revision = 1
        pending = self.folder/'camera1'
        pending.mkdir()
        s.send_camera = Mock()
        s.camera_dirty.add(0)
        s.lens_dirty.update((0, 1))
        s.sync_view()
        s.send_camera.assert_not_called()
        pending.rmdir()
        s.sync_view()
        s.sync_view()
        self.assertEqual(s.send_camera.call_count, 2)
        s.send_camera.assert_any_call(0)
        s.send_camera.assert_any_call(1, lens=True)

    def test_static_point_edits_refresh_hard_edges_including_after_style_toggle(self):
        s = self.session
        path = '|mesh|meshShape'
        s.object_slots, s.motion_kinds = {path: [3]}, {3: 0}
        s.still_stream = True
        s._watch_brushes = s.watch_materials = Mock()
        s.send_edit = Mock()
        s.bridge = Mock(side_effect=lambda *args: (self.folder/'shape.tmp').touch())
        self.vp._active_sgs, self.vp._sg_to_bucket_idx = {'sg'}, {'sg': 0}
        self.live.om.MFnMesh.return_value.getConnectedShaders.return_value = ([object()], [])
        self.live.om.MFnDependencyNode.return_value.name.return_value = 'sg'
        settings = {'hard_edges': False}
        target = {'settings': settings, 'objects': [path], 'shaders': []}
        graph = Mock(snapshot=lambda: [{'sets': [target]}], list_lines=lambda: ['line'],
                     list_merge_groups=lambda: [])
        with patch.object(reatoon, 'line_graph', graph, create=True), \
                patch.object(reatoon, 'rtx_ink', SimpleNamespace(_instance=None), create=True), \
                patch.object(reatoon, 'viewport', Mock(), create=True):
            s.update_line_styles()
            s.shape_dirty.add(path)
            s.sync_shapes()
            self.assertEqual(s.bridge.call_args.args[3], 9)
            s.send_edit.assert_not_called()
            settings['hard_edges'] = True
            s.update_line_styles()
            s.sync_shapes()
            s.send_edit.assert_called_once_with(12, f'101 1102\n3 0 -2 {path}')
            self.assertFalse(s.shape_dirty)
            self.assertFalse(s._stale_edges)
            s.bridge.assert_called_once()

    def test_static_slider_rgb_and_undo_preserve_real_key_samples(self):
        s = self.session
        cfg = pp.get_settings()
        self.cmds.keyframe.return_value = ['exposureCurve']
        self.cmds.getAttr.reset_mock()
        self.cmds.getAttr.side_effect = lambda plug, time: time / 1000.
        with patch.object(pp.anim, '_fields', {'exposure': ['fx.exposure']}), \
                patch.object(pp, '_current_settings', cfg):
            s.update_post()
            initial = s.fx_samples[:]
            self.assertEqual(self.cmds.getAttr.call_count, 1002)
            self.cmds.getAttr.reset_mock()
            cfg.update(contrast=2., gain=[1., 1.5, 2.])
            s.update_post()
            self.assertEqual(s.fx_samples[11::46], initial[11::46])
            self.assertEqual(set(s.fx_samples[12::46]), {2.})
            self.assertEqual(set(s.fx_samples[23::46]), {1.5})
            cfg.update(contrast=1., gain=[1., 1., 1.])
            s.update_post()
            self.assertEqual(s.fx_samples, initial)
            self.cmds.getAttr.assert_not_called()
            s.fx_dirty = True
            s.update_post()
            self.assertEqual(self.cmds.getAttr.call_count, 1002)

    def test_editor_focus_keeps_active_camera_in_multi_panel_layout(self):
        state = {'type': ['top', 'shot'], 'withFocus': 'scriptEditor', 'visiblePanels': ['top', 'shot']}
        self.cmds.getPanel.side_effect = lambda **flags: state[next(iter(flags))]
        self.views.active3dView.return_value.widget.return_value = 2
        self.views.getM3dViewFromModelPanel.side_effect = lambda p: Mock(widget=lambda: 2 if p == 'shot' else 1)
        self.assertEqual(view_scope.active_model_panel(), 'shot')
        state['withFocus'] = 'top'
        self.assertEqual(view_scope.active_model_panel(), 'top')


if __name__ == '__main__':
    unittest.main()
