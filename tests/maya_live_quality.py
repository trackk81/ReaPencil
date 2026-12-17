"""Run with mayapy in a private Maya app directory. No GPU or scene required."""
from pathlib import Path
import os
import sys
import tempfile
import unittest

import maya.standalone
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))


class LiveQualityTests(unittest.TestCase):
    def test_sync_both_directions_and_reject_stale_updates(self):
        from maya import cmds
        from reatoon import live_viewer as lv, toon_viewport as vp

        def set_preview(provider, scale, denoiser, samples):
            key = (vp.RTX_DLSS_MODE_OPTION, vp.RTX_FSR_QUALITY_OPTION,
                   vp.RTX_XESS_QUALITY_OPTION)[provider]
            for option, value in ((vp.RTX_UPSCALER_OPTION, provider), (key, scale),
                                  (vp.RTX_DENOISE_MODE_OPTION, denoiser),
                                  (vp.RTX_SAMPLES_OPTION, samples)):
                cmds.optionVar(intValue=(option, value))

        with tempfile.TemporaryDirectory() as root:
            session = lv.Session.__new__(lv.Session)
            session.folder = Path(root)
            session._pending_state = {}
            sent = session.folder / 'previewQuality'
            received = session.folder / 'liveQuality'

            def tick():
                session._quality_check = 0
                session.sync_quality()

            set_preview(0, 2, 3, 128)
            session.sync_quality(initial=True)
            self.assertEqual(sent.read_text(), '0 2 3 128 1')
            set_preview(2, 0, 0, 512)
            tick()
            self.assertEqual(sent.read_text(), '2 0 0 512 2')
            sent.unlink()
            for invalid in ('1 4 1 64 1', 'invalid', '0 2 3 42 2', '3 2 1 16 2'):
                received.write_text(invalid)
                tick()
                self.assertEqual(vp.rtx_target_samples(), 512)
                self.assertEqual(vp.rtx_upscaler(), 2)
            for samples in (1, 16, 24, 64, 128, 256, 512):
                received.write_text('1 4 1 %d 2' % samples)
                tick()
                self.assertEqual((vp.rtx_upscaler(), vp.upscale_quality(),
                                  vp.rtx_denoise_mode(), vp.rtx_target_samples()),
                                 (1, 4, 1, samples))
                tick()
                self.assertFalse(sent.exists(), 'viewer change echoed back to viewer')

    def test_custom_display_transform_cannot_use_standard_srgb(self):
        from reatoon.live_viewer import Session
        size, k, limit = 9, .006, 64.
        v = np.minimum(1., k * (np.power(1. + limit/k, np.linspace(0, 1, size)) - 1.))
        x = np.where(v <= .0031308, 12.92*v, 1.055*np.power(v, 1/2.4)-.055)
        data = np.ones((size, size, size, 4), dtype=np.float32)
        data[..., :3] = np.stack(np.meshgrid(x, x, x, indexing='ij')[::-1], axis=-1)
        self.assertTrue(Session._standard_srgb_view(data, size, k, limit, False))
        self.assertFalse(Session._standard_srgb_view(data, size, k, limit, True))
        data[4, 1, 3, 0] += .05
        self.assertFalse(Session._standard_srgb_view(data, size, k, limit, False))



if __name__ == '__main__':
    # On Windows Maya can hold mayaLog until the process exits.
    if '--isolated' not in sys.argv:
        import subprocess
        with tempfile.TemporaryDirectory() as prefs:
            env = dict(os.environ, MAYA_APP_DIR=prefs, MAYA_SKIP_USERSETUP_PY='1')
            sys.exit(subprocess.call([sys.executable, '-s', '-B', __file__, '--isolated',
                                      *sys.argv[1:]], env=env))
    sys.argv.remove('--isolated')
    maya.standalone.initialize(name='python')
    try:
        result = unittest.main(exit=False)
    finally:
        maya.standalone.uninitialize()
    sys.exit(not result.result.wasSuccessful())
