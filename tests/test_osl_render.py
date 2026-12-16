"""Verify the Arnold IPR command without opening windows or starting renders."""
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from reatoon import osl_render, view_scope


class ArnoldRenderViewTests(unittest.TestCase):
    def setUp(self):
        self.cmds = c = Mock(spec=('about', 'ls', 'nodeType', 'listRelatives',
                                   'getAttr', 'pluginInfo', 'loadPlugin',
                                   'arnoldRenderView', 'warning'))
        c.about.return_value = False
        c.getAttr.side_effect = {'defaultResolution.width': 1440,
                                 'defaultResolution.height': 960}.__getitem__
        c.pluginInfo.return_value = True
        c.arnoldRenderView.return_value = '1'
        self.shape = '|group|shot:camera|shot:cameraShape'
        self.ui = ui = Mock()
        view = ui.M3dView.getM3dViewFromModelPanel.return_value
        view.getCamera.return_value.fullPathName.return_value = self.shape
        api = SimpleNamespace(OpenMayaUI=ui)
        maya = SimpleNamespace(cmds=c, api=api)
        modules = patch.dict(sys.modules, {'maya': maya, 'maya.api': api})
        modules.start()
        self.addCleanup(modules.stop)
        panel = patch.object(view_scope, 'active_model_panel', return_value='modelPanel4')
        self.panel = panel.start()
        self.addCleanup(panel.stop)

    def test_menu_uses_active_camera_and_starts_live_ipr(self):
        c = self.cmds
        self.assertTrue(osl_render.preview(False))
        self.ui.M3dView.getM3dViewFromModelPanel.assert_called_once_with('modelPanel4')
        c.loadPlugin.assert_not_called()
        self.assertEqual(c.arnoldRenderView.call_args_list, [
            call(mode='open', camera=self.shape, width=1440, height=960),
            call(option=('Scene Updates', '1')),
            call(option=('Run IPR', '1')),
            call(getoption='Run IPR'),
        ])

    def test_explicit_transform_and_plugin_load(self):
        c = self.cmds
        c.pluginInfo.return_value = False
        c.ls.return_value = ['|group|shot:camera']
        c.nodeType.return_value = 'transform'
        c.listRelatives.return_value = [self.shape]
        self.assertTrue(osl_render.preview(camera='shot:camera'))
        self.panel.assert_not_called()
        c.loadPlugin.assert_called_once_with('mtoa', quiet=True)
        self.assertEqual(c.arnoldRenderView.call_args_list[0].kwargs['camera'], self.shape)

    def test_inactive_ipr_is_not_success(self):
        self.cmds.arnoldRenderView.return_value = '0'
        self.assertFalse(osl_render.preview())
        self.cmds.warning.assert_called_once()

    def test_missing_plugin(self):
        self.cmds.pluginInfo.return_value = False
        self.cmds.loadPlugin.side_effect = RuntimeError('MtoA unavailable')
        self.assertFalse(osl_render.preview())
        self.cmds.arnoldRenderView.assert_not_called()
        self.assertIn('MtoA unavailable', self.cmds.warning.call_args.args[0])

    def test_no_camera_or_batch_never_starts_ipr(self):
        self.panel.return_value = None
        self.assertFalse(osl_render.preview())
        self.cmds.ls.return_value = ['|one|camera', '|two|camera']
        self.assertFalse(osl_render.preview(camera='camera'))
        self.cmds.about.return_value = True
        self.assertFalse(osl_render.preview())
        self.cmds.arnoldRenderView.assert_not_called()
        self.cmds.loadPlugin.assert_not_called()


if __name__ == '__main__':
    unittest.main()
