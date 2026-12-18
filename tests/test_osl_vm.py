"""Unit tests for the general Arnold OSL GPU VM compiler, bytecode packer, and HLSL/C++ contract."""

import re
import struct
import unittest
from pathlib import Path

from reatoon import osl_vm, osl_scene_extract


ROOT = Path(__file__).resolve().parents[1]
SHADER_DIR = ROOT / 'scripts' / 'reatoon' / 'shaders'
NATIVE_DIR = ROOT / 'native'


class TestOslVmCompilerAndRuntime(unittest.TestCase):
    def test_synthetic_arithmetic_control_flow_and_cache(self):
        src = r'''
shader TestSimple(
    color Tint = color(0.8, 0.4, 0.2),
    float Gain = 1.5,
    int Steps = 4,
    output color OutColor = color(0.0),
    output float OutMask = 0.0
) {
    float acc = 0.0;
    for (int i = 0; i < Steps; ++i) {
        if (i == 2) {
            continue;
        }
        acc += 0.25;
    }
    float lum = dot(vector(Tint[0], Tint[1], Tint[2]), vector(0.2126, 0.7152, 0.0722));
    OutMask = clamp(acc * Gain * lum, 0.0, 1.0);
    OutColor = mix(color(0.1, 0.2, 0.3), Tint, OutMask);
}
'''
        if not osl_vm.find_oslc():
            self.skipTest('Arnold oslc.exe not installed')

        p1 = osl_vm.compile_osl_source(src)
        p2 = osl_vm.compile_osl_source(src)
        self.assertEqual(p1.code_hash, p2.code_hash)
        self.assertEqual(p1.warnings, [])
        self.assertGreater(len(p1.instrs), 10)
        self.assertIn('OutColor', p1.output_regs)
        self.assertIn('OutMask', p1.output_regs)

        res = osl_vm.eval_program_cpu(p1)
        # Steps=4 skipping i=2 -> 3 iterations * 0.25 = 0.75
        expected_lum = 0.8 * 0.2126 + 0.4 * 0.7152 + 0.2 * 0.0722
        expected_mask = max(0.0, min(1.0, 0.75 * 1.5 * expected_lum))
        self.assertAlmostEqual(res['OutMask'][0], expected_mask, places=4)
        for ci, (a, b) in enumerate(((0.1, 0.8), (0.2, 0.4), (0.3, 0.2))):
            expected_c = a * (1.0 - expected_mask) + b * expected_mask
            self.assertAlmostEqual(res['OutColor'][ci], expected_c, places=4)

    def test_static_dx_dy_autodiff(self):
        src = r'''
shader TestDerivs(
    float Scale = 2.0,
    output float GradX = 0.0,
    output float GradY = 0.0
) {
    float f = P[0] * Scale + P[1] * 3.0;
    GradX = Dx(f);
    GradY = Dy(f);
}
'''
        if not osl_vm.find_oslc():
            self.skipTest('Arnold oslc.exe not installed')

        prog = osl_vm.compile_osl_source(src)
        self.assertTrue(prog.uses_derivatives)
        self.assertEqual(prog.warnings, [])
        res = osl_vm.eval_program_cpu(
            prog,
            globals_map={
                'P': (1.0, 2.0, 3.0),
                'dPdx': (0.5, 0.1, 0.0),
                'dPdy': (-0.2, 0.4, 0.0),
            },
        )
        # d(2*P.x + 3*P.y)/dx = 2*0.5 + 3*0.1 = 1.3
        # d(2*P.x + 3*P.y)/dy = 2*(-0.2) + 3*0.4 = 0.8
        self.assertAlmostEqual(res['GradX'][0], 1.3, places=4)
        self.assertAlmostEqual(res['GradY'][0], 0.8, places=4)

    def test_nested_if_else_ending_with_inner_if(self):
        """Regression test for BrushHatch Pattern==1 || Pattern==2 ending with inner if(Pattern==2)."""
        src = r'''
shader TestNestedIf(
    int Mode = 1,
    output float OutVal = 0.0
) {
    float a = 0.0;
    float b = 0.0;
    if (Mode == 1 || Mode == 2) {
        a = 10.0;
        if (Mode == 2) {
            b = 20.0;
        }
    } else {
        a = -99.0;
    }
    OutVal = a + b;
}
'''
        if not osl_vm.find_oslc():
            self.skipTest('Arnold oslc.exe not installed')

        prog = osl_vm.compile_osl_source(src)
        self.assertEqual(prog.warnings, [])
        self.assertAlmostEqual(osl_vm.eval_program_cpu(prog, {'Mode': 1})['OutVal'][0], 10.0, places=4)
        self.assertAlmostEqual(osl_vm.eval_program_cpu(prog, {'Mode': 2})['OutVal'][0], 30.0, places=4)
        self.assertAlmostEqual(osl_vm.eval_program_cpu(prog, {'Mode': 0})['OutVal'][0], -99.0, places=4)

    def test_brushstudio_oso_corpus_compiles_cleanly(self):
        src_dir = Path(r'D:\chatGPT\Aozora\BrushStudio\src')
        if not src_dir.is_dir():
            self.skipTest('BrushStudio sample OSO shaders not present on disk')
        for name in ('BrushStudio.oso', 'BrushPencil.oso', 'BrushHatch.oso', 'BrushHighlight.oso'):
            oso_path = src_dir / name
            if not oso_path.is_file():
                continue
            prog = osl_vm.compile_oso_to_vm(oso_path.read_text(encoding='utf-8', errors='replace'))
            self.assertEqual(prog.warnings, [], f'Unexpected warnings for {name}: {prog.warnings}')
            self.assertGreater(len(prog.instrs), 50)
            self.assertLessEqual(prog.num_regs, osl_vm.MAX_LOCAL_REGS)

    def test_pack_osl_scene_buffers_deduplicates_bytecode_and_matches_struct_sizes(self):
        pdef = osl_vm.OslParamDef(name='Tint', vtype='color', slot=0, default_rgb=(0.1, 0.2, 0.3))
        prog = osl_vm.CompiledOslProgram(
            shader_name='MockOsl',
            code_hash='deadbeef1234',
            instrs=[(osl_vm.pack_op_dst(osl_vm.OP_ASSIGN, 0), 256, 0, 0), (osl_vm.pack_op_dst(osl_vm.OP_RET, 0), 0, 0, 0)],
            consts=[(0.25, 0.5, 0.75, 0.0)],
            params=[pdef],
            param_map={'Tint': pdef},
            output_regs={'Out': (0, 'color')},
            num_regs=1,
            uses_derivatives=False,
            warnings=[],
        )
        stage_a = {
            'prog': prog,
            'mode': 0,
            'flags': 1,
            'out_regs': (0, 255, 255, 255, 255, 0, 255, 0),
            'bus_inputs': (),
            'param_vals': ((0.1, 0.2, 0.3),),
            'probes': ({
                'type': 0, 'flags': 1, 'samples': 2, 'target_param_slot': 0,
                'param0': (1e-4, 100.0, 0.01, 0.0),
                'param1': (0.0, 1.0, 0.0, 0.0),
                'white': (0.0, 0.0, 0.0, 1.0),
                'black': (1.0, 1.0, 1.0, 1.0),
            },),
            'overlay_color': (0.0, 0.0, 0.0, 0.0),
            'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
        }
        stage_b = dict(stage_a)
        stage_b['param_vals'] = ((0.9, 0.8, 0.7),)
        stage_b['probes'] = ()
        packed = osl_scene_extract.pack_osl_scene_buffers([
            {'stages': [stage_a]},
            {'stages': [stage_b]},
        ])
        self.assertEqual(packed['instr_count'], 2)
        self.assertEqual(len(packed['instr_bytes']), 2 * 16)
        self.assertEqual(packed['const_count'], 1)
        self.assertEqual(len(packed['const_floats']), 4)
        self.assertEqual(packed['probe_count'], 1)
        self.assertEqual(len(packed['probe_bytes']), 80)
        self.assertEqual(packed['stage_count'], 2)
        self.assertEqual(len(packed['stage_bytes']), 2 * 80)
        self.assertEqual(packed['binding_count'], 2)
        self.assertEqual(len(packed['binding_bytes']), 2 * 16)
        # Verify stage 1 reuses instrStart=0, constStart=0 while getting its own paramStart=64
        st1 = struct.unpack_from('<12I8f', packed['stage_bytes'], 80)
        self.assertEqual(st1[0], 0)   # instrStart deduplicated
        self.assertEqual(st1[1], 2)   # instrCount
        self.assertEqual(st1[2], 0)   # constStart deduplicated
        self.assertEqual(st1[3], 64)  # paramStart separate

    def test_hlsl_and_cpp_osl_contract_alignment(self):
        osl_hlsl = (SHADER_DIR / 'rtx_osl_eval.hlsl').read_text(encoding='utf-8')
        pt_hlsl = (SHADER_DIR / 'rtx_pathtracer.hlsl').read_text(encoding='utf-8')
        rtx_h = (NATIVE_DIR / 'rtx_engine.h').read_text(encoding='utf-8')

        # Struct static_asserts in C++ header
        self.assertIn('static_assert(sizeof(RtxMaterial) == 256', rtx_h)
        self.assertIn('static_assert(sizeof(RtxOslInstr) == 16', rtx_h)
        self.assertIn('static_assert(sizeof(RtxOslProbe) == 80', rtx_h)
        self.assertIn('static_assert(sizeof(RtxOslStage) == 80', rtx_h)
        self.assertIn('static_assert(sizeof(RtxOslBinding) == 16', rtx_h)

        # gSceneFlags bit 7 (128u) used for OSL G-buffer active flag (does not collide with prevDyn bits 16/32/64)
        self.assertIn('(gSceneFlags & 128u) != 0u', pt_hlsl)
        self.assertIn('Texture2D<float4> gOslBaseLit : register(t19);', pt_hlsl)
        self.assertIn('Texture2D<float4> gOslNormRough : register(t20);', pt_hlsl)
        self.assertIn('Texture2D<float4> gOslEmitMetal : register(t21);', pt_hlsl)

        # Explicit 3xfloat4 POD struct for object transform SRVs in rtx_osl_eval.hlsl
        # (DXC ignores row_major inside StructuredBuffer<row_major float3x4> and silently compiles column_major!)
        self.assertIn('struct RtxMat3x4', osl_hlsl)
        self.assertIn('StructuredBuffer<RtxMat3x4> gObjInvWorld : register(t15);', osl_hlsl)
        self.assertIn('StructuredBuffer<RtxMat3x4> gObjToWorld : register(t16);', osl_hlsl)
        self.assertNotIn('StructuredBuffer<row_major float3x4>', osl_hlsl)

        # Signed int16x2 SNORM normal unpacking must match rtx_pathtracer.hlsl
        self.assertIn('int ix = int(packed << 16) >> 16;', osl_hlsl)
        self.assertIn('int iy = int(packed) >> 16;', osl_hlsl)

        # All VM opcodes defined in Python exist in HLSL interpreter (op == Nu or case Nu:)
        hlsl_ops = {int(m) for m in re.findall(r'(?:\bop\s*==\s*|\bcase\s+)(\d+)u?\b', osl_hlsl)}
        py_ops = {
            v for k, v in vars(osl_vm).items()
            if k.startswith('OP_') and isinstance(v, int)
        }
        missing = py_ops - hlsl_ops
        self.assertEqual(missing, set(), f'Missing HLSL opcodes: {missing}')

        # JIT template markers and DX12 hot-swap API contract
        self.assertIn('// @@OSL_JIT_FUNCTIONS@@', osl_hlsl)
        self.assertIn('// @@OSL_JIT_DISPATCH@@', osl_hlsl)
        self.assertIn('void setOslJitDxil(', rtx_h)

    def test_osl_jit_transpile_and_stage_jit_id_packing(self):
        from reatoon import osl_jit
        src = """
        shader JitTest(float Scale = 2.0, color Tint = color(0.8, 0.5, 0.2), output color Out = 0) {
            float acc = 0.0;
            for (int i = 0; i < 3; i += 1) {
                if (i == 1) continue;
                acc += float(i) * Scale;
            }
            Out = Tint * clamp(acc * 0.25, 0.0, 1.0);
        }
        """
        prog = osl_vm.compile_osl_source(src)
        hlsl_fn, mode = osl_jit.transpile_program_to_hlsl(prog, 'oslJitProg_1')
        self.assertEqual(mode, 'structured')
        self.assertIn('void oslJitProg_1(', hlsl_fn)
        self.assertIn('gsRegs[0u][lane]', hlsl_fn)
        full_hlsl = osl_jit.generate_specialized_osl_hlsl([(1, prog)], include_vm_fallback=False)
        self.assertIn('#define MAX_SRAM_REGS_VAL 8u', full_hlsl)
        self.assertIn('case 1u: oslJitProg_1(', full_hlsl)
        # Verify jit_id packs into upper 16 bits of stage flags
        stage = {
            'prog': prog,
            'mode': 0,
            'flags': (prog.num_regs << 8) | 1,
            'out_regs': (0, 255, 255, 255, 255, 255, 255, 0),
            'bus_inputs': (),
            'param_vals': ((2.0, 2.0, 2.0), (0.8, 0.5, 0.2)),
            'probes': (),
            'overlay_color': (0.0, 0.0, 0.0, 0.0),
            'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
        }
        packed = osl_scene_extract.pack_osl_scene_buffers([{'stages': [stage]}], jit_id_map={prog.code_hash: 3})
        st0 = struct.unpack_from('<12I8f', packed['stage_bytes'], 0)
        self.assertEqual((st0[7] >> 16) & 0xFFFF, 3)

    def test_fast_patch_osl_chain_and_controller_contract(self):
        class _FakeAngle:
            def __init__(self, deg):
                self._deg = float(deg)
            def asDegrees(self):
                return self._deg

        class _FakePlug:
            isCompound = False
            def __init__(self, val):
                self.val = val
            def asFloat(self):
                return float(self.val)
            def asMAngle(self):
                return _FakeAngle(self.val)

        prog = osl_vm.compile_osl_source(
            'shader P(float BrushSize = 1.0, float SunYaw = 0.0, output color Out = 0) { Out = color(BrushSize, SunYaw, 0.0); }'
        )
        p_size = _FakePlug(2.5)
        p_yaw = _FakePlug(-42.0)
        p_sw = _FakePlug(1.0)
        chain = {
            'base_shader': 'baseStd',
            'stages': [{
                'prog': prog,
                'mode': 0,
                'flags': (prog.num_regs << 8) | 1,
                'out_regs': (0, 255, 255, 255, 255, 255, 255, 0),
                'bus_inputs': (),
                'param_vals': ((1.0, 1.0, 1.0), (0.0, 0.0, 0.0)),
                'probes': (),
                'overlay_color': (0.0, 0.0, 0.0, 0.0),
                'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                '_patch_entries': (
                    (0, ('om_plug', p_size, True, False, (1.0, 1.0, 1.0))),
                    (1, ('om_plug', p_yaw, True, True, (0.0, 0.0, 0.0))),
                ),
                '_probe_patches': (),
                '_overlay_patch': None,
            }],
            'signature': (),
            '_switch_checks': (('swNode', 'mix', 'one', 1.0, p_sw),),
        }
        orig_cmds = osl_scene_extract.cmds
        osl_scene_extract.cmds = object()
        try:
            self.assertTrue(osl_scene_extract.fast_patch_osl_chain(chain))
            self.assertEqual(chain['stages'][0]['param_vals'][0], (2.5, 2.5, 2.5))
            self.assertEqual(chain['stages'][0]['param_vals'][1], (-42.0, -42.0, -42.0))
            sig1 = chain['signature']
            p_size.val = 4.0
            self.assertTrue(osl_scene_extract.fast_patch_osl_chain(chain))
            self.assertEqual(chain['stages'][0]['param_vals'][0], (4.0, 4.0, 4.0))
            self.assertNotEqual(chain['signature'], sig1)
            # Flipping a switch must force full re-extract (return False)
            p_sw.val = 0.0
            self.assertFalse(osl_scene_extract.fast_patch_osl_chain(chain))
        finally:
            osl_scene_extract.cmds = orig_cmds

        # Regression guard on toon_viewport controller watching & base-material edit safety
        tv_src = (ROOT / 'scripts' / 'reatoon' / 'toon_viewport.py').read_text(encoding='utf-8')
        self.assertIn('_IGNORED_TRANSFORM_ATTRS', tv_src)
        self.assertIn('obj.hasFn(om.MFn.kShape)', tv_src)
        self.assertIn('fast_patch_osl_chain', tv_src)
        self.assertIn('base_mat_edited', tv_src)

    def test_light_transform_and_dynamic_attr_upstream_tracking(self):
        """Shader-driving light transforms (e.g. Brush Studio HatchDirection <- vectorProduct <- directionalLight)
        must be discovered across dynamic network/OSL attrs and trigger live OSL fast patching."""
        tv_src = (ROOT / 'scripts' / 'reatoon' / 'toon_viewport.py').read_text(encoding='utf-8')
        self.assertIn('_xform_to_sgs', tv_src)
        self.assertIn('_XFORM_DRIVER_ATTRS', tv_src)
        self.assertIn('_UPSTREAM_IGNORED_DEST_ATTRS', tv_src)
        self.assertIn('_enqueue_dag_ancestors', tv_src)
        self.assertIn('tname not in _xform_to_sgs or attr_name not in _XFORM_DRIVER_ATTRS', tv_src)
        self.assertIn("nt == 'transform' and node in _xform_to_sgs", tv_src)
        self.assertIn('eval_memo=_osl_eval_memo', tv_src)

        # Verify eval_memo deduplicates shared eval_static_value calls across SGs in fast_patch_osl_chain
        calls = []
        orig_uncached = osl_scene_extract._eval_static_value_uncached
        orig_cmds = osl_scene_extract.cmds

        def _fake_uncached(node, attr, default, depth):
            calls.append((node, attr))
            return True, (0.5, 0.5, 0.707)

        prog = osl_vm.compile_osl_source(
            'shader L(vector HatchDirection = vector(0, 1, 0), output color Out = 0) { Out = color(HatchDirection[0], HatchDirection[1], HatchDirection[2]); }'
        )
        chain_a = {
            'base_shader': 'baseA',
            'stages': [{
                'prog': prog, 'mode': 0, 'flags': (prog.num_regs << 8) | 1,
                'out_regs': (0, 255, 255, 255, 255, 255, 255, 0), 'bus_inputs': (),
                'param_vals': ((0.0, 1.0, 0.0),), 'probes': (),
                'overlay_color': (0.0, 0.0, 0.0, 0.0), 'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                '_patch_entries': ((0, ('eval', ('Shadow_WorldDirection', 'outColor'), False, False, (0.0, 1.0, 0.0))),),
                '_probe_patches': (), '_overlay_patch': None,
            }],
            'signature': (), '_switch_checks': (),
        }
        chain_b = {
            'base_shader': 'baseB',
            'stages': [dict(chain_a['stages'][0])],
            'signature': (), '_switch_checks': (),
        }
        osl_scene_extract._eval_static_value_uncached = _fake_uncached
        osl_scene_extract.cmds = object()
        try:
            memo = {}
            self.assertTrue(osl_scene_extract.fast_patch_osl_chain(chain_a, eval_memo=memo))
            self.assertTrue(osl_scene_extract.fast_patch_osl_chain(chain_b, eval_memo=memo))
            self.assertEqual(len(calls), 1)
            self.assertEqual(chain_b['stages'][0]['param_vals'][0], (0.5, 0.5, 0.707))
        finally:
            osl_scene_extract._eval_static_value_uncached = orig_uncached
            osl_scene_extract.cmds = orig_cmds

    def test_unified_shadow_blend_parity_and_fallback(self):
        """Synthesized BSUnifiedFillMix / BSUnifiedLineMix must match BrushStudio UnifiedShadow.cpp
        closure weights exactly, pack skipDirectShadow into RtxOslBinding.flags, and unwrap unknown
        custom C++ shader wrappers gracefully."""
        import struct
        prog_fill = osl_scene_extract._get_unified_mix_prog('fill')
        prog_line = osl_scene_extract._get_unified_mix_prog('line')
        self.assertIsNotNone(prog_fill)
        self.assertIsNotNone(prog_line)

        cases = [
            (0.0, 0.0, 0.875, 1.0),
            (1.0, 0.0, 0.875, 1.0),
            (1.0, 1.0, 0.875, 1.0),
            (1.0, 1.0, 0.875, 0.0),
            (0.65, 0.4, 0.875, 1.0),
            (0.8, 0.9, 0.0, 1.0),
            (0.8, 0.9, 1.0, 1.0),
            (0.35, 0.7, 0.5, 0.0),
        ]
        for edge_in, strokes_in, density_in, overlay_in in cases:
            e = max(0.0, min(1.0, edge_in))
            s = max(0.0, min(1.0, strokes_in)) if (e > 0.0 and overlay_in > 0.5) else 0.0
            exp_line = e * s
            exp_fill = (e - exp_line) * max(0.0, min(1.0, density_in))
            exp_paint = 1.0 - exp_line - exp_fill

            r_fill = osl_vm.eval_program_cpu(
                prog_fill,
                {'Edge': (edge_in,) * 3, 'Strokes': (strokes_in,) * 3,
                 'Density': (density_in,) * 3, 'Overlay': (overlay_in,) * 3},
            )['MixWeight'][0]
            r_line = osl_vm.eval_program_cpu(
                prog_line,
                {'Edge': (edge_in,) * 3, 'Strokes': (strokes_in,) * 3,
                 'Overlay': (overlay_in,) * 3},
            )['MixWeight'][0]

            # Sequential stage blend: first lerp(paint, fill, r_fill), then lerp(..., ink, r_line)
            got_ink = r_line
            got_fill = r_fill * (1.0 - r_line)
            got_paint = (1.0 - r_fill) * (1.0 - r_line)
            self.assertAlmostEqual(got_ink, exp_line, places=5, msg=f'ink mismatch for {cases}')
            self.assertAlmostEqual(got_fill, exp_fill, places=5, msg=f'fill mismatch for {cases}')
            self.assertAlmostEqual(got_paint, exp_paint, places=5, msg=f'paint mismatch for {cases}')

        # Verify binding_flags is packed into RtxOslBinding.flags (uint32 word 2)
        packed = osl_scene_extract.pack_osl_scene_buffers([{
            'stages': [{
                'prog': prog_line, 'mode': 1, 'flags': (prog_line.num_regs << 8),
                'out_regs': (255, 255, 255, 255, 0, 255, 255, 0), 'bus_inputs': (),
                'param_vals': ((0.0, 0.0, 0.0),) * len(prog_line.params), 'probes': (),
                'overlay_color': (0.01, 0.01, 0.02, 1.0), 'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
            }],
            'binding_flags': 1,
        }])
        s_start, s_cnt, b_flags, _ = struct.unpack('<4I', packed['binding_bytes'])
        self.assertEqual((s_start, s_cnt, b_flags), (0, 1, 1))

        # Verify HLSL skipDirectShadow contract & JIT format version bump
        osl_hlsl = (ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_osl_eval.hlsl').read_text(encoding='utf-8')
        pt_hlsl = (ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_pathtracer.hlsl').read_text(encoding='utf-8')
        self.assertIn('skipShadow = ((bind.flags & 1u) != 0u)', osl_hlsl)
        self.assertIn('curLitScale + 2.0f', osl_hlsl)
        self.assertIn('bool skipDirectShadow;', pt_hlsl)
        self.assertIn('!em.skipDirectShadow', pt_hlsl)
        from reatoon import osl_jit
        self.assertNotEqual(osl_jit._JIT_FORMAT_VERSION, 'RP_OSL_JIT_V1')

        # Verify general unknown custom C++ wrapper shader unwrap fallback
        orig_nt = osl_scene_extract._node_type
        orig_src = osl_scene_extract._src_plug
        try:
            osl_scene_extract._node_type = lambda n: {'myCustomDllShader': 'aiFutureCustomWrapper', 'baseSurf': 'aiStandardSurface'}.get(n, '')
            osl_scene_extract._src_plug = lambda n, *attrs: ('baseSurf', 'outColor', 'baseSurf.outColor') if (n == 'myCustomDllShader' and 'legacy' in attrs) else (None, None, None)
            self.assertEqual(osl_scene_extract.unwrap_shader_node('myCustomDllShader'), 'baseSurf')
        finally:
            osl_scene_extract._node_type = orig_nt
            osl_scene_extract._src_plug = orig_src


if __name__ == '__main__':
    unittest.main()
