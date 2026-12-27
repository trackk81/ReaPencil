"""Panel-local handoff for shaders that need the real Arnold scene.

Never start a second IPR or switch an unrelated model panel. No changes to
render globals, node assignments, visibility, camera or project are made.
"""
from __future__ import annotations

from maya import cmds
from PySide6 import QtCore
from . import osl_sources, osl_runtime, osl_vm

OPTION = 'reaPencilPreviewOslAutoArnold'
ARNOLD = 'arnoldViewOverride'
_owner = None
_timer = None
_pending = {}
_held = set()


def enabled():
    return not cmds.optionVar(exists=OPTION) or bool(cmds.optionVar(q=OPTION))


def set_enabled(value):
    cmds.optionVar(intValue=(OPTION, int(bool(value))))
    _held.clear()
    if not value:
        restore()
    else:
        from . import toon_viewport as tv
        tv._invalidate_osl_nodes(osl_sources.status())


def stop_for_preview(*_):
    """Stop only our own handoff. Hold the panel until reload or opt-in."""
    if _owner:
        _held.add(_owner['panel'])
        restore()


def reload_sources():
    _held.clear()
    if _owner:
        _owner['initial_sync'] = True


def status():
    return _owner and _owner['panel']


def _ipr(command):
    try:
        return str(command(get='Run IPR')) == '1'
    except RuntimeError:
        return False


def _message(text):
    import html
    print('[ReaPencil OSL]', text)
    try:
        cmds.inViewMessage(amg=html.escape(text), pos='topCenter', fade=True, fadeStayTime=3800)
    except RuntimeError:
        pass


def _panel_valid(panel, renderer):
    try:
        return (cmds.modelPanel(panel, exists=True) and
                cmds.modelEditor(panel, q=True, rendererOverrideName=True) == renderer)
    except RuntimeError:
        return False


def _panel_control(panel):
    # Maya can retain a modelPanel object after the window that hosted it
    # closes. The full UI path distinguishes that orphan from a live view.
    try:
        name = cmds.modelPanel(panel, q=True, control=True)
        if name and name != 'NONE':
            return cmds.control(name, q=True, fullPathName=True) or name
    except RuntimeError:
        pass
    return ''


def _another_ipr(panel):
    return (_ipr(cmds.arnoldRenderView) or
            any(p != panel and _panel_valid(p, ARNOLD) for p in cmds.getPanel(type='modelPanel') or []))


def _active_panel():
    from . import preview_renderers
    panels = [p for p in cmds.getPanel(type='modelPanel') or []
              if _panel_valid(p, preview_renderers.NAME) and not preview_renderers.is_suspended(p)]
    focused = cmds.getPanel(withFocus=True)
    if focused in panels:
        return focused
    return panels[0] if len(panels) == 1 else None


def external_changed(nodes):
    if _owner:
        _owner['changed'].update(set(nodes).intersection(_owner['sources']))


def _connections(node):
    try:
        if cmds.objExists(node):
            return tuple(sorted(cmds.listConnections(node, source=False, destination=True,
                                                     plugs=True) or ()))
    except RuntimeError:
        pass
    return ()


def _source(node):
    try:
        if cmds.objExists(node + '.code'):
            return cmds.getAttr(node + '.code') or ''
    except RuntimeError:
        pass
    return None


def request(shader, reason):
    from . import toon_viewport as tv
    if (cmds.about(batch=True) or not enabled() or tv._live_owner is not None
            or _owner or not tv.rtx_enabled() or not cmds.pluginInfo('mtoa', q=True, loaded=True)):
        return
    if not _pending:
        QtCore.QTimer.singleShot(200, _start)
    _pending[shader] = reason


def cancel(shader):
    _pending.pop(shader, None)


