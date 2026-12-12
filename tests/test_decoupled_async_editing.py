"""Contract & unit tests for decoupled non-blocking async RTX editing UX:
- Zero-DXR cached HDR reuse for Post-Processing slider drags, pure mesh selection clicks & converged idle
- Decoupled background DX12 worker for stationary progressive refinement, shader/Hypershade & light edits
- Selection zero-scan fast path & pre-visHash non-blocking material deferral
- Smart RtxFastOverlayPass for non-gizmo editing (unselected / Select Tool Q / Post-Process drag)
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VP_CPP = ROOT / 'native' / 'viewport_preview_toon.cpp'
TOON_PY = ROOT / 'scripts' / 'reatoon' / 'toon_viewport.py'
PP_PY = ROOT / 'scripts' / 'reatoon' / 'post_process.py'


class DecoupledAsyncEditingTests(unittest.TestCase):
    def test_cpp_decoupled_async_and_cached_reuse_contracts(self):
        src = VP_CPP.read_text(encoding='utf-8')
        for sym in (
            'gRtxAsyncDecoupled',
            'gRtxPendingMatUpload',
            'gRtxMatChangedThisFrame',
            'gRtxGlStateHash',
            'gRtxVolFogDirty',
            'gPostProcessLastEditTime',
            'gSelectOnlyToolActive',
            'gLastRtxSyncSelTransformHash',
            'purePostOrSelReuse',
            'wantDecoupledAsync',
            'FAST_MAT_PRE',
            'needsNativeGizmo',
            'asyncZeroCopyPingPong',
            'gHasPendingDecoupledJob',
            'rp_toon_rtx_is_async_busy',
            'rp_toon_set_rtx_async_decoupled',
            'rp_toon_get_rtx_async_decoupled',
            '_schedule_rtx_async_poll',
        ):
            self.assertIn(sym, src, f'Missing {sym} in viewport_preview_toon.cpp')

    def test_post_process_edit_tracks_change_without_resetting_rtx(self):
        src = VP_CPP.read_text(encoding='utf-8')
        idx = src.index('void rp_toon_set_post_process(')
        fn_body = src[idx:idx + 3500]
        self.assertIn('std::memcmp(&prevPp, &gPostProcess', fn_body)
        self.assertIn('gPostProcessLastEditTime = std::chrono::steady_clock::now();', fn_body)
        # Post-process edits must never bump gMaterialRevision or gBucketRevision
        self.assertNotIn('gMaterialRevision', fn_body)
        self.assertNotIn('gBucketRevision', fn_body)

    def test_select_tool_tracking_preserves_transform_gizmos(self):
        src = VP_CPP.read_text(encoding='utf-8')
        idx = src.index('static bool refreshQuadDrawState()')
        fn_body = src[idx:idx + 1800]
        self.assertIn('selectsupercontext', fn_body)
        self.assertIn('gSelectOnlyToolActive = selectOnly;', fn_body)
        # Native gizmos (W/E/R/T) remain false for selectOnly -> OverlayPass draws 3D manipulators
        self.assertIn('const bool needsNativeGizmo = hasActiveSelection && !gSelectOnlyToolActive;', src)

    def test_python_async_poll_and_post_process_coalescing(self):
        tv = TOON_PY.read_text(encoding='utf-8')
        for sym in (
            'def _schedule_rtx_async_poll(',
            'rp_toon_rtx_is_async_busy',
            'rp_toon_set_rtx_async_decoupled',
            'rp_toon_get_rtx_async_decoupled',
            '_rtx_async_poll_timer',
        ):
            self.assertIn(sym, tv, f'Missing {sym} in toon_viewport.py')
        pp = PP_PY.read_text(encoding='utf-8')
        self.assertIn('_pp_refresh_pending', pp)
        self.assertIn('QTimer.singleShot(0, _do_pp_refresh)', pp)
        self.assertIn('_refresh_reapencil_viewports', pp)

    def test_post_process_fbo_detaches_stale_depth_on_resize(self):
        src = VP_CPP.read_text(encoding='utf-8')
        idx = src.index('auto ensurePostSrcFbo =')
        fn_body = src[idx:idx + 2800]
        # Must detach stale depth attachment when sizeChanged or !needDepth so glBlitFramebuffer
        # never clips to min(W_new, W_old) leaving right columns pitch black on docked panel resize.
        self.assertIn('GL_DEPTH_STENCIL_ATTACHMENT, GL_TEXTURE_2D, 0, 0', fn_body)
        self.assertIn('GL_DEPTH_ATTACHMENT, GL_TEXTURE_2D, 0, 0', fn_body)
        self.assertIn('else if (!needDepth && gPostSrcDepthFmt != 0)', fn_body)

    def test_multipane_panel_isolation_and_atomic_interop_fence(self):
        src = VP_CPP.read_text(encoding='utf-8')
        self.assertIn('static std::string gRtxGlPanelName;', src)
        self.assertIn('const bool panelMatchesCached = (gRtxGlPanelName == gSetupPanelNameThisFrame);', src)
        self.assertIn('asyncDone.panelName == gSetupPanelNameThisFrame', src)
        self.assertIn('job.fp.asyncHoldColorGen =', src)
        rtx_cpp = (ROOT / 'native' / 'rtx_engine.cpp').read_text(encoding='utf-8')
        self.assertIn('std::atomic<uint64_t> interopFenceVal{0};', rtx_cpp)
        self.assertIn('std::atomic<uint64_t> pendingGlInteropFenceVal{0};', rtx_cpp)
        self.assertIn('uint64_t holdGen = 0ull', rtx_cpp)

    def test_live_displacement_and_hypershade_normal_update_contracts(self):
        src = VP_CPP.read_text(encoding='utf-8')
        for sym in (
            'computeEntryDispHash(',
            'computeMeshDispAttrHash(',
            'bucketDispHashFromParams(',
            'curEntryDispHash != rec.dispHash',
            'computeEntryDispHash(itM->second) != b.dispHash',
            'nextDispHash != gActiveBuckets[idx]->lastDispHash',
            'rp_toon_rtx_has_pending_edit',
        ):
            self.assertIn(sym, src, f'Missing {sym} in viewport_preview_toon.cpp')

        tv = TOON_PY.read_text(encoding='utf-8')
        for sym in (
            'def _refresh_reapencil_viewports():',
            '_IGNORED_CONN_ATTRS',
            '_MESH_DISP_ATTRS',
            'rp_toon_rtx_has_pending_edit',
        ):
            self.assertIn(sym, tv, f'Missing {sym} in toon_viewport.py')
        # Connections on normalCamera/outValue must NOT be filtered out by _IGNORED_CONN_ATTRS
        idx_conn = tv.index('_IGNORED_CONN_ATTRS = frozenset((')
        conn_block = tv[idx_conn:idx_conn + 320]
        self.assertNotIn("'normalCamera'", conn_block)
        self.assertNotIn("'outValue'", conn_block)


if __name__ == '__main__':
    unittest.main()
