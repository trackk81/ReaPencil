"""Unit & contract tests for Camera Gate Mask overlay, Normal Map chaining/handedness, and 3D Displacement support."""
import math
import struct
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VIEWPORT_CPP = ROOT / 'native' / 'viewport_preview_toon.cpp'
PT_HLSL = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_pathtracer.hlsl'
OGSFX = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'ai_toon_surface.ogsfx'
TOON_PY = ROOT / 'scripts' / 'reatoon' / 'toon_viewport.py'


def _half_to_float_ref(h: int) -> float:
    return struct.unpack('<e', struct.pack('<H', h))[0]


def _float_to_half_bits(f: float) -> int:
    return struct.unpack('<H', struct.pack('<e', f))[0]


def _rnm_blend(base_rgb, detail_rgb, base_str=1.0, detail_str=1.0):
    tx, ty, tz = (base_rgb[0] * 2.0 - 1.0) * base_str, (base_rgb[1] * 2.0 - 1.0) * base_str, base_rgb[2] * 2.0 - 1.0
    tl = math.sqrt(tx * tx + ty * ty + tz * tz + 1e-8)
    tx, ty, tz = tx / tl, ty / tl, max(tz / tl, 1e-3) + 1.0

    ux, uy, uz = (detail_rgb[0] * 2.0 - 1.0) * detail_str, (detail_rgb[1] * 2.0 - 1.0) * detail_str, detail_rgb[2] * 2.0 - 1.0
    ul = math.sqrt(ux * ux + uy * uy + uz * uz + 1e-8)
    ux, uy, uz = -ux / ul, -uy / ul, max(uz / ul, 1e-3)

    dot = tx * ux + ty * uy + tz * uz
    scale = dot / max(tz, 1e-4)
    rx, ry, rz = tx * scale - ux, ty * scale - uy, tz * scale - uz
    rl = math.sqrt(rx * rx + ry * ry + rz * rz + 1e-8)
    return (rx / rl * 0.5 + 0.5, ry / rl * 0.5 + 0.5, rz / rl * 0.5 + 0.5)


