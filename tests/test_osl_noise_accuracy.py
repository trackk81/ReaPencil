"""Regression vectors sampled using the local Arnold OSL evaluator."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import osl_noise


class TestNoise(unittest.TestCase):
    xyz = (-3., -3.8125, -4.90625)

    def test_negative_coordinates(self):
        # Columns are the 1D, 2D and 3D scalar calls at the same point.
        for kind, ref in [(0, (0., .170431748, .294052333)),
                          (1, (.5, .585215867, .647026181)),
                          (2, (.238820106, .123605162, .782294154)),
                          (5, (.032999989, .784203529, .018068627))]:
            for dim, value in enumerate(ref, 1):
                with self.subTest(kind=kind, dim=dim):
                    for c in osl_noise.evaluate(self.xyz[:dim], kind, False):
                        self.assertAlmostEqual(c, value, delta=2e-7)

    def test_color_is_not_a_scalar_splat(self):
        for kind, expected in [(0, (.29405233, .21159332, .11481697)),
                               (1, (.64702618, .60579664, .55740851)),
                               (2, (.44507021, .52250707, .45102528)),
                               (5, (.70082062, .42840588, .18019912))]:
            result = osl_noise.evaluate(self.xyz, kind, True)
            for got, want in zip(result, expected):
                self.assertAlmostEqual(got, want, delta=2e-7)

    def test_cpu_rounds_before_selecting_the_lattice_cell(self):
        # The third component rounds up to 20908 in the Arnold OSL worker.
        point = (32774.16015625, -18083.67578125, 20907.9990234375)
        rgb = osl_noise.evaluate(point, 2, True)
        for got, ref in zip(rgb, (.81966996, .97309661, .82589948)):
            self.assertAlmostEqual(got, ref, delta=1e-7)
        for sign in (1, -1):
            edge = sign*20908.
            near = edge - .0009765625
            for dim in (1, 2, 3):
                for kind in (0, 1, 2, 5):
                    self.assertEqual(osl_noise.evaluate((near,)*dim, kind, False),
                                     osl_noise.evaluate((edge,)*dim, kind, False))
                self.assertNotEqual(osl_noise.evaluate((edge-.001953125,)*dim, 2, True),
                                    osl_noise.evaluate((edge,)*dim, 2, True))

    def test_world_space_perlin_precision(self):
        point = (32790.18359375, -18073.44921875, 20913.4541015625)
        for kind, ref in [(0, (.29630291, -.42658484, -.05949016)),
                          (1, (.64815146, .28670758, .47025493))]:
            for got, want in zip(osl_noise.evaluate(point, kind, True), ref):
                self.assertAlmostEqual(got, want, delta=2e-7)

    def test_cell_and_continuous_noise(self):
        a, b = (-1.2, .9), (-1.8, .1)
        self.assertEqual(osl_noise.evaluate(a, 2, True), osl_noise.evaluate(b, 2, True))
        self.assertNotEqual(osl_noise.evaluate(a, 5, True), osl_noise.evaluate(b, 5, True))
        for xyz in (a, self.xyz, b):
            for v, u in zip(osl_noise.evaluate(xyz, 0, True), osl_noise.evaluate(xyz, 1, True)):
                self.assertAlmostEqual((v+1)*.5, u)
