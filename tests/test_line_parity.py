"""Host-independent guardrails for the CPU PNG to Preview/Live comparison."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT)]
from reatoon import renderer, line_parity
from tools.compare_live_ink import line_scores, on_white


class LineMatchTests(unittest.TestCase):
    def test_empty_background_never_rewards_missing_ink(self):
        frame = np.zeros((512, 512, 4), np.uint8)
        with self.assertRaises(ValueError):
            line_scores(frame, frame)
        left, right = frame.copy(), frame.copy()
        left[40, 40, 3] = right[40, 41, 3] = 255
        self.assertEqual(line_scores(on_white(left), on_white(right))['score'], 0.)
        self.assertEqual(line_scores(on_white(left), on_white(frame))['score'], 0.)
        with self.assertRaises(ValueError):
            line_scores(frame, frame[:-1])

    def test_color_and_coverage_are_independent(self):
        red = np.array([[[255, 0, 0, 255]]], np.uint8)
        blue = red[:, :, [2, 1, 0, 3]]
        scores = line_scores(red, blue)
        self.assertEqual(scores['alpha_iou'], 100.)
        self.assertEqual(scores['color'], 0.)
        self.assertEqual(scores['score'], 0.)
        almost = red.copy()
        almost[..., 3] = 254
        scores = line_scores(red, on_white(almost))
        self.assertGreater(scores['alpha_iou'], 99.)
        self.assertEqual(scores['exact_pixels'], 0.)

    def test_png_quantization_at_strip_boundaries(self):
        rng = np.random.default_rng(42)
        for width, height, scale in [(17, 33, 1), (37, 49, 2), (256, 48, 3), (219, 63, 4)]:
            layer = rng.random((height * scale, width * scale, 4)).astype(np.float32)
            layer[..., :3] *= layer[..., 3:]
            layer[:2] = 0.
            packet = renderer._preview_line_packet(layer, scale)
            self.assertTrue(packet.flags.c_contiguous)
            self.assertTrue((packet[..., :3] <= packet[..., 3:]).all())
            cpu = renderer._white_matte_rgba(renderer._filter_line_samples(renderer._down(layer, scale)))
            png = np.clip(np.rint(cpu*255), 0, 255).astype(np.uint8)
            np.testing.assert_array_equal(on_white(packet), png)

    def test_exact_job_ignores_fast_options_preserves_input(self):
        scene = dict(line_sets={'a': dict(line_width=3)}, settings={'supersample': 3})
        base = dict(width=640, height=360, supersample=2, _preview_intersections=False,
                    _preview_profiles=False)
        settings = line_parity.settings_for(scene, base)
        with patch.object(renderer, 'render', return_value='result') as draw:
            self.assertEqual(line_parity.render(scene, settings), 'result')
        actual = draw.call_args.args[2]
        self.assertTrue(actual['triangle_outlines'] and actual['exact_visibility'])
        self.assertTrue(actual['_match_line_png'])
        self.assertEqual(actual['supersample'], 3)
        self.assertIs(actual['line_sets'], scene['line_sets'])
        self.assertNotIn('_preview_intersections', actual)
        self.assertNotIn('_preview_profiles', actual)
        self.assertIn('_preview_intersections', settings)
        self.assertEqual(base['supersample'], 2)


if __name__ == '__main__':
    unittest.main()
