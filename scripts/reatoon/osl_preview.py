"""Translate MtoA aiOslShader ports into ReaPencil colors, maps and RTX programs.

Direct mode never schedules an Arnold worker or evaluates a UV grid.
Optional legacy baking runs in a separate mayapy process.
"""
import hashlib
import os
import re
import sys
from pathlib import Path
from functools import lru_cache

import numpy as np
from maya import cmds
from . import osl_expression, osl_bake, osl_source, osl_interactive
from . import toon_viewport as tv


# Hash the OSL embedded in the node, ignoring comments, CRLF and indentation.
_PAINT = '845a235a859854b8e8098b666474d04fe986a49c839c211501aacb55ad19d46a'
_LEAF = '7f8c7fd4025e3a8435995c25864e811a0f9bfd4716f8fb91276eef3dde0eb18f'
_WHITE = (1., 1., 1.)
_GRAY = (.5, .5, .5)
_baker = osl_bake.Baker(workers=max(1, (os.cpu_count() or 1) // 4))
_drafts = osl_interactive.Drafts(_baker.workers)
_drag_mesh = {}
_reported = set()
_watch = {}
_timer = None
_delivery = None
_QUALITY = 'reaPencilOslResolution'
_ENABLED = 'reaPencilOslBakeCompatibility'
_CONTEXT = re.compile(r'\b(?:P|I|N|Ng|Ps|dPdu|dPdv|dPdt|surfacearea|trace|getattribute|raytype|transform|transformu|backfacing|calculatenormal|displace|filterwidth|Dx|Dy|Dz|aastep)\b')


def enabled():
    """Explicit compatibility opt-in, independent of the old auto-bake default."""
    return bool(cmds.optionVar(exists=_ENABLED) and cmds.optionVar(q=_ENABLED))


def resolution():
    value = cmds.optionVar(q=_QUALITY) if cmds.optionVar(exists=_QUALITY) else 1024
    return value if value in (64, 128, 256, 512, 1024, 2048) else 1024


def configure(*, active=None, side=None):
    if active is not None:
        cmds.optionVar(intValue=(_ENABLED, int(active)))
    if side is not None:
        cmds.optionVar(intValue=(_QUALITY, int(side)))
    rebuild()


def clear():
    global _timer
    if _timer is not None:
        _timer.stop()
        _timer.deleteLater()
        _timer = None
    _watch.clear()
    _drag_mesh.clear()
    _drafts.clear()
    _baker.clear()
    _reported.clear()
    osl_source._gpu_file.cache_clear()


def _snapshot(paths, eye):
    return (tuple(eye or ()), tuple(tuple(path.inclusiveMatrix()) for path in paths))


def _settled():
    """Refresh baked P/N/I only after camera or transform edits have settled."""
    if not _watch or tv._library is None or cmds.play(q=True, state=True):
        return
    from . import osl_geometry
    if not tv._live_owner:
        from . import preview_renderers
        if not preview_renderers.any_override_active():
            return
    eye = osl_geometry._eye(getattr(tv._live_owner, 'camera', None))
    changed = set()
    for slot, (paths, previous, pending, uses_eye) in list(_watch.items()):
        if slot[2] not in tv._active_sgs:
            _watch.pop(slot)
            continue
        try:
            current = _snapshot(paths, eye if uses_eye else None)
        except (RuntimeError, TypeError):
            _watch.pop(slot)
            continue
        if current == previous:
            pending = None
        elif current != pending:
            pending = current
        else:
            previous, pending = current, None
            changed.add(slot)
        _watch[slot] = paths, previous, pending, uses_eye
    if changed:
        _finish(changed, None)


def _watch_mesh(slot, eye, uses_eye):
    global _timer
    from PySide6.QtCore import QTimer
    om = tv.om
    obj = om.MSelectionList().add(slot[2]).getDependNode(0)
    members = om.MFnSet(obj).getMembers(False)
    paths = [members.getComponent(i)[0] for i in range(members.length())]
    _watch[slot] = paths, _snapshot(paths, eye if uses_eye else None), None, uses_eye
    if _timer is None:
        _timer = QTimer()
        _timer.timeout.connect(_settled)
        _timer.start(450)


def _notice(node, message):
    item = node, message
    if item not in _reported and len(_reported) < 64:
        _reported.add(item)
        cmds.warning('ReaPencil OSL · %s — %s' % item)


def _finish(slots, error):
    """On Maya's main thread, invalidate consumers before asking for a redraw."""
    nodes = {slot[0] for slot in slots}
    if error:
        _notice(sorted(nodes)[0], 'Arnold UV preview failed. %s · ReaPencil → OSL → Arnold IPR' % error)
        # Revisit a failed bundle once so surviving ports can retry alone.
        # Baker records failed digests and won't repeat the same notification.
    affected = set()
    for node in nodes:
        tv._input_revisions[node] = tv._input_revisions.get(node, 0) + 1
        affected.update(tv._node_to_sgs.get(node, ()))
        if node in tv._light_tex_nodes:
            tv._sky_dirty = True
    affected.update(slot[2] for slot in slots if slot[2])
    tv._dirty_sgs.update(affected)
    tv._dirty_sgs_full.update(affected)
    for key in list(tv._sg_spec_cache):
        if key[0] in affected:
            tv._sg_spec_cache.pop(key)
    tv._async_look += 1
    if tv._library is not None:
        tv.mark_dirty()
        tv._schedule_vp_refresh()


def rebuild():
    """Re-evaluate on demand after a file, geometry or camera change."""
    clear()
    types = ['aiOslShader', *osl_source.external_types(refresh=True)]
    types = list(set(types).intersection(cmds.allNodeTypes() or ()))
    nodes = (cmds.ls(type=types) or []) if types else []
    if not nodes:
        cmds.warning('ReaPencil OSL · No Arnold OSL nodes in the scene.')
        return
    tv._all_sgs_dirty = True
    _finish({(node, None, None) for node in nodes}, None)


def _dispatcher():
    """A held Maya slider can postpone idle callbacks until mouse release."""
    global _delivery
    if cmds.about(batch=True):
        return None
    if _delivery is None:
        from PySide6 import QtCore

        class Delivery(QtCore.QObject):
            ready = QtCore.Signal(object)

            def __init__(self):
                super().__init__()
                self.ready.connect(self.deliver, QtCore.Qt.QueuedConnection)

            @QtCore.Slot(object)
            def deliver(self, message):
                fn, args = message
                fn(*args)

            def post(self, fn, *args):
                self.ready.emit((fn, args))

        _delivery = Delivery()  # Constructed on Maya's main thread.
    return _delivery.post


_UTILITIES = {
    'aiCurvature': ('curvature', ('output', 'radius', 'threshold', 'bias', 'multiply')),
    'aiAmbientOcclusion': ('ambient_occlusion', ('near_clip', 'far_clip', 'falloff',
                                                  'invert_normals', 'white', 'black')),
}


def _utility(node, nt):
    """Snapshot simple Arnold ray shaders. The worker sees only the SG mesh."""
    shader, fields = _UTILITIES[nt]
    values = {}
    for key in ('samples', 'spread', 'inclusive', 'self_only', *fields):
        if tv._attr_exists(node, key):
            value = cmds.getAttr(node + '.' + key)
            if key in ('white', 'black'):
                value = value[0]
            values[key] = value
    return {'utility': shader, 'params': values}


def _bindings(node, source, depth, programs, indices, stack):
    """Keep OSL→OSL edges native, including named outputs and closures."""
    if node in stack or len(stack) >= 32 or len(indices) >= 64:
        raise ValueError('Cyclic or oversized OSL material network')
    stack = stack | {node}
    params = {}
    for name, kind in source.inputs.items():
        attr = source.input_plug(name)
        if not tv._attr_exists(node, attr):
            continue
        src, plug = tv._source_node(node, attr)
        nt = tv._om_type(src) if src else None
        if nt in _UTILITIES and plug == 'outColor' and kind == 'color':
            params[name] = _utility(src, nt)
            continue
        if src and osl_source.is_osl_type(nt):
            upstream = osl_source.discover(src, plug)
            if upstream.channel is None and (upstream.code or upstream.path):
                if src not in indices:
                    bindings = _bindings(src, upstream, depth+1, programs, indices, stack)
                    indices[src] = len(programs)
                    programs.append((upstream, bindings))
                params[name] = {'program': indices[src], 'output': upstream.output}
                continue
        if kind == 'string':
            plug = node + '.' + attr
            value = cmds.getAttr(plug, asString=True) if cmds.getAttr(plug, type=True) == 'enum' else cmds.getAttr(plug)
        elif kind in ('float', 'int', 'color', 'vector'):
            value = _value(node, attr, depth)
            if isinstance(value, np.ndarray) and kind in ('float', 'int'):
                value = value[..., :1]
        else:
            continue
        if value is not None:
            params[name] = value
    return params


_MULTIPLY = {'aiMultiply': 'outColor', 'multiplyDivide': 'output'}


def _destinations(node, attr):
    if not tv._attr_exists(node, attr):
        return ()
    plugs = cmds.listConnections(node + '.' + attr, s=False, d=True, plugs=True) or ()
    return [p.split('.', 1) for p in plugs]


def _multiplier(node, attr):
    nt = tv._om_type(node)
    if nt not in _MULTIPLY or attr not in ('input1', 'input2'):
        return ()
    if nt == 'multiplyDivide' and tv._get_float(node, 'operation', 1.) != 1:
        return ()
    other = 'input2' if attr == 'input1' else 'input1'
    if cmds.listConnections(node + '.' + other, s=True, d=False):
        return ()  # A textured multiplier needs its own network evaluation.
    return tv._get_rgb(node, other, _WHITE)


def _normal_scale(node, attr):
    if attr == 'normalCamera':
        return _WHITE
    scale = _multiplier(node, attr)
    if scale:
        out = _MULTIPLY[tv._om_type(node)]
        if any(name == 'normalCamera' for _, name in _destinations(node, out)):
            return scale
    return ()


def _output_group(node, source, scale, side):
    """Canonical order makes all consumers of a shader share a worker job."""
    requested = (source.output, scale)
    if source.output_type not in ('color', 'vector', 'float', 'int'):
        return [requested]
    cache_key = ('osl-group', node, side)
    if tv._in_sync_eval:
        cached = tv._sync_eval_cache.get(cache_key)
        if cached and requested in cached[0]:
            return cached[0]
    ports = {requested}
    for name, kind in source.outputs.items():
        if kind not in ('color', 'vector', 'float', 'int'):
            continue
        for dst, attr in _destinations(node, source.output_plug(name)):
            tangent = _normal_scale(dst, attr) if kind in ('vector', 'color') else ()
            ports.add((name, tangent))
    # The beauty output is raw, and any tangent conversion runs as an AOV.
    # Keep the working set bounded at high resolutions and for large shaders.
    limit = min(8, (192 << 20) // (side * side * 12))
    ordered = sorted(ports, key=lambda pair: (bool(pair[1]), pair))
    start = ordered.index(requested) // limit * limit
    group = ordered[start:start + limit]
    if group[0][1]:
        group = [(source.output, ()), requested]
    if tv._in_sync_eval:
        tv._sync_eval_cache[cache_key] = (group, None)
    return group


def _geometry(sg, dragging):
    from . import osl_geometry
    camera = getattr(tv._live_owner, 'camera', None)
    if dragging and sg in _drag_mesh:
        return _drag_mesh[sg], osl_geometry._eye(camera)
    mesh, eye = osl_geometry.collect(sg, camera=camera)
    if dragging and len(_drag_mesh) < 16 and mesh and sum(a.nbytes for a in mesh.values()) <= 4 << 20:
        _drag_mesh[sg] = mesh
    return mesh, eye


def _request(job, slot, defer, dragging):
    """Show the newest small frame first, refine only the settled parameters."""
    if defer is None:
        return _baker.request(job, slot, defer, _finish)
    if job.digest in _baker.cache or job.digest in _baker.failed:
        _drafts.cancel(slot)
        return _baker.request(job, slot, defer, _finish)
    draft, ready = _drafts.request(job, slot, defer, _finish, dragging)
    if dragging or not ready:
        _baker.cancel(slot)
        return draft
    # A previous full bake is useful only if there is no newer draft.
    previous = _baker.request(job, slot, defer, _finish)
    return draft if draft is not None else previous


def _native(node, source, depth, scale=()):
    if not enabled() or not (source.code or source.path) or source.output_type == 'string':
        return None
    if source.output_type and source.output_type not in ('float', 'color', 'int', 'vector', 'closure'):
        return None
    side = resolution()
    group = _output_group(node, source, scale, side)
    sg = getattr(tv, '_compiling_sg', None)
    slot = (node, tuple(group), sg, tv._active_udim_tile)
    sync_key = ('osl-outputs', slot)
    if tv._in_sync_eval:
        cached = tv._sync_eval_cache.get(sync_key)
        if cached is not None:
            result = cached[1]
            if isinstance(result, osl_bake.OutputMaps):
                return result.rgb(source.output, scale)
            return result
    defer = _dispatcher()
    dragging = bool(defer and sg and sg in tv._drag_sgs)
    if not dragging:
        _drag_mesh.pop(sg, None)
    programs = []
    params = _bindings(node, source, depth, programs, {}, set())

    mesh = eye = None
    # A single material map can use the actual world-space hit position,
    # normals and view vector if the mesh has an unambiguous UV layout.
    sources = [source, *(src for src, _ in programs)]
    context = any(s.path or s.output_type == 'closure' or _CONTEXT.search(s.code) for s in sources)
    utility = any(isinstance(v, dict) and 'utility' in v
                  for bindings in [params, *(b for _, b in programs)] for v in bindings.values())
    if sg and (context or utility or any(s for _, s in group)):
        mesh, eye = _geometry(sg, dragging)
        if mesh is None:
            _notice(node, 'No unique mesh UV layout. Using a flat preview · ReaPencil → OSL → Arnold IPR')
    root = Path(cmds.workspace(q=True, rootDirectory=True))
    arnold = Path(cmds.pluginInfo('mtoa', q=True, path=True)).parent.parent
    maya = Path(os.environ.get('MAYA_LOCATION') or Path(sys.executable).parent.parent)
    exe = maya/'bin'/'mayapy.exe'
    frame = fps = None
    if any(s.path or 'getattribute' in s.code for s in sources):
        frame = cmds.currentTime(query=True)
        fps = tv.om.MTime(1, tv.om.MTime.kSeconds).asUnits(tv.om.MTime.uiUnit())
    if not mesh:
        if scale:
            return None
        group = [item for item in group if not item[1]]

    def prepare(ports):
        head = source._replace(output=ports[0][0])
        bundle = [dict(output=name, tangent=s) if s else dict(output=name)
                  for name, s in ports[1:]]
        return osl_bake.prepare(exe, arnold, root, head, params, side, side,
                                mesh, eye, programs, frame, fps, bundle)

    job = prepare(group)
    if mesh and defer and not dragging and not cmds.about(batch=True):
        uses_eye = any(s.path or s.output_type == 'closure' or
                       re.search(r'\b(I|raytype|trace|backfacing|transform|getattribute)\b', s.code)
                       for s in sources)
        try:
            _watch_mesh(slot, eye, uses_eye)
        except (ImportError, RuntimeError, TypeError, AttributeError):
            _watch.pop(slot, None)
    result = _request(job, slot, defer, dragging)
    if len(group) > 1 and job.digest in _baker.failed:
        separate = [(source.output, ())]
        if scale:
            separate.append((source.output, scale))
        if group != separate:
            solo = (node, tuple(separate), sg, tv._active_udim_tile)
            result = _baker.request(prepare(separate), solo, defer, _finish)
    elif tv._in_sync_eval and (result is None or isinstance(result, osl_bake.OutputMaps)):
        # All named ports share one Maya input traversal, mesh snapshot and
        # worker request for this material sync. PixelCache accounts for maps.
        tv._sync_eval_cache[sync_key] = (None, result)
    if isinstance(result, osl_bake.OutputMaps):
        return result.rgb(source.output, scale)
    return result


def _source(node, port, code=None):
    key = ('osl-signature', node)
    if tv._in_sync_eval:
        cached = tv._sync_eval_cache.get(key)
        if cached:
            return osl_source.select_output(node, cached[0], port)
    source = osl_source.discover(node, port, code=code)
    if tv._in_sync_eval:
        tv._sync_eval_cache[key] = (source, None)
    return source


def normal(node, plug):
    """Bake a signed OSL normal into the tangent frame used by the RTX shader."""
    try:
        nt = tv._om_type(node)
        scale = _WHITE
        if nt in _MULTIPLY and plug == _MULTIPLY[nt]:
            for attr in ('input1', 'input2'):
                src, output = tv._source_node(node, attr)
                if src and osl_source.is_osl_type(tv._om_type(src)):
                    scale = _multiplier(node, attr)
                    node, plug = src, output
                    break
        if not scale or not osl_source.is_osl_type(tv._om_type(node)):
            return None
        if not enabled():
            _notice(node, 'Unsupported OSL normal connection in direct mode · ' + str(plug))
            return None
        source = _source(node, plug)
        if source.channel is not None or source.output_type not in ('color', 'vector'):
            return None
        pixels = _native(node, source, 0, scale)
        if pixels is not None:
            rgba = np.ones((*pixels.shape[:2], 4), np.float32)
            rgba[..., :3] = pixels
            return rgba
    except (OSError, RuntimeError, ValueError, AttributeError, TypeError, ImportError) as exc:
        _notice(node, str(exc))
    return None


@lru_cache(maxsize=32)
def _fingerprint(text):
    text = re.sub(r'//[^\n]*|/\*.*?\*/', '', text, flags=re.S)
    return hashlib.sha256(re.sub(r'\s+', '', text).encode('utf8')).hexdigest()


def _code(node):
    if not tv._attr_exists(node, 'code'):
        return ''
    code = cmds.getAttr(node + '.code') or ''
    return code if len(code) <= 1024**2 else ''


def _value(node, name, depth):
    if not tv._attr_exists(node, name):
        return None
    upstream, plug = tv._source_node(node, name)
    source_type = (tv._om_type(upstream) or '') if upstream else ''
    if (upstream and source_type not in ('transform', 'network', 'joint', 'time', 'unitConversion')
            and not source_type.startswith('animCurve')):
        rgb, pixels, _ = tv._evaluate_color_source(upstream, depth + 1, plug)
        if not osl_source.is_osl_type(source_type) and (plug == 'outAlpha' or (plug or '').endswith(('R', 'G', 'B', 'X', 'Y', 'Z'))):
            const, mask = tv._extract_plug_scalar(pixels, rgb, upstream, plug, depth+1)
            if mask is None:
                return const
            pixels = np.repeat(mask[:, :, None], 3, axis=2)
        if pixels is None:
            # A named upstream float such as Signal is replicated into RGB.
            if cmds.getAttr(node + '.' + name, type=True) in ('float', 'double', 'long', 'short', 'bool', 'enum'):
                return rgb[0]
            return rgb
        h, w = pixels.shape[:2]
        if max(h, w) > 1024:
            scale = 1024 / max(h, w)
            pixels = tv._resize_2d(pixels, max(1,round(h*scale)), max(1,round(w*scale)))
        return pixels[..., :3]
    raw = cmds.getAttr(node + '.' + name)
    if isinstance(raw, (list, tuple)) and len(raw) == 1:
        raw = raw[0]
    return raw if isinstance(raw, (int, float, tuple, list)) else None


def sample(node, output, depth):
    """CPU preview, standard texture slots and fallback for unsupported code."""
    port = (output or 'outColor').rsplit('.', 1)[-1]
    text = _code(node) if tv._om_type(node) == 'aiOslShader' else ''
    key = _fingerprint(text)
    source = None
    if key not in (_PAINT, _LEAF):
        rgb = None
        try:
            source = _source(node, port, code=text)
            if enabled():
                rgb = osl_expression.evaluate(text, source.output, lambda name: _value(node, name, depth))
                if rgb is None:
                    rgb = _native(node, source, depth)
            else:
                from . import osl_gpu
                col = osl_gpu.uniform(node, source)
                if col is not None:
                    return col, None, ('osl-constant', key, port, col)
                _notice(node, 'OSL direct mode · using material input for ' + port + ' · Arnold IPR for full shading')
            if rgb is not None and source.channel is not None:
                rgb = np.repeat(rgb[..., source.channel:source.channel+1], 3, axis=2)
        except (OSError, RuntimeError, ValueError, AttributeError, TypeError, ImportError) as exc:
            _notice(node, str(exc))
        if rgb is not None:
            if rgb.shape[:2] == (1, 1) or np.all(rgb == rgb[0, 0]):
                col = tuple(map(float, rgb[0, 0]))
                return col, None, ('osl-constant', key, port, col)
            arr = np.ones((*rgb.shape[:2], 4), np.float32)
            arr[..., :3] = rgb
            identity = (node, port, getattr(tv, '_compiling_sg', None), tv._active_udim_tile)
            return _WHITE, arr, ('osl-uv', identity, key, arr.shape, hashlib.sha256(arr).digest())
        if source and source.output_type in ('float', 'int'):
            # Use the authored surface controls while a new shader is compiling.
            dests = _destinations(node, source.output_plug(source.output))
            if any(attr == 'mix' and tv._om_type(dst) == 'aiMixShader' for dst, attr in dests):
                return (0., 0., 0.), None, ('osl-pending-mix', key, port)
            for _, attr in dests:
                if attr in ('metalness', 'specularRoughness'):
                    field = 'Metalness' if attr == 'metalness' else 'Roughness'
                    for name in ('Input' + field, field, attr):
                        if source.inputs.get(name) == 'float':
                            value = tv._get_float(node, source.input_plug(name))
                            return (value,) * 3, None, ('osl-pending-input', key, port, value)
    # Temporary preview during a bake, or permanent fallback on failure.
    mask = any(token in port.lower() for token in ('alpha', 'opacity', 'mask', 'coverage'))
    names = ('Coverage', 'Opacity', 'Alpha', 'Mask') if mask else (
        'Pigment', 'BaseColor', 'Base_Color', 'Albedo', 'DiffuseColor', 'Color',
        'Tint', 'InputColor', 'Input', 'Kd', 'Cs')
    attrs = {a.lower(): a for a in (cmds.listAttr(node, userDefined=True) or [])}
    outputs = set(re.findall(r'\boutput\s+\w+\s+(\w+)', text))
    if source:
        outputs.update(source.output_plug(name) for name in source.outputs)
    for name in names:
        attr = attrs.get(name.lower())
        if not attr or attr == port or attr in outputs:
            continue
        upstream, plug = tv._source_node(node, attr)
        if upstream:
            # Only the recognized Paint/Leaf programs need their source
            # image here. Unsupported shaders must not indirectly request
            # a texture resize, procedural map or UV evaluation.
            if not enabled() and (key not in (_PAINT, _LEAF) or
                                  tv._om_type(upstream) not in ('file', 'aiImage')):
                continue
            return tv._evaluate_color_source(upstream, depth+1, plug)
        val = _value(node, attr, depth)
        if isinstance(val, (int, float)):
            val = (val,) * 3
        if isinstance(val, (tuple, list)) and len(val) == 3:
            col = tuple(map(float, val))
            return col, None, ('osl-input', attr, col)
    return (_WHITE if mask else _GRAY), None, ('osl-unsupported', key, port)


def _tex(node, attr):
    src, output = tv._source_node(node, attr)
    if src and tv._om_type(src) in ('file', 'aiImage'):
        return tv._resolve_source_color_and_tex(src, output)[1]
    return -1


def _emission(shader, paint):
    src, plug = tv._source_node(shader, 'emissionColor')
    if (src, plug) == (paint, 'Painted'):
        return _WHITE
    if (src and tv._om_type(src) == 'multiplyDivide' and plug == 'output'
            and tv._get_float(src, 'operation', 1) == 1
            and tv._source_node(src, 'input1') == (paint, 'Painted')
            and not tv._source_node(src, 'input2')[0]):
        return tv._get_rgb(src, 'input2', _WHITE)
    return None


def paint_layer(shader, paint, output):
    """One material instruction evaluates paint once for both color lobes."""
    if output != 'Painted' or _fingerprint(_code(paint)) != _PAINT:
        return None
    flags = sum(1 << i for i, k in enumerate(('Ring', 'Round', 'Road', 'FresnelLens'))
                if tv._get_float(paint, k) == 1)
    scale, blend, grain_id, grain = _WHITE, 0., -1, _GRAY
    tooth, _ = tv._source_node(paint, 'Tooth')
    if tooth and tv._om_type(tooth) == 'aiTriplanar':
        grain_id = _tex(tooth, 'input')
        scale = tv._get_rgb(tooth, 'scale', _WHITE)
        blend = tv._get_float(tooth, 'blend')
    elif not tooth:
        grain = tv._get_rgb(paint, 'Tooth', _GRAY)
    ao, _ = tv._source_node(paint, 'Contact')
    contact, far, falloff, spread = _WHITE, 0., 0., 1.
    if ao and tv._om_type(ao) == 'aiAmbientOcclusion':
        contact = tv._get_rgb(ao, 'black')
        far = tv._get_float(ao, 'farClip')
        falloff = tv._get_float(ao, 'falloff')
        spread = tv._get_float(ao, 'spread', 1.)
    elif not ao:
        contact = tv._get_rgb(paint, 'Contact', _WHITE)
    # Layout in shaders/osl_paint.hlsli, rpOSLPaint.
    params = (tv._get_float(paint, 'SurfaceID'), flags,
              tv._get_float(paint, 'TextureStrength', 1.), tv._get_float(paint, 'Aerial', 1.),
              tv._get_float(paint, 'FoliageLevel', 1.), tv._get_float(paint, 'GlassLight', 1.), far, falloff,
              *scale, blend, *grain, spread)
    tint = _emission(shader, paint)
    layer = (params, contact, 1., _tex(paint, 'Enamel') if flags & 1 else -1,
             grain_id, -1, (28 << 24) | int(tint is not None), 0.)
    return layer, tint


def coverage_layer(shader, attr):
    """Use the actual file alpha on primary, secondary and shadow rays."""
    node, plug = tv._source_node(shader, attr)
    gaps = 0.
    if node and tv._om_type(node) == 'aiOslShader' and plug == 'Mask' and _fingerprint(_code(node)) == _LEAF:
        gaps = tv._get_float(node, 'AirGaps', 1.)
        node, plug = tv._source_node(node, 'Coverage')
    if not node or tv._om_type(node) != 'aiRange' or plug != 'outColor':
        return None
    links = {tv._source_node(node, 'input'+ch) for ch in 'RGB'}
    if len(links) != 1:
        return None
    file, port = links.pop()
    if not file or port != 'outAlpha' or tv._om_type(file) != 'file':
        return None
    if (tv._get_bool(file, 'alphaIsLuminance') or tv._get_float(file, 'alphaGain', 1.) != 1.
            or tv._get_float(file, 'alphaOffset') != 0. or tv._source_node(file, 'alphaGain')[0]):
        return None  # Non-default alpha controls use the regular UV mask evaluator.
    tex = tv._resolve_source_color_and_tex(file, 'outColor')[1]
    if tex < 0:
        return None
    params = tuple(tv._get_float(node, key) for key in ('inputMin','inputMax','outputMin','outputMax'))
    if params[1] <= params[0]:
        return None
    return (params + (0.,)*12, _WHITE, gaps, tex, -1, -1, 29 << 24, float(tv._get_bool(node,'smoothstep')))
