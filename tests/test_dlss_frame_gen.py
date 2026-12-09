"""Unit tests for NVIDIA DLSS Frame Generation GPU classification, multiplier filtering, Auto pacing, and Maya hooks."""
import math
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from reatoon import dlss_fg


def _linear_to_pq(v: float) -> float:
    y = max(0.0, min(100.0, v)) * 0.01
    yp = y ** 0.1593017578125
    num = 0.8359375 + 18.8515625 * yp
    den = 1.0 + 18.6875 * yp
    return max(0.0, min(1.0, (num / den) ** 78.84375))


def _pq_to_linear(n: float) -> float:
    np_ = max(0.0, min(1.0, n)) ** (1.0 / 78.84375)
    num = max(np_ - 0.8359375, 0.0)
    den = max(18.8515625 - 18.6875 * np_, 1e-6)
    return ((num / den) ** (1.0 / 0.1593017578125)) * 100.0


class GpuClassificationTests(unittest.TestCase):
    def test_rtx_50_series_and_blackwell(self):
        for name in (
            'NVIDIA GeForce RTX 5090',
            'NVIDIA GeForce RTX 5080',
            'NVIDIA GeForce RTX 5070 Ti',
            'NVIDIA GeForce RTX 5060 Laptop GPU',
            'NVIDIA RTX PRO 6000 Blackwell Workstation Edition',
            'NVIDIA RTX PRO 4500 Blackwell',
        ):
            info = dlss_fg.classify_rtx_gpu(name, vendor_id=0x10DE)
            self.assertEqual(info['rtx_series'], 50, name)
            self.assertEqual(info['max_mult'], 6, name)

    def test_rtx_40_series_and_ada_workstation(self):
        for name in (
            'NVIDIA GeForce RTX 4090',
            'NVIDIA GeForce RTX 4080 SUPER',
            'NVIDIA GeForce RTX 4070 Ti',
            'NVIDIA GeForce RTX 4060 Laptop GPU',
            'NVIDIA RTX 6000 Ada Generation',
            'NVIDIA RTX 5000 Ada Generation',  # Must classify as Ada 40-series, NOT RTX 50!
            'NVIDIA RTX 4000 SFF Ada Generation',
            'NVIDIA L40S',
        ):
            info = dlss_fg.classify_rtx_gpu(name, vendor_id=0x10DE)
            self.assertEqual(info['rtx_series'], 40, name)
            self.assertEqual(info['max_mult'], 2, name)

    def test_rtx_30_and_20_unsupported_for_fg(self):
        for name, expected_series in (
            ('NVIDIA GeForce RTX 3090 Ti', 30),
            ('NVIDIA GeForce RTX 3060', 30),
            ('NVIDIA RTX A6000', 30),
            ('NVIDIA RTX A5000', 30),
            ('NVIDIA GeForce RTX 2080 Ti', 20),
            ('NVIDIA TITAN RTX', 20),
            ('Quadro RTX 8000', 20),
        ):
            info = dlss_fg.classify_rtx_gpu(name, vendor_id=0x10DE)
            self.assertEqual(info['rtx_series'], expected_series, name)
            self.assertEqual(info['max_mult'], 1, name)

    def test_future_rtx_and_pci_fallback_and_non_nvidia(self):
        fut = dlss_fg.classify_rtx_gpu('NVIDIA GeForce RTX 6090', vendor_id=0x10DE)
        self.assertEqual(fut['rtx_series'], 60)
        self.assertEqual(fut['max_mult'], 6)

        oem_bw = dlss_fg.classify_rtx_gpu('NVIDIA Custom Graphics Device', vendor_id=0x10DE, device_id=0x2B85)
        self.assertEqual(oem_bw['rtx_series'], 50)
        self.assertEqual(oem_bw['max_mult'], 6)

        oem_ada = dlss_fg.classify_rtx_gpu('NVIDIA Custom Graphics Device', vendor_id=0x10DE, device_id=0x2684)
        self.assertEqual(oem_ada['rtx_series'], 40)
        self.assertEqual(oem_ada['max_mult'], 2)

        for name, vid in (('AMD Radeon RX 7900 XTX', 0x1002), ('Intel(R) Arc(TM) A770 Graphics', 0x8086)):
            info = dlss_fg.classify_rtx_gpu(name, vendor_id=vid)
            self.assertEqual(info['rtx_series'], 0)
            self.assertEqual(info['max_mult'], 1)