def _start():
    global _owner, _timer
    from . import toon_viewport as tv
    if not _pending:
        return
    failures = dict(_pending)
    _pending.clear()
    if tv._library is None or tv._live_owner is not None or not enabled() or _owner:
        return
    panel = _active_panel()
    if not panel or panel in _held:
        return
    # A previously visible node could be disconnected while the debounce was pending.
    active = tv._active_sgs
    shaders = [s for s in failures if active.intersection(tv._node_to_sgs.get(s, ()))]
    if not shaders:
        return
    if (any(_panel_valid(p, ARNOLD) for p in cmds.getPanel(type='modelPanel') or [])
            or _ipr(cmds.arnoldRenderView) or _ipr(cmds.arnoldViewport)):
        _message('OSL · Existing Arnold session left unchanged')
        return
    if cmds.getAttr('defaultRenderGlobals.currentRenderer') != 'arnold':
        _message('OSL · Select Arnold as render engine for scene-dependent shaders')
        return
    failing_sgs = set().union(*(active.intersection(tv._node_to_sgs.get(s, ())) for s in shaders))
    nodes = {n: _source(n) for n in cmds.ls(type='aiOslShader') or []
             if failing_sgs.intersection(tv._node_to_sgs.get(n, ()))}
    if not nodes:
        return
    required = {n for n, (route, _) in osl_sources.status().items() if route in ('Arnold scene', 'GPU approximation') and n in nodes}
    _owner = dict(panel=panel, sources=nodes, requires=required, started=False, initial_sync=True,
                  control=_panel_control(panel), visible=panel in (cmds.getPanel(visiblePanels=True) or []),
                  changed=set(), links={n: _connections(n) for n in nodes})
    try:
        cmds.modelEditor(panel, e=True, rendererOverrideName=ARNOLD)
        if not _panel_valid(panel, ARNOLD):
            raise RuntimeError('Arnold viewport unavailable')
        if not _ipr(cmds.arnoldViewport):
            cmds.arnoldViewport(opt=('Run IPR', '1'))
        _owner['started'] = True
        if _timer is None:
            _timer = QtCore.QTimer()
            _timer.setInterval(500)
            _timer.timeout.connect(_observe)
        _timer.start()
        _message('ReaPencil OSL → Arnold IPR · ' + failures[shaders[0]][:100] + ' · Preview Settings > OSL')
    except Exception as exc:
        _held.add(panel)
        restore()
        cmds.warning(f'ReaPencil OSL · Arnold IPR unavailable · {exc}')


def _requires_scene(node):
    """Probe only the changed source, without starting a second renderer."""
    from . import osl_scene_extract as scene
    try:
        data = osl_sources._read(node, scene, (), False)
        prog = osl_vm.compile_oso_to_vm(data[0], data[1])
        if prog.warnings or osl_sources._arnold_noise(prog, node, scene):
            osl_sources._request(node, data, scene, (), False)
        return False
    except (osl_runtime.SceneRequired, RuntimeError, ValueError, KeyError, OSError):
        return True


def _forget():
    global _owner
    _owner = None
    if _timer is not None:
        _timer.stop()


def _observe():
    if not _owner:
        return
    panel = _owner['panel']
    if _another_ipr(panel):
        _held.add(panel)
        _forget()
        return
    if ((_owner['control'] and _panel_control(panel) != _owner['control'])
            or (_owner['visible'] and panel not in (cmds.getPanel(visiblePanels=True) or []))):
        if _panel_valid(panel, ARNOLD):
            restore(target='')
        else:
            _forget()
        return
    if not _panel_valid(panel, ARNOLD) or not _ipr(cmds.arnoldViewport):
        # An explicit renderer change or IPR stop always wins.
        _held.add(panel)
        _forget()
        return
    changes = _owner['changed']
    _owner['changed'] = set()
    for node, old in list(_owner['sources'].items()):
        text = _source(node)
        if _connections(node) != _owner['links'][node]:
            # On disconnect or reassignment, run the new graph through discovery.
            restore()
            return
        if text != old:
            changes.add(node)
            _owner['sources'][node] = text
    # MtoA creates the viewport asynchronously. A material edit on the very
    # frame of the handoff leaves the initial universe empty on Maya 2025.
    # Issue one full sync only after the new panel owns a running IPR.
    if not changes and not _owner['initial_sync']:
        return
    _owner['initial_sync'] = False
    required = _owner['requires']
    if changes and not required:
        # A graph limit (e.g. cross-stage register capacity) can require
        # the scene even when each individual source compiles on the GPU.
        restore()
        return
    if required:
        for node in changes:
            if _owner['sources'][node] is not None and _requires_scene(node):
                required.add(node)
            else:
                required.discard(node)
        if not required:
            restore()
            _message('OSL · ReaPencil RTX')
            return
    try:
        cmds.arnoldViewport(opt=('Update Full Scene', '1'))
    except RuntimeError as exc:
        cmds.warning(f'ReaPencil OSL · Arnold refresh failed · {exc}')


def restore(target=None):
    _pending.clear()
    if not _owner:
        return
    if target is None:
        from . import preview_renderers
        target = preview_renderers.NAME
    panel = _owner['panel']
    started = _owner['started']
    _forget()
    if not _panel_valid(panel, ARNOLD) or _another_ipr(panel):
        return
    try:
        if started and _ipr(cmds.arnoldViewport):
            cmds.arnoldViewport(opt=('Run IPR', '0'))
    finally:
        if _panel_valid(panel, ARNOLD):
            cmds.modelEditor(panel, e=True, rendererOverrideName=target)
            if target:
                from . import toon_viewport as tv
                tv.mark_dirty()
                tv._schedule_vp_refresh(25)


def cleanup():
    _held.clear()
    restore(target='')
