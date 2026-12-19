"""Maya-native animation for the post studio. No Maya imports at package load."""
from contextlib import contextmanager

_node = None
_fields = {}
_watch = None
_pending = False
_writing = False


@contextmanager
def undo(label):
    import maya.cmds as c
    c.undoInfo(openChunk=True, chunkName=label)
    try:
        yield
    finally:
        c.undoInfo(closeChunk=True)


def names(key):
    from .post_process import DEFAULT_SETTINGS
    base = 'rp' + ''.join(word.capitalize() for word in key.split('_'))
    val = DEFAULT_SETTINGS.get(key)
    is_rgb = isinstance(val, list) and len(val) == 3 and all(isinstance(x, (int, float)) for x in val)
    return [base + s for s in ('RGB' if is_rgb else [''])]


def detach():
    global _watch, _node, _fields
    if _watch is not None:
        from maya.api import OpenMaya as om
        try:
            om.MMessage.removeCallback(_watch)
        except RuntimeError:
            pass
    _watch, _node, _fields = None, None, {}


def bind(node):
    from .post_process import DEFAULT_SETTINGS
    detach()
    if not node:
        return
    import maya.cmds as c
    from maya.api import OpenMaya as om
    global _node, _fields, _watch
    _node = node
    attrs = set(c.listAttr(node, userDefined=True) or [])
    for key in DEFAULT_SETTINGS:
        if key not in ('version', 'outline_targets', 'outline_sets', 'outline_active_set') and attrs.issuperset(names(key)):
            _fields[key] = [node+'.'+a for a in names(key)]
    sel = om.MSelectionList()
    sel.add(node)
    _watch = om.MNodeMessage.addNodeDirtyPlugCallback(sel.getDependNode(0), _dirty)


def _dirty(obj, plug, *_):
    global _pending
    if _pending or _writing or not _fields:
        return
    from maya import utils
    _pending = True
    utils.executeDeferred(_deferred)


def _deferred():
    global _pending
    _pending = False
    import maya.cmds as c
    if not c.play(q=True, state=True):
        evaluate()


def _on_time(*_):
    if _fields:
        import maya.cmds as c
        # timeChanged precedes normal-context DG evaluation during playback.
        evaluate(time=c.currentTime(q=True))


def evaluate(time=None):
    """Update the packed GPU constants during playback even with the panel closed."""
    if not _fields or _writing:
        return
    from . import post_process as pp
    import maya.cmds as c
    cfg = pp.get_settings()
    try:
        for key, plugs in _fields.items():
            values = [c.getAttr(p) if time is None else c.getAttr(p, time=time) for p in plugs]
            val = values if len(values) > 1 else values[0]
            cfg[key] = val
            if key.startswith('outline_') and key != 'outline_enabled':
                sets = cfg.get('outline_sets')
                idx = int(cfg.get('outline_active_set', 0) or 0)
                if isinstance(sets, list) and 0 <= idx < len(sets):
                    set_key = key[len('outline_'):]
                    sets[idx][set_key] = list(val) if isinstance(val, list) else val
    except (RuntimeError, ValueError):
        detach()
        return
    cfg = pp.normalize_settings(cfg)
    if cfg != pp.get_settings():
        pp.push_to_gpu(cfg)
        if time is None and not c.play(q=True, state=True):
            pp._refresh_viewport()


def plugs(key, create=False):
    if key in _fields or not create:
        return _fields.get(key, [])
    from . import post_process as pp
    import maya.cmds as c
    node = pp.find_scene_node() or pp.save_to_scene()
    val = pp.get_settings()[key]
    for attr, v in zip(names(key), val if isinstance(val, list) else [val]):
        if not c.attributeQuery(attr, node=node, exists=True):
            kind = 'bool' if isinstance(v, bool) else 'long' if isinstance(v, int) else 'double'
            c.addAttr(node, longName=attr, attributeType=kind, defaultValue=v, keyable=True)
    bind(node)
    return _fields[key]


def write(plug, value, commit=True):
    import maya.cmds as c
    if not c.getAttr(plug, settable=True):
        raise ValueError('Locked or driven channel: ' + plug)
    c.setAttr(plug, value)
    if commit and c.autoKeyframe(q=True, state=True) and c.keyframe(plug, q=True, keyframeCount=True):
        key_channels([plug])


def store_values(cfg, keys=None):
    global _writing
    _writing = True
    try:
        import maya.cmds as c
        for k, paths in _fields.items():
            if keys is not None and k not in keys:
                continue
            v = cfg[k]
            for path, x in zip(paths, v if isinstance(v, list) else [v]):
                if c.getAttr(path) != x:
                    write(path, x)
    finally:
        _writing = False


