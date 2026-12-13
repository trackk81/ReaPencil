import unittest

import numpy as np

from tools.compare_live_ink import compare


class LiveInkMetric(unittest.TestCase):
    def test_missed_stroke_is_not_diluted_by_background(self):
        frame = np.zeros((640, 960, 4), np.uint8)
        other = frame.copy()
        frame[0, 20:100, 3] = 255
        self.assertEqual(compare(frame, other)['error_pct'], 100)
        self.assertEqual(compare(frame, frame)['error_pct'], 0)

    def test_pixel_shift_is_counted(self):
        a = np.zeros((3, 3, 4), np.uint8)
        a[0, 0, 3] = 128
        b = np.roll(a, 1, axis=0)
        metrics = compare(a, b)
        self.assertEqual(metrics['error_pct'], 100)
        self.assertEqual(metrics['within_1px_error_pct'], 0)

    def test_alpha_difference(self):
        a = np.zeros((1, 1, 4), np.uint8)
        a[..., 3] = 200
        b = a.copy()
        b[..., 3] = 100
        self.assertAlmostEqual(compare(a, b)['error_pct'], 33.333)

