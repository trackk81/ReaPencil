"""Unit tests for Brush Studio integration, icons, and installer/packager asset coverage."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))


class TestBrushStudioIntegration(unittest.TestCase):

    def test_icons_and_brush_studio_assets_exist(self):
        icons = ROOT / 'scripts' / 'reatoon' / 'icons'
        self.assertTrue((icons / 'post_processing.png').is_file())
        self.assertTrue((icons / 'brush_studio.png').is_file())
        self.assertGreater((icons / 'post_processing.png').stat().st_size, 500)
        self.assertGreater((icons / 'brush_studio.png').stat().st_size, 500)

        bs = ROOT / 'scripts' / 'reatoon' / 'brush_studio'
        for rel in (
            '__init__.py',
            'src/setpanel.py',
            'src/setmodel.py',
            'src/setgraph.py',
            'src/setsource.py',
            'src/brush.py',
            'src/hatch.py',
            'src/hatchlight.py',
            'src/outline.py',
            'src/unified.py',
            'src/BrushStudio.osl',
            'src/BrushHatch.osl',
            'src/BrushHighlight.osl',
            'src/BrushPencil.osl',
            'src/BrushMarks.h',
            'bin/BSOutline.dll',
            'bin/BSOutline.mtd',
            'bin/BSUnifiedShadow.dll',
            'bin/BSUnifiedShadow.mtd',
            'bridge/BSOutlineBoot.dll',
            'bridge/BSUnifiedShadowBoot.dll',
        ):
            self.assertTrue((bs / rel).is_file(), f'Missing integrated Brush Studio asset: {rel}')

    def test_menu_and_two_window_wiring(self):
        ui_src = (ROOT / 'scripts' / 'reatoon' / 'ui.py').read_text(encoding='utf-8')
        pp_pos = ui_src.find('Post-Processing')
        bs_pos = ui_src.find('Brush Studio')
        self.assertGreater(pp_pos, 0)
        self.assertGreater(bs_pos, pp_pos)
        self.assertIn('post_processing.png', ui_src)
        self.assertIn('brush_studio.png', ui_src)
        self.assertIn('_apply_menu_item_icon', ui_src)

        panel_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'setpanel.py').read_text(encoding='utf-8')
        self.assertIn('class BrushListWindow', panel_src)
        self.assertIn('def show_list(', panel_src)
        self.assertIn('def show_inspector(', panel_src)
        self.assertIn("w.setObjectName('SetList')", panel_src)
        self.assertIn("w.setObjectName('MeshList')", panel_src)
        self.assertIn("LIST_WORKSPACE='reaPencilBrushStudioListWorkspaceControl'", panel_src)
        self.assertIn("INSPECTOR_WORKSPACE='reaPencilBrushStudioInspectorWorkspaceControl'", panel_src)
        self.assertIn('workspaceControl(', panel_src)

        init_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / '__init__.py').read_text(encoding='utf-8')
        for sym in ('def _restore_list_workspace(', 'def _restore_inspector_workspace(', 'def _on_list_closed(', 'def _on_inspector_closed('):
            self.assertIn(sym, init_src)

        model_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'setmodel.py').read_text(encoding='utf-8')
        for sym in ('def studios(', 'def create_studio(', 'def set_studio_enabled(', 'def delete_studio('):
            self.assertIn(sym, model_src)

        source_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'setsource.py').read_text(encoding='utf-8')
        for sh in ('aiMatte', 'aiFlat', 'aiToon', 'aiCarPaint', 'aiStandardHair',
                   'aiWireframe', 'aiShadowMatte', 'aiLayerShader', 'aiMixShader',
                   'aiTwoSided', 'aiSwitch', 'aiRaySwitch', 'aiPassthrough',
                   'openPBRSurface', 'surfaceShader'):
            self.assertIn(f'"{sh}"', source_src)

        graph_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'setgraph.py').read_text(encoding='utf-8')
        self.assertIn('def _paint_channels(', graph_src)
        self.assertIn('def _paint_tree(', graph_src)
        self.assertIn('def _opacity_source_node(', graph_src)

    def test_installer_and_packager_include_icons_and_brush_studio(self):
        for rel in ('tools/install.py', 'tools/package_portable.py', 'tools/publish_github.py'):
            txt = (ROOT / rel).read_text(encoding='utf-8')
            self.assertIn('.png', txt, rel)
            self.assertIn('.osl', txt, rel)
            self.assertIn('.mtd', txt, rel)


if __name__ == '__main__':
    unittest.main()
