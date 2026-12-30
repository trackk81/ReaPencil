"""Refresh must not search unrelated Maya plugs for unowned strokes."""
from contextlib import ExitStack
from pathlib import Path
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import line_graph, maya_scene, preview_settings, surface_lines
from reatoon import toon_viewport as toon, viewport


class LinePresenceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        swap = self.stack.enter_context
        self.modern = swap(mock.patch.object(line_graph, 'list_lines', return_value=[]))
        self.tagged = swap(mock.patch.object(maya_scene, '_tagged', return_value=[]))
        self.records = swap(mock.patch.object(surface_lines, 'records', return_value={}))

    def tearDown(self):
        self.records.assert_not_called()

    def test_modern_line_owns_strokes_even_in_namespace(self):
        self.modern.return_value = ['library:ink']
        self.assertTrue(toon._scene_has_reapencil_lines())
        self.tagged.assert_not_called()

    def test_empty_legacy_add_remove_undo_redo(self):
        self.tagged.side_effect = [[], ['a:b:legacy'], [], ['a:b:legacy'], []]
        found = [toon._scene_has_reapencil_lines() for _ in range(5)]
        self.assertEqual(found, [False, True, False, True, False])
        self.tagged.assert_called_with('lineSet', 'objectSet')

    def test_modern_empty_transition_must_not_cache(self):
        self.modern.side_effect = [[], ['layer'], [], ['layer'], []]
        found = [toon._scene_has_reapencil_lines() for _ in range(5)]
        self.assertEqual(found, [False, True, False, True, False])

    def test_draw_empty_returns_without_loading_bindings(self):
        swap = self.stack.enter_context
        swap(mock.patch.dict(os.environ, REVTOON_VIEWPORT_BACKEND='gpu'))
        swap(mock.patch.object(preview_settings, 'lines_enabled', return_value=True))
        fake_cmds = mock.Mock()
        fake_cmds.currentTime.return_value = 241
        swap(mock.patch.multiple(viewport, _graph_mode=False, _last_report={},
            cmds=fake_cmds, helper_nodes=mock.Mock(return_value=[])))
        data = viewport.build_draw_data(None)
        self.assertEqual(data.groups, [])
        self.assertEqual(data.report.get('reason'), 'lines_disabled_or_empty')
        self.assertEqual(data.report.get('evaluated_frame'), 241)


class TaggedSetTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.api = mock.Mock()
        self.cmds = mock.Mock()
        stack.enter_context(mock.patch.multiple(maya_scene, om=self.api, cmds=self.cmds))
        self.it = self.api.MItDependencyNodes.return_value
        self.it.isDone.side_effect = [False, False, True]
        self.node = self.api.MFnDependencyNode.return_value
        self.node.hasAttribute.return_value = False
        self.cmds.ls.return_value = ['defaultSet', 'ns1:part:ink']
        self.cmds.attributeQuery.side_effect = [False, True]
        self.cmds.getAttr.return_value = 'lineSet'

    def test_negative_skips_all_per_set_queries(self):
        self.assertEqual(maya_scene._tagged('lineSet', 'objectSet'), [])
        self.cmds.ls.assert_not_called()
        self.cmds.attributeQuery.assert_not_called()
        self.assertEqual(self.it.next.call_count, 2)

    def test_possible_positive_uses_existing_names_and_type(self):
        self.node.hasAttribute.side_effect = [False, True]
        self.assertEqual(maya_scene._tagged('lineSet', 'objectSet'), ['ns1:part:ink'])
        self.cmds.ls.assert_called_once_with(type='objectSet')
        self.cmds.getAttr.assert_called_once_with('ns1:part:ink.reaToonKind')

    def test_api_error_uses_normal_search(self):
        self.node.hasAttribute.side_effect = RuntimeError('node removed')
        self.assertEqual(maya_scene._tagged('lineSet', 'objectSet'), ['ns1:part:ink'])

    def test_settings_are_independent(self):
        self.cmds.getAttr.return_value = 'settings'
        self.assertEqual(maya_scene._tagged('settings'), ['ns1:part:ink'])
        self.api.MItDependencyNodes.assert_not_called()
