"""Maya brush bindings. Freeze node parameters and source images, not a UV tile.

_sample is retained only for the explicitly enabled compatibility option.
"""
import copy
import math
import os
import numpy as np

RESOLUTION = 256
_KEYS = {'enabled', 'node', 'uuid', 'amount', 'uv_set'}


def validate(value):
    if not isinstance(value, dict) or set(value)-{'color', 'width'}:
        raise ValueError('Brush maps require color and/or width entries')
    result = {}
    for channel, descriptor in value.items():
        if not isinstance(descriptor, dict) or set(descriptor)-_KEYS:
            raise ValueError('Invalid '+channel+' brush map')
        item = dict(enabled=True, node='', uuid='', amount=1., uv_set='')
        item.update(descriptor)
        if not isinstance(item['enabled'], bool):
            raise ValueError('Brush map enabled must be boolean')
        for key in ('node', 'uuid', 'uv_set'):
            if not isinstance(item[key], str) or len(item[key]) > 1024 or any(c in item[key] for c in '\r\n\x00'):
                raise ValueError('Invalid brush map '+key)
        amount = item['amount']
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) or not 0 <= amount <= 1:
            raise ValueError('Brush map amount must be between 0 and 1')
        item['amount'] = float(amount)
        result[channel] = item
    return result


def active(descriptor):
    return bool(descriptor and descriptor.get('enabled', True) and descriptor.get('amount', 1.) > 0)


def resolve_node(descriptor, cmds):
    """A renamed texture is recovered by UUID; stale UUID never binds a new node."""
    identity = descriptor.get('uuid', '')
    matches = cmds.ls(identity, long=True) if identity else []
    if not matches and not identity:
        matches = cmds.ls(descriptor.get('node', ''), long=True) if descriptor.get('node') else []
    if len(matches or []) != 1:
        raise ValueError('Brush map texture was deleted or is not connected: '+descriptor.get('node', ''))
    node = matches[0]
    if not cmds.attributeQuery('outColor', node=node, exists=True):
        raise ValueError('Brush map texture requires outColor: '+node)
    return node


def binding(node, cmds, amount=1., uv_set=''):
    if not cmds.objExists(node) or not cmds.attributeQuery('outColor', node=node, exists=True):
        raise ValueError('Select one 2D texture node with outColor')
    return dict(enabled=True, node=node, uuid=(cmds.ls(node, uuid=True) or [''])[0], amount=float(amount), uv_set=uv_set)


_RAMP_UV_ATTRS = {'uvCoord', 'uvFilterSize', 'uCoord', 'vCoord', 'uvCoord.uCoord', 'uvCoord.vCoord',
                  'uvFilterSize.uvFilterSizeX', 'uvFilterSize.uvFilterSizeY'}


