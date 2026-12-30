"""The fast paths must never restore a different object with a reused name."""
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import preview_members, live_members


class Handle:
    def __init__(self, name, id_):
        self.name = name
        self.key = id_
        self.alive = True
        self.multiple = False

    def node(self): return self
    def hashCode(self): return self.key
    def isValid(self): return self.alive
    def isAlive(self): return self.alive
    def isInstanced(self): return self.multiple
    def object(self): return self
    def fullPathName(self): return self.name
    def getDagPath(self, index): return self


class TestMembership(unittest.TestCase):
    def setUp(self):
        self.a = Handle('|a|shape', 7)
        self.b = Handle('|b|shape', 42)
        self.p = Handle('|prop|proxy', 57)
        self.lookup = {n.name: n for n in (self.a, self.b, self.p)}
        self.om = SimpleNamespace(
            MObjectHandle=lambda n: n,
            MSelectionList=lambda: SimpleNamespace(add=self.lookup.__getitem__),
            MDagPath=SimpleNamespace(getAPathTo=lambda n: n))
        self.sg = {'paint': 0, 'other': 1}
        self.signature = ((), (
            ('paint', (self.a.name+'.f[2:5]', self.a.name+'.f[7]', self.b.name), ('x',)),
            ('other', (self.a.name+'.f[0:1]',), ('y',)),
        ), ((self.p.name, 'aiStandIn', 'dso'),))
        self.preview = preview_members.Index()
        self.preview.bind(self.signature, self.om)
        with TemporaryDirectory() as folder:
            path = Path(folder)
            (path/'deleteSlots').write_text('S 55 |a|shape\nS 12 |b|shape\nP 0 |prop|proxy\n')
            self.live = live_members.Membership(path, self.om)

    def plan(self, *events, exists=False, ramps=()):
        changes = ({ev.key: ev for ev in events}, set(), False)
        return self.preview.plan(changes, self.signature, ramps, self.sg, lambda _: exists)

    def test_retains_face_ranges_and_empty_slot(self):
        self.a.alive = self.p.alive = False
        absent, edits, deleted, delta, mixed = self.plan(self.a, self.p)
        self.assertEqual(absent, {self.a.name, self.p.name})
        self.assertEqual((delta, mixed), (-1, -2))
        self.assertEqual(deleted[1][1][1], ())
        self.assertEqual(deleted[2], ())
        self.assertEqual(edits[0][-1], {self.a.name})
        self.preview.absent = absent
        original, self.signature = self.signature, deleted
        self.a.alive = self.p.alive = True
        absent, edits, restored, delta, mixed = self.plan(self.p, self.a)
        self.assertEqual(restored, original)
        self.assertEqual((delta, mixed), (1, 2))
        self.assertEqual(edits[0][2], list(original[1][0][1][:2]))
        self.assertFalse(absent)

    def test_reuse_and_ambiguous_changes(self):
        self.a.alive = False
        self.preview.absent.add(self.a.name)
        self.live.absent.add(self.a.key)
        for item in [Handle(self.a.name, 7), Handle(self.a.name, 91)]:
            self.assertIsNone(self.plan(item))
            self.assertIsNone(self.live.plan({item.key:item}, set(), lambda p: True))
        self.a.alive = True
        self.a.multiple = True
        self.assertIsNone(self.plan(self.a))
        self.assertIsNone(self.live.plan({7:self.a}, set(), lambda p: True))

    def test_unrelated_shader_edit_and_reused_path(self):
        self.a.alive = False
        self.preview.observe(self.a)
        self.preview.assignment(self.b)
        self.assertIsNone(self.preview.plan(self.preview.drain(), self.signature, (), self.sg, lambda p: False))
        self.assertIsNone(self.plan(self.a, ramps={'other': ('|another|shape',)}))
        self.assertIsNone(self.plan(self.a, exists=True))
        self.assertIsNone(self.live.plan({7:self.a}, set(), lambda p: True))
        self.assertIsNone(self.live.plan({7:self.a}, {self.a.name}, lambda p: False))

    def test_cached_vertex_ramp_can_remove_the_same_owner(self):
        self.a.alive = False
        self.assertIsNotNone(self.plan(self.a, ramps={'other': self.signature[1][1][1]}))

    def test_same_tick_mixed_undo(self):
        for node in (self.a, self.p):
            self.preview.observe(node)
            self.preview.observe(node)
        for made in (False, True):
            self.preview.assignment(self.a, 10, 'instObjGroups[0]', made)
        inputs = self.preview.drain()
        self.assertEqual(self.preview.plan(inputs, self.signature, (), self.sg, lambda _: True),
                         (set(), [], self.signature, 0, 0))
        self.assertEqual(self.live.plan(inputs[0], set(), lambda _: True)[0], set())
        self.assertTrue(inputs[0].cancelled(self.a.key, True))
        self.assertTrue(inputs[0].cancelled(self.p.key, False))

    def test_reassignment_or_component_connection_cannot_cancel(self):
        for plug, target in [('instObjGroups[0]', 20), ('instObjGroups[0].objectGroups[4]', 10)]:
            self.preview.observe(self.a)
            self.preview.observe(self.a)
            self.preview.assignment(self.a, 10, plug, False)
            self.preview.assignment(self.a, target, plug, True)
            changes = self.preview.drain()
            self.assertFalse(changes[0].cancelled(self.a.key, True))
            self.assertIsNone(self.preview.plan(changes, self.signature, (), self.sg, lambda _: True))

    def test_split_undo_and_reassign_rejects_old_materials(self):
        events = preview_members.EventMap()
        key = self.b.key
        self.b.alive = False
        events.observe(self.b)
        events.connection(key, 41, 'instObjGroups', False)
        before = events.assignment_plan({}, [key])
        self.assertIn(key, before)
        events.clear()
        self.b.alive = True
        events.observe(self.b)
        # An Undo and a shadingGroup reassignment before refresh.
        events.connection(key, 41, 'instObjGroups', True)
        self.assertEqual(events.assignment_plan(before, [key]), {})
        events.connection(key, 41, 'instObjGroups', False)
        events.connection(key, 42, 'instObjGroups', True)
        self.assertIsNone(events.assignment_plan(before, [key]))
        self.assertIn(key, before)

    def test_only_direct_reassignment_to_one_other_group_can_be_routed(self):
        events = preview_members.EventMap()
        key = self.b.key
        paths = {self.b.name: key}
        events.observe(self.b)
        old = (41, 'instObjGroups')
        new = (42, 'instObjGroups')
        self.live.absent = {key}
        self.live.detached = {key: {old: 1}}
        for delta in ({old: 1}, {new: 1}, {old: 0, new: 2},
                      {old: 0, new: 1, (43, 'instObjGroups'): 0},
                      {old: 0, (42, 'instObjGroups[1]'): 1},
                      {old: 0, (42, 'instObjGroups.objectGroups'): 1}):
            events.changes = {key: delta}
            self.assertIsNone(self.live.restored_assignment(events, paths, set()))
        events.changes = {key: {old: 0, new: 1}}
        self.assertEqual(self.live.restored_assignment(events, paths, set()),
                         (self.b.name, key, 12, 42))
        self.assertIsNone(self.live.restored_assignment(events, paths, {key}))
        self.assertIsNone(self.live.restored_assignment(events, {self.a.name:key}, set()))
        self.assertEqual(self.live.detached, {key: {old: 1}})
        events.uncertain.add(key)
        self.assertIsNone(self.live.restored_assignment(events, paths, set()))
        events.uncertain.clear()
        events.observe(self.b)
        self.assertIsNone(self.live.restored_assignment(events, paths, set()))
        events.observe(self.p)
        self.assertIsNone(self.live.restored_assignment(events, paths, set()))

    def test_look_barrier_survives_coalesced_masks(self):
        packets = []
        def write(name, value):
            packets.append(value.split())
        self.live.publish({42}, 7, write)
        self.live.publish(set(), 7, write, after_look=9)
        self.live.publish({57}, 7, write)
        self.live.publish({7, 57}, 7, write, after_look=4)
        self.live.publish({7}, 7, write, after_look=11)
        self.assertEqual(packets[0], '7 1 1 S 12'.split())
        self.assertEqual(packets[1], '7 2 0 L 9'.split())
        self.assertEqual(packets[2], '7 3 1 P 0 L 9'.split())
        self.assertEqual(packets[3], '7 4 2 S 55 P 0 L 9'.split())
        self.assertEqual(packets[4], '7 5 1 S 55 L 11'.split())

    def test_per_face_restore_needs_all_original_links(self):
        events = preview_members.EventMap()
        key = self.a.key
        self.a.alive = False
        events.observe(self.a)
        plugs = [(21,'instObjGroups.objectGroups[1]'),(21,'instObjGroups.objectGroups[2]'),
                 (42,'instObjGroups.objectGroups[3]')]
        for sg,plug in plugs:
            events.connection(key,sg,plug,False)
        before = events.assignment_plan({}, [key])
        events.clear()
        self.a.alive = True
        events.observe(self.a)
        for sg,plug in plugs[:2]:
            events.connection(key,sg,plug,True)
        self.assertIsNone(events.assignment_plan(before, [key]))
        events.connection(key,*plugs[2],True)
        self.assertEqual(events.assignment_plan(before, [key]), {})

    def test_proxy_without_assignments_still_restores(self):
        events = preview_members.EventMap()
        self.p.alive = False
        events.observe(self.p)
        before = events.assignment_plan({}, events)
        self.assertEqual(before, {self.p.key: {}})
        events.clear()
        self.p.alive = True
        events.observe(self.p)
        self.assertEqual(events.assignment_plan(before, events), {})

    def test_event_key_collision_falls_back(self):
        self.preview.observe(self.a)
        self.preview.observe(Handle('|new|shape', self.a.key))
        self.a.alive = False
        inputs = self.preview.drain()
        self.assertTrue(inputs[2])
        self.assertIsNone(self.preview.plan(inputs, self.signature, (), self.sg, lambda _: False))

    def test_notifications_are_reset_between_ticks(self):
        changes = preview_members.EventMap()
        changes.observe(self.b)
        changes.observe(self.b)
        changes.connection(self.b.key, 3, 'instObjGroups', False)
        changes.connection(self.b.key, 3, 'instObjGroups', True)
        self.assertTrue(changes.cancelled(self.b.key, True))
        changes.clear()
        self.assertFalse(changes.cancelled(self.b.key, True))
        self.assertFalse(changes.changes)

    def test_break_and_restore_the_same_inmesh(self):
        paths = {self.a.name: self.a.key}
        links = self.live.history
        history = Handle('polyPlane', 44)
        history.alive = False
        links.connection(7, history, 'output', False)
        links.detached = links.plan(paths, set(), {7}, set(paths))
        self.assertEqual(links.detached, {7: (history, 'output')})
        links.clear_events()
        # An Undo must reconnect the very same operator.
        self.assertIsNone(links.plan(paths, {7}, set(), set()))
        history.alive = True
        links.connection(7, Handle('polyPlane', 44), 'output', True)
        self.assertIsNone(links.plan(paths, {7}, set(), set(paths)))
        links.clear_events()
        links.connection(7, history, 'output', True)
        self.assertEqual(links.plan(paths, {7}, set(), set(paths)), {})

    def test_history_edits_are_not_discarded(self):
        links = self.live.history
        paths = {self.a.name: 7}
        history = Handle('polyPlane', 44)
        self.assertIsNone(links.plan(paths, set(), {7}, set(paths)))
        links.connection(7, history, 'output', False)
        self.assertIsNone(links.plan(paths, set(), {7}, set(paths)))
        links.connection(7, history, 'output', True)
        self.assertEqual(links.plan(paths, set(), set(), set(paths)), {})
        links.blocked.add(7)
        self.assertIsNone(links.plan(paths, set(), set(), set(paths)))
        self.assertEqual(links.plan({self.b.name: 42}, set(), {42}, set(paths)), {})

    def test_only_patched_groups_skip_the_deferred_face_walk(self):
        event = preview_members.EventMap()
        event.connection(self.a.key, 11, 'instObjGroups[0].objectGroups[0]', False)
        event.connection(self.a.key, 13, 'instObjGroups[0].objectGroups[1]', False)
        event.connection(self.b.key, 12, 'instObjGroups', False)
        groups = event.patched_groups({self.a.key})
        self.assertEqual(groups, {11, 13})
        queued = [Handle('used', 11), Handle('other', 12), Handle('used', 11)]
        cached = {11: frozenset({1}), 12: frozenset(), 13: frozenset({5})}
        preview_members.invalidate_queued_sets(groups, queued, cached)
        self.assertEqual(len(queued), 3)
        self.assertIsNone(cached[11])
        self.assertEqual(cached[12], frozenset())
        self.assertEqual(cached[13], frozenset({5}))
        self.assertTrue(preview_members.consume_invalidated_set(cached, 11))
        self.assertNotIn(11, cached)
        self.assertFalse(preview_members.consume_invalidated_set(cached, 11))
        self.assertFalse(preview_members.consume_invalidated_set(cached, 12))
        self.assertFalse(preview_members.consume_invalidated_set(cached, 13))

    def test_balanced_or_unrelated_notifications_are_not_suppressed(self):
        event = preview_members.EventMap()
        event.connection(self.a.key, 11, 'instObjGroups', True)
        event.connection(self.a.key, 11, 'instObjGroups', False)
        event.connection(self.b.key, 12, 'instObjGroups', True)
        self.assertEqual(event.patched_groups([self.a.key]), set())
        self.assertEqual(event.patched_groups([]), set())
        self.assertEqual(event.patched_groups([self.b.key]), {12})

    def test_failed_or_retired_handles_leave_a_fresh_snapshot_alone(self):
        old = Handle('old', 32)
        old.alive = False
        def invalid(): raise RuntimeError('dead')
        bad = SimpleNamespace(isValid=invalid)
        cached = {32: frozenset({1})}
        preview_members.invalidate_queued_sets({32}, [bad, old], cached)
        self.assertEqual(cached[32], frozenset({1}))
        # A full scan can repopulate the cache before the deferred check.
        preview_members.invalidate_queued_sets({32}, [Handle('new', 32)], cached)
        cached[32] = frozenset({9})
        self.assertFalse(preview_members.consume_invalidated_set(cached, 32))
        self.assertEqual(cached[32], frozenset({9}))

    def test_live_full_state_sequence(self):
        packets = []
        def write(name, value):
            self.assertEqual(name, 'membership')
            packets.append(value.split())
        for n in (self.a, self.p, self.a, self.p):
            n.alive = not n.alive
            absent, _ = self.live.plan({n.key:n}, set(), lambda _: False)
            self.live.publish(absent, 23, write)
        self.assertEqual(packets[0], '23 1 1 S 55'.split())
        self.assertEqual(packets[1], '23 2 2 S 55 P 0'.split())
        self.assertEqual(packets[2], '23 3 1 P 0'.split())
        self.assertEqual(packets[3], '23 4 0'.split())

    def test_publish_failure_keeps_old_mask(self):
        def fail(*_):
            raise PermissionError
        with self.assertRaises(PermissionError):
            self.live.publish({7}, 1, fail, after_look=11)
        self.assertEqual(self.live.after_look, 0)
        self.assertFalse(self.live.absent)
        self.assertEqual(self.live.revision, 0)