class MultiplierAndAutoTests(unittest.TestCase):
    def test_supported_modes_and_clamping(self):
        self.assertEqual(dlss_fg.supported_fg_modes(1), (0,))
        self.assertEqual(dlss_fg.supported_fg_modes(2), (0, 1, 2))
        self.assertEqual(dlss_fg.supported_fg_modes(4), (0, 1, 2, 3, 4))
        self.assertEqual(dlss_fg.supported_fg_modes(6), (0, 1, 2, 3, 4, 5, 6))

        self.assertEqual(dlss_fg.clamp_fg_mode(4, 1), 0)
        self.assertEqual(dlss_fg.clamp_fg_mode(1, 1), 0)
        self.assertEqual(dlss_fg.clamp_fg_mode(4, 2), 2)
        self.assertEqual(dlss_fg.clamp_fg_mode(1, 2), 1)
        self.assertEqual(dlss_fg.clamp_fg_mode(6, 4), 4)
        self.assertEqual(dlss_fg.clamp_fg_mode(6, 6), 6)
        self.assertEqual(dlss_fg.clamp_fg_mode(0, 6), 0)

    def test_auto_multiplier_targets_monitor_hz(self):
        # Already at 60 fps on 60Hz monitor -> bypass (1x)
        m, _, _ = dlss_fg.select_auto_fg_multiplier(16.67, 60.0, max_mult=6, frame_count=1)
        self.assertEqual(m, 1)

        # 24 fps on 60Hz monitor on RTX 40 (max 2x) -> 2x
        m, _, _ = dlss_fg.select_auto_fg_multiplier(41.67, 60.0, max_mult=2, frame_count=1)
        self.assertEqual(m, 2)

        # 24 fps on 120Hz monitor on RTX 50 DLSS 4 (max 4x) -> 4x
        m, _, _ = dlss_fg.select_auto_fg_multiplier(41.67, 120.0, max_mult=4, frame_count=1)
        self.assertEqual(m, 4)

        # 24 fps on 144Hz monitor on RTX 50 DLSS 4.5 (max 6x) -> 6x
        m, _, _ = dlss_fg.select_auto_fg_multiplier(41.67, 144.0, max_mult=6, frame_count=1)
        self.assertEqual(m, 6)

        # 30 fps on 120Hz monitor on RTX 50 (max 6x) -> 4x
        m, _, _ = dlss_fg.select_auto_fg_multiplier(33.33, 120.0, max_mult=6, frame_count=1)
        self.assertEqual(m, 4)

        # Heavy 10fps scene (real_render_ms=100ms > 41.67ms Real-Time target) on 144Hz RTX 50 -> caps to 4x (not 6x!)
        m, _, _ = dlss_fg.select_auto_fg_multiplier(
            100.0, 144.0, max_mult=6, frame_count=1, real_render_ms=100.0, target_period_ms=41.67
        )
        self.assertEqual(m, 4)

        # Heavy 10fps scene on 60Hz RTX 50 -> 3x (budget=30ms, step=12ms -> floor(30/12)+1=3)
        m, _, _ = dlss_fg.select_auto_fg_multiplier(
            100.0, 60.0, max_mult=6, frame_count=1, real_render_ms=100.0, target_period_ms=41.67
        )
        self.assertEqual(m, 3)

        # Fast 24fps scene (real_render_ms=18ms < 41.67ms) on 144Hz RTX 50 -> still unlocks full 6x!
        m, _, _ = dlss_fg.select_auto_fg_multiplier(
            41.67, 144.0, max_mult=6, frame_count=1, real_render_ms=18.0, target_period_ms=41.67
        )
        self.assertEqual(m, 6)

    def test_auto_multiplier_hysteresis(self):
        cur, cand, cframes = 4, 4, 0
        # 11 frames of 60fps on 120Hz (wants 2x) should stay at 4x
        for i in range(11):
            cur, cand, cframes = dlss_fg.select_auto_fg_multiplier(
                16.67, 120.0, max_mult=4,
                prev_mult=cur, candidate_mult=cand, candidate_frames=cframes, frame_count=5 + i
            )
            self.assertEqual(cur, 4)
        # 12th consecutive frame commits transition to 2x
        cur, cand, cframes = dlss_fg.select_auto_fg_multiplier(
            16.67, 120.0, max_mult=4,
            prev_mult=cur, candidate_mult=cand, candidate_frames=cframes, frame_count=20
        )
        self.assertEqual(cur, 2)
        self.assertEqual(cframes, 0)

    def test_menu_items_and_status_text(self):
        self.assertEqual([m for m, _ in dlss_fg.mode_menu_items(1, 'ko')], [0])
        self.assertEqual([m for m, _ in dlss_fg.mode_menu_items(2, 'ko')], [0, 1, 2])
        self.assertEqual([m for m, _ in dlss_fg.mode_menu_items(4, 'en')], [0, 1, 2, 3, 4])
        self.assertEqual([m for m, _ in dlss_fg.mode_menu_items(6, 'ko')], [0, 1, 2, 3, 4, 5, 6])

        s_ready = dlss_fg.format_fg_status(1, 'NVIDIA GeForce RTX 5090', 50, 6, active_mult=4, lang='ko')
        self.assertIn('RTX 5090', s_ready)
        self.assertIn('6x', s_ready)
        self.assertIn('4x', s_ready)

        s_hags = dlss_fg.format_fg_status(0, 'NVIDIA GeForce RTX 4090', 40, 2, raw_info='enable Windows HAGS', lang='ko')
        self.assertIn('HAGS', s_hags)

        s_miss = dlss_fg.format_fg_status(-2, 'NVIDIA GeForce RTX 4080', 40, 2, lang='en')
        self.assertIn('nvngx_dlssg.dll', s_miss)

        s_old = dlss_fg.format_fg_status(0, 'NVIDIA GeForce RTX 3090', 30, 1, lang='ko')
        self.assertIn('RTX 30', s_old)

    def test_pq_10bit_hdr_roundtrip(self):
        for lin in (0.0, 0.01, 0.18, 0.5, 1.0, 4.0, 12.0, 50.0, 100.0):
            pq = _linear_to_pq(lin)
            q10 = round(pq * 1023.0) / 1023.0
            rec = _pq_to_linear(q10)
            tol = max(0.005, lin * 0.03)
            self.assertLessEqual(abs(rec - lin), tol, f'lin={lin} pq={pq} rec={rec}')


