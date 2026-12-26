"""Arnold distant light cone and preview integration regression checks."""
import math
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class TestDirectionalAngle(unittest.TestCase):
    def test_distant_light_transport(self):
        cpp = (ROOT / 'native/viewport_preview_toon.cpp').read_text(encoding='utf8')
        directional = cpp.split('if (isMayaDir) {', 1)[1].split('} else if (isMayaPt)', 1)[0]
        self.assertIn('readFloatPlug(fnDep, "aiAngle", 0.0f)', directional)
        self.assertIn('pi / 360.0', directional)
        self.assertIn('2.0 * s * s', directional)
        self.assertIn('if (!isNorm)', directional)
        for i in (0, 1):
            self.assertIn(f'rl.extra[{i}] = sl.extra[{i}]', cpp)
        self.assertIn('rtxLights.size() * sizeof(reatoon_rtx::RtxLight)', cpp)

    def test_directional_paths(self):
        hlsl = (ROOT / 'scripts/reatoon/shaders/rtx_pathtracer.hlsl').read_text(encoding='utf8')
        def body(name):
            return hlsl.split(' ' + name + '(', 1)[1].split('\n}', 1)[0]

        sample = body('sampleDistantLight')
        self.assertLess(sample.index('if (lt.extra.x <= 0.0f) return axis'), sample.index('rand2(rng)'))
        self.assertIn('oneMinusCos * (2.0f - oneMinusCos)', sample)
        for name in ('matteVisibility', 'evalAnalyticalLightsSplit', 'evalSssExitDirect',
                     'evalVolumeDirectLights', 'evalMeshVolumeDirectLights', 'evalSingleToonLight'):
            self.assertIn('sampleDistantLight(', body(name), name)
        self.assertIn('lt.extra.x > 0.0f) usedStochastic = true', body('evalSingleToonLight'))
        self.assertIn('cand.extra.y', body('evalLightImportanceW'))

    def test_arnold_reference_planes(self):
        # Orthographic receiver at z=0 and half-plane blocker at z=1.
        # At 20 degrees Arnold 7.3.7.2 reaches 99.5% light around x=.17.
        # For a white Lambert receiver and normalized intensity 2.5 the
        # unoccluded linear PNG values for 0, 20, 60 degrees are 203, 201, 189.
        for degrees, reference in ((0, 203), (20, 201), (60, 189)):
            cap = 2.0 * math.sin(math.radians(degrees) / 4.0) ** 2
            mean_cos = 1.0 - cap / 2.0
            self.assertAlmostEqual(255 * 2.5 * mean_cos / math.pi, reference, delta=1)
            if degrees == 20:
                extent = math.sqrt(cap * (2.0 - cap)) / (1.0 - cap)
                self.assertAlmostEqual(extent, 0.17, delta=0.01)


if __name__ == '__main__':
    unittest.main()