def _sample_fast_ramp(node, cmds, resolution, compact=False):
    """Evaluate pure Maya 2D ramp nodes using 1D Maya colorAtPoint probes (<2 ms)."""
    if cmds.nodeType(node) != 'ramp':
        return None
    rtype = int(cmds.getAttr(node + '.type'))
    if rtype not in (0, 1, 2, 3, 4, 5):
        return None
    if (abs(float(cmds.getAttr(node + '.uWave'))) > 1e-7
            or abs(float(cmds.getAttr(node + '.vWave'))) > 1e-7
            or abs(float(cmds.getAttr(node + '.noise'))) > 1e-7):
        return None
    incoming = cmds.listConnections(node, source=True, destination=False, plugs=True, connections=True) or []
    p2d_nodes = set()
    for dst, src in zip(incoming[::2], incoming[1::2]):
        attr = dst.split('.', 1)[1] if '.' in dst else ''
        if attr not in _RAMP_UV_ATTRS:
            return None
        src_node = src.split('.', 1)[0]
        if cmds.nodeType(src_node) != 'place2dTexture':
            return None
        p2d_nodes.add(src_node)
    if len(p2d_nodes) > 1:
        return None
    if p2d_nodes:
        p2d = next(iter(p2d_nodes))
        if cmds.listConnections(p2d, source=True, destination=False):
            return None
        nu, nv = cmds.getAttr(p2d + '.noiseUV')[0]
        if (abs(float(nu)) > 1e-7 or abs(float(nv)) > 1e-7
                or abs(float(cmds.getAttr(p2d + '.rotateUV'))) > 1e-7
                or abs(float(cmds.getAttr(p2d + '.rotateFrame'))) > 1e-7
                or bool(cmds.getAttr(p2d + '.stagger'))):
            return None
        if rtype >= 2:
            ru, rv = cmds.getAttr(p2d + '.repeatUV')[0]
            ou, ov = cmds.getAttr(p2d + '.offset')[0]
            cu, cv = cmds.getAttr(p2d + '.coverage')[0]
            tu, tv = cmds.getAttr(p2d + '.translateFrame')[0]
            if (abs(float(ru) - 1.0) > 1e-7 or abs(float(rv) - 1.0) > 1e-7
                    or abs(float(ou)) > 1e-7 or abs(float(ov)) > 1e-7
                    or abs(float(cu) - 1.0) > 1e-7 or abs(float(cv) - 1.0) > 1e-7
                    or abs(float(tu)) > 1e-7 or abs(float(tv)) > 1e-7
                    or bool(cmds.getAttr(p2d + '.mirrorU')) or bool(cmds.getAttr(p2d + '.mirrorV'))
                    or not bool(cmds.getAttr(p2d + '.wrapU')) or not bool(cmds.getAttr(p2d + '.wrapV'))):
                return None
    axis = (np.arange(resolution, dtype=float) + 0.5) / resolution
    if rtype in (0, 1):
        al = axis.tolist()
        mid = [0.5] * resolution
        vals = cmds.colorAtPoint(node, output='RGB', u=mid if rtype == 0 else al, v=al if rtype == 0 else mid)
        pixels = np.asarray(vals, dtype=np.float32)
        if pixels.size != resolution * 3 or not np.isfinite(pixels).all():
            return None
        if compact:
            return pixels.reshape((resolution,1,3) if rtype==0 else (1,resolution,3))
        if rtype == 0:
            return np.broadcast_to(pixels.reshape(resolution, 1, 3), (resolution, resolution, 3)).copy()
        return np.broadcast_to(pixels.reshape(1, resolution, 3), (resolution, resolution, 3)).copy()
    lut_n = max(512, resolution * 2)
    s = (np.arange(lut_n, dtype=float) + 0.5) / lut_n
    if rtype == 2:
        u_probe, v_probe = s, s
    elif rtype == 3:
        ang = (0.5 - s) * (2.0 * math.pi)
        u_probe = 0.5 + 0.25 * np.sin(ang)
        v_probe = 0.5 + 0.25 * np.cos(ang)
    elif rtype == 4:
        u_probe = 0.5 + 0.5 * s
        v_probe = 0.5 + 0.5 * s
    else:
        u_probe = 0.5 + 0.5 * s
        v_probe = np.full(lut_n, 0.5, dtype=float)
    vals = cmds.colorAtPoint(node, output='RGB', u=u_probe.tolist(), v=v_probe.tolist())
    lut = np.asarray(vals, dtype=np.float32)
    if lut.size != lut_n * 3 or not np.isfinite(lut).all():
        return None
    lut = lut.reshape(lut_n, 3)
    ax32 = axis.astype(np.float32)
    u, v = np.meshgrid(ax32, ax32)
    if rtype == 2:
        t = 0.5 * (u + v)
    elif rtype == 3:
        t = (0.5 - np.arctan2(u - 0.5, v - 0.5) / (2.0 * np.pi)) % 1.0
    elif rtype == 4:
        t = np.clip(np.hypot(u - 0.5, v - 0.5) * np.float32(math.sqrt(2.0)), 0.0, 1.0)
    else:
        t = np.clip(2.0 * np.maximum(np.abs(u - 0.5), np.abs(v - 0.5)), 0.0, 1.0)
    interp = int(cmds.getAttr(node + '.interpolation'))
    pos = np.clip(t * lut_n - 0.5, 0.0, lut_n - 1.0)
    if interp == 0:
        return lut[np.rint(pos).astype(np.int32)]
    i0 = np.floor(pos).astype(np.int32)
    i1 = np.minimum(i0 + 1, lut_n - 1)
    frac = (pos - i0)[..., None]
    return lut[i0] * (1.0 - frac) + lut[i1] * frac


