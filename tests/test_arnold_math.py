"""Tests for the same math kernels used for constant and textured inputs."""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import arnold_math as am


class ArnoldMathTests(unittest.TestCase):
    def test_all_operators_and_image_broadcast(self):
        x = np.array([.25, .5, .75], dtype=np.float32)
        y = np.array([1., 2., 3.], dtype=np.float32)
        image = np.tile(x, (2, 4, 1))
        for node, attrs in am.INPUTS.items():
            with self.subTest(node=node):
                options = tuple(1. for _ in am.OPTIONS.get(node, ()))
                args = [y] if len(attrs) == 2 else []
                constant = am.evaluate(node, options, x, *args)
                pixels = am.evaluate(node, options, image, *args)
                self.assertEqual(pixels.shape, image.shape)
                self.assertEqual(pixels.dtype, np.float32)
                self.assertTrue(np.all(np.isfinite(pixels)))
                np.testing.assert_allclose(pixels, np.broadcast_to(constant, image.shape))
        np.testing.assert_array_equal(x, [.25, .5, .75])

    def test_vector_ops(self):
        x = np.array([3., 4., 0.], dtype=np.float32)
        y = np.array([1., 0., 0.], dtype=np.float32)
        np.testing.assert_allclose(am.evaluate('aiDot', (), x, y), [3.]*3)
        np.testing.assert_allclose(am.evaluate('aiCross', (), x, y), [0., 0., -4.])
        np.testing.assert_allclose(am.evaluate('aiNormalize', (), x), [.6, .8, 0.])
        for i, norm in enumerate((7., 5., 25.)):
            np.testing.assert_allclose(am.evaluate('aiLength', (i,), x), [norm]*3)
        rgb = am.evaluate('aiVectorToRgb', (2,), y)
        np.testing.assert_allclose(am.evaluate('aiRgbToVector', (1,), rgb), y)

    def test_angles_and_logarithms(self):
        angles = np.array([0., 30., 90.], dtype=np.float32)
        np.testing.assert_allclose(am.evaluate('aiTrigo', (1, 1, 1., 0.), angles), [0., .5, 1.])
        a = np.array([1., 2., 8.], dtype=np.float32)
        np.testing.assert_allclose(am.evaluate('aiLog', (), a, np.full_like(a, 2.)), [0., 1., 3.])
        np.testing.assert_allclose(am.evaluate('aiAtan', (1,), a, a), [45.]*3)

    def test_zero_divisors_and_bad_pixels(self):
        zeros = np.zeros(3, dtype=np.float32)
        for op in ('aiNormalize', 'aiReciprocal'):
            np.testing.assert_array_equal(am.evaluate(op, (), zeros), zeros)
        bad = np.array([np.nan, 1., np.inf], dtype=np.float32)
        np.testing.assert_array_equal(am.evaluate('aiIsFinite', (), bad), zeros)
        self.assertTrue(np.isfinite(am.evaluate('aiModulo', (), bad, zeros)).all())
        self.assertTrue(np.isnan(bad[0]))  # Input buffers can be shared by other graphs.


if __name__ == '__main__':
    unittest.main()
