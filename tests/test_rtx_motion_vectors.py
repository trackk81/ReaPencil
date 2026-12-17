"""Unit & contract tests for RTX motion vectors, Reversed-Z DLSS depth, Bayer blue-noise RNG, and volumetric temporal reprojection."""
import math
import re
import struct
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RTX_ENGINE_CPP = ROOT / 'native' / 'rtx_engine.cpp'
VIEWPORT_CPP = ROOT / 'native' / 'viewport_preview_toon.cpp'
PT_HLSL = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_pathtracer.hlsl'
DN_HLSL = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_denoise.hlsl'
PT_DXIL = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_pathtracer.dxil'
DN_DXIL = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_denoise.dxil'

_BAYER4 = (
    0, 8, 2, 10,
    12, 4, 14, 6,
    3, 11, 1, 9,
    15, 7, 13, 5,
)


def _frac(x: float) -> float:
    return x - math.floor(x)


def _pcg_hash(v: int) -> int:
    v &= 0xFFFFFFFF
    state = (v * 747796405 + 2891336453) & 0xFFFFFFFF
    word = (((state >> ((state >> 28) + 4)) ^ state) * 277803737) & 0xFFFFFFFF
    return ((word >> 22) ^ word) & 0xFFFFFFFF


def _bayer4_tile_idx(x: int, y: int, tile_hash: int) -> int:
    lx = x & 3
    ly = y & 3
    if tile_hash & 1:
        lx ^= 3
    if tile_hash & 2:
        ly ^= 3
    if tile_hash & 4:
        lx, ly = ly, lx
    return _BAYER4[(ly << 2) | lx]


def _bayer_blue_1d(x: int, y: int, seq: int, dim: int) -> float:
    tx, ty = x >> 2, y >> 2
    h = _pcg_hash(((tx * 73856093) ^ (ty * 19349663) ^ ((dim + 1) * 83492791)) & 0xFFFFFFFF)
    idx = _bayer4_tile_idx(x, y, h)
    cp = ((h >> 8) & 0xFFFF) / 65536.0
    return _frac((idx + 0.5) / 16.0 + cp + 0.6180339887 * (seq + 1))


def _bayer_blue_2d(x: int, y: int, seq: int, dim: int):
    tx, ty = x >> 2, y >> 2
    h0 = _pcg_hash(((tx * 73856093) ^ (ty * 19349663) ^ ((dim * 2 + 1) * 83492791)) & 0xFFFFFFFF)
    h1 = _pcg_hash(h0 ^ 0x9E3779B9)
    u_idx = _bayer4_tile_idx(x, y, h0)
    u_hi = u_idx >> 2
    u_lo = u_idx & 3
    v_idx = ((u_hi ^ u_lo) << 2) | (u_hi ^ 2)
    cp_x = ((h0 >> 8) & 0xFFFF) / 65536.0
    cp_y = ((h1 >> 8) & 0xFFFF) / 65536.0
    return (
        _frac((u_idx + 0.5) / 16.0 + cp_x + (seq + 1) * 0.7548776662),
        _frac((v_idx + 0.5) / 16.0 + cp_y + (seq + 1) * 0.5698402910),
    )


def _to_fp16(val: float) -> float:
    return struct.unpack('<e', struct.pack('<e', val))[0]


