"""Drag-release behaviour without requiring a running Maya session."""
import ast
from pathlib import Path
import unittest
from unittest.mock import Mock


def drag_functions(cmds, refresh, invalidate, editor):
    path = Path(__file__).resolve().parents[1] / 'scripts' / 'reatoon' / 'toon_viewport.py'
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    names = {'_directional_light_selection', '_on_drag_release_shadows', '_same_time_light_edit'}
    tree.body = [node for node in tree.body
                 if isinstance(node, ast.FunctionDef) and node.name in names]
    namespace = dict(cmds=cmds, _schedule_vp_refresh=refresh,
                     _invalidate_shadows=invalidate, _is_non_viewport_editor_focused=editor)
    exec(compile(tree, str(path), 'exec'), namespace)
    return namespace


class DirectionalDragTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cmds = Mock()
        cls.refresh = Mock()
        cls.reset = Mock()
        cls.editor = Mock()
        cls.functions = drag_functions(cls.cmds, cls.refresh, cls.reset, cls.editor)
        cls.drag = staticmethod(cls.functions['_on_drag_release_shadows'])

    def setUp(self):
        self.functions.update(_last_edit_time=None, _animated_sg_inputs={}, _last_proxy_sig=())
        self.refresh.reset_mock()
        self.reset.reset_mock()
        self.editor.return_value = False
        self.cmds.ls.return_value = ['|rig|sun']
        self.cmds.nodeType.side_effect = {'|rig|sun': 'transform', 'sunShape': 'directionalLight',
                                          'geo': 'mesh', 'lamp': 'pointLight'}.__getitem__
        self.cmds.listRelatives.side_effect = (
            lambda node, **kw: ['|rig|sun'] if kw.get('parent') else ['sunShape'])
        self.cmds.listConnections.return_value = ['sun.instObjGroups[0]', 'defaultLightSet.dagSetMembers[0]']

    def test_light_only_refreshes_without_geometry_reset(self):
        for node in ('|rig|sun', 'sunShape'):
            self.cmds.ls.return_value = [node]
            for _ in range(12):
                self.drag(None)
        self.assertEqual(self.refresh.call_count, 24)
        self.reset.assert_not_called()

    def test_mixed_or_unrelated_selection_uses_normal_reset(self):
        for selection in ([], ['geo'], ['lamp'], ['|rig|sun', 'geo']):
            self.cmds.ls.return_value = selection
            self.drag()
        self.assertEqual(self.reset.call_count, 4)
        self.refresh.assert_not_called()

    def test_light_parent_with_geometry_or_constraint_still_resets(self):
        self.cmds.listRelatives.side_effect = lambda *a, **kw: ['sunShape', 'geo']
        self.drag()
        self.cmds.listRelatives.side_effect = lambda *a, **kw: ['sunShape']
        self.cmds.listConnections.return_value = ['sun.worldMatrix[0]', 'constraint.inputMatrix']
        self.drag()
        self.assertEqual(self.reset.call_count, 2)
        self.refresh.assert_not_called()

    def test_deleted_light_and_editor_drags(self):
        self.cmds.nodeType.side_effect = RuntimeError('Deleted')
        self.drag()
        self.editor.return_value = True
        self.drag()
        self.reset.assert_called_once_with()
        self.refresh.assert_not_called()

    def test_only_duplicate_time_events_can_skip_reset(self):
        same = self.functions['_same_time_light_edit']
        self.cmds.currentTime.return_value = 101
        self.assertFalse(same(False))
        self.assertTrue(same(False))
        self.cmds.currentTime.return_value = 101.5
        self.assertFalse(same(False))
        self.assertFalse(same(True))
        self.assertFalse(same(False))
        self.cmds.ls.return_value = ['geo']
        self.assertFalse(same(False))

    def test_animated_material_or_proxy_keeps_time_sync(self):
        same = self.functions['_same_time_light_edit']
        self.cmds.currentTime.return_value = 101
        self.functions.update(_last_edit_time=101, _animated_sg_inputs={'sg': {('node', 'color')}})
        self.assertFalse(same(False))
        self.functions.update(_animated_sg_inputs={}, _last_proxy_sig=(('cache', 'gpuCache'),))
        self.assertFalse(same(False))

