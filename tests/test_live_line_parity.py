"""Exercise Live's CPU transport and editing paths with a mock Maya host."""
import unittest
from unittest.mock import Mock, patch

import numpy as np

if __package__:
    from . import test_live_edits as host
else:
    import test_live_edits as host


class LiveLineParityTests(unittest.TestCase):
    def setUp(self):
        host.LiveEditTests.setUp(self)
        self.graph = Mock()
        self.graph.snapshot.return_value = []
        self.viewport = Mock(_fast_target_revision=0, _visibility_generation=0)
        self.parity = Mock()
        self.parity.enabled.return_value = True
        self.parity.revision.return_value = 0
        self.parity.snapshot.side_effect = lambda _cam, w, h, _aspect, **kw: (
            dict(meshes=[], frame=0.0), dict(width=w, height=h))
        self.parity.render.side_effect = lambda scene, settings: np.full(
            (settings['height'], settings['width'], 4), int(scene['frame']), dtype=np.uint8)
        host.reatoon.maya_scene._tagged.return_value = []
        for context in (patch.object(host.reatoon, 'viewport', self.viewport, create=True),
                        patch.object(host.reatoon, 'line_graph', self.graph, create=True),
                        patch.object(self.live, 'line_parity', self.parity)):
            context.start()
            self.addCleanup(context.stop)
        self.live.QtWidgets.QApplication.mouseButtons.return_value = self.live.QtCore.Qt.NoButton
        s = self.session
        s.last, s.width, s.height = 103, 28, 16
        s.cameras.append('|other|shape')
        s.scene_version = 3

    def request(self, frame=101, camera=0, playing=False, vector=False, version=3):
        (self.folder/'pencil').write_text(f'{camera} {frame} {int(playing)} {int(vector)} {version}')
        self.session.ink_tick()

    def complete(self):
        self.session.ink_job.result(timeout=3)
        self.session.ink_tick()

    def test_default_for_plain_and_mapped_and_legacy_fallback_for_explicit_fast(self):
        styles = [{}, {'brush_preset': 1}, {'brush_maps': {'size': {'uuid': 'x'}}},
                  {'feature_brushes': {'crease': {'width_profile': [1]}}}]
        for style in styles:
            self.assertEqual(self.live._preferred_line_mode([style], False, 640), 2)
        self.parity.enabled.return_value = False
        self.assertEqual([self.live._preferred_line_mode([s], False, 640)
                          for s in styles], [0, 1, 1, 2])

    def test_playback_prefetch_wraps_once_and_reuses_completed_packets(self):
        s = self.session
        self.request(frame=102, playing=True)
        for frame in (102, 103, 101):
            self.assertEqual(s.ink_target, (1, frame))
            self.complete()
            self.assertEqual((self.folder/'ink1'/str(frame)).read_bytes(), bytes([frame])*28*16*4)
        self.assertEqual((self.folder/'inkState').read_text(), '1 0 3 0 0 3')
        self.request(frame=103)
        self.assertIsNone(s.ink_job)
        self.assertEqual(self.parity.snapshot.call_count, 3)
        self.assertEqual(self.parity.render.call_count, 3)
        self.assertEqual(s.ink_done, {101, 102, 103})
        self.request(frame=103, camera=1, version=2)
        self.assertEqual(s.ink_serial, 1)
        self.request(frame=103, camera=1)
        self.complete()
        self.assertEqual((self.folder/'inkState').read_text(), '2 1 1 0 0 3')
        self.assertEqual(self.parity.snapshot.call_args.args, ('|other|shape', 28, 16, 1.75))

    def test_share_single_layer_only_for_verified_hold(self):
        (self.folder/'instanceHold').touch()
        self.request(frame=102, playing=True)
        self.complete()
        self.assertEqual((self.folder/'inkState').read_text(), '1 0 3 0 1 3')
        self.assertEqual((self.folder/'ink1'/'101').read_bytes(), bytes([102])*28*16*4)
        self.assertIsNone(self.session.ink_job)
        self.cmds.listConnections.return_value = ['driver']
        self.assertFalse(self.session._static_line_range())

    def test_edit_during_worker_drops_stale_result_and_rerenders_current_only(self):
        s = self.session
        self.request(frame=103)
        s.ink_job.result(timeout=3)
        self.viewport._visibility_generation += 1
        s.ink_tick()
        self.assertFalse((self.folder/'ink1'/'103').exists())
        self.complete()
        self.assertEqual(s.ink_done, {103})
        self.assertEqual(s.ink_serial, 2)
        self.viewport._fast_target_revision += 1
        s.ink_tick()
        self.complete()
        self.parity.revision.return_value += 1
        s.ink_tick()
        self.complete()
        self.assertEqual((self.folder/'inkState').read_text(), '4 0 1 0 0 3')
        self.assertEqual(self.parity.render.call_count, 4)

    def test_camera_motion_reuses_geometry_and_new_keys_retire_a_static_hold(self):
        s = self.session
        (self.folder/'instanceHold').touch()
        self.request(frame=103)
        self.complete()
        self.assertTrue(s.ink_shared)
        s.focus_dirty = False
        s.send_camera = Mock()
        s.camera_dirty.add(1)
        s.sync_view()
        self.assertEqual(s.ink_serial, 1)
        self.cmds.listConnections.return_value = ['cameraDriver']
        s.camera_dirty.add(0)
        s.sync_view()
        self.assertEqual(s.ink_serial, 2)
        s.camera_settle = -1
        s.ink_tick()
        self.complete()
        self.assertFalse(s.ink_shared)
        self.assertEqual(s.ink_done, {103})
        self.parity.snapshot.assert_called_once()
        host.reatoon.maya_scene._camera.assert_called_once_with(s.cameras[0], 1.75)

    def test_uv_and_alpha_edits_redraw_without_recomputing_for_shader_sliders(self):
        s = self.session
        self.parity.snapshot.side_effect = lambda *a, **kw: (
            {'meshes': [{'alpha_boundary': True}]}, dict(width=28, height=16))
        self.request()
        self.complete()
        flags = self.live.om.MNodeMessage
        flags.kAttributeSet, flags.kConnectionMade, flags.kConnectionBroken = 1, 2, 4
        flags.kAttributeArrayAdded, flags.kAttributeArrayRemoved = 8, 16
        plug = Mock()
        plug.node.return_value.hasFn.return_value = False
        dep = self.live.om.MFnDependencyNode.return_value
        dep.typeName = 'aiStandardSurface'
        s.on_edit(1, plug)
        self.assertIsNotNone(s.ink_signature)
        dep.typeName = 'place2dTexture'
        s.on_edit(1, plug)
        self.assertIsNone(s.ink_signature)
        s.ink_tick()
        self.complete()
        plug.partialName.return_value = 'uvSet[0].uvSetPoints[0]'
        s.on_points(1, plug)
        self.assertIsNone(s.ink_signature)
        s.ink_tick()
        self.complete()
        self.assertEqual(self.parity.render.call_count, 3)

    def test_map_replacement_and_ramp_edit_refresh_without_a_vector_layout(self):
        s = self.session
        self.request()
        self.complete()
        s._file_watch = Mock()
        s._file_watch.poll.return_value = {'texture'}
        s.ink_tick()
        self.complete()
        self.assertEqual(s.ink_serial, 2)
        s._file_watch.poll.assert_called_once_with(self.cmds)
        flags = self.live.om.MNodeMessage
        flags.kAttributeSet, flags.kConnectionMade, flags.kConnectionBroken = 1, 2, 4
        flags.kAttributeArrayAdded, flags.kAttributeArrayRemoved = 8, 16
        s._brush_changed(16, None, None, {'ramp'})
        self.assertIsNone(s.ink_signature)
        s.ink_tick()
        self.complete()
        self.assertEqual(s.ink_serial, 3)
        self.assertEqual(self.parity.render.call_count, 3)

    def test_vector_mode_switch_does_not_reuse_exact_mesh_or_commit_old_job(self):
        s = self.session
        self.request()
        s.ink_job.result(timeout=3)
        with patch.object(s, 'snapshot_ink', return_value=({'meshes': []}, {})) as snap, \
                patch.object(self.live, 'vector_packet', return_value=np.zeros(20, np.uint8)) as vector:
            self.request(vector=True)
            self.complete()
            vector.assert_called_once()
            snap.assert_called_once_with(101)
        self.assertEqual(self.parity.render.call_count, 1)
        self.assertFalse((self.folder/'ink1'/'101').exists())
        self.assertEqual((self.folder/'inkState').read_text(), '2 0 1 1 0 3')

    def test_offline_request_uses_output_size_and_leaves_live_view_untouched(self):
        s = self.session
        self.request()
        self.complete()
        state = (self.folder/'inkState').read_bytes()
        (self.folder/'lineRequest').write_text('8 3 1 102 56 32')
        s.export_line_tick()
        s._export_ink.result(timeout=3)
        s.export_line_tick()
        self.assertEqual((self.folder/'lineResult8').read_bytes(), bytes([102])*56*32*4)
        self.assertEqual(self.parity.snapshot.call_args.args, ('|other|shape', 56, 32, 1.75))
        self.assertFalse((self.folder/'lineRequest').exists())
        self.assertEqual((self.folder/'inkState').read_bytes(), state)
        self.assertEqual((s.ink_frame, s.ink_camera, s.width, s.height), (101, 0, 28, 16))

    def test_offline_stale_scene_and_worker_failure_publish_error_instead_of_draft(self):
        s = self.session
        (self.folder/'lineRequest').write_text('9 2 0 101 28 16')
        with self.assertRaises(ValueError):
            s.export_line_tick()
        self.assertTrue((self.folder/'lineResult9.error').exists())
        self.parity.render.side_effect = RuntimeError('failed')
        (self.folder/'lineRequest').write_text('10 3 0 101 28 16')
        s.export_line_tick()
        with self.assertRaises(RuntimeError):
            s._export_ink.result(timeout=3)
        self.assertTrue((self.folder/'lineResult10.error').exists())
        self.assertFalse((self.folder/'lineResult10').exists())
