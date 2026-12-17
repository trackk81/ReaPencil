"""Viewport-only performance preferences. Never save CPU renderer settings."""
from maya import cmds
WINDOW='reaPencilPreviewPerformance'
LINES_ENABLED='reaPencilPreviewLinesEnabled'
LINES_BEFORE_EFFECTS='reaPencilPreviewLinesBeforeEffects'
SMOOTH='reaPencilPreviewSmoothLines'
INTERSECTIONS='reaPencilPreviewIntersections'
INTERSECTIONS_DEFAULT_MIGRATED='reaPencilPreviewIntersectionsDefaultV2'
DEFER_DRAG_INTERSECTIONS='reaPencilDeferDragIntersections'
PROFILES='reaPencilPreviewStrokeProfiles'
BRUSH_NAVIGATION='reaPencilPreviewBrushNavigation'

def alpha_failures():
    """Current preview diagnostics only; never rebuild or evaluate geometry."""
    from . import viewport
    live=viewport._gpu_scene
    if live is None:return []
    return [dict(name=m['name'],reason=m['viewport_alpha_fallback'])
            for m in live.scene['meshes'] if m.get('viewport_alpha_fallback')]

def show_alpha_failures():
    from . import i18n
    def label(en,ko):return en if i18n.language()=='en' else ko
    window='reaPencilPreviewAlphaFailures'
    if cmds.window(window,exists=True):cmds.deleteUI(window)
    cmds.window(window,title=label('Preview — Alpha Error Meshes','프리뷰 — 알파 오류 메시 목록'),widthHeight=(740,340))
    cmds.columnLayout(adjustableColumn=True,rowSpacing=8)
    cmds.text(label=label('These meshes use their original surfaces. Healthy alpha boundaries remain enabled.',
                         '문제 메시만 원래 표면으로 표시하며, 정상 메시의 알파 경계는 유지합니다.'),align='left',wordWrap=True)
    status=cmds.text(align='left')
    listing=cmds.textScrollList(allowMultiSelection=True,height=130)
    detail=cmds.scrollField(editable=False,wordWrap=True,height=85)
    rows=[]
    def chosen(*_):
        indices=cmds.textScrollList(listing,q=True,selectIndexedItem=True) or []
        return [rows[i-1] for i in indices]
    def details(*_):cmds.scrollField(detail,e=True,text='\n\n'.join(r['reason'] for r in chosen()))
    def select(*_):
        names=[r['name'] for r in chosen() if cmds.objExists(r['name'])]
        if names:cmds.select(names,replace=True)
    def refresh(*_):
        rows[:]=alpha_failures();cmds.textScrollList(listing,e=True,removeAll=True)
        if rows:cmds.textScrollList(listing,e=True,append=[r['name'] for r in rows],selectIndexedItem=1)
        cmds.text(status,e=True,label=label('%d affected mesh(es). Unchanged errors skip alpha recalculation.',
                                           '오류 메시 %d개. 같은 입력의 오류는 알파 재계산을 건너뜁니다.')%len(rows));details()
    cmds.textScrollList(listing,e=True,selectCommand=details,doubleClickCommand=select)
    cmds.button(label=label('Select meshes in the scene','장면에서 메시 선택'),command=select)
    cmds.button(label=label('Refresh list (no geometry rebuild)','목록 새로 고침 (지오메트리 재계산 없음)'),command=refresh)
    refresh();cmds.showWindow(window)
    return window

def value(name,default):return bool(cmds.optionVar(q=name)) if cmds.optionVar(exists=name) else bool(default)

def lines_enabled():
    """Master switch for all viewport line preview drawing and geometry caching."""
    return value(LINES_ENABLED, True)

def intersections_enabled():
    """Viewport intersections default OFF (toggleable in Renderer -> ReaPencil Preview Option Box)."""
    if not cmds.optionVar(exists=INTERSECTIONS_DEFAULT_MIGRATED):
        cmds.optionVar(intValue=(INTERSECTIONS_DEFAULT_MIGRATED, 1))
        cmds.optionVar(intValue=(INTERSECTIONS, 0))
    return value(INTERSECTIONS, False)

def load():
    from . import maya_scene
    settings=maya_scene.load_settings().copy()
    settings['enabled_smooth_mesh']=value(SMOOTH,settings['enabled_smooth_mesh'])
    if not intersections_enabled():settings['intersections']=False;settings['self_intersections']=False
    return settings

def filter_passes(passes):
    if not value(PROFILES,True):
        for item in passes:
            for style in item['styles']:style['width_profile']=[];style['alpha_profile']=[]
    if not intersections_enabled():
        for item in passes:
            for style in item['styles']:style['intersections']=False;style['self_intersections']=False
    return passes

def rebuild():
    from . import viewport
    if not lines_enabled():
        cmds.refresh(force=True)
        return
    viewport._gpu_rebuild=True;viewport._smooth_rebuild_only=False
    viewport._gpu_graph_dirty=True
    viewport.request_refresh()
    cmds.refresh(force=True)

def _sync_line_controls_enabled(is_on):
    if cmds.layout('reaPencilPreviewLineSubCol', exists=True):
        cmds.columnLayout('reaPencilPreviewLineSubCol', e=True, enable=bool(is_on))
    if cmds.layout('reaPencilPreviewAlphaSubCol', exists=True):
        cmds.columnLayout('reaPencilPreviewAlphaSubCol', e=True, enable=bool(is_on))

