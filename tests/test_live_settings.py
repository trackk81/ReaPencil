"""Contract tests for Live Viewer Settings UI and OIDN/CPU fallback wiring."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LiveViewerSettingsContractTests(unittest.TestCase):
    def test_settings_header_exposes_render_controls_and_defaults(self):
        src = (ROOT / 'native' / 'live_settings.h').read_text(encoding='utf8')
        for token in (
            'uint32_t upscaler = 0;',
            'uint32_t dlssMode = 2;',
            'uint32_t denoiseMode = 3;',
            'uint32_t sppThisFrame = 1;',
            'uint32_t pausedTargetSamples = 24;',
            'bool fullPlaybackQuality = true;',
            'uint32_t frameGenMode = 0;',
            'supportedFgMaxMult(',
            'clampFgModeForLimit(',
            'loadRenderSettings()',
            'saveRenderSettings(',
            'struct SettingsWindow',
            'L"FRAME GENERATION  (POST-PROCESS · PLAYBACK)"',
            'Post-Process Optical-Flow FG ',
            'L"Reset Defaults"',
        ):
            self.assertIn(token, src)

    def test_controls_and_viewer_wire_settings_button_without_hardcoded_render_modes(self):
        controls = (ROOT / 'native' / 'live_controls.h').read_text(encoding='utf8')
        self.assertIn('struct BarLayout', controls)
        self.assertIn('settingsWindow.toggle()', controls)
        self.assertIn('L"Settings"', controls)

        viewer = (ROOT / 'native' / 'live_viewer.cpp').read_text(encoding='utf8')
        self.assertIn('#include "live_settings.h"', viewer)
        self.assertIn('fp.upscaler=renderSettings.upscaler;', viewer)
        self.assertIn('fp.dlssMode=renderSettings.dlssMode;', viewer)
        self.assertIn('fp.denoiseMode=renderSettings.denoiseMode;', viewer)
        self.assertIn('fp.sppThisFrame=stepSpp;', viewer)
        self.assertIn('fp.targetSamples=renderSettings.pausedTargetSamples;', viewer)
        self.assertIn('fp.dlssFgMultiplier=1u;', viewer)
        self.assertIn('display.submitPostFgFrame(', viewer)
        self.assertNotIn('evaluateExternalFrameGen(', viewer)
        self.assertNotIn('evaluateViewerCompositedFrameGen(', viewer)
        self.assertIn('MAKEINTRESOURCEW(1)', viewer)
        self.assertIn('Display::CpuFrame cpuFrame', viewer)
        self.assertNotIn('fp.sppThisFrame=1;fp.dlssMode=2;fp.denoiseMode=3;', viewer)

    def test_live_display_supports_cpu_readback_fallback_for_oidn(self):
        display = (ROOT / 'native' / 'live_display.h').read_text(encoding='utf8')
        self.assertIn('struct CpuFrame', display)
        self.assertIn('struct UploadTex', display)
        self.assertIn('UploadTex cpuInput[3];', display)
        self.assertIn('fgInput[kRtxFgMaxGenFrames]', display)
        self.assertIn('int fgSlot=-1,bool reuseInk=false', display)
        self.assertIn('presentQueue', display)
        self.assertIn('void burstWorker()', display)
        self.assertIn('void submitBurst(', display)

    def test_live_viewer_icon_and_resource_exist(self):
        ico = ROOT / 'native' / 'live_viewer.ico'
        rc = ROOT / 'native' / 'live_viewer.rc'
        build = (ROOT / 'tools' / 'build_toon.ps1').read_text(encoding='utf8')
        self.assertTrue(ico.is_file() and ico.stat().st_size > 1024)
        self.assertIn('live_viewer.ico', rc.read_text(encoding='utf8'))
        self.assertIn('live_viewer.res', build)
        for lib in ('windowscodecs.lib', 'mfplat.lib', 'mfreadwrite.lib', 'mfuuid.lib', 'comdlg32.lib'):
            self.assertIn(lib, build)

    def test_live_render_button_and_export_pipeline_contract(self):
        controls = (ROOT / 'native' / 'live_controls.h').read_text(encoding='utf8')
        self.assertIn('renderWindow.toggle()', controls)
        self.assertIn('L"Render"', controls)

        render_h = (ROOT / 'native' / 'live_render.h').read_text(encoding='utf8')
        for token in (
            'struct MayaRenderDefaults',
            'loadMayaRenderDefaults(',
            'applyRenderPreset(',
            'resolveRenderInternalSize(',
            'struct RenderWindow',
            'L"Start Render"',
        ):
            self.assertIn(token, render_h)

        export_h = (ROOT / 'native' / 'live_export.h').read_text(encoding='utf8')
        for token in ('unpackAndResampleHdr(', 'savePngWic(', 'saveExrHalf(', 'struct Mp4Writer'):
            self.assertIn(token, export_h)

        display_h = (ROOT / 'native' / 'live_display.h').read_text(encoding='utf8')
        self.assertIn('void compositeOffscreenHdr(', display_h)
        self.assertIn('0x40000000u', display_h)
        self.assertIn('0x80000000u', display_h)

        py_lv = (ROOT / 'scripts' / 'reatoon' / 'live_viewer.py').read_text(encoding='utf8')
        self.assertIn('def update_render_defaults(', py_lv)
        self.assertIn("'renderDefaults'", py_lv)

        viewer = (ROOT / 'native' / 'live_viewer.cpp').read_text(encoding='utf8')
        self.assertIn('!renderJobPending&&!running&&pausedSamples>=', viewer)
        self.assertIn('WM_CTLCOLORSTATIC', render_h)

    def test_film_grain_uses_pcg_integer_hash_without_fp32_sin_striping(self):
        display_h = (ROOT / 'native' / 'live_display.h').read_text(encoding='utf8')
        vp_cpp = (ROOT / 'native' / 'viewport_preview_toon.cpp').read_text(encoding='utf8')
        viewer = (ROOT / 'native' / 'live_viewer.cpp').read_text(encoding='utf8')

        self.assertIn('uint grainHash(uint v)', display_h)
        self.assertNotIn('12.9898', display_h)
        self.assertNotIn('43758.5453', display_h)
        self.assertIn('float ssaaScale=1.0f', display_h)
        self.assertIn('localParams[35]=std::max(localParams[35],0.5f)*ssaaScale;', display_h)
        self.assertIn('const float ssaaScale=float(intW)/float(std::max(outW,1u));', viewer)

        self.assertIn('uint rpGrainHash(uint v)', vp_cpp)
        self.assertNotIn('12.9898', vp_cpp)
        self.assertNotIn('43758.5453', vp_cpp)

    def test_maya_ocio_view_transform_3d_lut_contract(self):
        lut_h = (ROOT / 'native' / 'live_view_lut.h').read_text(encoding='utf8')
        for token in ('kViewLutMagic', 'struct ViewLut', 'evalViewLut(', 'loadViewLutFile('):
            self.assertIn(token, lut_h)

        vp_cpp = (ROOT / 'native' / 'viewport_preview_toon.cpp').read_text(encoding='utf8')
        self.assertIn('rp_toon_bake_view_transform_lut(', vp_cpp)
        self.assertIn('MColorPickerUtilities::applyViewTransform(', vp_cpp)

        display_h = (ROOT / 'native' / 'live_display.h').read_text(encoding='utf8')
        self.assertIn('#include "live_view_lut.h"', display_h)
        self.assertIn('Buffer<float4> viewLut:register(t5);', display_h)
        self.assertIn('float3 applyViewLut(float3 c)', display_h)
        self.assertIn('void setViewLut(const ViewLut& lut)', display_h)

        export_h = (ROOT / 'native' / 'live_export.h').read_text(encoding='utf8')
        self.assertIn('const ViewLut* viewLut = nullptr', export_h)
        self.assertIn('evalViewLut(*viewLut', export_h)

        viewer = (ROOT / 'native' / 'live_viewer.cpp').read_text(encoding='utf8')
        self.assertIn('loadViewLutFile(dir/"viewLut"', viewer)
        self.assertIn('display.setViewLut(viewLut)', viewer)
        self.assertIn('exportLut', viewer)

        py_lv = (ROOT / 'scripts' / 'reatoon' / 'live_viewer.py').read_text(encoding='utf8')
        self.assertIn('def update_view_lut(self):', py_lv)
        self.assertIn('rp_toon_bake_view_transform_lut', py_lv)
        self.assertIn("'viewLut'", py_lv)

    def test_fg_pacing_and_realtime_speed_guards(self):
        display = (ROOT / 'native' / 'live_display.h').read_text(encoding='utf8')
        self.assertIn('desc.BufferCount=3;', display)
        self.assertIn('timeBeginPeriod', display)
        self.assertIn('CreateWaitableTimerExW', display)
        self.assertIn('waitBurstUntil(', display)
        self.assertIn('emaPresentGpuMs', display)
        self.assertIn('hasLastPresent', display)

        viewer = (ROOT / 'native' / 'live_viewer.cpp').read_text(encoding='utf8')
        self.assertIn('emaWorkMs', viewer)
        self.assertIn('emaCycleMs', viewer)
        self.assertIn('updateTimingEma', viewer)
        self.assertNotIn('renderOnlyMs', viewer)
        self.assertIn('fgMaxStep', viewer)
        self.assertIn('playStepTime', viewer)
        self.assertIn('frameWallSec*sceneRate', viewer)

    def test_video_player_post_process_optical_flow_fg_contract(self):
        hlsl = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'live_post_fg.hlsl'
        dxil = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'live_post_fg.dxil'
        post_fg_h = (ROOT / 'native' / 'live_post_fg.h').read_text(encoding='utf8')
        display = (ROOT / 'native' / 'live_display.h').read_text(encoding='utf8')
        viewer = (ROOT / 'native' / 'live_viewer.cpp').read_text(encoding='utf8')
        settings_h = (ROOT / 'native' / 'live_settings.h').read_text(encoding='utf8')
        vp_cpp = (ROOT / 'native' / 'viewport_preview_toon.cpp').read_text(encoding='utf8')
        py_lv = (ROOT / 'scripts' / 'reatoon' / 'live_viewer.py').read_text(encoding='utf8')

        self.assertTrue(hlsl.is_file() and dxil.is_file() and dxil.stat().st_size > 1024)
        hlsl_src = hlsl.read_text(encoding='utf8')
        for token in ('rgbToYCbCr(', 'patchCost3x3(', 'packMidFlow(', 'cohErrF', 'warpDiff', 'median9(', 'cutStatsIn', 'stage == 4u'):
            self.assertIn(token, hlsl_src)

        for token in ('struct LivePostFg', 'void computeFlow(', 'void warp(', 'void swapPyramids()'):
            self.assertIn(token, post_fg_h)

        for token in ('def _make_prep_progress(', 'def _update_prep_progress(', 'progress_cb='):
            self.assertIn(token, py_lv)

        self.assertIn('continuousPlayback', viewer)
        self.assertIn('engine.resetSamplesOnly();', viewer)
        self.assertIn('fp.forceResetAccum=false;', viewer)

        for token in (
            '#include "live_post_fg.h"',
            'LivePostFg postFg;',
            'kPostFgRingSize=4',
            'acquirePostFgSlot(',
            'submitPostFgFrame(',
            'presentWarpSync(',
            'postFg.computeFlow(',
            'postFg.swapPyramids()',
        ):
            self.assertIn(token, display)

        self.assertIn('display.acquirePostFgSlot(', viewer)
        self.assertIn('display.submitPostFgFrame(', viewer)
        self.assertIn('return 6;', settings_h)
        self.assertIn('Frame Generation has been removed from Maya Viewport Preview', vp_cpp)

        self.assertIn('DXGI_FEATURE_PRESENT_ALLOW_TEARING', display)
        self.assertIn('DXGI_SWAP_CHAIN_FLAG_ALLOW_TEARING', display)
        self.assertIn('DXGI_PRESENT_ALLOW_TEARING', display)
        self.assertIn('THREAD_PRIORITY_HIGHEST', display)

    def test_shading_and_line_two_toggle_buttons_and_line_only_mode(self):
        controls = (ROOT / 'native' / 'live_controls.h').read_text(encoding='utf8')
        display = (ROOT / 'native' / 'live_display.h').read_text(encoding='utf8')
        viewer = (ROOT / 'native' / 'live_viewer.cpp').read_text(encoding='utf8')

        for token in (
            'shading=true,lines=false',
            'shadeW',
            'shadeX',
            'L"Shading ON"',
            'L"Shading OFF"',
            'if(!lines&&!shading)shading=true;',
            'if(!shading&&!lines)lines=true;',
        ):
            self.assertIn(token, controls)

        for token in (
            'bool shading=true, lines=false, beforeFx=true;',
            'p[1].Constants={0,0,61};',
            'uint extraFlags;',
            'float4 samplePencil(float2 uv)',
            'if((extraFlags&1u)!=0u)',
            'bool transparentBg=false',
        ):
            self.assertIn(token, display)

        for token in (
            "if(key=='S'){shading=!shading;if(!shading&&!lines)lines=true;paintBar(h);}",
            'if(display.shading!=shading)',
            'const bool transparentBg=!shading&&(cfg.format!=2u);',
        ):
            self.assertIn(token, viewer)

    def test_multithreaded_pso_compile_and_progress_ui_contract(self):
        rtx_h = (ROOT / 'native' / 'rtx_engine.h').read_text(encoding='utf8')
        rtx_cpp = (ROOT / 'native' / 'rtx_engine.cpp').read_text(encoding='utf8')
        controls = (ROOT / 'native' / 'live_controls.h').read_text(encoding='utf8')
        viewer = (ROOT / 'native' / 'live_viewer.cpp').read_text(encoding='utf8')
        vp_cpp = (ROOT / 'native' / 'viewport_preview_toon.cpp').read_text(encoding='utf8')
        vp_py = (ROOT / 'scripts' / 'reatoon' / 'toon_viewport.py').read_text(encoding='utf8')

        for token in ('struct RtxCompileProgress', 'shaderCompileProgress()'):
            self.assertIn(token, rtx_h)

        for token in (
            'compilePsoBatch(',
            'std::thread::hardware_concurrency',
            'CreateComputePipelineState',
            'GetCachedBlob',
            'CachedPSO',
            'compileActive',
            'compileDone',
            'compileTotal',
            'compileThreads',
            'rtx_pathtracer',
            'rtx_denoise',
        ):
            self.assertIn(token, rtx_cpp)

        for token in ('struct CompileOverlayState', 'drawCompileOverlay(', 'DX12 셰이더 컴파일 중'):
            self.assertIn(token, controls)

        for token in ('drawCompileOverlay(h,dc)', 'engine.shaderCompileProgress()', 'compileOverlay.active'):
            self.assertIn(token, viewer)

        for token in (
            'rp_toon_rtx_compile_status',
            'rp_toon_rtx_compile_stage',
            'MGlobal::kInteractive',
        ):
            self.assertIn(token, vp_cpp)

        for token in (
            'rp_toon_rtx_compile_status',
            'rp_toon_rtx_compile_stage',
            '_start_rtx_compile_monitor',
            '_stop_rtx_compile_monitor',
            'reaPencilRtxCompileBanner',
            'DX12 셰이더 컴파일 중',
        ):
            self.assertIn(token, vp_py)

    def test_unidirectional_interop_fences_and_async_thread_safety_contract(self):
        rtx_h = (ROOT / 'native' / 'rtx_engine.h').read_text(encoding='utf8')
        rtx_cpp = (ROOT / 'native' / 'rtx_engine.cpp').read_text(encoding='utf8')
        vp_cpp = (ROOT / 'native' / 'viewport_preview_toon.cpp').read_text(encoding='utf8')
        ink_inl = (ROOT / 'native' / 'maya_ink.inl').read_text(encoding='utf8')
        ink_py = (ROOT / 'scripts' / 'reatoon' / 'rtx_ink.py').read_text(encoding='utf8')

        for token in ('glToDxFenceNtHandle', 'glToDxFenceGen', 'markInteropGlSignaled(uint64_t val, uint64_t colorGen'):
            self.assertIn(token, rtx_h)

        for token in ('ComPtr<ID3D12Fence> glToDxFence;', 'lastGlReadFenceVal', 'slotGlWaitValue('):
            self.assertIn(token, rtx_cpp)

        for token in ('GLuint glSem = 0;', 'importSingleSem(', 'MSceneMessage::kMayaExiting', '~RtxAsyncRunner()', '~RtxWorkerPool()'):
            self.assertIn(token, vp_cpp)

        self.assertIn('gRtxAsync.waitIdle();', ink_inl)
        self.assertIn('om.MFn.kLight', ink_py)


if __name__ == '__main__':
    unittest.main()
