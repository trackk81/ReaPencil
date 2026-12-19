"""Unit tests for the Unified Arnold/Maya Shader Graph Evaluator (`shader_graph_compiler.py`),
OSL `point("camera", ...)` space transforms, unified opacity stages, and texture/triplanar probes."""

import math
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from reatoon import osl_vm, osl_jit, osl_scene_extract, shader_graph_compiler as sgc


class TestUnifiedShaderGraphEvaluator(unittest.TestCase):

    def test_osl_camera_space_point_constructor(self):
        """`point("camera", 0, 0, 0)` must emit OP_TRANSFORM_P from camera(2) to world(0)
        so `distance(P, point("camera", 0, 0, 0))` computes true camera distance (not distance to world origin!)."""
        src = '''
        shader CamDistTest(output float Dist = 0.0) {
            Dist = distance(P, point("camera", 0, 0, 0));
        }
        '''
        prog = osl_vm.compile_osl_source(src)
        ops = [ins[0] & 0xFF for ins in prog.instrs]
        self.assertIn(osl_vm.OP_TRANSFORM_P, ops)
        # Verify camera at (1800, 150, -3600) and surface at (1803, 154, -3600) -> distance == 5.0 (NOT ~4030!)
        res = osl_vm.eval_program_cpu(
            prog,
            globals_map={'P': (1803.0, 154.0, -3600.0), 'cam_pos': (1800.0, 150.0, -3600.0)},
        )
        self.assertAlmostEqual(res['Dist'][0], 5.0, places=4)

    def test_unified_graph_compiler_file_range_mix_colorcorrect_triplanar(self):
        """Arbitrary Maya/Arnold DAGs (file -> aiRange, aiTriplanar, aiColorCorrect, aiMixRgba,
        aiNoise, aiFacingRatio, condition, multiplyDivide) compile to valid VM bytecode & match CPU math."""
        graph_types = {
            'texA': 'file',
            'rngA': 'aiRange',
            'ccA': 'aiColorCorrect',
            'triB': 'aiTriplanar',
            'imgB': 'aiImage',
            'mixAB': 'aiMixRgba',
            'mat': 'aiStandardSurface',
        }
        graph_conns = {
            ('mat', 'baseColor'): ('mixAB', 'outColor', 'mixAB.outColor'),
            ('mixAB', 'input1'): ('ccA', 'outColor', 'ccA.outColor'),
            ('mixAB', 'input2'): ('triB', 'outColor', 'triB.outColor'),
            ('ccA', 'input'): ('rngA', 'outColor', 'rngA.outColor'),
            ('rngA', 'input'): ('texA', 'outAlpha', 'texA.outAlpha'),
            ('triB', 'input'): ('imgB', 'outColor', 'imgB.outColor'),
        }
        floats = {
            ('rngA', 'inputMin'): 0.2, ('rngA', 'inputMax'): 0.8,
            ('rngA', 'outputMin'): 0.0, ('rngA', 'outputMax'): 1.0,
            ('rngA', 'smoothstep'): 1.0, ('rngA', 'bias'): 0.5,
            ('ccA', 'gamma'): 1.0, ('ccA', 'saturation'): 1.0,
            ('ccA', 'contrast'): 1.0, ('ccA', 'exposure'): 0.0, ('ccA', 'invert'): 0.0,
            ('ccA', 'mask'): 1.0,
            ('mixAB', 'mix'): 0.25,
            ('triB', 'coordSpace'): 0.0, ('triB', 'blend'): 0.1,
            ('imgB', 'sscale'): 1.0, ('imgB', 'tscale'): 1.0,
            ('texA', 'alphaGain'): 1.0, ('texA', 'alphaOffset'): 0.0,
        }
        vec3s = {
            ('ccA', 'multiply'): (1.0, 1.0, 1.0), ('ccA', 'add'): (0.0, 0.0, 0.0),
            ('triB', 'scale'): (0.1, 0.1, 0.1), ('triB', 'offset'): (0.0, 0.0, 0.0),
            ('imgB', 'multiply'): (1.0, 1.0, 1.0), ('imgB', 'offset'): (0.0, 0.0, 0.0),
        }

        def _nt(n): return graph_types.get(n, '')
        def _src(n, *attrs):
            for a in attrs:
                if (n, a) in graph_conns:
                    return graph_conns[(n, a)]
            return None, None, None
        def _gf(n, a, d=0.0): return float(floats.get((n, a), d))
        def _gv(n, a, d=(0.0, 0.0, 0.0)): return tuple(vec3s.get((n, a), d))
        def _st(n, a, d=(0.0, 0.0, 0.0)):
            if (n, a) in graph_conns:
                return False, d
            if (n, a) in vec3s:
                return True, vec3s[(n, a)]
            if (n, a) in floats:
                f = floats[(n, a)]
                return True, (f, f, f)
            return True, d
        def _tex(n): return {'texA': 5, 'imgB': 9}.get(n, -1)

        compiled = sgc.compile_maya_graph_to_vm(
            [('Out', 'mat', 'baseColor', (0.5, 0.5, 0.5))],
            node_type_fn=_nt, src_plug_fn=_src, get_float_fn=_gf, get_vec3_fn=_gv,
            eval_static_fn=_st, tex_uploader=_tex, shader_name='TestDAG',
        )
        self.assertIsNotNone(compiled)
        prog = compiled['prog']
        self.assertGreater(len(prog.instrs), 10)
        # JIT must transpile the compiled unified graph cleanly!
        hlsl = osl_jit.transpile_program_to_hlsl(prog, 1)
        self.assertIsNotNone(hlsl)
        # Evaluate on CPU with fake textures: texA alpha = 0.5 (smoothstep(0.2, 0.8, 0.5) = 0.5), imgB rgb = (0.8, 0.4, 0.2)
        # Expected mix(0.5, (0.8, 0.4, 0.2), 0.25) = (0.575, 0.475, 0.425)
        def _sample(tid, u, v):
            if tid == 5:
                return (0.0, 0.0, 0.0, 0.5)
            return (0.8, 0.4, 0.2, 1.0)
        ev = osl_vm.eval_program_cpu(
            prog,
            globals_map={'P': (1.0, 2.0, 3.0), 'N': (0.0, 1.0, 0.0), 'u': (0.5, 0.5, 0.5), 'v': (0.5, 0.5, 0.5), 'sample_tex': _sample},
        )
        self.assertAlmostEqual(ev['Out'][0], 0.575, places=4)
        self.assertAlmostEqual(ev['Out'][1], 0.475, places=4)
        self.assertAlmostEqual(ev['Out'][2], 0.425, places=4)

    def test_direct_texture_and_triplanar_probes(self):
        """`aiRange(file.outAlpha)` -> Probe type 2, `aiTriplanar(aiImage)` -> Probe type 3."""
        types = {'f1': 'file', 'r1': 'aiRange', 'img1': 'aiImage', 'tri1': 'aiTriplanar'}
        conns = {('r1', 'input'): ('f1', 'outAlpha', 'f1.outAlpha'), ('tri1', 'input'): ('img1', 'outColor', 'img1.outColor')}
        floats = {
            ('r1', 'inputMin'): 0.28, ('r1', 'inputMax'): 0.58, ('r1', 'outputMin'): 0.0, ('r1', 'outputMax'): 1.0,
            ('r1', 'smoothstep'): 1.0, ('r1', 'bias'): 0.5, ('r1', 'contrast'): 1.0,
            ('tri1', 'coordSpace'): 0.0, ('tri1', 'blend'): 0.075,
            ('img1', 'sscale'): 1.0, ('img1', 'tscale'): 1.0,
            ('f1', 'alphaGain'): 1.0, ('f1', 'alphaOffset'): 0.0,
        }
        vec3s = {
            ('tri1', 'scale'): (0.0128, 0.0128, 0.0128), ('tri1', 'offset'): (0.0, 0.0, 0.0),
            ('tri1', 'rotate'): (0.0, 0.0, 0.0), ('img1', 'multiply'): (1.0, 1.0, 1.0), ('img1', 'offset'): (0.0, 0.0, 0.0),
        }
        _nt = lambda n: types.get(n, '')
        _src = lambda n, *a: next((conns[(n, x)] for x in a if (n, x) in conns), (None, None, None))
        _gf = lambda n, a, d=0.0: float(floats.get((n, a), d))
        _gv = lambda n, a, d=(0.0, 0.0, 0.0): tuple(vec3s.get((n, a), d))
        _tx = lambda n: {'f1': 12, 'img1': 7}.get(n, -1)

        pr_rng = sgc.extract_direct_texture_probe('r1', 'outColor', 0, _nt, _src, _gf, _gv, _tx)
        self.assertIsNotNone(pr_rng)
        self.assertEqual(pr_rng['type'], 2)
        self.assertEqual(pr_rng['samples'], 12)
        self.assertTrue((pr_rng['flags'] & 1) and (pr_rng['flags'] & 4) and (pr_rng['flags'] & 8))
        self.assertAlmostEqual(pr_rng['param1'][0], 0.28, places=4)
        self.assertAlmostEqual(pr_rng['param1'][1], 0.58, places=4)

        pr_tri = sgc.extract_direct_texture_probe('tri1', 'outColor', 1, _nt, _src, _gf, _gv, _tx)
        self.assertIsNotNone(pr_tri)
        self.assertEqual(pr_tri['type'], 3)
        self.assertEqual(pr_tri['samples'], 7)
        self.assertAlmostEqual(pr_tri['param0'][0], 0.0128, places=4)
        self.assertAlmostEqual(pr_tri['param0'][3], 0.075, places=4)

    def test_opacity_binding_packing_and_hlsl_cpp_contracts(self):
        """Verify `opacity_stage_idx` packs into RtxOslBinding.pad and HLSL/C++ expose t27..t34."""
        prog = osl_vm.compile_osl_source('shader Op(output float Mask = 0.5) { Mask = 0.5; }')
        packed = osl_scene_extract.pack_osl_scene_buffers([{
            'stages': [{
                'prog': prog, 'mode': 3, 'flags': (prog.num_regs << 8),
                'out_regs': (255, 255, 255, 255, 0, 255, 255, 0), 'bus_inputs': (),
                'param_vals': (), 'probes': (),
                'overlay_color': (0, 0, 0, 0), 'overlay_pbr': (0, 0, 0, 0),
            }],
            'binding_flags': 2,
            'opacity_stage_idx': 0,
        }])
        s_start, s_cnt, b_flags, b_op_idx = struct.unpack('<4I', packed['binding_bytes'])
        self.assertEqual((s_start, s_cnt, b_flags, b_op_idx), (0, 1, 2, 0))

        osl_hlsl = (ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_osl_eval.hlsl').read_text(encoding='utf-8')
        pt_hlsl = (ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_pathtracer.hlsl').read_text(encoding='utf-8')
        cpp_src = (ROOT / 'native' / 'rtx_engine.cpp').read_text(encoding='utf-8')
        self.assertIn('evalTexture2DProbe', osl_hlsl)
        self.assertIn('evalTriplanarProbe', osl_hlsl)
        self.assertIn('evalOslOpacityStageLocal', osl_hlsl)
        self.assertIn('* mat.emissionWeight', osl_hlsl)
        self.assertIn('evalOslOpacityStage', pt_hlsl)
        self.assertIn('register(t27)', pt_hlsl)
        self.assertIn('0x20000000', pt_hlsl)
        self.assertIn('rLightLink[1].BaseShaderRegister = 27;', cpp_src)

    def test_post_osl_multiply_divide_and_airange_static_guard(self):
        """Post-OSL multiplyDivide compiles to a 1-instruction bus stage, and aiRange is shading-time."""
        g_types = {
            'Ink_Bitumen': 'aiStandardSurface',
            'Violet_Shadow_Bitumen': 'multiplyDivide',
            'Tone_Bitumen': 'aiOslShader',
        }
        g_conns = {
            ('Ink_Bitumen', 'emissionColor'): ('Violet_Shadow_Bitumen', 'output', 'Violet_Shadow_Bitumen.output'),
            ('Violet_Shadow_Bitumen', 'input1'): ('Tone_Bitumen', 'paramColor', 'Tone_Bitumen.paramColor'),
        }
        g_floats = {('Violet_Shadow_Bitumen', 'operation'): 1.0}
        g_vecs = {('Violet_Shadow_Bitumen', 'input2'): (0.82, 0.866, 1.115)}

        def src_plug(n, *attrs):
            for a in attrs:
                if (n, a) in g_conns:
                    return g_conns[(n, a)]
            return (None, None, None)

        res = sgc.compile_maya_graph_to_vm(
            [('emit', 'Ink_Bitumen', 'emissionColor', (0.0, 0.0, 0.0))],
            node_type_fn=lambda n: g_types.get(n, ''),
            src_plug_fn=src_plug,
            get_float_fn=lambda n, a, d=0.0: g_floats.get((n, a), d),
            get_vec3_fn=lambda n, a, d=(0.0, 0.0, 0.0): g_vecs.get((n, a), d),
            eval_static_fn=lambda n, a, d=(0.0, 0.0, 0.0): (False, d),
            shader_name='UnifiedPostChannelGraph',
        )
        self.assertIsNotNone(res)
        # Output attr 'paramColor' ends with 'r', must NOT be swizzled by _apply_swizzle!
        self.assertEqual(len(res['osl_deps']), 1)
        self.assertEqual(res['osl_deps'][0][1:], ('Tone_Bitumen', 'paramColor'))
        prog = res['prog']
        self.assertEqual(len(prog.instrs), 1)
        ev = osl_vm.eval_program_cpu(prog, {'osl_0': (0.1, 0.2, 0.3), 'p_1': (0.82, 0.866, 1.115)})
        self.assertAlmostEqual(ev['emit'][0], 0.082, places=4)
        self.assertAlmostEqual(ev['emit'][1], 0.1732, places=4)
        self.assertAlmostEqual(ev['emit'][2], 0.3345, places=4)

        # Ensure aiRange and multiplyDivide upstream of shading-time nodes are never statically folded
        self.assertIn('aiRange', osl_scene_extract._SHADING_TIME_NODE_SET)
        self.assertIn('aiColorCorrect', osl_scene_extract._SHADING_TIME_NODE_SET)
        self.assertIn('remapValue', osl_scene_extract._SHADING_TIME_NODE_SET)

        # Ensure Brush Studio network nodes with .message links from aiOslShader still fold static switches!
        osl_ext_src = (ROOT / 'scripts' / 'reatoon' / 'osl_scene_extract.py').read_text(encoding='utf-8')
        self.assertIn("src_plug.endswith('.message')", osl_ext_src)
        self.assertIn("if nt in ('network', 'objectSet', 'transform'", osl_ext_src)

    def test_ailayerrgba_vm_compilation_and_arnold_osl_channels(self):
        """aiLayerRgba multi-layer multiply/overwrite compiles cleanly to VM bytecode, and Arnold shader tables exist."""
        g_types = {
            'Matte1': 'aiMatte',
            'Layer1': 'aiLayerRgba',
        }
        g_conns = {
            ('Matte1', 'color'): ('Layer1', 'outColor', 'Layer1.outColor'),
        }
        g_floats = {
            ('Layer1', 'enable1'): 1.0,
            ('Layer1', 'enable2'): 1.0,
            ('Layer1', 'mix2'): 0.5,
            ('Layer1', 'operation2'): 5.0,  # multiply
        }
        g_vecs = {
            ('Layer1', 'input1'): (0.8, 0.4, 0.2),
            ('Layer1', 'input2'): (0.5, 0.5, 0.5),
        }

        def src_plug(n, *attrs):
            for a in attrs:
                if (n, a) in g_conns:
                    return g_conns[(n, a)]
            return (None, None, None)

        res = sgc.compile_maya_graph_to_vm(
            [('emit', 'Matte1', 'color', (0.0, 0.0, 0.0))],
            node_type_fn=lambda n: g_types.get(n, ''),
            src_plug_fn=src_plug,
            get_float_fn=lambda n, a, d=0.0: g_floats.get((n, a), d),
            get_vec3_fn=lambda n, a, d=(0.0, 0.0, 0.0): g_vecs.get((n, a), d),
            eval_static_fn=lambda n, a, d=(0.0, 0.0, 0.0): (False, d),
            shader_name='TestLayerRgba',
        )
        self.assertIsNotNone(res)
        prog = res['prog']
        # Build input overrides from compiled param_vals
        ov = {pd.name: res['param_vals'][pd.slot] for pd in prog.params}
        ev = osl_vm.eval_program_cpu(prog, ov)
        # mix(c1, c1*c2, 0.5) = c1 * 0.75 -> (0.6, 0.3, 0.15)
        self.assertAlmostEqual(ev['emit'][0], 0.6, places=4)
        self.assertAlmostEqual(ev['emit'][1], 0.3, places=4)
        self.assertAlmostEqual(ev['emit'][2], 0.15, places=4)

        for sh in ('aiMatte', 'aiFlat', 'aiToon', 'aiCarPaint', 'aiStandardHair', 'aiWireframe', 'aiShadowMatte'):
            self.assertIn(sh, osl_scene_extract._ARNOLD_CHAN_TABLE)

        # Constant reader used by force_white_params must survive fast_patch_osl_chain!
        self.assertEqual(
            osl_scene_extract._eval_compiled_reader(('const', None, False, False, (1.0, 1.0, 1.0))),
            (1.0, 1.0, 1.0),
        )


if __name__ == '__main__':
    unittest.main()