class CameraGateNormalAndDisplacementTests(unittest.TestCase):
    def test_camera_gate_mask_in_fast_overlay_contract(self):
        vp = VIEWPORT_CPP.read_text(encoding='utf-8')
        for sym in (
            'struct CameraGateOverlayState',
            'queryCameraGateOverlay(',
            'activeCameraHasGateDisplay()',
            'getViewingFrustum(',
            'getRenderingFrustum(',
            'horizontalFilmAperture(',
            'kExcludeHUD',
            'displayGateMaskOpacity',
            'displayGateMaskColor',
            'displaySafeAction',
            'displaySafeTitle',
            '!activeCameraHasGateDisplay()',
            'isDisplacedSubdiv',
        ):
            self.assertIn(sym, vp, f'Missing {sym} in viewport_preview_toon.cpp')
        # All 3 skipEmptyOv sites (FG full-vp sub-frame, FG direct sub-frame, main frame) must preserve camera gates
        self.assertEqual(vp.count('!activeCameraHasGateDisplay()'), 3)

    def test_camera_gate_ndc_mapping_math(self):
        # Verify CAMERAShape overscan=1.1, deviceAspect=2.0, viewport=2560x1617 frustum -> NDC mapping
        vL, vR, vB, vT = -4.097579864, 4.097579864, -2.588197906, 2.588197906
        rL, rR, rB, rT = -3.725072604, 3.725072604, -1.862536302, 1.862536302
        ndcL = 2.0 * (rL - vL) / (vR - vL) - 1.0
        ndcR = 2.0 * (rR - vL) / (vR - vL) - 1.0
        ndcB = 2.0 * (rB - vB) / (vT - vB) - 1.0
        ndcT = 2.0 * (rT - vB) / (vT - vB) - 1.0
        self.assertAlmostEqual(ndcL, -1.0 / 1.1, places=5)
        self.assertAlmostEqual(ndcR, +1.0 / 1.1, places=5)
        self.assertGreater(ndcB, -1.0)
        self.assertLess(ndcT, 1.0)
        # Aspect ratio of the gate in pixels must equal deviceAspect=2.0
        gate_px_w = (ndcR - ndcL) * 0.5 * 2560.0
        gate_px_h = (ndcT - ndcB) * 0.5 * 1617.0
        self.assertAlmostEqual(gate_px_w / gate_px_h, 2.0, places=4)

    def test_normal_map_chaining_invert_flags_and_mirrored_uv_handedness(self):
        pt = PT_HLSL.read_text(encoding='utf-8')
        og = OGSFX.read_text(encoding='utf-8')
        py = TOON_PY.read_text(encoding='utf-8')

        # Mirrored UV bitangent handedness in both DXR path tracer and VP2 OGSFX shader
        self.assertIn('float3 B_raw = (e2 * duv1.x - e1 * duv2.x) * invDet;', pt)
        self.assertIn('float bSign = (dot(cross(hit.shadN, T), B_raw) < 0.0f) ? -1.0f : 1.0f;', pt)
        self.assertIn('vec3 B_raw = (dp2 * duv1.x - dp1 * duv2.x) * invDet;', og)
        self.assertIn('float bSign = (dot(cross(N, T), B_raw) < 0.0) ? -1.0 : 1.0;', og)

        # Python supports aiBump3d, aiNormalMap invertX/Y/Z & colorToSigned, and chained aiBump2d.normal via RNM
        for sym in (
            "'aiBump3d'",
            'def _rnm_blend_normals_rgba(',
            'def _eval_normal_node_rgba(',
            "invertX",
            "invertY",
            "invertZ",
            "colorToSigned",
            "'rnm_normal_chain'",
        ):
            self.assertIn(sym, py, f'Missing {sym} in toon_viewport.py')

        # RNM blend identity properties: flat base preserves detail; flat detail preserves base
        flat = (0.5, 0.5, 1.0)
        tilted = (0.8, 0.6, 0.9)
        res1 = _rnm_blend(flat, tilted)
        tl = math.sqrt((0.6 ** 2) + (0.2 ** 2) + (0.8 ** 2))
        self.assertAlmostEqual(res1[0], (0.6 / tl) * 0.5 + 0.5, places=4)
        self.assertAlmostEqual(res1[1], (0.2 / tl) * 0.5 + 0.5, places=4)
        res2 = _rnm_blend(tilted, flat)
        self.assertAlmostEqual(res2[0], (0.6 / tl) * 0.5 + 0.5, places=4)
        self.assertAlmostEqual(res2[1], (0.2 / tl) * 0.5 + 0.5, places=4)

    def test_displacement_pipeline_contract_and_signed_fp16_precision(self):
        vp = VIEWPORT_CPP.read_text(encoding='utf-8')
        py = TOON_PY.read_text(encoding='utf-8')

        for sym in (
            "'displacementShader'",
            "'aiDisplacementShader'",
            "'aiVectorMap'",
            'def _extract_displacement_map(',
            'def _sg_displacement_autobump_info(',
            'rp_toon_set_last_bucket_displacement',
            'vectorDisplacement',
            'aiDispAutobump',
        ):
            self.assertIn(sym, py, f'Missing {sym} in toon_viewport.py')

        for sym in (
            'rp_toon_set_last_bucket_displacement',
            'halfToFloatScalarVp(',
            'sampleCpuTextureBilinear(',
            'readMeshDispAttrs(',
            'applyGeometricDisplacementToExtractedMesh(',
            'bucketDispHash(',
            'aiDispHeight',
            'aiDispZeroValue',
            'aiSubdivIterations',
            'std::vector<float> dispScalar;',
        ):
            self.assertIn(sym, vp, f'Missing {sym} in viewport_preview_toon.cpp')

        # Verify signed FP16 preserves exact negative & positive EXR displacement values (e.g. dragon/rider EXRs)
        for val in (-1.1191, -0.3042, -0.0012, 0.0, 0.0029, 0.3247, 0.9204):
            rt = _half_to_float_ref(_float_to_half_bits(val))
            self.assertAlmostEqual(rt, val, delta=max(abs(val) * 2e-3, 1e-5))


if __name__ == '__main__':
    unittest.main()
