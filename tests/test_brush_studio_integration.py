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

    def test_impasto_osl_vm_compile_and_preset_wiring(self):
        from reatoon import osl_vm

        osl_path = ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'BrushStudio.osl'
        src = osl_path.read_text(encoding='utf-8-sig')
        prog = osl_vm.compile_osl_source(src)
        self.assertEqual(prog.warnings, [], f'Unexpected OSL VM warnings: {prog.warnings}')
        # GPU OSL VM shared memory register file MAX_SRAM_REGS = 72 in rtx_osl_eval.hlsl
        self.assertLessEqual(prog.num_regs, 72, f'BrushStudio.osl exceeded GPU SRAM regs: {prog.num_regs} > 72')
        param_names = {p.name for p in prog.params}
        for key in ('Impasto', 'Swirl', 'WetGloss', 'BrushSpace'):
            self.assertIn(key, param_names)

        brush_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'brush.py').read_text(encoding='utf-8')
        for token in ('"Impasto":', '"Swirl":', '"WetGloss":', 'IMPASTO_CONTROLS', 'BrushSpace'):
            self.assertIn(token, brush_src)

        panel_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'setpanel.py').read_text(encoding='utf-8')
        for token in (
            "'Impasto'", "'임파스토'", "'Impasto Relief'", "'임파스토 두께'",
            "'Swirl Flow'", "'소용돌이 흐름'", "'Wet Gloss'", "'젖은 광택'",
            'm.brush_preset', 'm.set_impasto_value', 'm.set_brush_space',
            "'BrushSpace'", "'좌표 기준'", "'실제 크기 (오브젝트)'",
            'class _ShaderPickerDialog', 'AddShaderBtn', 'MaterialList',
            'def add_material(', 'def remove_material(',
        ):
            self.assertIn(token, panel_src)

        graph_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'setgraph.py').read_text(encoding='utf-8')
        self.assertIn('def install_impasto(', graph_src)
        self.assertIn('BrushSpace', graph_src)

        model_src = (ROOT / 'scripts' / 'reatoon' / 'brush_studio' / 'src' / 'setmodel.py').read_text(encoding='utf-8')
        for sym in ('def brush_preset(', 'def set_impasto_value(', 'def set_brush_space(',
                    'def scene_shaders(', 'def selected_shader_nodes(', 'def add_materials(',
                    'def remove_materials(', 'def materials(', 'def material_clashes('):
            self.assertIn(sym, model_src)

    def test_osl_layered_texture_and_remap_hsv_support(self):
        from reatoon import shader_graph_compiler as sgc, osl_vm

        for nt in ('layeredTexture', 'remapHsv', 'remapColor', 'fractal', 'aiDot', 'aiStateVector', 'vectorProduct'):
            self.assertIn(nt, sgc._SHADING_TIME_NODE_TYPES)

        # 1. Pure-2D layeredTexture / remapHsv bakes to zero-stage RtxOslProbe(type=2)
        node_types = {'lt1': 'layeredTexture', 'rh1': 'remapHsv', 'curv1': 'aiCurvature'}
        pr, c_rgb = sgc.extract_baked_2d_graph_probe(
            'lt1', 'outColor', 0,
            node_type_fn=lambda n: node_types.get(n, ''),
            graph_tex_baker=lambda n, a: (42, (1.0, 1.0, 1.0), (0.4, 0.2, 0.1)),
        )
        self.assertIsNotNone(pr)
        self.assertIsNone(c_rgb)
        self.assertEqual(pr['type'], 2)
        self.assertEqual(pr['samples'], 42)
        self.assertEqual(pr['mean_rgb'], (0.4, 0.2, 0.1))

        # 2. 3D node (aiCurvature) refuses pure-2D bake and compiles via VM graph compiler
        pr3, c3 = sgc.extract_baked_2d_graph_probe(
            'curv1', 'outColor', 0,
            node_type_fn=lambda n: node_types.get(n, ''),
            graph_tex_baker=lambda n, a: (99, (1.0, 1.0, 1.0), (0.5, 0.5, 0.5)),
        )
        self.assertIsNone(pr3)
        self.assertIsNone(c3)

        # 3. Direct VM compilation of layeredTexture + remapHsv produces valid executable bytecode
        conns = {
            ('dst', 'Pigment'): ('lt1', 'outColor', None),
            ('lt1', 'inputs[0].color'): ('rh1', 'outColor', None),
            ('lt1', 'inputs[1].color'): ('f1', 'outColor', None),
            ('rh1', 'color'): ('f1', 'outColor', None),
        }
        nt_map = {'lt1': 'layeredTexture', 'rh1': 'remapHsv', 'f1': 'file'}
        compiled = sgc.compile_maya_graph_to_vm(
            [('Pre_0', 'dst', 'Pigment', (0.5, 0.5, 0.5))],
            node_type_fn=lambda n: nt_map.get(n, ''),
            src_plug_fn=lambda n, *attrs: next((conns[(n, a)] for a in attrs if (n, a) in conns), (None, None, None)),
            get_float_fn=lambda n, a, d=0.0: 0.5 if 'alpha' in a else (1.0 if 'isVisible' in a or 'blendMode' in a else d),
            get_vec3_fn=lambda n, a, d=(0.0, 0.0, 0.0): d,
            eval_static_fn=lambda n, a, d=(0.0, 0.0, 0.0): (False, d),
            tex_uploader=lambda n: 7,
            shader_name='TestLayeredRemap',
        )
        self.assertIsNotNone(compiled)
        self.assertGreater(len(compiled['prog'].instrs), 0)
        self.assertLessEqual(compiled['prog'].num_regs, 64)
        self.assertIn('Pre_0', compiled['prog'].output_regs)


if __name__ == '__main__':
    unittest.main()
