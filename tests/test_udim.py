"""Unit tests for ReaPencil real-time UDIM discovery, grid packing, and float EXR helpers."""
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _import_toon_viewport():
    """Import reatoon.toon_viewport with lightweight Maya stubs when running outside mayapy."""
    if 'reatoon.toon_viewport' in sys.modules:
        return sys.modules['reatoon.toon_viewport']
    if 'maya' not in sys.modules:
        maya_mod = types.ModuleType('maya')
        maya_mod.cmds = types.SimpleNamespace(workspace=lambda **kw: '')
        maya_mod.utils = types.SimpleNamespace()
        maya_api = types.ModuleType('maya.api')
        maya_api.OpenMaya = types.SimpleNamespace()
        maya_api.OpenMayaRender = types.SimpleNamespace()
        sys.modules['maya'] = maya_mod
        sys.modules['maya.cmds'] = maya_mod.cmds
        sys.modules['maya.utils'] = maya_mod.utils
        sys.modules['maya.api'] = maya_api
        sys.modules['maya.api.OpenMaya'] = maya_api.OpenMaya
        sys.modules['maya.api.OpenMayaRender'] = maya_api.OpenMayaRender
    return importlib.import_module('reatoon.toon_viewport')


class TestUdimHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tv = _import_toon_viewport()

    def test_udim_number_to_uv(self):
        fn = self.tv._udim_number_to_uv
        self.assertIsNone(fn(1000))
        self.assertIsNone(fn(999))
        self.assertEqual(fn(1001), (0, 0))
        self.assertEqual(fn(1002), (1, 0))
        self.assertEqual(fn(1010), (9, 0))
        self.assertEqual(fn(1011), (0, 1))
        self.assertEqual(fn(1021), (0, 2))
        self.assertEqual(fn(1024), (3, 2))
        self.assertIsNone(fn(2000))  # tv = 99 >= 64

    def test_scan_udim_tiles_tokens_and_concrete(self):
        tv = self.tv
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dragon_tiles = [1001, 1002, 1003, 1021, 1022, 1023, 1024]
            for n in dragon_tiles:
                (root / f'myrrgowl_model_body_BaseColor.{n}.exr').write_bytes(b'x')
            # Unrelated file that must NOT match
            (root / 'myrrgowl_model_body_Roughness.1001.exr').write_bytes(b'x')

            # <UDIM> token (Arnold aiImage or Maya file)
            t1 = tv._scan_udim_tiles_for_path(str(root / 'myrrgowl_model_body_BaseColor.<UDIM>.exr'))
            self.assertEqual(
                list(t1.keys()),
                [(0, 0), (1, 0), (2, 0), (0, 2), (1, 2), (2, 2), (3, 2)],
            )
            self.assertTrue(tv._is_udim_tile_dict_active(t1))

            # %(UDIM)d token
            t2 = tv._scan_udim_tiles_for_path(str(root / 'myrrgowl_model_body_BaseColor.%(UDIM)d.exr'))
            self.assertEqual(list(t2.keys()), list(t1.keys()))

            # Concrete tile path with allow_concrete_tile=False must NOT trigger UDIM scan
            t3 = tv._scan_udim_tiles_for_path(
                str(root / 'myrrgowl_model_body_BaseColor.1001.exr'),
                allow_concrete_tile=False,
            )
            self.assertEqual(t3, {})

            # Concrete tile path with allow_concrete_tile=True (Maya uvTilingMode=3) MUST find all 7 tiles
            t4 = tv._scan_udim_tiles_for_path(
                str(root / 'myrrgowl_model_body_BaseColor.1001.exr'),
                allow_concrete_tile=True,
            )
            self.assertEqual(list(t4.keys()), list(t1.keys()))

    def test_is_udim_active_single_origin_vs_offset(self):
        tv = self.tv
        self.assertFalse(tv._is_udim_tile_dict_active({}))
        self.assertFalse(tv._is_udim_tile_dict_active({(0, 0): 'a.1001.png'}))
        self.assertTrue(tv._is_udim_tile_dict_active({(1, 0): 'a.1002.png'}))
        self.assertTrue(tv._is_udim_tile_dict_active({(0, 0): 'a.1001.png', (1, 0): 'a.1002.png'}))

    def test_build_udim_grid_sparse_dragon_and_offset(self):
        tv = self.tv
        dragon_map = {
            (0, 0): 10, (1, 0): 11, (2, 0): 12,
            (0, 2): 13, (1, 2): 14, (2, 2): 15, (3, 2): 16,
        }
        min_u, min_v, cols, rows, flat, fb = tv._build_udim_grid(dragon_map)
        self.assertEqual((min_u, min_v, cols, rows), (0, 0, 4, 3))
        self.assertEqual(fb, 10)
        self.assertEqual(
            flat,
            [
                10, 11, 12, -1,   # v=0: 1001, 1002, 1003, empty
                -1, -1, -1, -1,   # v=1: empty
                13, 14, 15, 16,   # v=2: 1021, 1022, 1023, 1024
            ],
        )

        # Offset grid not containing (0, 0)
        off_map = {(1, 2): 20, (3, 2): 21}
        min_u2, min_v2, cols2, rows2, flat2, fb2 = tv._build_udim_grid(off_map)
        self.assertEqual((min_u2, min_v2, cols2, rows2), (1, 2, 3, 1))
        self.assertEqual(flat2, [20, -1, 21])
        self.assertEqual(fb2, 20)

    def test_float_decode_and_downsample_and_height_normal(self):
        tv = self.tv
        # Exact 4x integer box filter
        big = np.zeros((2048, 2048, 3), dtype=np.float32)
        big[:1024, :1024, 0] = 0.5
        small = tv._downsample_float_hwc(big, max_dim=1024)
        self.assertEqual(small.shape, (1024, 1024, 3))
        self.assertAlmostEqual(float(small[0, 0, 0]), 0.5, places=5)
        self.assertAlmostEqual(float(small[-1, -1, 0]), 0.0, places=5)

        # Float color space handling & NaN sanitization
        arr = np.array([[[0.5, 0.25, 0.1, 1.0], [np.nan, np.inf, -np.inf, 1.0]]], dtype=np.float32)
        raw_out = tv._decode_float_rgba_to_linear(arr.copy(), 'raw', True)
        self.assertAlmostEqual(float(raw_out[0, 0, 0]), 0.5, places=5)
        self.assertEqual(float(raw_out[0, 1, 0]), 0.0)
        self.assertAlmostEqual(float(raw_out[0, 1, 1]), 65504.0, places=1)

        # Linear Rec.709 -> ACEScg applies matrix without double-gamma
        lin_rec709 = np.array([[[1.0, 0.0, 0.0, 1.0]]], dtype=np.float32)
        aces = tv._decode_float_rgba_to_linear(lin_rec709.copy(), 'scene-linear rec.709-srgb', True)
        self.assertAlmostEqual(float(aces[0, 0, 0]), float(tv._REC709_TO_ACESCG[0, 0]), places=5)
        self.assertAlmostEqual(float(aces[0, 0, 1]), float(tv._REC709_TO_ACESCG[1, 0]), places=5)

        # Edge-clamped height-to-normal has no wrap-around seam on monotonic ramp
        ramp = np.tile(np.linspace(0.0, 1.0, 16, dtype=np.float32), (16, 1))
        nmap = tv._height_to_normal_rgba(ramp, 1.0)
        self.assertEqual(nmap.shape, (16, 16, 4))
        # Positive slope along +X -> nx < 0 -> nmap.r < 0.5 EVERYWHERE including left/right borders!
        self.assertTrue(np.all(nmap[..., 0] < 0.5))

    def test_multi_uv_layered_texture_and_circular_ramp_contract(self):
        root = Path(__file__).resolve().parents[1]
        hlsl = (root / 'scripts' / 'reatoon' / 'shaders' / 'rtx_pathtracer.hlsl').read_text(encoding='utf-8')
        tv_src = (root / 'scripts' / 'reatoon' / 'toon_viewport.py').read_text(encoding='utf-8')
        # Per-layer explicit UV0/UV1 color & mask sampling in GPU layeredTexture compositor
        self.assertIn('bool explicitUv = ((pl.flags & 0x200000u) != 0u);', hlsl)
        self.assertIn('float2 colUv = explicitUv ?', hlsl)
        self.assertIn('float2 maskUv = explicitUv ?', hlsl)
        # Exact Arnold MayaRamp Circular Ramp radius (sqrt(2) * length(d))
        self.assertIn('1.41421356f*length(d)', hlsl)
        # Multi-layer mixed-UV splitting in Python layeredTexture resolver
        self.assertIn('has_mixed_uv = (len(all_uvs) > 1)', tv_src)
        self.assertIn('0x200000 | (0x800000 if c_uv == 1 else 0) | (0x400000 if a_uv == 1 else 0)', tv_src)

    def test_surface_shader_projection_and_arnold_ramp_noise(self):
        tv = self.tv
        # 1. Arnold/MtoA ramp.noise is unipolar [0, +noise_amp] with mean ~0.5 * noise_amp and scale = 16 * noiseFreq
        u = np.linspace(0.0, 1.0, 128, endpoint=False, dtype=np.float32) + 0.5 / 128.0
        uu, vv = np.meshgrid(u, u)
        amp = 0.2298
        n = tv._maya_ramp_noise_2d(uu, vv, amp, 1.0)
        self.assertEqual(n.shape, (128, 128))
        self.assertGreaterEqual(float(n.min()), 0.0)
        self.assertLessEqual(float(n.max()), amp + 1e-5)
        self.assertAlmostEqual(float(n.mean()), 0.5 * amp, delta=0.025)
        # noiseFreq = 0 produces constant offset (matching MtoA scale 0 0 0, offset 0.75)
        n0 = tv._maya_ramp_noise_2d(uu, vv, amp, 0.0)
        self.assertAlmostEqual(float(n0.max() - n0.min()), 0.0, places=5)

        # 2. V-Ramp with noise=0.23 shifts transition [0.666..0.751] down by +0.5*amp (~0.55..0.64) like Arnold aa_ramp4
        entries = [(0.66605, (1.0, 1.0, 1.0)), (0.75092, (0.0, 0.0, 0.0))]
        arr = tv._eval_2d_maya_ramp_np(
            0, 1, entries, (1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1, 1),
            128, 128, noise_amp=amp, noise_freq=1.0,
        )
        # At v=0.50 (row 64): solid white (1.0); at v=0.70 (row 90): solid black (0.0)
        self.assertGreater(float(arr[64, :, 0].mean()), 0.95)
        self.assertLess(float(arr[90, :, 0].mean()), 0.05)

        # 3. surfaceShader routes 3D world-space projection layers through bCol -> unlit emission
        root = Path(__file__).resolve().parents[1]
        tv_src = (root / 'scripts' / 'reatoon' / 'toon_viewport.py').read_text(encoding='utf-8')
        self.assertIn("_resolve_base_color_with_world_proj(shader, uv1_nodes, attr='outColor')", tv_src)
        self.assertIn('rtx_proj_layers=tuple(ss_proj_layers)', tv_src)
        self.assertIn('has_2d_distort = (abs(noise_amp) > 1e-5 or abs(u_wave) > 1e-5 or abs(v_wave) > 1e-5)', tv_src)


if __name__ == '__main__':
    unittest.main()