class MockedMayaPlaybackAndUiTests(unittest.TestCase):
    def _make_maya_stubs(self):
        opt_vars = {}
        play_state = {'playing': False}
        menu_items = []
        created_menus = {}

        cmds = types.ModuleType('maya.cmds')

        def optionVar(**kw):
            if 'exists' in kw:
                return kw['exists'] in opt_vars
            if 'q' in kw:
                return opt_vars[kw['q']]
            if 'intValue' in kw:
                k, v = kw['intValue']
                opt_vars[k] = int(v)
            if 'floatValue' in kw:
                k, v = kw['floatValue']
                opt_vars[k] = float(v)
            if 'clearArray' in kw:
                opt_vars[kw['clearArray']] = []
            if 'floatValueAppend' in kw:
                k, v = kw['floatValueAppend']
                opt_vars.setdefault(k, []).append(float(v))
            return None

        cmds.optionVar = optionVar
        cmds.play = lambda **kw: play_state['playing'] if kw.get('q') else None
        cmds.currentTime = lambda **kw: 10.0
        cmds.allNodeTypes = lambda: []
        cmds.ls = lambda **kw: []
        cmds.about = lambda **kw: True if kw.get('batch') else '2025'
        cmds.refresh = mock.MagicMock()
        cmds.window = lambda name, **kw: False if kw.get('exists') else name
        cmds.deleteUI = lambda name: None
        cmds.showWindow = lambda name: None
        cmds.scrollLayout = lambda *a, **kw: 'scroll'
        cmds.columnLayout = lambda *a, **kw: 'col'
        cmds.frameLayout = lambda *a, **kw: 'frame'
        cmds.separator = lambda *a, **kw: 'sep'
        cmds.checkBox = lambda *a, **kw: 'cb'
        cmds.button = lambda *a, **kw: 'btn'
        cmds.text = lambda *a, **kw: 'txt'
        cmds.setParent = lambda *a, **kw: None
        cmds.layout = lambda *a, **kw: False

        current_menu = {'name': None}

        def optionMenuGrp(name, *a, **kw):
            if kw.get('e'):
                created_menus.setdefault(name, {})['edit'] = kw
                return name
            if kw.get('q'):
                return created_menus.get(name, {}).get('select', 1)
            current_menu['name'] = name
            created_menus[name] = {'kwargs': kw, 'items': []}
            return name

        def menuItem(**kw):
            if current_menu['name'] is not None:
                created_menus[current_menu['name']]['items'].append(kw.get('label', ''))
            menu_items.append(kw.get('label', ''))
            return 'mi'

        cmds.optionMenuGrp = optionMenuGrp
        cmds.menuItem = menuItem

        utils = types.ModuleType('maya.utils')
        utils.executeDeferred = lambda fn, *a, **kw: fn(*a, **kw)

        om = types.ModuleType('maya.api.OpenMaya')
        omr = types.ModuleType('maya.api.OpenMayaRender')
        omr.MRenderer = types.SimpleNamespace(drawAPI=lambda: 1, kOpenGLCoreProfile=1, kNone=0)

        maya_pkg = types.ModuleType('maya')
        maya_pkg.cmds = cmds
        maya_pkg.utils = utils
        maya_api = types.ModuleType('maya.api')
        maya_api.OpenMaya = om
        maya_api.OpenMayaRender = omr

        return {
            'maya': maya_pkg,
            'maya.cmds': cmds,
            'maya.utils': utils,
            'maya.api': maya_api,
            'maya.api.OpenMaya': om,
            'maya.api.OpenMayaRender': omr,
        }, opt_vars, play_state, created_menus

    def test_playback_vs_scrub_time_changed_and_ui_filtering(self):
        stubs, opt_vars, play_state, created_menus = self._make_maya_stubs()
        pyside6 = types.ModuleType('PySide6')
        qtcore = types.ModuleType('PySide6.QtCore')
        qtcore.Qt = types.SimpleNamespace(PreciseTimer=0)
        class _FakeTimer:
            @staticmethod
            def singleShot(*_a, **_kw):
                return None
        qtcore.QTimer = _FakeTimer
        pyside6.QtCore = qtcore
        stubs['PySide6'] = pyside6
        stubs['PySide6.QtCore'] = qtcore
        if 'numpy' not in sys.modules:
            try:
                import numpy  # noqa: F401
            except ImportError:
                class _FakeVal:
                    def __truediv__(self, o): return self
                    def __add__(self, o): return self
                    def __pow__(self, o): return self
                    def __le__(self, o): return self
                    def astype(self, *a, **kw): return self
                np_stub = types.ModuleType('numpy')
                np_stub.float32 = float
                np_stub.arange = lambda *a, **kw: _FakeVal()
                np_stub.where = lambda *a, **kw: _FakeVal()
                np_stub.power = lambda *a, **kw: _FakeVal()
                np_stub.array = lambda *a, **kw: _FakeVal()
                stubs['numpy'] = np_stub
        saved_modules = {k: sys.modules.get(k) for k in list(stubs.keys()) + [
            'reatoon.toon_viewport', 'reatoon.preview_settings', 'reatoon.i18n',
            'reatoon.viewport_alpha', 'reatoon.viewport_alpha_gpu', 'reatoon.maya_scene',
        ]}
        try:
            sys.modules.update(stubs)
            for mod_name in ('reatoon.toon_viewport', 'reatoon.preview_settings'):
                sys.modules.pop(mod_name, None)

            import reatoon.toon_viewport as tv
            import reatoon.preview_settings as ps

            lib = mock.MagicMock()
            lib.rp_toon_rtx_dlss_fg_max_mult.return_value = 2
            lib.rp_toon_rtx_dlss_fg_status.return_value = 1
            lib.rp_toon_rtx_dlss_fg_active_mult.return_value = 1
            lib.rp_toon_rtx_gpu_name.return_value = b'NVIDIA GeForce RTX 4090'
            lib.rp_toon_rtx_gpu_series.return_value = 40
            lib.rp_toon_rtx_dlss_fg_info.return_value = b'NVIDIA DLSS Frame Generation ready (2x)'
            lib.rp_toon_rtx_dlss_status.return_value = 1
            lib.rp_toon_rtx_dlss_rr_status.return_value = 1
            lib.rp_toon_rtx_oidn_status.return_value = 0
            tv._library = lib

            # 1. During playback, _on_time_changed uses rp_toon_rtx_reset_samples (NOT full reset!)
            play_state['playing'] = True
            tv._on_time_changed()
            lib.rp_toon_rtx_reset_samples.assert_called_once()
            lib.rp_toon_rtx_reset.assert_not_called()

            # 2. When stopped (manual scrub), _on_time_changed calls full rp_toon_rtx_reset
            lib.reset_mock()
            play_state['playing'] = False
            tv._on_time_changed()
            lib.rp_toon_rtx_reset.assert_called_once()
            lib.rp_toon_rtx_reset_samples.assert_not_called()

            # 3. Playback stop callback notifies native C++ FG cleanup
            lib.reset_mock()
            tv._on_playback_mode_changed()
            lib.rp_toon_rtx_fg_on_playback_stop.assert_called_once()

            # 4. Setting mode 4 on RTX 40 (max=2) clamps to 2
            clamped = tv.set_rtx_dlss_fg_mode(4)
            self.assertEqual(clamped, 2)
            lib.rp_toon_set_rtx_dlss_fg_mode.assert_called_with(2)

            # 5 & 6. Setting via preview_settings.set_option & UI dropdown adaptation per RTX GPU
            fake_i18n = types.SimpleNamespace(language=lambda: 'ko')
            fake_va = types.SimpleNamespace(enabled=lambda: False, resolution=lambda: 512, OPTION='vaOpt', RESOLUTION='vaRes')
            fake_vag = types.SimpleNamespace(OPTION='vagOpt')
            fake_ms = types.SimpleNamespace(load_settings=lambda: {'enabled_smooth_mesh': True})
            fake_vp = types.SimpleNamespace()
            with mock.patch.dict(sys.modules, {
                'reatoon.i18n': fake_i18n,
                'reatoon.viewport_alpha': fake_va,
                'reatoon.viewport_alpha_gpu': fake_vag,
                'reatoon.maya_scene': fake_ms,
                'reatoon.viewport': fake_vp,
            }):
                ps.set_option(tv.RTX_DLSS_FG_MODE_OPTION, 1)
                self.assertEqual(tv.rtx_dlss_fg_mode(), 1)

                created_menus.clear()
                ps.show()
                fg_ctl = created_menus['reaPencilPreviewRtxDlssFgModeControl']
                self.assertTrue(fg_ctl['kwargs']['enable'])
                self.assertEqual(len(fg_ctl['items']), 3)  # Off, Auto, 2x on RTX 40

                lib.rp_toon_rtx_dlss_fg_max_mult.return_value = 6
                lib.rp_toon_rtx_gpu_name.return_value = b'NVIDIA GeForce RTX 5090'
                lib.rp_toon_rtx_gpu_series.return_value = 50
                created_menus.clear()
                ps.show()
                fg_ctl_50 = created_menus['reaPencilPreviewRtxDlssFgModeControl']
                self.assertTrue(fg_ctl_50['kwargs']['enable'])
                self.assertEqual(len(fg_ctl_50['items']), 7)  # Off, Auto, 2x..6x on RTX 50

                lib.rp_toon_rtx_dlss_fg_max_mult.return_value = 1
                lib.rp_toon_rtx_dlss_fg_status.return_value = 0
                lib.rp_toon_rtx_gpu_name.return_value = b'NVIDIA GeForce RTX 3090'
                lib.rp_toon_rtx_gpu_series.return_value = 30
                created_menus.clear()
                ps.show()
                fg_ctl_30 = created_menus['reaPencilPreviewRtxDlssFgModeControl']
                self.assertFalse(fg_ctl_30['kwargs']['enable'])
                self.assertEqual(len(fg_ctl_30['items']), 1)  # Off only on RTX 30
        finally:
            for k, v in saved_modules.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v


if __name__ == '__main__':
    unittest.main()