def key_channels(paths, remove=False):
    import maya.cmds as c
    now = c.currentTime(q=True)
    for p in paths:
        if not c.getAttr(p, settable=True):
            raise ValueError('Locked or driven channel: ' + p)
    for p in paths:
        if remove:
            c.cutKey(p, time=(now, now), clear=True)
        else:
            opts = {'outTangentType':'step'} if c.getAttr(p, type=True) in ('bool','long','short','enum') else {}
            c.setKeyframe(p, time=now, value=c.getAttr(p), insertBlend=False, **opts)


def focus_driver(plug):
    import maya.cmds as c
    src = c.connectionInfo(plug, sourceFromDestination=True)
    node = src.split('.')[0]
    if node and c.objExists(node+'.rpFocusNodes'):
        return node
    return None


def follow(plug, target=None):
    """Project the selected transform origin onto the camera axis. Keep any old curve connected."""
    import maya.cmds as c
    cam = plug.split('.')[0]
    driver = focus_driver(plug)
    if c.getAttr(plug, lock=True):
        raise ValueError('Locked camera channel: '+plug)
    if target:
        if c.nodeType(target) != 'transform' and not c.objectType(target, isAType='transform'):
            target = (c.listRelatives(target, parent=True, fullPath=True) or [None])[0]
        parent = c.listRelatives(cam, parent=True, fullPath=True)[0]
        if not target or target == parent or not c.objExists(target+'.worldMatrix'):
            raise ValueError('Select a different transform')
    with undo('Rea Focus Target'):
        if driver:
            original = c.connectionInfo(driver+'.input[0]', sourceFromDestination=True)
            value = c.getAttr(driver+'.input[0]')
            helpers = c.listConnections(driver+'.rpFocusNodes', s=True, d=False) or []
            if original:
                c.connectAttr(original, plug, force=True)
            c.delete([driver]+helpers)
            if not original:
                c.setAttr(plug, value)
        if not target:
            return
        original = c.connectionInfo(plug, sourceFromDestination=True)
        driver = c.createNode('blendTwoAttr', name='reaFocusLink#', skipSelect=True)
        c.addAttr(driver, ln='rpFocusNodes', at='message', multi=True)
        def helper(kind, i):
            node = c.createNode(kind, name='reaFocus'+kind+'#', skipSelect=True)
            c.connectAttr(node+'.message', driver+'.rpFocusNodes[%d]' % i)
            return node
        mat = helper('multMatrix', 0)
        xyz = helper('decomposeMatrix', 1)
        sign = helper('multDoubleLinear', 2)
        limit = helper('clamp', 3)
        from maya.api import OpenMaya as om
        paths = om.MSelectionList()
        paths.add(target)
        paths.add(parent)
        world = target+'.worldMatrix[%d]' % paths.getDagPath(0).instanceNumber()
        inverse = parent+'.worldInverseMatrix[%d]' % paths.getDagPath(1).instanceNumber()
        c.connectAttr(world, mat+'.matrixIn[0]')
        c.connectAttr(inverse, mat+'.matrixIn[1]')
        c.connectAttr(mat+'.matrixSum', xyz+'.inputMatrix')
        c.connectAttr(xyz+'.outputTranslateZ', sign+'.input1')
        c.setAttr(sign+'.input2', -1)
        c.connectAttr(sign+'.output', limit+'.inputR')
        c.setAttr(limit+'.minR', .05)
        c.setAttr(limit+'.maxR', 1.e10)
        c.connectAttr(limit+'.outputR', driver+'.input[1]')
        if original:
            c.connectAttr(original, driver+'.input[0]')
        else:
            c.setAttr(driver+'.input[0]', c.getAttr(plug))
        c.setAttr(driver+'.attributesBlender', 1)
        c.connectAttr(driver+'.output', plug, force=True)


_events = []


def _reload(*_):
    from . import post_process as pp
    pp.sync_from_scene(refresh_window=False)


def install():
    if _events:
        return
    from maya.api import OpenMaya as om
    _events.append(om.MEventMessage.addEventCallback('timeChanged', _on_time))
    for event in ('Undo', 'Redo'):
        _events.append(om.MEventMessage.addEventCallback(event, _reload))
    for event in (om.MSceneMessage.kAfterOpen, om.MSceneMessage.kAfterNew):
        _events.append(om.MSceneMessage.addCallback(event, _reload))


def uninstall():
    from maya.api import OpenMaya as om
    detach()
    while _events:
        om.MMessage.removeCallback(_events.pop())

