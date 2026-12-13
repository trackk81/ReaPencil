"""Panel-local Maya Renderer menu entries for precise and fast previews."""
from maya import cmds,utils,mel
from maya.api import OpenMayaRender as render
NAME='reaPencilPreview'
_override=None
_pending=False

class AlphaSurface(render.MSceneRender):
    def renderFilterOverride(self):return self.kRenderShadedItems

class AlphaOverlay(render.MSceneRender):
    def preRender(self):
        from . import viewport_alpha_gpu
        if viewport_alpha_gpu._library is not None:viewport_alpha_gpu._library.rt_alpha_phase(0)
    def renderFilterOverride(self):return self.kRenderNonShadedItems
    def clearOperation(self):
        clear=super().clearOperation()
        clear.setMask(render.MClearOperation.kClearNone)
        return clear

class AlphaDepth(AlphaOverlay):
    def objectSetOverride(self):
        from maya.api import OpenMaya as om
        from . import viewport
        selected=om.MSelectionList()
        for node in viewport.helper_nodes():selected.add(node)
        return selected
    def preRender(self):
        from . import viewport_alpha_gpu
        if viewport_alpha_gpu._library is not None:viewport_alpha_gpu._library.rt_alpha_phase(1)
    def postRender(self):
        from . import viewport_alpha_gpu
        if viewport_alpha_gpu._library is not None:viewport_alpha_gpu._library.rt_alpha_phase(0)

class Preview(render.MRenderOverride):
    def __init__(self):
        super().__init__(NAME)
        self.operations=[render.MSceneRender('ReaPencil_scene'),render.MHUDRender(),render.MPresentTarget('ReaPencil_present')]
        self.standard=list(self.operations)
        self.alpha=[AlphaSurface('ReaPencil_alpha_surface'),AlphaDepth('ReaPencil_alpha_depth'),AlphaOverlay('ReaPencil_alpha_overlay')]+self.standard[1:]
        self.index=0
    def uiName(self):return 'ReaPencil Preview'
    def supportedDrawAPIs(self):return render.MRenderer.kOpenGL|render.MRenderer.kOpenGLCoreProfile|render.MRenderer.kDirectX11
    def startOperationIterator(self):self.index=0;return True
    def renderOperation(self):return self.operations[self.index] if self.index<len(self.operations) else None
    def nextRenderOperation(self):self.index+=1;return self.index<len(self.operations)
    def setup(self,destination):
        global _pending
        from . import fast_targets,viewport
        if fast_targets._watching:fast_targets._watching=False;viewport._scene_changed()
        live=viewport._gpu_scene
        # Transparent surfaces otherwise cover the inner half of their contour.
        # Keep the established single scene pass for non-alpha previews and non-OpenGLCore APIs.
        use_alpha=(render.MRenderer.drawAPI()==render.MRenderer.kOpenGLCoreProfile and live is not None
                   and any(m.get('_gpu_alpha',{}).get('groups') for m in live.scene['meshes']))
        self.operations=self.alpha if use_alpha else self.standard
        clear=self.operations[0].clearOperation()
        use_grad=bool(cmds.displayPref(q=True,displayGradient=True))
        bg1=cmds.displayRGBColor('backgroundTop' if use_grad else 'background',q=True)
        bg2=cmds.displayRGBColor('backgroundBottom',q=True)
        if bg1:
            clear.setClearColor(list(bg1)+[1.])
            if bg2:clear.setClearColor2(list(bg2)+[1.])
            clear.setClearGradient(use_grad)
            clear.setOverridesColors(True)
        from . import viewport
        if not _pending and not viewport.helper_ready():
            _pending=True
            def create():
                global _pending
                try:
                    # A deferred request can outlive a switch to Fast/VP2.
                    if _override is not None and allowed(destination):viewport.enable(_from_renderer=True)
                finally:_pending=False
            utils.executeDeferred(create)

def register():
    global _override
    if _override is not None:return
    from pathlib import Path
    from maya.api import OpenMaya as om
    from . import fast_viewport,toon_viewport
    try:
        fast_viewport.register()
    except Exception as exc:
        om.MGlobal.displayWarning('ReaPencil Fast Preview unavailable: %s' % exc)
    scripts_dir=Path(__file__).resolve().parents[1]
    for mel_name in ('reaPencilPreviewOptionBox.mel','reaPencilFastPreviewOptionBox.mel'):
        mel_file=scripts_dir/mel_name
        try:
            target=mel_file.as_posix() if mel_file.is_file() else mel_name
            mel.eval('source "%s";' % target)
        except Exception as exc:
            om.MGlobal.displayWarning('ReaPencil MEL source warning (%s): %s' % (mel_name,exc))
    try:
        if toon_viewport.register():
            _override='native'
            return
        _override=Preview();render.MRenderer.registerOverride(_override)
    except Exception as exc:
        _override=None
        om.MGlobal.displayWarning('ReaPencil Preview override unavailable: %s' % exc)

_release_pending=False

def is_suspended(panel):
    if not panel:
        return False
    try:
        from . import toon_viewport
        return bool(toon_viewport.is_panel_suspended(panel))
    except Exception:
        return False

def allowed(panel):
    if _override is None:return True
    return bool(cmds.modelPanel(panel,exists=True) and cmds.modelEditor(panel,q=True,rendererOverrideName=True)==NAME)

_last_active_panel = None

def any_override_active():
    """Return True when at least one ReaPencil Preview panel has Use All Lights ON (RTX/aiToon active)."""
    global _last_active_panel
    if _override is None:return True
    # Revalidate the last panel every time. A switch, suspension or closed
    # window falls through to the complete search, including other panels.
    def active(panel):
        try:
            return cmds.modelEditor(panel,q=True,rendererOverrideName=True)==NAME and not is_suspended(panel)
        except RuntimeError:
            return False
    if _last_active_panel and active(_last_active_panel):
        return True
    for panel in cmds.getPanel(type='modelPanel') or []:
        if panel != _last_active_panel and active(panel):
            _last_active_panel = panel
            return True
    _last_active_panel = None
    return False

def any_active():
    """Return True when any panel is using ReaPencil Preview (including Use-All-Lights-OFF VP2+Lines mode)."""
    if _override is None:return True
    for panel in cmds.getPanel(type='modelPanel') or []:
        try:
            if cmds.modelEditor(panel,q=True,rendererOverrideName=True)==NAME:
                return True
        except RuntimeError:
            continue
    return False

def release_all_gpu():
    global _release_pending
    _release_pending=False
    if any_active():
        return
    from . import viewport, toon_viewport, retained_viewport
    toon_viewport.release_idle_gpu()
    viewport._release_gpu_scene()
    retained_viewport._key=None
    retained_viewport._deferred_entries=[]
    retained_viewport._fixed_pass_ranges=[]

def schedule_release_gpu():
    global _release_pending
    if _release_pending or cmds.about(batch=True):
        return
    _release_pending=True
    utils.executeDeferred(release_all_gpu)

def select_precise():
    if _override is None:return
    for panel in cmds.getPanel(type='modelPanel') or []:
        cmds.modelEditor(panel,e=True,rendererOverrideName=NAME,displayLights='all')

def unregister():
    global _override
    from . import toon_viewport
    for panel in cmds.getPanel(type='modelPanel') or []:
        if cmds.modelEditor(panel,q=True,rendererOverrideName=True) in (NAME,'reaPencilFastPreview'):
            cmds.modelEditor(panel,e=True,rendererOverrideName='')
    if _override=='native':
        toon_viewport.unregister()
        _override=None
    elif _override is not None:
        render.MRenderer.deregisterOverride(_override);_override=None