def sources(node, cmds):
    """listHistory need not include the output texture itself."""
    return dict.fromkeys([node] + (cmds.listHistory(node, pruneDagObjects=True) or []))


def _file_path(source, cmds):
    filename = cmds.getAttr(source+'.fileTextureName') or ''
    return cmds.workspace(expandName=os.path.expandvars(filename)) if filename else ''


def _stamp(path):
    try:
        st = os.stat(path)
        return path, st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino
    except (ValueError, OSError):
        return path, None


_warned = {}


class FileWatch:
    """Track disk edits, resolving file inputs separately from output map UUIDs."""

    def __init__(self):
        self.roots = {}
        self.stamps = {}

    def reset(self, styles, cmds):
        from .brush_map_geometry import iter_styles
        roots, seen = {}, set()
        for style in iter_styles(styles):
            for descriptor in style.get('brush_maps', {}).values():
                if not active(descriptor):
                    continue
                key = descriptor.get('uuid') or descriptor.get('node')
                if key in seen:
                    continue
                seen.add(key)
                try:
                    node = resolve_node(descriptor, cmds)
                    identity = (cmds.ls(node, uuid=True) or [node])[0]
                    for src in sources(node, cmds):
                        if cmds.nodeType(src) == 'file':
                            file_id = (cmds.ls(src, uuid=True) or [src])[0]
                            roots.setdefault(file_id, set()).add(identity)
                            if file_id not in self.stamps:
                                self.stamps[file_id] = _stamp(_file_path(src, cmds))
                except (ValueError, RuntimeError):
                    # A disconnected node is reported by the actual sampler.
                    continue
        self.roots = roots
        self.stamps = {key: self.stamps.get(key) for key in roots}

    def poll(self, cmds):
        changed = set()
        for key, roots in self.roots.items():
            try:
                matches = cmds.ls(key, long=True) or []
                stamp = _stamp(_file_path(matches[0], cmds)) if len(matches) == 1 else None
            except (RuntimeError, ValueError):
                stamp = None
            previous = self.stamps.get(key)
            if previous == stamp:
                continue
            self.stamps[key] = stamp
            changed.update(roots)
            # Maya can keep the old image in memory. Its native reload writes
            # the filename plug and marks the scene modified, so keep it opt-in.
            if (previous and stamp and stamp[0] == previous[0] and stamp[1] is not None
                    and _warned.get(key) != stamp):
                if len(_warned) >= 256:
                    _warned.clear()
                _warned[key] = stamp
                from .i18n import tr
                cmds.warning('ReaPencil: '+tr('If the edited image still looks unchanged, right-click the brush map and choose Reload map.')+' '+stamp[0])
        return changed


def reload_map(descriptor, cmds):
    """Explicitly reload file inputs the same way as Maya's File AE template."""
    node = resolve_node(descriptor, cmds)
    files = []
    for source in sources(node, cmds):
        if cmds.nodeType(source) != 'file':
            continue
        attr = source+'.fileTextureName'
        expanded = _file_path(source, cmds)
        if not os.path.isfile(expanded):
            raise ValueError('Brush map image was not found: '+expanded)
        if cmds.referenceQuery(source, isNodeReferenced=True) or not cmds.getAttr(attr, settable=True):
            raise ValueError('Cannot reload a referenced, locked or driven brush map: '+source)
        files.append((attr, cmds.getAttr(attr)))
    for attr, filename in files:
        cmds.setAttr(attr, filename, type='string')
        cmds.callbacks(filename, executeCallbacks=True, hook='textureReload')
    return (cmds.ls(node, uuid=True) or [node])[0]


