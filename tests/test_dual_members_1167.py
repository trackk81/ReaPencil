"""Live has independent edit events. Preview indexes only committed slots."""
from contextlib import ExitStack
from pathlib import Path
from importlib import util
from types import ModuleType
from types import SimpleNamespace
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import preview_members, preview_renderers, preview_settings
from reatoon import toon_viewport as toon, viewport


class RestoredMaterialTests(unittest.TestCase):
    """The replacement look must succeed before a restored owner can reappear."""
    def setUp(self):
        # Do not initialize Qt's import hooks in the headless test process.
        spec = util.spec_from_file_location('reatoon._route_test',
            Path(__file__).resolve().parents[1] / 'scripts/reatoon/live_viewer.py')
        live = util.module_from_spec(spec)
        qt = ModuleType('PySide6')
        qt.QtCore = qt.QtWidgets = None
        api = ModuleType('maya.api')
        api.OpenMaya = api.OpenMayaAnim = None
        with mock.patch.dict(sys.modules, {'PySide6':qt,'maya.api':api}):
            spec.loader.exec_module(live)
        live.vp = toon
        self.live = live
        self.path = '|a|shape'
        handle = mock.Mock()
        group = mock.Mock()
        group.hashCode.return_value = 11
        group.name.return_value = 'replacement'
        self.mesh = mock.Mock(numVertices=4,numPolygons=1,numEdges=4)
        self.mesh.getConnectedShaders.return_value = ([group], [0])
        self.session = SimpleNamespace(
            first=1,last=1,busy=False,revision=4,assignment_changed=True,
            assignment_nodes={5:handle},mesh_events={5:handle},
            direct_mesh=set(),object_slots={self.path:[7]},motion_kinds={7:0},
            mesh_sizes={self.path:(4,1,4)},send_edit=mock.Mock(),
            _patch_objects=mock.Mock(return_value=True))
        api = SimpleNamespace(MDagPath=mock.Mock(), MFnMesh=lambda dag:self.mesh,
                              MObjectHandle=lambda g:g, MFnDependencyNode=lambda g:g)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(live,'om',api))
        stack.enter_context(mock.patch.multiple(toon,_sg_to_bucket_idx={},
                                               _active_sgs=set(),_sg_order=['first']))
        self.run_route = lambda: live.Session._route_restored_material(
            self.session,(self.path,5,7,11))

    def test_new_material_uses_editor(self):
        self.assertTrue(self.run_route())
        self.session._patch_objects.assert_called_once_with({self.path},set())
        self.session.send_edit.assert_not_called()
        self.assertFalse(self.session.busy)

    def test_undo_and_reuse_inactive_slot(self):
        toon._sg_to_bucket_idx['replacement'] = 1
        toon._sg_order.append('replacement')
        self.assertTrue(self.run_route())
        self.session._patch_objects.assert_called_once()
        toon._active_sgs.add('replacement')
        self.assertTrue(self.run_route())
        self.session.send_edit.assert_called_once_with(12,'1 1\n7 0 1 |a|shape')
        self.assertEqual(self.session.revision,5)

    def test_failed_patch_requests_capture_and_restores_busy(self):
        self.session._patch_objects.side_effect=RuntimeError('layout')
        self.session.busy=True
        self.assertFalse(self.run_route())
        self.assertTrue(self.session.busy)
        self.assertEqual(self.session.revision,4)

    def test_changed_geometry_and_stale_slot_are_rejected(self):
        self.mesh.numPolygons=2
        self.assertFalse(self.run_route())
        self.mesh.numPolygons=1
        toon._sg_to_bucket_idx['replacement']=0
        self.assertFalse(self.run_route())
        self.session._patch_objects.assert_not_called()
        self.session.send_edit.assert_not_called()


    def test_reused_material_names_attach_to_new_objects(self):
        prev, other, new = mock.Mock(), mock.Mock(), mock.Mock()
        prev.isValid.return_value = False
        other.isValid.return_value = new.isValid.return_value = True
        # Maya can even recycle an old hash after discarding Undo history.
        new.hashCode.return_value = 1
        session = self.session
        session.material_handles = {'surface':1, 'other':2}
        session.look_callbacks = {1:(prev,11), 2:(other,12)}
        session.light_handles = set()
        session.on_edit = mock.Mock()
        api = mock.Mock()
        api.MObjectHandle.side_effect = lambda node:node
        api.MSelectionList.return_value.add.return_value.getDependNode.return_value = new
        api.MNodeMessage.addAttributeChangedCallback.return_value = 13
        with mock.patch.object(self.live, 'om', api), mock.patch.object(toon, '_node_to_sgs',
                {'surface':{'group'}, 'other':{'otherGroup'}}):
            self.live.Session.watch_materials(session)
            self.live.Session.watch_materials(session)
        api.MMessage.removeCallback.assert_called_once_with(11)
        api.MNodeMessage.addAttributeChangedCallback.assert_called_once_with(new, session.on_edit)
        self.assertEqual(session.look_callbacks, {1:(new,13),2:(other,12)})

    def test_unwatched_shared_light_keeps_callback(self):
        session = self.session
        current = mock.Mock()
        current.isValid.return_value = True
        session.material_handles = {'light':7}
        session.look_callbacks = {7:(current,11)}
        session.light_handles = {7}
        with mock.patch.object(toon, '_node_to_sgs', {}):
            self.live.Session.watch_materials(session)
        self.assertFalse(session.material_handles)
        self.assertEqual(session.look_callbacks[7], (current,11))


class DeletedGroupTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        groups = ('new', 'old')
        state = {k:set(groups) for k in ('_active_sgs', '_dirty_sgs', '_dirty_sgs_full',
                                          '_dirty_sgs_has_conn', '_dirty_sgs_has_file')}
        state.update({k:dict.fromkeys(groups) for k in ('_last_sg_uv1_nodes','_animated_sg_inputs',
                        '_vertex_ramp_targets','_edited_plugs','_channel_edits')})
        state.update(_sg_to_bucket_idx={'old':0,'new':1}, _sg_order=['old','new'],
            _sg_upstream={'old':{'texture','old'},'new':{'texture','new'}},
            _node_to_sgs={'texture':set(groups),'new':{'new'},'old':{'old'}},
            _sg_xform_drivers={'old':{'dir'},'new':{'dir'}}, _xform_to_sgs={'dir':set(groups)},
            _sg_spec_cache={('old',True,()):{}, ('old',False,('uv2',)):{}, ('new',True,()):{}},
            _dirty=True,_geom_dirty=True,cmds=SimpleNamespace(objExists=lambda sg:sg=='new'))
        stack.enter_context(mock.patch.multiple(toon, **state))

    def test_only_missing_groups_are_retired(self):
        toon._forget_deleted_groups(toon._dirty_sgs_has_conn)
        self.assertEqual(toon._active_sgs, {'new'})
        self.assertEqual(toon._dirty_sgs, {'new'})
        self.assertEqual(toon._node_to_sgs, {'texture':{'new'}, 'new':{'new'}})
        self.assertEqual(toon._xform_to_sgs, {'dir':{'new'}})
        self.assertEqual(toon._sg_spec_cache, {('new',True,()):{}})
        self.assertEqual(toon._sg_to_bucket_idx, {'old':0,'new':1})
        self.assertEqual(toon._sg_order, ['old','new'])
        self.assertTrue(toon._geom_dirty and toon._dirty)

    def test_rewired_or_recreated_group_remains_dirty(self):
        toon._forget_deleted_groups(['new'])
        self.assertEqual(toon._active_sgs, {'old','new'})
        self.assertIn('new', toon._dirty_sgs_has_conn)
        self.assertEqual(len(toon._sg_spec_cache),3)


class RecycledHandleTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.api = mock.Mock()
        self.api.MObjectHandle.side_effect = lambda node:node
        self.api.MFnDependencyNode.return_value.typeName = 'shader'
        self.api.MNodeMessage.addAttributeChangedCallback.side_effect = [19,21]
        stack.enter_context(mock.patch.multiple(toon, om=self.api,
            _watched_node_handles={}, _node_callbacks=set(), _sg_snapshots={}, _pending_sg_handles=[]))
        self.a, self.b = mock.Mock(), mock.Mock()
        for obj in (self.a, self.b):
            obj.object.return_value = obj
            obj.isValid.return_value = True
            obj.hashCode.return_value = 72
            obj.hasFn.return_value = False

    def test_duplicate_notifications_do_not_duplicate_callbacks(self):
        toon._watch_single_obj(self.a)
        toon._watch_single_obj(self.a)
        self.assertEqual(toon._node_callbacks, {19})

    def test_recycle_after_undo_requires_new_callback_and_snapshot(self):
        toon._watch_single_obj(self.a)
        self.a.isValid.return_value=False
        self.a.object.side_effect=RuntimeError('removed')
        toon._sg_snapshots[72]={'mesh'}
        toon._watch_single_obj(self.b)
        toon._watch_single_obj(self.b)
        self.assertEqual(toon._node_callbacks,{19,21})
        self.assertIs(toon._watched_node_handles[72][-1][0],self.b)
        self.assertNotIn(72,toon._sg_snapshots)

    def test_failed_registration_can_retry(self):
        self.api.MNodeMessage.addAttributeChangedCallback.side_effect=[RuntimeError('node busy'),45]
        toon._watch_single_obj(self.a)
        toon._watch_single_obj(self.a)
        self.assertEqual(toon._node_callbacks,{45})

    def test_live_hash_collision_does_not_duplicate_either_node(self):
        for node in (self.a,self.b,self.a,self.b):
            toon._watch_single_obj(node)
        self.assertEqual(len(toon._watched_node_handles[72]),2)
        self.api.MMessage.removeCallback.assert_not_called()
        self.assertEqual(toon._node_callbacks,{19,21})

    def test_retired_node_after_redo_is_discarded(self):
        toon._watch_single_obj(self.a)
        self.a.isValid.return_value=False
        self.a.isAlive.return_value=False
        toon._watch_single_obj(self.b)
        self.api.MMessage.removeCallback.assert_called_once_with(19)
        self.assertEqual(toon._node_callbacks,{21})
        self.assertEqual(len(toon._watched_node_handles[72]),1)

    def test_optional_callback_failure_does_not_leak_first_registration(self):
        self.api.MNodeMessage.addNodeDirtyCallback.side_effect = RuntimeError('busy')
        with mock.patch.object(toon, '_drag_types', {'shader'}):
            toon._watch_single_obj(self.a)
            self.assertEqual(toon._node_callbacks,{19})
            self.assertEqual(toon._watched_node_handles[72][0][1],[19])
            toon._clear_node_watches()
            self.api.MMessage.removeCallback.assert_called_once_with(19)
            self.assertFalse(toon._watched_node_handles)
            self.api.MNodeMessage.addNodeDirtyCallback.side_effect = None
            self.api.MNodeMessage.addNodeDirtyCallback.return_value = 25
            toon._watch_single_obj(self.a)
            self.assertEqual(toon._node_callbacks,{21,25})
            toon._clear_node_watches()
            self.assertEqual(self.api.MMessage.removeCallback.call_count,3)

    def test_reopening_detaches_old_callbacks_and_pending_sets(self):
        toon._watch_single_obj(self.a)
        toon._pending_sg_handles.append(self.a)
        toon._sg_snapshots[72]=set()
        toon._clear_node_watches()
        toon._clear_node_watches()
        self.api.MMessage.removeCallback.assert_called_once_with(19)
        self.assertFalse(toon._sg_snapshots)
        self.assertFalse(toon._pending_sg_handles)
        toon._watch_single_obj(self.a)
        self.assertEqual(toon._node_callbacks,{21})


class AssignmentPatchTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.lib = mock.Mock()
        self.push = stack.enter_context(mock.patch.object(toon, '_push_bucket_to_cpp', return_value=True))
        stack.enter_context(mock.patch.multiple(toon, _sg_to_bucket_idx={'a':0,'b':1},
                                               _vertex_ramp_targets={}, _library=self.lib))
        self.spec = (('toon_mode',2),('highlight_tex_id',-1))
        self.base = self.scene()
        self.drop = self.scene(('a',))
        self.move = self.scene(('a',), ('b','x'))
        self.new = self.scene(('a',), extra=(('c', ('x',), self.spec),))
        self.undo = self.scene(extra=(('c', (), ('tombstone',)),))

    def scene(self, a=('a','x'), b=('b',), extra=()):
        return (), (('a',a,self.spec),('b',b,self.spec)) + extra, (('bush','aiStandIn'),)

    def plan(self, old, new, extracted=()):
        return toon._whole_material_edit(old, new, set(extracted))

    def test_single_move_and_return_drop_old_target_first(self):
        self.assertEqual(self.plan(self.move, self.base), ('x',1,0,[]))
        self.assertEqual(toon._patch_whole_material(self.base,self.move,set(),{},{}), 'x')
        self.assertEqual(self.lib.rp_toon_patch_targets.call_args_list,
                         [mock.call(0,b'a',b'',b'x'),mock.call(1,b'b',b'x',b'')])
        self.push.assert_not_called()

    def test_add_retire_then_reuse_one_simple_slot(self):
        spec = dict(self.spec)
        self.assertEqual(self.plan(self.drop,self.new,('c',)), ('x',None,2,[2]))
        self.assertEqual(toon._patch_whole_material(self.drop,self.new,{'c'},{'c':spec},{}), 'x')
        self.push.assert_called_once_with('c',spec,'__TOMBSTONE__')
        self.assertEqual(toon._sg_to_bucket_idx['c'],2)
        self.assertEqual(self.plan(self.new,self.undo), ('x',2,0,[2]))
        self.assertEqual(toon._patch_whole_material(self.new,self.undo,set(),{},{'empty':True}), 'x')
        self.lib.rp_toon_end_materials_only.assert_called_once()
        self.assertEqual(self.plan(self.undo,self.new,('c',)), ('x',0,2,[2]))

    def test_reject_unrelated_assignment_or_shader_work(self):
        self.assertIsNone(self.plan(self.base,self.move,('b',)))
        self.assertIsNone(self.plan(self.base,self.scene(('a',),('x','b','z'))))
        self.assertIsNone(self.plan(self.base,self.scene(('a',),('b','z'))))
        self.assertIsNone(self.plan(self.base,self.move[:2]+((),)))
        self.assertIsNone(self.plan(self.base,self.scene(('a',),('b','x.f[2]'))))
        self.assertIsNone(self.plan(self.base,self.scene(('a',),('b','x','x'))))
        self.assertIsNone(self.plan(self.scene(('a','x'),('b','x.f[3]')),
                                    self.scene(('a',),('b','x','x.f[3]'))))
        toon._vertex_ramp_targets['a']=['x']
        self.assertIsNone(self.plan(self.base,self.move))

    def test_no_shortcut_for_change_to_osl_displacement_or_vertex_ramp(self):
        for attr,value in [('osl_sig','new'),('highlight_tex_id',1),('disp_tex_id',9),('toon_mode',1)]:
            spec = dict(self.spec)
            spec[attr] = value
            new = self.scene(('a',),extra=(('c',('x',),tuple(spec.items())),))
            self.assertIsNone(self.plan(self.drop,new,('c',)))

    def test_stale_index_or_failed_edit_falls_back(self):
        self.lib.rp_toon_patch_targets.return_value = False
        self.assertIsNone(toon._patch_whole_material(self.base,self.move,set(),{},{}))
        self.lib.rp_toon_patch_targets.assert_called_once()
        toon._sg_to_bucket_idx['b']=7
        self.assertIsNone(self.plan(self.base,self.move))

    def test_failed_reuse_closes_edit(self):
        toon._sg_to_bucket_idx['c']=2
        self.push.return_value = False
        self.assertIsNone(toon._patch_whole_material(self.undo,self.new,{'c'},{'c':{}},{}))
        self.lib.rp_toon_end_materials_only.assert_called_once()


class DualPanelTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.scene = ((), (('s', ('|a|shape','|b|shape'), ()),), (('|tree|sh','aiStandIn','asset'),))
        self.index = preview_members.Index()
        dag = {}
        for key, path in enumerate(('|a|shape','|b|shape','|tree|sh'), 1):
            h = mock.Mock()
            h.getDagPath.return_value = h
            h.node.return_value = h
            h.isInstanced.return_value = False
            h.isValid.return_value = True
            h.hashCode.return_value = key
            dag[path] = h
        om = SimpleNamespace(MSelectionList=lambda: SimpleNamespace(add=dag.__getitem__),
                             MObjectHandle=lambda h: h)
        self.active = stack.enter_context(mock.patch.object(preview_renderers, 'any_override_active', return_value=False))
        stack.enter_context(mock.patch.object(preview_settings, 'lines_enabled', return_value=False))
        stack.enter_context(mock.patch.object(viewport, 'helper_ready', return_value=False))
        self.sync = mock.Mock()
        stack.enter_context(mock.patch.multiple(toon, om=om, _preview_members=self.index,
            _members_waiting_for_panel=False, _live_owner=object(), _library=mock.Mock(),
            _last_cpp_sync_sig=self.scene, _dirty=False, _drag_nodes=set(), sync=self.sync))

    def test_live_only_then_open_panel(self):
        toon._index_members(self.scene)
        self.assertTrue(toon._members_waiting_for_panel)
        self.assertFalse(self.index.owners)
        self.active.return_value = True
        toon.on_setup('modelPanel4')
        self.assertFalse(toon._members_waiting_for_panel)
        self.assertEqual(set(self.index.owners), {1, 2, 3})

    def test_active_capture_indexes_both_types(self):
        self.active.return_value = True
        toon._index_members(self.scene)
        self.assertEqual(set(self.index.owners), {1, 2, 3})

    def _setup_history(self):
        self.active.return_value = True
        toon._index_members(self.scene)
        toon.om.MDagPath = SimpleNamespace(getAPathTo=lambda obj: obj)
        for handle, path in self.index.owners.values():
            handle.object.return_value = handle
            handle.fullPathName.return_value = path
        env = mock.patch.multiple(
            toon, cmds=SimpleNamespace(objExists=lambda path: False, currentTime=lambda **_: 241),
            _sky_dirty=False, _all_sgs_dirty=False, _dirty_sgs=set(), _scene_extras_synced=True,
            _last_proxy_sig=self.scene[2], _last_proxy_sync_time=None, _pending_sg_handles={},
            _sg_to_bucket_idx={'s': 0}, _vertex_ramp_targets={}, _geom_dirty=False,
            _proxy_members_dirty=False, _sync_pending_sg_snapshots=mock.Mock(),
            _invalidate_patched_sets=mock.Mock(), _last_summary={'toon_meshes': 2, 'mixed_face_meshes': 0})
        env.start()
        self.addCleanup(env.stop)
        return toon._library

    def _apply_visibility(self, keys, alive=False, coalesced=False):
        events = preview_members.EventMap()
        for key in keys:
            handle, _ = self.index.owners[key]
            handle.isValid.return_value = alive
            events[key] = handle
            if coalesced:
                events.repeated.add(key)
        return toon._apply_membership((events, set(), False))

    def test_proxy_delete_and_undo_both_clear_previous_image(self):
        lib = self._setup_history()
        seen = []
        lib.rp_toon_rtx_reset.side_effect = lambda: seen.append(
            (self.index.absent.copy(), toon._sync_pending_sg_snapshots.call_count))
        self.assertTrue(self._apply_visibility([3]))
        self.assertTrue(self._apply_visibility([3], alive=True))
        self.assertEqual(seen, [({'|tree|sh'}, 1), (set(), 2)])
        lib.rp_toon_patch_members.assert_not_called()
        self.assertEqual(lib.rp_toon_filter_proxy_paths.call_count, 2)

    def test_combined_delete_resets_history_once_for_all_shapes(self):
        lib = self._setup_history()
        self.assertTrue(self._apply_visibility([1, 2, 3]))
        lib.rp_toon_rtx_reset.assert_called_once_with()
        self.assertEqual(len(self.index.absent), 3)
        self.assertTrue(self._apply_visibility([1, 2, 3], alive=True))
        self.assertEqual(lib.rp_toon_rtx_reset.call_count, 2)
        self.assertEqual(self.index.absent, set())
        self.assertEqual(toon._last_cpp_sync_sig, self.scene)

    def test_mesh_only_edit_clears_temporal_history(self):
        lib = self._setup_history()
        self.assertTrue(self._apply_visibility([2]))
        lib.rp_toon_rtx_reset.assert_called_once_with()
        lib.rp_toon_filter_proxy_paths.assert_not_called()

    def test_cancelled_delete_preserves_temporal_history(self):
        lib = self._setup_history()
        toon._dirty = toon._geom_dirty = toon._proxy_members_dirty = True
        self.assertTrue(self._apply_visibility([2, 3], alive=True, coalesced=True))
        self.assertIs(toon._last_cpp_sync_sig, self.scene)
        self.assertFalse(toon._dirty or toon._geom_dirty or toon._proxy_members_dirty)
        lib.rp_toon_rtx_reset.assert_not_called()
        lib.rp_toon_filter_proxy_paths.assert_not_called()
        lib.rp_toon_patch_members.assert_not_called()

    def test_failed_filter_defers_history_to_normal_sync(self):
        lib = self._setup_history()
        lib.rp_toon_filter_proxy_paths.return_value = 0
        self.assertFalse(self._apply_visibility([3]))
        lib.rp_toon_rtx_reset.assert_not_called()
        self.assertFalse(self.index.absent)

    def test_live_only_session_does_not_flush_preview_on_delete(self):
        lib = self._setup_history()
        self.active.return_value = False
        self.assertFalse(self._apply_visibility([3]))
        lib.rp_toon_filter_proxy_paths.assert_not_called()
        lib.rp_toon_rtx_reset.assert_not_called()

    def test_older_host_does_not_fail_after_accepted_filter(self):
        lib = self._setup_history()
        del lib.rp_toon_rtx_reset
        self.assertTrue(self._apply_visibility([3]))
        self.assertEqual(self.index.absent, {'|tree|sh'})
        lib.rp_toon_filter_proxy_paths.assert_called_once_with(b'')

    def test_panel_destroyed_disables_patch(self):
        self.active.side_effect = RuntimeError('panel no longer exists')
        toon._index_members(self.scene)
        with mock.patch.object(self.index, 'plan') as plan:
            self.assertFalse(toon._apply_membership(({1:object()},set(),False)))
            plan.assert_not_called()
        self.assertTrue(toon._members_waiting_for_panel)

    def test_reset_forgets_uncommitted_reindex(self):
        toon._index_members(self.scene)
        toon._reset_cpp_sync_sig()
        self.active.return_value = True
        toon.on_setup('modelPanel4')
        self.assertFalse(toon._members_waiting_for_panel)
        self.assertFalse(self.index.owners)

    def test_partial_rebind_after_clear_populates_all_slots(self):
        toon._index_members(self.scene)
        self.active.return_value = True
        toon._index_members(self.scene, {'|a|shape'})
        self.assertEqual(set(self.index.owners), {1, 2, 3})

    def test_dirty_retry_binds_only_latest_commit(self):
        toon._index_members(self.scene)
        self.active.return_value = True
        toon._dirty = True
        toon.on_setup('modelPanel4')
        self.assertFalse(self.index.owners)
        self.assertTrue(toon._members_waiting_for_panel)
        self.sync.assert_called_once_with()
        toon._last_cpp_sync_sig = ((),(('s',('|a|shape',),()),),())
        toon._dirty = False
        toon.on_setup('modelPanel4')
        self.assertEqual(set(self.index.owners), {1})
        self.assertFalse(toon._members_waiting_for_panel)

    def test_preview_only_has_no_panel_query(self):
        toon._live_owner = None
        toon._index_members(self.scene)
        self.active.assert_not_called()
        self.assertEqual(set(self.index.owners), {1, 2, 3})
