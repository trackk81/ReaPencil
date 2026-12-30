"""Exercise actual deferred callbacks with disposable in-memory set handles in mayapy."""
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import preview_members, toon_viewport as toon, viewport as lines


def handle(identity):
    h = mock.Mock()
    h.hashCode.return_value = identity
    h.isValid.return_value = h.isAlive.return_value = True
    h.object.return_value.hasFn.return_value = True
    return h


class DeferredSetTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.a, self.b = handle(101), handle(102)
        self.frame = frozenset([(8, 0, 0)])
        self.mesh_events = preview_members.EventMap()
        self.mesh_events.connection(8, 101, 'instObjGroups[0].objectGroups[2]', False)
        self.keys = self.mesh_events.patched_groups({8})
        self.expected = {101: self.frame, 102: self.frame}
        self.toon_draw = mock.Mock()
        self.line_draw = mock.Mock()
        self.members = mock.Mock(return_value=self.frame)
        stack.enter_context(mock.patch.multiple(
            toon, _sg_snapshots=self.expected.copy(), _pending_sg_handles=[self.a,self.a,self.b],
            _sg_flush_scheduled=True, _geom_dirty=False, _dirty=False, _library=None,
            _pause_rtx_refine=mock.Mock(), _schedule_vp_refresh=self.toon_draw))
        stack.enter_context(mock.patch.multiple(
            lines, _sg_member_snapshots=self.expected.copy(), _pending_target_handles=[self.a,self.b],
            _target_flush_scheduled=True, _gpu_scene=None, _gpu_rebuild=True, _gpu_graph_dirty=False,
            _incremental_mesh_dirty=False, _incremental_changed_hashes=set(), _smooth_rebuild_only=True,
            _fast_target_revision=44, _sg_real_members=self.members, request_refresh=self.line_draw))

    def test_live_keeps_draws_but_skips_both_face_queries_for_one_owner(self):
        toon._invalidate_patched_sets(self.keys, live=True)
        lines._flush_targets_changed()
        toon._flush_sg_checks()
        self.assertEqual(self.members.call_args_list,[mock.call(self.b.object())]*2)
        self.assertEqual(lines._fast_target_revision,45)
        self.assertTrue(lines._gpu_graph_dirty and lines._gpu_rebuild and toon._dirty and toon._geom_dirty)
        self.assertFalse(lines._smooth_rebuild_only)
        self.line_draw.assert_called_once_with(graph_changed=True)
        self.toon_draw.assert_called_once_with(16)
        self.assertNotIn(101,lines._sg_member_snapshots)
        self.assertNotIn(101,toon._sg_snapshots)
        self.assertFalse(lines._pending_target_handles or toon._pending_sg_handles)
        self.assertFalse(lines._target_flush_scheduled or toon._sg_flush_scheduled)
        # A later unverified edit of the same set must take both normal paths.
        self.members.reset_mock()
        lines._pending_target_handles.append(self.a)
        toon._pending_sg_handles.append(self.a)
        toon._flush_sg_checks()
        lines._flush_targets_changed()
        self.assertEqual(self.members.call_args_list,[mock.call(self.a.object())]*2)
        self.assertEqual(toon._sg_snapshots,self.expected)
        self.assertEqual(lines._sg_member_snapshots,self.expected)

    def test_first_snapshot_consumer_does_not_consume_other_notification(self):
        toon._invalidate_patched_sets(self.keys, live=True)
        toon._flush_sg_checks()
        self.assertIsNone(lines._sg_member_snapshots[101])
        lines._flush_targets_changed()
        self.assertEqual(self.members.call_args_list,[mock.call(self.b.object())]*2)

    def test_retained_lines_still_diff_and_preview_consumes_its_own_queue(self):
        lines._gpu_scene = object()
        toon._invalidate_patched_sets(self.keys)
        self.assertEqual(lines._sg_member_snapshots,self.expected)
        self.assertEqual(toon._sg_snapshots,self.expected)
        lines._flush_targets_changed()
        toon._flush_sg_checks()
        self.assertEqual(self.members.call_count,4)
        self.toon_draw.assert_not_called()
        self.line_draw.assert_not_called()

    def test_new_shader_or_balanced_change_still_compares_all_groups(self):
        self.mesh_events.connection(8,101,'instObjGroups[0].objectGroups[2]',True)
        toon._invalidate_patched_sets(self.mesh_events.patched_groups({8}),live=True)
        lines._flush_targets_changed()
        toon._flush_sg_checks()
        self.assertEqual(self.members.call_count,4)
        self.assertEqual(lines._fast_target_revision,44)
        self.assertFalse(toon._dirty)

    def test_repeated_validated_delete_and_restore_do_not_walk_faces(self):
        for _ in range(3):
            lines._pending_target_handles[:]=[self.a]
            toon._pending_sg_handles[:]=[self.a,self.a]
            toon._invalidate_patched_sets(self.keys,live=True)
            toon._flush_sg_checks()
            lines._flush_targets_changed()
        self.members.assert_not_called()
        self.assertEqual(lines._fast_target_revision,47)
        self.assertEqual(self.toon_draw.call_count,3)
