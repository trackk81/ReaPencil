"""Unit tests for ReaPencil per-shot Post-Processing data model & file import/export."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from reatoon import post_process as pp


class TestPostProcessModel(unittest.TestCase):
    def test_defaults_and_pack_length(self):
        cfg = pp.normalize_settings()
        self.assertFalse(cfg['enabled'])
        self.assertEqual(cfg['version'], pp.SCHEMA_VERSION)
        packed = pp.pack_floats(cfg)
        self.assertEqual(len(packed), 60)
        self.assertEqual(packed[0], 0.0)
        self.assertEqual(packed[1], 1.0)
        self.assertEqual(packed[46], 0.0)
        self.assertAlmostEqual(packed[48], 1.45, places=4)
        self.assertAlmostEqual(packed[49], 2.0, places=4)
        self.assertAlmostEqual(packed[2], 1.0)
        self.assertAlmostEqual(packed[12], 1.0)
        self.assertAlmostEqual(packed[13], 1.0)
        self.assertEqual(packed[36], 0.0)
        self.assertAlmostEqual(packed[39], 0.85)

    def test_clamping_and_non_finite_safety(self):
        cfg = pp.normalize_settings({
            'enabled': True,
            'bloom_threshold': -5.0,
            'bloom_intensity': float('nan'),
            'exposure': 99.0,
            'contrast': -2.0,
            'tone_map_mode': 7,
            'lift': [-9.0, float('inf'), 0.2],
            'gamma': [0.0, 1.2, 10.0],
        })
        self.assertTrue(cfg['enabled'])
        self.assertEqual(cfg['bloom_threshold'], 0.0)
        self.assertEqual(cfg['bloom_intensity'], pp.DEFAULT_SETTINGS['bloom_intensity'])
        self.assertEqual(cfg['exposure'], 6.0)
        self.assertEqual(cfg['contrast'], 0.1)
        self.assertEqual(cfg['tone_map_mode'], 3)
        self.assertEqual(cfg['lift'], [-0.5, 0.0, 0.2])
        self.assertEqual(cfg['gamma'], [0.1, 1.2, 3.0])

    def test_all_presets_valid(self):
        self.assertGreaterEqual(len(pp.PRESETS), 5)
        for key, en, ko, _ in pp.PRESETS:
            self.assertTrue(en and ko)
            cfg = pp.get_preset(key)
            self.assertTrue(cfg['enabled'])
            packed = pp.pack_floats(cfg)
            self.assertEqual(len(packed), 60)
            self.assertEqual(packed[0], 1.0)

    def test_depth_height_fog_pack_and_clamping(self):
        cfg = pp.normalize_settings({
            'enabled': True,
            'fog_enabled': True,
            'fog_density': 99.0,
            'fog_start': -10.0,
            'fog_max_opacity': 2.5,
            'fog_height': 12.5,
            'fog_height_falloff': -1.0,
            'fog_color': [-1.0, 0.5, 9.0],
            'fog_affect_background': 0.75,
        })
        self.assertTrue(cfg['fog_enabled'])
        self.assertEqual(cfg['fog_density'], 5.0)
        self.assertEqual(cfg['fog_start'], 0.0)
        self.assertEqual(cfg['fog_max_opacity'], 1.0)
        self.assertAlmostEqual(cfg['fog_height'], 12.5)
        self.assertEqual(cfg['fog_height_falloff'], 0.0)
        self.assertEqual(cfg['fog_color'], [0.0, 0.5, 4.0])
        self.assertAlmostEqual(cfg['fog_affect_background'], 0.75)
        packed = pp.pack_floats(cfg)
        self.assertEqual(packed[36], 1.0)
        self.assertAlmostEqual(packed[37], 5.0)
        self.assertAlmostEqual(packed[40], 12.5)
        self.assertAlmostEqual(packed[45], 0.75)

    def test_json_export_and_import_roundtrip(self):
        src = pp.get_preset('cinematic_cool')
        src['bloom_tint'] = [0.85, 0.92, 1.0]
        src['sharpen'] = 0.35
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'shot01_post.json'
            pp.export_json(out, src)
            loaded = pp.import_file(out)
        self.assertEqual(loaded, src)

    def test_import_directly_from_maya_ascii_scene(self):
        src = pp.get_preset('warm_sunset')
        payload = json.dumps(src, sort_keys=True, separators=(',', ':'))
        escaped = payload.replace('\\', '\\\\').replace('"', '\\"')
        fake_ma = (
            '//Maya ASCII 2025 scene\n'
            'createNode network -n "reaPencilPostProcess";\n'
            '\taddAttr -ci true -sn "rpPostProcessJson" -ln "rpPostProcessJson" -dt "string";\n'
            f'\tsetAttr ".rpPostProcessJson" -type "string" "{escaped}";\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            ma_path = Path(tmp) / 'shot_A.ma'
            ma_path.write_text(fake_ma, encoding='utf-8')
            loaded = pp.import_file(ma_path)
        self.assertEqual(loaded, src)

    def test_color_wheel_bijection_and_zero_luma_drift(self):
        for wx, wy, master, scale in (
            (0.0, 0.0, 1.0, 0.45),
            (0.6, 0.0, 1.0, 0.45),
            (-0.3, 0.5, 1.1, 0.65),
            (0.2, -0.4, 0.05, 0.24),
        ):
            rgb = pp.wheel_to_rgb(wx, wy, master, scale, -0.5, 4.0)
            self.assertAlmostEqual(sum(rgb) / 3.0, master, places=6)
            rx, ry, rm = pp.rgb_to_wheel(rgb, scale)
            self.assertAlmostEqual(rx, wx, places=5)
            self.assertAlmostEqual(ry, wy, places=5)
            self.assertAlmostEqual(rm, master, places=5)

    def test_compute_focus_distance_along_camera(self):
        # Camera at (0, 3, 20) looking along (0, 0, -1), hero object at (2, 3, 0) -> flat-field dist = 20.0
        fd = pp.compute_focus_distance_along_camera((0, 3, 20), (0, 0, -1), (2, 3, 0), 1.0)
        self.assertAlmostEqual(fd, 20.0, places=5)
        # Scaled camera rig (scale = 2.0) -> local focusDistance = 10.0
        fd_scaled = pp.compute_focus_distance_along_camera((0, 3, 20), (0, 0, -1), (0, 3, 0), 2.0)
        self.assertAlmostEqual(fd_scaled, 10.0, places=5)

    def test_outline_sets_legacy_migration(self):
        legacy = {
            'outline_enabled': True,
            'outline_width': 3.25,
            'outline_offset': 6.0,
            'outline_color': [0.8, 0.1, 0.2],
            'outline_targets': ['|pCube1', '|pCube1', '  |pCube2  '],
        }
        cfg = pp.normalize_settings(legacy)
        self.assertTrue(cfg['outline_enabled'])
        self.assertEqual(len(cfg['outline_sets']), 1)
        s0 = cfg['outline_sets'][0]
        self.assertEqual(s0['name'], 'Outline Set 1')
        self.assertTrue(s0['enabled'])
        self.assertAlmostEqual(s0['width'], 3.25, places=4)
        self.assertAlmostEqual(s0['offset'], 6.0, places=4)
        self.assertEqual(s0['color'], [0.8, 0.1, 0.2])
        self.assertEqual(s0['targets'], ['|pCube1', '|pCube2'])

    def test_outline_sets_multi_pack_and_roundtrip(self):
        s1 = pp.default_outline_set('Cube A')
        s1['targets'] = ['|pCube1']
        s1['width'] = 2.5
        s1['offset'] = 4.0
        s1['color'] = [0.02, 0.02, 0.05]
        s2 = pp.default_outline_set('Cube B')
        s2['targets'] = ['|pCube2']
        s2['width'] = 3.0
        s2['offset'] = 6.0
        s2['color'] = [0.9, 0.1, 0.1]
        s2['enabled'] = True
        s2['distance_scale'] = True
        s2['ref_distance'] = 18.5

        cfg = pp.normalize_settings({
            'outline_enabled': True,
            'outline_sets': [s1, s2],
            'outline_active_set': 1,
        })
        self.assertEqual(len(cfg['outline_sets']), 2)
        self.assertEqual(cfg['outline_active_set'], 1)
        # Active set (index 1) mirrors into flat legacy fields
        self.assertAlmostEqual(cfg['outline_width'], 3.0, places=4)
        self.assertTrue(cfg['outline_distance_scale'])
        self.assertAlmostEqual(cfg['outline_ref_distance'], 18.5, places=4)
        self.assertEqual(cfg['outline_targets'], ['|pCube2'])
        self.assertEqual(pp.next_outline_set_name(cfg['outline_sets']), 'Outline Set 1')

        count, floats, groups = pp.pack_outline_sets(cfg, resolve_shapes=False)
        self.assertEqual(count, 2)
        self.assertEqual(len(floats), 32)
        self.assertEqual(groups, [['|pCube1'], ['|pCube2']])
        self.assertAlmostEqual(floats[2], 2.5, places=4)
        self.assertAlmostEqual(floats[14], 0.0, places=4)
        self.assertAlmostEqual(floats[16 + 2], 3.0, places=4)
        self.assertAlmostEqual(floats[16 + 11], 0.9, places=4)
        self.assertAlmostEqual(floats[16 + 14], 1.0, places=4)
        self.assertAlmostEqual(floats[16 + 15], 18.5, places=4)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'multi_outline.json'
            pp.export_json(p, cfg)
            loaded = pp.import_file(p)
        self.assertEqual(loaded, cfg)


if __name__ == '__main__':
    unittest.main()