def _sample(node, cmds, resolution=RESOLUTION, fast_preview=False, compact=False):
    for source in sources(node, cmds):
        kind = cmds.nodeType(source)
        if kind in ('projection', 'place3dTexture') or (cmds.getClassification(kind, satisfies='texture/3d')):
            raise ValueError('Brush maps currently support UV-based 2D textures only: '+node)
        if kind == 'file':
            if cmds.attributeQuery('uvTilingMode', node=source, exists=True) and cmds.getAttr(source+'.uvTilingMode'):
                raise ValueError('UDIM brush maps are not supported yet: '+source)
            expanded = _file_path(source, cmds)
            if not expanded:
                raise ValueError('Brush map file has no image: '+source)
            if not os.path.isfile(expanded):
                raise ValueError('Brush map image was not found: '+expanded)
    fast_pixels = _sample_fast_ramp(node, cmds, resolution, compact)
    if fast_pixels is not None:
        return dict(pixels=np.clip(fast_pixels, 0., 1.), repeat=False, uv_domain=[0.,0.,1.,1.],
                    source=node, resolution=resolution, sampling='maya-uv-tile', approximate=False)
    sample_res = min(resolution, 64) if fast_preview else resolution
    axis = (np.arange(sample_res, dtype=float)+.5)/sample_res
    u, v = np.meshgrid(axis, axis)
    result = np.empty((sample_res*sample_res, 3), dtype=np.float32)
    for first in range(0, len(result), 4096):
        last = min(first+4096, len(result))
        values = cmds.colorAtPoint(node, output='RGB', u=u.ravel()[first:last].tolist(), v=v.ravel()[first:last].tolist())
        pixels = np.asarray(values, dtype=np.float32)
        if pixels.size != (last-first)*3 or not np.isfinite(pixels).all():
            raise ValueError('Maya could not evaluate the brush texture: '+node)
        result[first:last] = pixels.reshape(-1, 3)
    return dict(pixels=np.clip(result.reshape(sample_res, sample_res, 3), 0., 1.), repeat=False, uv_domain=[0.,0.,1.,1.],
                source=node, resolution=sample_res, sampling='maya-uv-tile', approximate=(sample_res < resolution))


def freeze_settings_maps(settings, cmds, cache):
    """Return a copy; scene data gets texture IDs, persisted JSON stays untouched."""
    result = dict(settings)
    maps = settings.get('brush_maps', {})
    if maps:
        frozen = copy.deepcopy(maps)
        for channel, descriptor in frozen.items():
            if not active(descriptor):
                continue
            node = resolve_node(descriptor, cmds)
            texture_id = (cmds.ls(node, uuid=True) or [node])[0]
            if texture_id not in cache:
                from .direct_maps import capture
                cache[texture_id] = capture(node, cmds)
            descriptor['texture_id'] = texture_id
            descriptor['node'] = node
        result['brush_maps'] = frozen
    if settings.get('feature_brushes'):
        result['feature_brushes'] = {key: freeze_settings_maps(value, cmds, cache) for key, value in settings['feature_brushes'].items()}
    if settings.get('hidden_style'):
        result['hidden_style'] = freeze_settings_maps(settings['hidden_style'], cmds, cache)
    return result


def freeze_scene_maps(scene, cmds, cache=None):
    cache = {} if cache is None else cache
    if 'settings' in scene:
        scene['settings'] = freeze_settings_maps(scene['settings'], cmds, cache)
    if scene.get('line_sets'):
        scene['line_sets'] = {key: freeze_settings_maps(value, cmds, cache) for key, value in scene['line_sets'].items()}
    if cache:
        scene['brush_map_textures'] = cache
    return scene


def create_file_texture(path, cmds):
    texture = cmds.shadingNode('file', asTexture=True, name='reaPencilBrushMap')
    placement = cmds.shadingNode('place2dTexture', asUtility=True, name='reaPencilBrushMapUV')
    for attribute in ('coverage', 'translateFrame', 'rotateFrame', 'mirrorU', 'mirrorV', 'stagger', 'wrapU', 'wrapV',
                      'repeatUV', 'offset', 'rotateUV', 'noiseUV', 'vertexUvOne', 'vertexUvTwo', 'vertexUvThree', 'vertexCameraOne'):
        cmds.connectAttr(placement+'.'+attribute, texture+'.'+attribute, force=True)
    cmds.connectAttr(placement+'.outUV', texture+'.uvCoord', force=True)
    cmds.connectAttr(placement+'.outUvFilterSize', texture+'.uvFilterSize', force=True)
    cmds.setAttr(texture+'.fileTextureName', path.replace('\\', '/'), type='string')
    return texture
