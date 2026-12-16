"""Explicit full-scene OSL preview in MtoA's Arnold RenderView.

IPR uses the live Maya graph, geometry and ray context. Never launch it from
material extraction, scene-open callbacks or texture evaluation.
"""

from .i18n import language


def _text(en, ko):
    return en if language() == 'en' else ko


def _camera_shape(cmds, camera):
    if camera is None:
        from maya.api import OpenMayaUI
        from .view_scope import active_model_panel

        panel = active_model_panel()
        if panel:
            view = OpenMayaUI.M3dView.getM3dViewFromModelPanel(panel)
            return view.getCamera().fullPathName()
    else:
        paths = cmds.ls(camera, long=True) or []
        if len(paths) == 1:
            if cmds.nodeType(paths[0]) == 'camera':
                return paths[0]
            shapes = cmds.listRelatives(paths[0], shapes=True, type='camera',
                                        noIntermediate=True, fullPath=True) or []
            if len(shapes) == 1:
                return shapes[0]
    raise RuntimeError(_text('Activate a camera viewport and try again.',
                             '카메라 뷰포트를 활성화한 뒤 다시 실행하세요.'))


def _start(cmds, camera):
    if cmds.about(batch=True):
        raise RuntimeError(_text('Arnold RenderView requires interactive Maya.',
                                 'Arnold RenderView는 Maya의 대화형 화면에서 실행하세요.'))
    # Read the active camera before opening any windows that could take focus.
    shape = _camera_shape(cmds, camera)
    width = int(cmds.getAttr('defaultResolution.width'))
    height = int(cmds.getAttr('defaultResolution.height'))
    if not cmds.pluginInfo('mtoa', query=True, loaded=True):
        cmds.loadPlugin('mtoa', quiet=True)
    # The generic Maya IPR entry point changes render globals and may close
    # Maya Render View. Call MtoA directly, with no edits to the scene graph.
    arv = cmds.arnoldRenderView
    arv(mode='open', camera=shape, width=width, height=height)
    arv(option=('Scene Updates', '1'))
    arv(option=('Run IPR', '1'))
    if str(arv(getoption='Run IPR')) != '1':
        raise RuntimeError(_text('IPR did not start. Check the Arnold RenderView log and render settings.',
                                 'IPR이 시작되지 않았습니다. Arnold RenderView 로그와 렌더 설정을 확인하세요.'))


def preview(*_args, camera=None):
    """Start Arnold IPR explicitly. True means IPR enabled, not render success."""
    from maya import cmds

    try:
        _start(cmds, camera)
    except (AttributeError, ImportError, RuntimeError, TypeError, ValueError) as exc:
        cmds.warning('ReaPencil · Arnold IPR — ' + str(exc))
        return False
    return True