def set_option(name,enabled):
    from . import viewport_alpha,viewport_alpha_gpu,toon_viewport,viewport
    from . import line_parity
    if name == toon_viewport.RTX_MAYA_BG_OPTION:
        cmds.optionVar(intValue=(name, int(bool(enabled))))
        toon_viewport._apply_rtx_options()
        cmds.refresh(force=True)
        return
    if name == line_parity.OPTION:
        cmds.optionVar(intValue=(name,int(bool(enabled))))
        line_parity.invalidate_maps()
        cmds.refresh(force=True)
        return
    valid=(
        LINES_ENABLED,LINES_BEFORE_EFFECTS,SMOOTH,INTERSECTIONS,DEFER_DRAG_INTERSECTIONS,PROFILES,BRUSH_NAVIGATION,
        viewport_alpha.OPTION,viewport_alpha_gpu.OPTION,
        toon_viewport.OPTION,toon_viewport.SHADOW_OPTION,
        toon_viewport.RTX_OPTION,toon_viewport.RTX_DENOISE_OPTION,toon_viewport.RTX_DENOISE_MODE_OPTION,
        toon_viewport.RTX_DLSS_MODE_OPTION,toon_viewport.RTX_DLSS_FG_MODE_OPTION,toon_viewport.RTX_ORBIT_BOOST_OPTION,toon_viewport.RTX_LIGHTS_OFF_MODE_OPTION,toon_viewport.RTX_DYNAMIC_RES_OPTION,toon_viewport.RTX_SMOOTH_MESH_OPTION,toon_viewport.RTX_SEL_HIGHLIGHT_OPTION,toon_viewport.DOF_ENABLED_OPTION,
    )
    if name not in valid:raise ValueError('Unknown viewport preference')
    if name==LINES_BEFORE_EFFECTS:
        toon_viewport.set_lines_before_effects(bool(enabled))
        cmds.refresh(force=True)
        return
    if name==LINES_ENABLED:
        flag=bool(enabled)
        cmds.optionVar(intValue=(LINES_ENABLED,int(flag)))
        _sync_line_controls_enabled(flag)
        if not flag:
            try:
                viewport.disable()
            except Exception:
                pass
        else:
            if toon_viewport._scene_has_reapencil_lines():
                try:
                    viewport.enable(_from_renderer=True)
                except Exception:
                    pass
        toon_viewport.mark_dirty()
        cmds.refresh(force=True)
        return
    if name==DEFER_DRAG_INTERSECTIONS:
        cmds.optionVar(intValue=(name,int(bool(enabled))))
        return
    if name==toon_viewport.OPTION:
        toon_viewport.set_enabled(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.SHADOW_OPTION:
        toon_viewport.set_shadows_enabled(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_OPTION:
        toon_viewport.set_rtx_enabled(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_DENOISE_OPTION:
        toon_viewport.set_rtx_denoise_enabled(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_DENOISE_MODE_OPTION:
        toon_viewport.set_rtx_denoise_mode(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_DLSS_MODE_OPTION:
        toon_viewport.set_rtx_dlss_mode(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_DLSS_FG_MODE_OPTION:
        toon_viewport.set_rtx_dlss_fg_mode(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_ORBIT_BOOST_OPTION:
        toon_viewport.set_rtx_orbit_boost_mode(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_LIGHTS_OFF_MODE_OPTION:
        toon_viewport.set_rtx_lights_off_mode(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_DYNAMIC_RES_OPTION:
        toon_viewport.set_rtx_dynamic_res_enabled(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_SMOOTH_MESH_OPTION:
        toon_viewport.set_rtx_smooth_mesh_enabled(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.DOF_ENABLED_OPTION:
        toon_viewport.set_dof_enabled(enabled)
        cmds.refresh(force=True)
        return
    if name==toon_viewport.RTX_SEL_HIGHLIGHT_OPTION:
        toon_viewport.set_rtx_selection_highlight_enabled(enabled)
        cmds.refresh(force=True)
        return
    cmds.optionVar(intValue=(name,int(bool(enabled))))
    if name in (viewport_alpha.OPTION,viewport_alpha_gpu.OPTION):
        viewport._watchers_stale=True
    if name in (PROFILES,BRUSH_NAVIGATION):
        if name==BRUSH_NAVIGATION:
            from . import preview_brush_navigation
            preview_brush_navigation.reset()
        viewport._gpu_style_dirty=True;viewport._generation+=1
        viewport.request_refresh();cmds.refresh(force=True)
    else:rebuild()

def show():
    from . import i18n, viewport_alpha, viewport_alpha_gpu, toon_viewport
    def label(en,ko):return en if i18n.language()=='en' else ko
    if cmds.window(WINDOW,exists=True):cmds.deleteUI(WINDOW)
    cmds.window(WINDOW,title=label('ReaPencil — Preview Performance','ReaPencil — 프리뷰 성능 설정'),widthHeight=(480,760),sizeable=True)
    cmds.scrollLayout(childResizable=True)
    cmds.columnLayout(adjustableColumn=True,rowSpacing=10,columnOffset=('both',8))
    try:
        from maya.api import OpenMayaRender as omr
        is_gl_core = (omr.MRenderer.drawAPI() == omr.MRenderer.kOpenGLCoreProfile)
    except Exception:
        is_gl_core = True
    if not is_gl_core:
        cmds.text(label=label(
            'DirectX 11 compatibility mode: outlines render normally. Switch Viewport 2.0 Rendering engine to OpenGL - Core Profile (Compatibility) for retained GPU shaders, aiToon real-time shading, and Fast Preview.',
            'DirectX 11 호환 모드: 외곽선 프리뷰는 정상 동작합니다. 고속 쉐이더·Arnold 리얼타임 쉐이딩·고속 프리뷰를 사용하려면 Maya 설정의 Viewport 2.0 엔진을 OpenGL - Core Profile (Compatibility)로 변경하세요.'
        ),align='left',wordWrap=True,height=48,backgroundColor=(0.28,0.24,0.16))

    cmds.text(label=label('Viewport preview only. Final CPU/Arnold render settings are unchanged.',
                          '뷰포트 프리뷰 전용 설정입니다. 최종 렌더 설정에는 영향을 주지 않습니다.'),align='left',wordWrap=True,height=22)

    # --- Category 1: Line Preview (with 1-Click Master Toggle) ---
    lines_on = lines_enabled()
    cmds.frameLayout(
        label=label('Line Preview (ReaPencil Outlines)','라인 프리뷰 (ReaPencil 외곽선)'),
        collapsable=True, collapse=False, marginWidth=8, marginHeight=8
    )
    cmds.columnLayout(adjustableColumn=True,rowSpacing=6)
    cmds.checkBox(
        'reaPencilPreviewLinesMasterControl',
        label=label('Enable Line Preview (uncheck to disable all line calculations & display at once)',
                    '라인 프리뷰 전체 켜기 (끄면 모든 라인 계산·표시 일괄 해제)'),
        value=lines_on,
        changeCommand=lambda v:set_option(LINES_ENABLED,v)
    )
    cmds.separator(height=4,style='in')
    cmds.columnLayout('reaPencilPreviewLineSubCol',adjustableColumn=True,rowSpacing=6,enable=lines_on)
    from . import line_parity
    cmds.checkBox('reaPencilMatchCpuLinesControl',
                  label=label('Match CPU lines in Preview and Live (Auto)',
                              '프리뷰와 Live 자동 모드에서 CPU 렌더와 같은 선 사용'),
                  value=line_parity.enabled(), changeCommand=lambda v:set_option(line_parity.OPTION, v))
    cmds.text(align='left', wordWrap=True, label=label(
        'After editing, use render settings for smoothing, intersections, profiles and maps. Turn this off for faster approximate lines.',
        '편집이 끝나면 스무스, 교차선, 곡선과 맵에 CPU 렌더 설정을 사용합니다. 이 옵션을 끄면 아래의 빠른 프리뷰 설정을 사용합니다.'))
    cmds.checkBox(
        'reaPencilPreviewLinesBeforeFxControl',
        label=label('Composite lines before Fog / DOF / Post-Process / Frame Gen (Recommended)',
                    '안개 · DOF · 포스트 프로세스 · 프레임 생성 전에 라인 합성 (권장)'),
        value=toon_viewport.lines_before_effects(),
        changeCommand=lambda v:set_option(LINES_BEFORE_EFFECTS,v)
    )
    cmds.checkBox('reaPencilPreviewSmoothControl',label=label('Smooth line geometry with the viewport mesh','뷰포트 메시의 스무스를 선에도 적용'),value=load()['enabled_smooth_mesh'],changeCommand=lambda v:set_option(SMOOTH,v))
    cmds.checkBox('reaPencilPreviewIntersectionControl',label=label('Allow object/self intersections (slower)','교차선·자체 교차선 계산 허용 (속도 비용 있음)'),value=intersections_enabled(),changeCommand=lambda v:set_option(INTERSECTIONS,v))
    cmds.checkBox('reaPencilPreviewDeferDragIntersectionControl',label=label('Defer intersection updates while dragging objects (fast transform)','오브젝트 이동·회전·스케일 드래그 중 교차선 지연 갱신'),value=value(DEFER_DRAG_INTERSECTIONS,True),changeCommand=lambda v:set_option(DEFER_DRAG_INTERSECTIONS,v))
    cmds.checkBox('reaPencilPreviewProfileControl',label=label('Show stroke width and alpha profiles','선폭·알파 곡선 표시'),value=value(PROFILES,True),changeCommand=lambda v:set_option(PROFILES,v))
    cmds.checkBox('reaPencilPreviewBrushNavigationControl',label=label('Keep camera navigation smooth with brush strokes and dashes','붓 스트로크·대시 사용 중 카메라 이동 최적화'),value=value(BRUSH_NAVIGATION,True),changeCommand=lambda v:set_option(BRUSH_NAVIGATION,v))
    cmds.button(label=label('Rebuild viewport line geometry cache','뷰포트 라인 지오메트리 캐시 다시 계산'),command=lambda *_:rebuild())
    cmds.setParent('..')
    cmds.setParent('..')
    cmds.setParent('..')

    # --- Category 2: Alpha Boundary (Collapsed by default) ---
    cmds.frameLayout(
        label=label('Alpha Boundary (Material Cutout Lines)','알파 경계 (재질 알파 윤곽선)'),
        collapsable=True, collapse=True, marginWidth=8, marginHeight=8
    )
    cmds.columnLayout('reaPencilPreviewAlphaSubCol',adjustableColumn=True,rowSpacing=6,enable=lines_on)
    cmds.checkBox('reaPencilPreviewAutoAlphaControl',label=label('Detect alpha boundaries from materials','재질 알파 경계 자동 인식'),value=viewport_alpha.enabled(),changeCommand=lambda v:set_option(viewport_alpha.OPTION,v))
    cmds.checkBox('reaPencilPreviewGPUAlphaControl',label=label('Fast leaf alpha contours (experimental)','잎 알파 윤곽 고속 표시 (실험)'),value=value(viewport_alpha_gpu.OPTION,False),changeCommand=lambda v:set_option(viewport_alpha_gpu.OPTION,v))
    resolution=cmds.optionMenuGrp('reaPencilPreviewAlphaResolutionControl',label=label('Alpha boundary resolution','알파 경계 해상도'))
    current=viewport_alpha.resolution()
    choices=sorted(set((128,256,512,1024,2048,4096,current)))
    for n in choices:cmds.menuItem(label=str(n))
    cmds.optionMenuGrp(resolution,e=True,value=str(current))
    def alpha_resolution(*_):
        cmds.optionVar(intValue=(viewport_alpha.RESOLUTION,int(cmds.optionMenuGrp(resolution,q=True,value=True))));rebuild()
    cmds.optionMenuGrp(resolution,e=True,changeCommand=alpha_resolution)
    cmds.button(label=label('List meshes with alpha errors','알파 오류 메시 목록'),command=lambda *_:show_alpha_failures())
    cmds.setParent('..')
    cmds.setParent('..')

    # --- Category 3: Arnold Real-Time Surface & Hardware RTX ---
    cmds.frameLayout(
        label=label('Arnold Real-Time Surface & RTX','Arnold 실시간 쉐이딩 / RTX 레이트레이싱'),
        collapsable=True, collapse=False, marginWidth=8, marginHeight=8
    )
    cmds.columnLayout(adjustableColumn=True,rowSpacing=6)
    cmds.checkBox('reaPencilPreviewAiToonControl',label=label('Arnold real-time surface shading (aiToon / aiStandardSurface)','Arnold 리얼타임 면 쉐이딩 (aiToon · aiStandardSurface)'),value=toon_viewport.enabled(),changeCommand=lambda v:set_option(toon_viewport.OPTION,v))
    cmds.checkBox('reaPencilPreviewRtxControl',label=label('Hardware RTX raytracing for aiStandardSurface (DXR 1.1)','하드웨어 RTX 레이트레이싱 사용 (aiStandardSurface, DXR 1.1)'),value=toon_viewport.rtx_enabled(),changeCommand=lambda v:set_option(toon_viewport.RTX_OPTION,v))
    cmds.checkBox('reaPencilPreviewDofControl',label=label('Camera Depth of Field (Auto-sync Maya / Arnold Camera DOF)','카메라 심도 (DOF: Maya · Arnold 카메라 자동 연동)'),value=toon_viewport.dof_enabled(),changeCommand=lambda v:set_option(toon_viewport.DOF_ENABLED_OPTION,v))
    lights_off_items = (
        (1, label('Instant Resume (VP2 Shading + Lines · Keep RTX Cache, Recommended)', '즉시 복귀 (VP2 쉐이딩 + 라인 유지 · RTX 캐시 보관, 권장)')),
        (0, label('Free VRAM (VP2 Shading + Lines · Release RTX Memory, Low VRAM)', 'VRAM 해제 (VP2 쉐이딩 + 라인 유지 · RTX 메모리 해제, VRAM 절약용)')),
    )
    rtx_lights_off = cmds.optionMenuGrp(
        'reaPencilPreviewLightsOffModeControl',
        label=label('Use All Lights OFF (7) mode', '모든 라이트 끄기(7) 동작 모드'),
    )
    for _, item_label in lights_off_items:
        cmds.menuItem(label=item_label)
    cur_lo = toon_viewport.rtx_lights_off_mode()
    cur_lo_idx = next((idx + 1 for idx, (m, _) in enumerate(lights_off_items) if m == cur_lo), 1)
    cmds.optionMenuGrp(rtx_lights_off, e=True, select=cur_lo_idx)
    def _on_rtx_lights_off(*_):
        sel_idx = int(cmds.optionMenuGrp(rtx_lights_off, q=True, select=True)) - 1
        mode = lights_off_items[sel_idx][0] if 0 <= sel_idx < len(lights_off_items) else 1
        toon_viewport.set_rtx_lights_off_mode(mode)
        cmds.refresh(force=True)
    cmds.optionMenuGrp(rtx_lights_off, e=True, changeCommand=_on_rtx_lights_off)
    cmds.text(
        label=label(
            'Turning Use All Lights OFF keeps Renderer on ReaPencil Preview with fast Viewport 2.0 shading + Line Preview (turning it back ON resumes RTX/aiToon). Instant Resume keeps RTX caches hot; Free VRAM releases RTX GPU memory on heavy scenes.',
            '모든 라이트 사용(7)을 꺼도 렌더러는 ReaPencil Preview에 그대로 유지되며, 쉐이딩만 고속 Viewport 2.0으로 표시되고 라인 프리뷰는 계속 보입니다(다시 켜면 RTX·aiToon 즉시 복귀). 즉시 복귀는 RTX 캐시를 보관하며, VRAM 해제는 대형 씬에서 RTX GPU 메모리를 비웁니다.',
        ),
        align='left', wordWrap=True, height=34,
    )
    providers = ('NVIDIA DLSS', 'AMD FSR', 'Intel XeSS')
    provider = toon_viewport.rtx_upscaler()
    provider_control = cmds.optionMenuGrp('reaPencilPreviewRtxUpscalerControl',
                                          label=label('RTX upscaler', 'RTX 업스케일러'))
    for name in providers:
        cmds.menuItem(label=name)
    cmds.optionMenuGrp(provider_control, e=True, select=provider + 1)
    def select_provider(*_):
        which = cmds.optionMenuGrp(provider_control, q=True, select=True) - 1
        toon_viewport.set_rtx_upscaler(which)
        cmds.refresh(force=True)
        from maya import utils
        utils.executeDeferred(show)
    cmds.optionMenuGrp(provider_control, e=True, changeCommand=select_provider)

    denoise_items = (
        (3, label('NVIDIA DLSS Ray Reconstruction (AI Unified · Recommended)', 'NVIDIA DLSS Ray Reconstruction (AI 디노이즈+업스케일 통합 · 권장)')),
        (2, label('Hybrid: GPU Fast + AI OIDN', '하이브리드: GPU 고속 + AI OIDN')),
        (1, label('GPU Fast Only (v08 Dual-Channel A-Trous)', 'GPU 고속만 사용 (v08 À-Trous)')),
        (0, label('Off (No Denoise - Raw Noise)', '완전 끄기 (디노이즈 없음 · 원본 노이즈)')),
    )
    if provider != 0:
        denoise_items = denoise_items[1:]
    rtx_dn = cmds.optionMenuGrp('reaPencilPreviewRtxDenoiseModeControl', label=label('RTX denoiser mode', 'RTX 디노이저 모드'))
    for _, item_label in denoise_items:
        cmds.menuItem(label=item_label)
    cur_dn = toon_viewport.rtx_denoise_mode()
    cur_dn_idx = next((idx + 1 for idx, (m, _) in enumerate(denoise_items) if m == cur_dn), 1)
    cmds.optionMenuGrp(rtx_dn, e=True, select=cur_dn_idx)
    def _on_rtx_dn(*_):
        sel_idx = int(cmds.optionMenuGrp(rtx_dn, q=True, select=True)) - 1
        mode = denoise_items[sel_idx][0] if 0 <= sel_idx < len(denoise_items) else 3
        toon_viewport.set_rtx_denoise_mode(mode)
        cmds.refresh(force=True)
    cmds.optionMenuGrp(rtx_dn, e=True, changeCommand=_on_rtx_dn)
    rr_st = toon_viewport.rtx_dlss_rr_status()
    oidn_st = toon_viewport.rtx_oidn_status()
    if provider != 0 and cur_dn == 3:
        oidn_msg = label("Hybrid denoising is used with this upscaler.", "이 업스케일러에서는 하이브리드 디노이즈를 사용합니다.")
    elif rr_st == 1 and provider == 0:
        oidn_msg = label('Ray Reconstruction (RR2) active — unified GPU AI denoise + upscale (no OIDN CPU round-trip).',
                         'Ray Reconstruction (RR2) 활성 — GPU 단일 AI 패스로 디노이즈+업스케일 통합 처리 (최고속)')
    elif rr_st == -1 and provider == 0:
        oidn_msg = label('Ray Reconstruction (nvngx_dlssd.dll) detected — auto-activates on RTX start.',
                         'Ray Reconstruction (nvngx_dlssd.dll) 설치 감지됨 — RTX 시작 시 자동 활성')
    elif oidn_st == 3:
        oidn_msg = label('AI denoiser: Intel OIDN CUDA GPU active (GPU while moving, AI when stopped).',
                         'AI 디노이저: Intel OIDN CUDA GPU 활성 (이동 시 GPU / 정지 시 AI 자동 전환)')
    elif oidn_st in (2, 4):
        oidn_msg = label('AI denoiser: Intel OIDN GPU active (GPU while moving, AI when stopped).',
                         'AI 디노이저: Intel OIDN GPU 활성 (이동 시 GPU / 정지 시 AI 자동 전환)')
    elif oidn_st == 1:
        oidn_msg = label('AI denoiser: Intel OIDN CPU active (GPU while moving, AI at milestones).',
                         'AI 디노이저: Intel OIDN CPU 활성 (이동 시 GPU / 정지 시 단계별 AI 적용)')
    elif oidn_st == -1:
        oidn_msg = label('AI denoiser: Intel OIDN detected (auto-activates on RTX start).',
                         'AI 디노이저: Intel OIDN 설치 감지됨 (RTX 시작 시 CUDA/CPU 자동 활성)')
    else:
        oidn_msg = label('AI denoiser: RR/OIDN not found (falls back to GPU A-Trous).',
                         'AI 디노이저: RR·OIDN 미감지 (자동으로 GPU À-Trous 동작)')
    cmds.text('reaPencilPreviewRtxOidnStatusText', label=oidn_msg, align='left', wordWrap=True, height=22)
    dlss_items = (
        (0, label('Off (Native 100%)', '끄기 (네이티브 100%)')),
        (1, label('DLAA (100% AI Anti-Aliasing · Preset K)', 'DLAA (100% AI 안티에일리어싱 · Preset K)')),
        (2, label('Quality (67% -> 100% · Preset K)', '품질 / Quality (67% → 100% · Preset K)')),
        (3, label('Balanced (58% -> 100% · Preset K)', '균형·표준 / Balanced (58% → 100% · Preset K)')),
        (4, label('Performance (50% -> 100% · Preset M, Recommended)', '성능 / Performance (50% → 100% · Preset M, 권장)')),
        (5, label('Ultra Performance (33% -> 100% · Preset L)', '울트라 성능 / Ultra Perf (33% → 100% · Preset L)')),
    )
    if provider != 0:
        dlss_items = tuple(enumerate((
            label('Off', '끄기'), label('Native AA', '네이티브 AA'), label('Quality', '품질'),
            label('Balanced', '균형'), label('Performance', '성능'), label('Ultra Performance', '울트라 성능'))))
    rtx_dlss = cmds.optionMenuGrp('reaPencilPreviewRtxDlssModeControl',
                                  label=providers[provider] + ' ' + label('quality', '품질'))
    for _, item_label in dlss_items:
        cmds.menuItem(label=item_label)
    cur_dlss = toon_viewport.upscale_quality()
    cur_dlss_idx = next((idx + 1 for idx, (m, _) in enumerate(dlss_items) if m == cur_dlss), 5)
    cmds.optionMenuGrp(rtx_dlss, e=True, select=cur_dlss_idx)
    def _on_rtx_dlss(*_):
        sel_idx = int(cmds.optionMenuGrp(rtx_dlss, q=True, select=True)) - 1
        mode = dlss_items[sel_idx][0] if 0 <= sel_idx < len(dlss_items) else 4
        toon_viewport.set_upscale_quality(mode)
        cmds.refresh(force=True)
    cmds.optionMenuGrp(rtx_dlss, e=True, changeCommand=_on_rtx_dlss)
    dlss_st = toon_viewport.rtx_dlss_status()
    if provider:
        active = toon_viewport.upscaler_status()
        if active == 1:
            dlss_msg = providers[provider] + label(' is active.', ' 활성')
        elif active < 0:
            dlss_msg = toon_viewport.upscaler_info() or label('Upscaler unavailable.', '업스케일러를 사용할 수 없습니다.')
        else:
            dlss_msg = label('Upscaling starts in the RTX viewport.', 'RTX 뷰포트에서 업스케일링이 시작됩니다.')
    elif dlss_st == 1:
        dlss_msg = label('DLSS 4.5+ Super Resolution active (RTX 2nd-Gen Transformer K/L/M).',
                         'DLSS 4.5+ 업스케일 활성 (RTX 2세대 Transformer K/L/M · 4배 적은 광선으로 선명한 출력)')
    elif dlss_st == -1:
        dlss_msg = label('DLSS 4.5+ detected (auto-activates when RTX viewport starts).',
                         'DLSS 4.5+ 설치 감지됨 (RTX 뷰포트 시작 시 자동 활성)')
    else:
        dlss_msg = label('DLSS unavailable on this GPU/driver (falls back to native / dynamic resolution).',
                         'DLSS 미지원 환경 (자동으로 네이티브 / 동적 해상도 모드 동작)')
    cmds.text('reaPencilPreviewRtxDlssStatusText', label=dlss_msg, align='left', wordWrap=True, height=22)
    from . import dlss_fg
    fg_st = toon_viewport.rtx_dlss_fg_status()
    fg_max_mult = toon_viewport.rtx_dlss_fg_max_mult()
    fg_active_mult = toon_viewport.rtx_dlss_fg_active_mult()
    fg_gpu_name = toon_viewport.rtx_gpu_name()
    fg_gpu_series = toon_viewport.rtx_gpu_series()
    fg_raw_info = toon_viewport.rtx_dlss_fg_info()
    if provider == 1:
        fg_max_mult = 2
        fg_items = [(0, label('Off', '끄기')), (1, label('Auto', '자동')), (2, '2×')]
    elif provider == 2:
        fg_max_mult = 1
        fg_items = [(0, label('Off', '끄기'))]
    else:
        fg_items = dlss_fg.mode_menu_items(fg_max_mult, lang=i18n.language())
    rtx_fg = cmds.optionMenuGrp(
        'reaPencilPreviewRtxDlssFgModeControl',
        label=(label('DLSS Frame Generation (Playback)', 'DLSS 프레임 생성 (재생)') if provider == 0
               else label('Frame generation (playback)', '프레임 생성 (재생)')),
        enable=(fg_max_mult >= 2),
    )
    for _, item_label in fg_items:
        cmds.menuItem(label=item_label)
    cur_fg = dlss_fg.clamp_fg_mode(toon_viewport.playback_fg_mode(), fg_max_mult)
    cur_fg_idx = next((idx + 1 for idx, (m, _) in enumerate(fg_items) if m == cur_fg), 1)
    cmds.optionMenuGrp(rtx_fg, e=True, select=cur_fg_idx)
    def _on_rtx_fg(*_):
        sel_idx = int(cmds.optionMenuGrp(rtx_fg, q=True, select=True)) - 1
        mode = fg_items[sel_idx][0] if 0 <= sel_idx < len(fg_items) else 0
        toon_viewport.set_playback_fg_mode(mode)
        cmds.refresh(force=True)
    cmds.optionMenuGrp(rtx_fg, e=True, changeCommand=_on_rtx_fg)
    fg_msg = dlss_fg.format_fg_status(
        status=fg_st,
        gpu_name=fg_gpu_name,
        rtx_series=fg_gpu_series,
        max_mult=fg_max_mult,
        active_mult=fg_active_mult,
        raw_info=fg_raw_info,
        lang=i18n.language(),
    )
    if provider == 1:
        fg_msg = label('FSR interpolates one frame between rendered frames during playback.',
                       '재생 중 FSR이 렌더된 두 프레임 사이에 한 프레임을 생성합니다.')
    elif provider == 2:
        fg_msg = label('XeSS Super Resolution', 'XeSS 초해상도')
    cmds.text('reaPencilPreviewRtxDlssFgStatusText', label=fg_msg, align='left', wordWrap=True, height=32)
    playback = cmds.optionMenuGrp('reaPencilPlaybackModeControl',
                                  label=label('Playback quality', '재생 품질'))
    for item in ('Quality', 'Balanced', 'Performance'):
        cmds.menuItem(label=item)
    cmds.optionMenuGrp(playback, edit=True, select=toon_viewport.playback_mode() + 1,
                       changeCommand=lambda *_: toon_viewport.set_playback_mode(
                           cmds.optionMenuGrp(playback, query=True, select=True) - 1))
    cmds.text(label=label(
        'Quality keeps ray settings. Balanced limits ray depth and fog samples. Both use DLSS Quality or better when enabled. Performance uses lighter rays and DLSS Performance. Loop caching adapts to VRAM.',
        'Quality는 광선 설정을 유지하고 Balanced는 광선 깊이와 안개 샘플을 줄입니다. 두 모드 모두 DLSS 사용 시 Quality 이상을 적용합니다. Performance는 경량 광선과 DLSS 성능 모드를 사용합니다. 반복 재생 캐시는 VRAM에 따라 자동 조절됩니다.'),
        align='left', wordWrap=True, height=64)
    wave = cmds.optionMenuGrp('reaPencilWaveControl',
                              label=label('Playback engine', '재생 엔진'))
    for item in (label('Classic', '기존 방식'), 'Wavefront', 'Wavefront + ReSTIR DI',
                 'Wavefront + ReSTIR GI', 'Wavefront + ReSTIR DI + GI'):
        cmds.menuItem(label=item)
    cmds.optionMenuGrp(wave, edit=True, select=toon_viewport.wave_playback() + 1,
                       changeCommand=lambda *_: toon_viewport.set_wave_playback(
                           cmds.optionMenuGrp(wave, query=True, select=True) - 1))
    cmds.text(label=label(
        'Experimental, 1 sample per frame. A popup tracks shader setup, which may take a few minutes. Extra VRAM required. ReSTIR may introduce ghosting or brightness shifts.',
        'Wavefront는 프레임당 1샘플 재생용 실험 기능입니다. 추가 VRAM이 필요하며 첫 재생 시 셰이더 준비 창이 몇 분간 표시될 수 있습니다. ReSTIR에서 잔상이나 밝기 차이가 생길 수 있습니다.'),
        align='left', wordWrap=True, height=58)
    cmds.checkBox('reaPencilPlaybackOverlapControl',
                  label=label('Overlap RTX playback (1 frame delay)', 'RTX 병렬 재생 (화면 1프레임 지연)'),
                  value=toon_viewport.playback_overlap(),
                  changeCommand=toon_viewport.set_playback_overlap)
    cmds.text(label=label(
        'For DLSS Ray Reconstruction without Frame Generation. Turn off for frame-accurate timing.',
        'DLSS 광선 재구성 사용 시 프레임 생성을 끄면 적용됩니다. 타이밍을 정확히 볼 때는 병렬 재생을 끄세요.'),
        align='left', wordWrap=True, height=40)
    orbit_items = (
        (0, label('Off (Keep full quality while orbiting)', '끄기 (회전 중 원본 품질 유지)')),
        (1, label('Fast Orbit (Light rays while orbiting · 0 extra VRAM, Recommended)', '빠른 회전 (회전 중 경량 광선 · 추가 VRAM 없음, 권장)')),
        (2, label('Hybrid 120fps (Fast Orbit + Async 3D Reprojection · Heavy scenes)', '하이브리드 120fps (빠른 회전 + 비동기 3D 재투영 · 초대형 씬용)')),
    )
    rtx_orbit = cmds.optionMenuGrp('reaPencilPreviewRtxOrbitBoostControl', label=label('Camera orbit boost', '카메라 회전 가속'))
    for _, item_label in orbit_items:
        cmds.menuItem(label=item_label)
    cur_orbit = toon_viewport.rtx_orbit_boost_mode()
    cur_orbit_idx = next((idx + 1 for idx, (m, _) in enumerate(orbit_items) if m == cur_orbit), 2)
    cmds.optionMenuGrp(rtx_orbit, e=True, select=cur_orbit_idx)
    def _on_rtx_orbit(*_):
        sel_idx = int(cmds.optionMenuGrp(rtx_orbit, q=True, select=True)) - 1
        mode = orbit_items[sel_idx][0] if 0 <= sel_idx < len(orbit_items) else 1
        toon_viewport.set_rtx_orbit_boost_mode(mode)
        cmds.refresh(force=True)
    cmds.optionMenuGrp(rtx_orbit, e=True, changeCommand=_on_rtx_orbit)
    cmds.text(
        label=label(
            'Fast Orbit cuts secondary GI/AO/SSS rays while dragging (zero extra VRAM, crisp full quality on stop). Hybrid 120fps adds async 3D reprojection on <45fps heavy scenes.',
            '빠른 회전은 회전 중에만 간접광·AO·SSS 광선을 경량화해 VRAM 추가 없이 가속하며 정지 시 즉시 원본 품질로 복원됩니다. 하이브리드 120fps는 초대형 씬에서 비동기 3D 재투영을 추가합니다.',
        ),
        align='left', wordWrap=True, height=34,
    )
    cmds.checkBox(
        'reaPencilPreviewRtxDynamicResControl',
        label=label('Dynamic resolution 50% while dragging/deforming when DLSS is Off',
                    'DLSS 끄기 상태에서 조작·디폼 중 동적 해상도 50% (정지 시 100% 복원)'),
        value=toon_viewport.rtx_dynamic_res_enabled(),
        changeCommand=lambda v: set_option(toon_viewport.RTX_DYNAMIC_RES_OPTION, v)
    )
    cmds.checkBox(
        'reaPencilPreviewRtxSmoothMeshControl',
        label=label('Reflect Smooth Mesh Preview (3 key) in RTX viewport',
                    '스무스 메시 프리뷰 (3번 키) 실시간 RTX 반영'),
        value=toon_viewport.rtx_smooth_mesh_enabled(),
        changeCommand=lambda v: set_option(toon_viewport.RTX_SMOOTH_MESH_OPTION, v)
    )
    cmds.checkBox(
        'reaPencilPreviewRtxSelHighlightControl',
        label=label('High-contrast selection wireframe highlight (for animation editing)',
                    '선택 오브젝트 고대비 와이어 하이라이트 (애니메이션 편집용)'),
        value=toon_viewport.rtx_selection_highlight_enabled(),
        changeCommand=lambda v: set_option(toon_viewport.RTX_SEL_HIGHLIGHT_OPTION, v)
    )
    cmds.checkBox('reaPencilPreviewRtxMayaBackground',
                  label=label('Show Maya background on transparent pixels', '투명 영역에 Maya 배경 표시'),
                  value=toon_viewport.rtx_maya_background(),
                  changeCommand=lambda v: set_option(toon_viewport.RTX_MAYA_BG_OPTION, v))
    rtx_spp=cmds.optionMenuGrp('reaPencilPreviewRtxSamplesControl',label=label('RTX target samples (progressive)','RTX 목표 수렴 샘플 수'))
    for s in toon_viewport.RTX_SAMPLE_TARGETS:cmds.menuItem(label=str(s))
    cmds.optionMenuGrp(rtx_spp,e=True,value=str(toon_viewport.rtx_target_samples()))
    def _on_rtx_spp(*_):
        toon_viewport.set_rtx_target_samples(int(cmds.optionMenuGrp(rtx_spp,q=True,value=True)))
        cmds.refresh(force=True)
    cmds.optionMenuGrp(rtx_spp,e=True,changeCommand=_on_rtx_spp)
    cmds.separator(height=4,style='in')
    cmds.checkBox('reaPencilPreviewAiToonShadowControl',label=label('Real-time cast shadows (aiToon / fallback rasterizer)','실시간 그림자 (aiToon / 래스터 모드)'),value=toon_viewport.shadows_enabled(),changeCommand=lambda v:set_option(toon_viewport.SHADOW_OPTION,v))
    shd_res=cmds.optionMenuGrp('reaPencilPreviewAiToonShadowResControl',label=label('Shadow map resolution (aiToon)','그림자 맵 해상도 (aiToon)'))
    for r in (1024,2048,4096):cmds.menuItem(label=str(r))
    cmds.optionMenuGrp(shd_res,e=True,value=str(toon_viewport.shadow_resolution()))
    def _on_shd_res(*_):
        toon_viewport.set_shadow_resolution(int(cmds.optionMenuGrp(shd_res,q=True,value=True)))
        cmds.refresh(force=True)
    cmds.optionMenuGrp(shd_res,e=True,changeCommand=_on_shd_res)
    cmds.text(label=label('Camera movement runs at 1 spp for responsiveness; stopping automatically refines to target samples.',
                          '카메라 이동 중에는 1 spp로 빠르게 반응하며, 멈추면 목표 샘플 수까지 자동으로 노이즈가 수렴됩니다.'),align='left',wordWrap=True,height=32)
    cmds.setParent('..')
    cmds.setParent('..')

    # --- Category 4: Real-Time Volumetric Fog (Arnold Auto Sync) ---
    vcfg = toon_viewport.rtx_vol_fog_settings()
    cmds.frameLayout(
        label=label('Volumetric Fog (Real-Time Light Shafts)','볼륨 포그 (실시간 라이트 빛줄기 · God-Ray)'),
        collapsable=True, collapse=False, marginWidth=8, marginHeight=8
    )
    cmds.columnLayout(adjustableColumn=True,rowSpacing=6)
    vf_items = (
        (0, label('Auto (Arnold aiAtmosphereVolume / aiFog)', '자동 (Arnold aiAtmosphereVolume · aiFog 연동)')),
        (2, label('Off (Disable Volumetric Fog)', '끄기 (볼륨 포그 비활성화)')),
    )
    vf_mode_ctl = cmds.optionMenuGrp('reaPencilPreviewVolFogModeControl', label=label('Volumetric fog mode', '볼륨 포그 모드'))
    for _, item_label in vf_items:
        cmds.menuItem(label=item_label)
    cur_vf_idx = 2 if vcfg['mode'] == 2 else 1
    cmds.optionMenuGrp(vf_mode_ctl, e=True, select=cur_vf_idx)

    def _apply_vf_ui(*_):
        sel_idx = int(cmds.optionMenuGrp(vf_mode_ctl, q=True, select=True)) - 1
        mode = vf_items[sel_idx][0] if 0 <= sel_idx < len(vf_items) else 0
        toon_viewport.set_rtx_vol_fog(mode=mode)
        cmds.refresh(force=True)

    cmds.optionMenuGrp(vf_mode_ctl, e=True, changeCommand=_apply_vf_ui)
    cmds.setParent('..')
    cmds.setParent('..')

    cmds.showWindow(WINDOW)
    return WINDOW


def filter_scene(scene):
    if intersections_enabled():return scene
    result=dict(scene)
    result['line_sets']={name:dict(style,intersections=False,self_intersections=False) for name,style in scene.get('line_sets',{}).items()}
    return result