class RtxMotionVectorAndDenoiseContractTests(unittest.TestCase):
    def test_playback_upload_order(self):
        engine = RTX_ENGINE_CPP.read_text(encoding='utf8')
        submit = engine.split('uint64_t submitPlayback(', 1)[1].split('return done;', 1)[0]
        self.assertLess(submit.index('ExecuteCommandLists'), submit.index('queue->Signal(fence.Get()'))
        miss = engine.split('++playbackMisses;', 1)[1]
        self.assertLess(miss.index('waitPlaybackUpload();'), miss.index('updateDynamicVertices('))
        viewport = VIEWPORT_CPP.read_text(encoding='utf8')
        sync = viewport.split('const bool lateUpload =', 1)[1].split('if (okDyn)', 1)[0]
        self.assertLess(sync.index('updateMeshBindingsCpu('), sync.index('collectLiveInstances('))
        self.assertLess(sync.index('collectLiveInstances('), sync.index('directDynStage = gRtxEngine.beginDynamicStaging'))
        self.assertLess(sync.index('gWorkerPool.parallelFor'), sync.index('commitDynamicStaging('))

    def test_dxil_binaries_are_present_and_up_to_date(self):
        for hlsl, dxil in ((PT_HLSL, PT_DXIL), (DN_HLSL, DN_DXIL)):
            self.assertTrue(dxil.exists(), f'Missing compiled shader: {dxil}')
            self.assertGreater(dxil.stat().st_size, 4096)
            self.assertGreaterEqual(
                dxil.stat().st_mtime + 1.0,
                hlsl.stat().st_mtime,
                f'{dxil.name} is older than {hlsl.name}',
            )

    def test_path_program_binaries_and_build_rules(self):
        # Runtime fallback is deliberately silent. Catch a missing or stale
        # specialized kernel here, before a package ships with slow startup.
        header = (ROOT / 'native/rtx_program.h').read_text(encoding='utf8')
        build = (ROOT / 'tools/build_toon.ps1').read_text(encoding='utf8')
        names = set(re.findall(r'return "([a-z_]+)";', header))
        variants = build.split('$variants = [ordered]@{', 1)[1].split('}', 1)[0]
        rules = set(re.findall(r'^\s+(\w+)\s*=\s*@\(', variants, re.MULTILINE))
        self.assertEqual(names, rules | {'opaque', 'pathtracer'})
        newest = max(PT_HLSL.stat().st_mtime, (PT_HLSL.parent/'procedural.hlsli').stat().st_mtime)
        for name in sorted(names):
            with self.subTest(name=name):
                blob = PT_HLSL.with_name('rtx_' + name + '.dxil')
                with blob.open('rb') as stream:
                    self.assertEqual(stream.read(4), b'DXBC')
                self.assertGreaterEqual(blob.stat().st_mtime + 1.0, newest)

    def test_descriptor_heap_and_shader_register_contract(self):
        engine = RTX_ENGINE_CPP.read_text(encoding='utf-8')
        pt = PT_HLSL.read_text(encoding='utf-8')
        dn = DN_HLSL.read_text(encoding='utf-8')

        # Path tracer prev-vertex & prev-instance SRVs + FrameCB fields
        for sym in (
            'kDescPrevDynVertices = 46',
            'kDescPrevInstanceWorld = 47',
            'kDescSrvMotionVec = 48',
            'kDescSrvVolHistory = 49',
            'kDescSrvPrevNormDepth = 50',
            'kDescBindlessBase = 56',
            'uint32_t temporalSeed;',
            'uint32_t dynVertStart;',
            'uint32_t overlayVertStart;',
            'uint32_t prevInstCount;',
            'float temporalAlpha;',
            'uint32_t temporalFlags;',
        ):
            self.assertIn(sym, engine, f'Missing {sym} in rtx_engine.cpp')

        for sym in (
            'uint gTemporalSeed;',
            'uint gDynVertStart;',
            'uint gOverlayVertStart;',
            'uint gPrevInstCount;',
            'StructuredBuffer<RtxVertex> gPrevDynVertices : register(t17);',
            'StructuredBuffer<float3x4> gPrevInstanceWorld : register(t18);',
            'float3 getPrevLocalPos(',
            'computeScreenMotionVec(clipP, hit.prevPos)',
            'ignBlue2D(',
            'uint sampleSeq = gTemporalSeed + sampleNum;',
        ):
            self.assertIn(sym, pt, f'Missing {sym} in rtx_pathtracer.hlsl')

        # No stale camera-only hit.pos motion vector formula left in primary geometry paths
        self.assertNotIn('mul(gPrevViewProj, float4(hit.pos, 1.0f))', pt)

        # Denoise shader Mode 0x380 must precede Mode 0x300
        pos_380 = dn.find('(gPassIndex & 0x380u) == 0x380u')
        pos_300 = dn.find('(gPassIndex & 0x300u) == 0x300u')
        self.assertGreater(pos_380, 0, 'Missing Mode 0x380 temporal volfog pass')
        self.assertGreater(pos_300, pos_380, 'Mode 0x380 must run before Mode 0x300 check')
        self.assertIn('Texture2D<float4> gPrevNormDepth : register(t4);', dn)
        self.assertIn('float gTemporalAlpha;', dn)
        self.assertIn('uint gTemporalFlags;', dn)

    def test_dlss_rr_history_and_timeline_scrub_dof_guards(self):
        engine = RTX_ENGINE_CPP.read_text(encoding='utf-8')
        vp = VIEWPORT_CPP.read_text(encoding='utf-8')

        # Persistent view/proj buffers + frameTimeDeltaMs in DlssBackend
        self.assertIn('InFrameTimeDeltaInMsec', engine)
        self.assertIn('lastViewMtx[16]', engine)
        self.assertIn('lastProjMtx[16]', engine)

        # Full-viewport external FG reuses RTX per-object motion vectors
        self.assertIn('gRtxMvec', engine)
        self.assertIn('gRtxCompDepth', engine)

        # Timeline scrub / deformation / camera motion must prevent raytraced DOF from disabling DLSS-RR
        self.assertIn('gDofLastMotionTime', vp)
        self.assertIn('gSetupTimeChangedThisFrame', vp)
        m = re.search(r'const bool dofMotionNow\s*=\s*([^;]+);', vp)
        self.assertIsNotNone(m, 'Missing dofMotionNow expression')
        expr = m.group(1)
        for token in ('forceInter', 'camMovedDof', 'gRtxDeformedThisFrame', 'gSetupTimeChangedThisFrame', 'isPlayingNow'):
            self.assertIn(token, expr)
        # Must NOT include bare lingering inInteraction (breaks stationary raytraced DOF settle)
        self.assertNotIn('inInteraction', expr)

    def test_reversed_z_dlss_depth_contract_and_fp16_precision(self):
        engine = RTX_ENGINE_CPP.read_text(encoding='utf-8')
        vp = VIEWPORT_CPP.read_text(encoding='utf-8')
        pt = PT_HLSL.read_text(encoding='utf-8')

        # DLSS-RR & DLSS-SR MUST set DepthInverted (1=near, 0=far) so near=0.1 cameras never collapse in FP16
        self.assertEqual(engine.count('NVSDK_NGX_DLSS_Feature_Flags_DepthInverted'), 2)
        self.assertIn('DLSSG.DepthInverted', engine)
        self.assertIn('depthInverted ? 1u : 0u', engine)
        self.assertIn('prevDepthInverted', engine)
        self.assertIn('float revDepthViewCol2[4];', engine)
        self.assertIn('float revDepthProjCoeffs[4];', engine)

        # Direct RTX projMatrix uses FP64 Reversed-Z while Full-Viewport OpenGL FG stays standard [0..1]
        self.assertIn('0.5 * projMtx(r, 3) - 0.5 * projMtx(r, 2)', vp)
        self.assertIn('0.5 * projMtx(r, 2) + 0.5 * projMtx(r, 3)', vp)

        # Shader uses computeReversedNdcDepth for firstNdcDepth (0.0=far) and preserves rawNdcDepth for firstCompDepth
        self.assertIn('float firstNdcDepth = 0.0f;', pt)
        self.assertIn('float computeReversedNdcDepth(', pt)
        self.assertEqual(pt.count('firstNdcDepth = computeReversedNdcDepth(hit.pos, clipP);'), 3)
        self.assertEqual(pt.count('firstCompDepth = rawNdcDepth;'), 3)
        self.assertNotIn('firstNdcDepth = rawNdcDepth;', pt)

        # Camera-relative FP64 invViewProjRel prevents FP32 ray-unprojection 10x10 block quantization at near=0.1!
        self.assertIn('invViewProjRel', vp)
        self.assertIn('camWorldOrigin', vp)
        self.assertIn('params.hasInvViewProjRel', engine)
        self.assertIn('float3 rayOrig = pNear.xyz + gCamRayOrigin;', pt)

        def f32(v: float) -> float:
            return struct.unpack('<f', struct.pack('<f', v))[0]

        # Simulate FP32 unprojection at near=0.1, far=10000, camPos=(4000, 3000, 2000) across adjacent pixels on 1920px viewport:
        near, far, p00, cam_x = 0.1, 10000.0, 1.35, 4000.0
        inv_p00 = 1.0 / p00
        inv_p23 = -(far - near) / (2.0 * far * near)
        inv_p33 = (far + near) / (2.0 * far * near)
        ndc0, ndc1 = 0.1000, 0.1000 + 2.0 / 1920.0
        # World-space invViewProj adds ndc*inv_p00 (~0.07) to (-inv_p23 + inv_p33)*cam_x (~40000) -> severe quantization!
        p_near_x0_old = f32(f32(f32(ndc0 * inv_p00) + f32(-1.0 * f32(inv_p23 * cam_x))) + f32(inv_p33 * cam_x)) / f32(1.0 / near)
        p_mid_x0_old = f32(f32(ndc0 * inv_p00) + f32(inv_p33 * cam_x)) / f32(inv_p33)
        p_near_x1_old = f32(f32(f32(ndc1 * inv_p00) + f32(-1.0 * f32(inv_p23 * cam_x))) + f32(inv_p33 * cam_x)) / f32(1.0 / near)
        p_mid_x1_old = f32(f32(ndc1 * inv_p00) + f32(inv_p33 * cam_x)) / f32(inv_p33)
        # Camera-relative invViewProjRel keeps zero camPos term during NDC unprojection -> exact ray step!
        dx_rel0 = f32(f32(ndc0 * inv_p00) / f32(inv_p33)) - f32(f32(ndc0 * inv_p00) / f32(1.0 / near))
        dx_rel1 = f32(f32(ndc1 * inv_p00) / f32(inv_p33)) - f32(f32(ndc1 * inv_p00) / f32(1.0 / near))
        expected_step = (ndc1 - ndc0) * inv_p00 * (1.0 / inv_p33 - near)
        rel_err = abs((dx_rel1 - dx_rel0) - expected_step) / expected_step
        old_err = abs(((p_mid_x1_old - p_near_x1_old) - (p_mid_x0_old - p_near_x0_old)) - expected_step) / expected_step
        self.assertLess(rel_err, 1e-4, f'Camera-relative unprojection lost precision: {rel_err}')
        self.assertGreater(old_err, 0.5, f'Expected world-space invViewProj to suffer >50% per-pixel error, got {old_err}')

        # Verify IEEE-754 FP16 precision on Maya default persp (near=0.1, far=10000 and far=1e6):
        # Forward-Z collapses dragon (d=500) & cave (d=2500) & sky to 1.0, while Reversed-Z keeps them cleanly separated!
        for far in (10000.0, 1_000_000.0):
            near = 0.1
            p22_rev = near / (far - near)
            p32_rev = (far * near) / (far - near)
            rev_dragon = (p32_rev - p22_rev * 500.0) / 500.0
            rev_cave = (p32_rev - p22_rev * 2500.0) / 2500.0
            fwd_dragon = 1.0 - rev_dragon
            fwd_cave = 1.0 - rev_cave
            self.assertEqual(_to_fp16(fwd_dragon), 1.0)
            self.assertEqual(_to_fp16(fwd_cave), 1.0)
            self.assertGreater(_to_fp16(rev_dragon), _to_fp16(rev_cave) * 4.0)
            self.assertGreater(_to_fp16(rev_cave), 0.0)

    def test_spatiotemporal_blue_noise_temporal_coverage_and_spatial_decorrelation(self):
        pt = PT_HLSL.read_text(encoding='utf-8')
        # Linear IGN diagonal lattice must be replaced by 4x4 tile-hashed Bayer multi-jitter
        self.assertNotIn('52.9829189f', pt)
        self.assertIn('kBayer4[16]', pt)
        self.assertIn('bayer4TileIdx(', pt)

        # Temporal coverage: 64 consecutive frames at fixed pixel should cover [0,1)^2 uniformly
        pts = [_bayer_blue_2d(320, 240, seq, 0) for seq in range(64)]
        mean_x = sum(p[0] for p in pts) / len(pts)
        mean_y = sum(p[1] for p in pts) / len(pts)
        self.assertAlmostEqual(mean_x, 0.5, delta=0.04)
        self.assertAlmostEqual(mean_y, 0.5, delta=0.04)
        self.assertEqual(len({(round(p[0], 5), round(p[1], 5)) for p in pts}), 64)

        # 4x4 tile multi-jittered stratification: verify exact 16-bin 1D stratification in BOTH U & V,
        # exact 16-cell (4x4) 2D coverage in tile frame, and full 4-quarter 2x2 blue-noise separation!
        for tx in range(4):
            for ty in range(4):
                x0, y0 = tx * 4, ty * 4
                h0 = _pcg_hash(((tx * 73856093) ^ (ty * 19349663) ^ 83492791) & 0xFFFFFFFF)
                cells = set()
                u_bins, v_bins = set(), set()
                for dy in range(4):
                    for dx in range(4):
                        u_idx = _bayer4_tile_idx(x0 + dx, y0 + dy, h0)
                        u_hi, u_lo = u_idx >> 2, u_idx & 3
                        v_idx = ((u_hi ^ u_lo) << 2) | (u_hi ^ 2)
                        cells.add((u_hi, v_idx >> 2))
                        u_bins.add(u_idx)
                        v_bins.add(v_idx)
                self.assertEqual(len(cells), 16, f'4x4 tile ({tx},{ty}) did not cover all 16 2D strata')
                self.assertEqual(len(u_bins), 16)
                self.assertEqual(len(v_bins), 16)
                # Every 2x2 sub-block inside the 4x4 tile must cover all 4 quarters in BOTH u and v
                for by in (0, 2):
                    for bx in (0, 2):
                        uq, vq = set(), set()
                        for dy in (0, 1):
                            for dx in (0, 1):
                                u_idx = _bayer4_tile_idx(x0 + bx + dx, y0 + by + dy, h0)
                                u_hi, u_lo = u_idx >> 2, u_idx & 3
                                v_idx = ((u_hi ^ u_lo) << 2) | (u_hi ^ 2)
                                uq.add(u_hi)
                                vq.add(v_idx >> 2)
                        self.assertEqual(len(uq), 4)
                        self.assertEqual(len(vq), 4)
                # Cranley-Patterson toroidal shift preserves exact 1/16 uniform spacing in U & V
                pts_tile = [_bayer_blue_2d(x0 + dx, y0 + dy, 0, 0) for dy in range(4) for dx in range(4)]
                us = sorted(p[0] for p in pts_tile)
                vs = sorted(p[1] for p in pts_tile)
                for i in range(16):
                    du = (us[(i + 1) % 16] - us[i]) % 1.0
                    dv = (vs[(i + 1) % 16] - vs[i]) % 1.0
                    self.assertAlmostEqual(du, 1.0 / 16.0, places=5)
                    self.assertAlmostEqual(dv, 1.0 / 16.0, places=5)

        # Spatial decorrelation: lag-1 neighbor correlation must be strongly negative (true blue noise!)
        # and macro-scale diagonal lag (~15px) must have near-zero correlation (no IGN diagonal striping!)
        grid = [[_bayer_blue_1d(x, y, 0, 5) - 0.5 for x in range(64)] for y in range(64)]
        var = sum(v * v for row in grid for v in row) / (64 * 64)
        cov_x = sum(grid[y][x] * grid[y][x + 1] for y in range(64) for x in range(63)) / (64 * 63)
        cov_y = sum(grid[y][x] * grid[y + 1][x] for y in range(63) for x in range(64)) / (63 * 64)
        cov_diag15 = sum(grid[y][x] * grid[y + 1][x + 15] for y in range(63) for x in range(49)) / (63 * 49)
        self.assertLess(cov_x / var, -0.20, f'Expected negative X blue-noise correlation, got {cov_x / var:.3f}')
        self.assertLess(cov_y / var, -0.10, f'Expected negative Y blue-noise correlation, got {cov_y / var:.3f}')
        self.assertLess(abs(cov_diag15 / var), 0.15, f'Unexpected diagonal lattice correlation {cov_diag15 / var:.3f}')

    def test_motion_vector_sign_convention(self):
        # Point moving +10px right from prev=90 to cur=100 must yield mv = -10px so prevPos = curPos + mv = 90
        w, h = 1920.0, 1080.0
        cur_ndc_x = (100.5 / w) * 2.0 - 1.0
        prev_ndc_x = (90.5 / w) * 2.0 - 1.0
        mv_x = (prev_ndc_x - cur_ndc_x) * 0.5 * w
        self.assertAlmostEqual(mv_x, -10.0, places=5)
        self.assertAlmostEqual(100.5 + mv_x, 90.5, places=5)


if __name__ == '__main__':
    unittest.main()
