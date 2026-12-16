"""Freeze Maya's 2D nodes as instructions. Evaluate only the requested UVs.

Only freeze() reads Maya or decodes a source image. All operands are constants,
source pixels, or indices into a topologically sorted list. evaluate() is safe
to call on concurrent render workers. An unsupported operation is reported at
freeze time so the caller can ask Maya for those specific samples instead.
"""
import math
import os
import numpy as np

from .texture_cache import PixelCache


class Unsupported(ValueError):
    """The original DG is required to evaluate this graph."""


_TEXTURES = {'ramp', 'checker', 'file', 'grid', 'bulge'}
_INPUTS = {
    'checker': ('color1', 'color2'),
    'grid': ('lineColor', 'fillerColor'),
    'multiplyDivide': ('input1', 'input2'),
    'reverse': ('input',),
    'blendColors': ('color1', 'color2', 'blender'),
    'clamp': ('input', 'min', 'max'),
    'gammaCorrect': ('value', 'gamma'),
    'luminance': ('value',),
    'addDoubleLinear': ('input1', 'input2'),
    'multDoubleLinear': ('input1', 'input2'),
    'setRange': ('value', 'oldMin', 'oldMax', 'min', 'max'),
    'condition': ('firstTerm', 'secondTerm', 'colorIfTrue', 'colorIfFalse'),
    'surfaceShader': ('outColor',),
}
_ATTRS = {
    'ramp': ('type', 'interpolation', 'uWave', 'vWave', 'noise', 'noiseFreq'),
    'checker': ('contrast',),
    'grid': ('contrast', 'uWidth', 'vWidth'),
    'bulge': ('uWidth', 'vWidth'),
    'multiplyDivide': ('operation',),
    'condition': ('operation',),
}
_SUPPORTED = set(_INPUTS) | _TEXTURES
_CONTROLS = {'transform', 'network', 'joint', 'time', 'expression'}
_RGB = ('outColor', 'output', 'outValue')
_SCALAR = ('outAlpha', 'outTransparency', 'outValue', 'output')
_IMAGES = PixelCache(128 * 1024 * 1024)


def _read(cmds, node, field):
    value = cmds.getAttr(node + '.' + field)
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if value is None or not np.isfinite(value).all():
        raise Unsupported('Invalid UV input: ' + node + '.' + field)
    return tuple(value) if isinstance(value, (tuple, list)) else value


def _connections(node, cmds):
    pairs = cmds.listConnections(node, source=True, destination=False, plugs=True,
                                 connections=True) or []
    return {dest.split('.', 1)[1]: src for dest, src in zip(pairs[::2], pairs[1::2])}


def _placement(links, cmds):
    src = links.get('uvCoord')
    if not src:
        if any(k.split('.')[-1] in ('uCoord', 'vCoord', 'uvCoord') for k in links):
            raise Unsupported('Custom UV coordinates')
        return None
    node, plug = src.split('.', 1)
    if cmds.nodeType(node) != 'place2dTexture' or plug != 'outUV':
        raise Unsupported('Custom UV source: ' + src)
    if any(_read(cmds, node, 'noiseUV')):
        raise Unsupported('UV placement noise: ' + node)
    return {k: _read(cmds, node, k) for k in (
        'repeatUV', 'offset', 'coverage', 'translateFrame', 'mirrorU', 'mirrorV',
        'wrapU', 'wrapV', 'stagger', 'rotateUV', 'rotateFrame')}


def _image(path, stamp):
    # Maya colorAtPoint returns raw, bottom-up samples even for files tagged
    # sRGB in an ACEScg workspace. Keep original resolution and channel values.
    key = (path, stamp)
    cached = _IMAGES.get(key)
    if cached is not None:
        return cached
    from PySide6.QtGui import QImage
    image = QImage(path)
    if image.isNull() or image.depth() > 32:
        raise Unsupported('Native file reader required: ' + path)
    image = image.convertToFormat(QImage.Format_RGBA8888)
    rows = np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), image.width(), 4)
    pixels = rows[::-1].astype(np.float32)
    pixels /= np.float32(255.)
    pixels.flags.writeable = False
    _IMAGES[key] = pixels
    return pixels


def _file(node, cmds):
    if cmds.getAttr(node + '.uvTilingMode') or cmds.getAttr(node + '.useFrameExtension'):
        raise Unsupported('Tiled or animated image: ' + node)
    if cmds.getAttr(node + '.disableFileLoad'):
        raise Unsupported('File loading disabled: ' + node)
    path = cmds.getAttr(node + '.fileTextureName') or ''
    path = cmds.workspace(expandName=os.path.expandvars(path)) if path else ''
    if not path or not os.path.isfile(path):
        raise ValueError('Brush map image was not found: ' + path)
    stat = os.stat(path)
    return _image(path, (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino))


def freeze(node, cmds):
    """Snapshot the connected graph; keep repeated references to one source."""
    nodes, visited, pending = [], {}, set()

    def visit(name):
        if name in visited:
            return visited[name]
        if name in pending or len(pending) > 48 or len(nodes) >= 256:
            raise Unsupported('Cyclic or excessively deep texture graph: ' + name)
        op = cmds.nodeType(name)
        if op not in _SUPPORTED:
            raise Unsupported('UV operation requires Maya: ' + op)
        pending.add(name)
        links = _connections(name, cmds)

        def connection(field, src):
            source, port = src.split('.', 1)
            kind = cmds.nodeType(source)
            if kind in _CONTROLS or kind.startswith('animCurve'):
                return _read(cmds, name, field)
            if port not in _RGB + _SCALAR and not (port[:-1] in _RGB and port[-1] in 'RGBXYZ'):
                raise Unsupported('UV source plug: ' + src)
            return {'ref': visit(source), 'port': port}

        def operand(field):
            if field in links:
                return connection(field, links[field])
            # Maya can expose child plugs as short or compound paths.
            # Freeze only the unconnected channels as constants.
            for suffix in ('RGB', 'XYZ'):
                paths = [field + c for c in suffix]
                sources = [links.get(path) or links.get(field+'.'+path.rsplit('.', 1)[-1]) for path in paths]
                if any(sources):
                    return {'components': [connection(path, src) if src else _read(cmds, name, path)
                                           for path, src in zip(paths, sources)]}
            return _read(cmds, name, field)

        fields = _ATTRS.get(op, ())
        inputs = _INPUTS.get(op, ())
        record = dict(name=name, op=op, placement=None)
        if op in _TEXTURES:
            inputs += ('colorGain', 'colorOffset', 'defaultColor')
            fields += ('invert', 'alphaGain', 'alphaOffset', 'alphaIsLuminance', 'filter', 'filterOffset')
            record['placement'] = _placement(links, cmds)
        attrs = {k: _read(cmds, name, k) for k in fields}
        for key in set(fields).intersection(links):
            kind = cmds.nodeType(links[key].split('.', 1)[0])
            if kind not in _CONTROLS and not kind.startswith('animCurve'):
                raise Unsupported('Varying UV parameter: ' + name + '.' + key)
        if op in _TEXTURES:
            attrs['uvFilter'] = 'uvFilterSize' in links
        if op == 'grid' and not attrs['uvFilter'] and not attrs['filterOffset']:
            # Without a filter-size connection Maya uses a native singular
            # footprint. Query that DG explicitly instead of dropping lines.
            raise Unsupported('Unfiltered Maya grid: ' + name)
        if op == 'ramp':
            if attrs['noise'] or any(_read(cmds, name, k) for k in ('hueNoise', 'satNoise', 'valNoise')):
                raise Unsupported('Maya procedural ramp noise: ' + name)
            ids = cmds.getAttr(name + '.colorEntryList', multiIndices=True) or []
            entries = []
            for i in ids:
                base = 'colorEntryList[%d].' % i
                pos = operand(base + 'position')
                if isinstance(pos, dict):
                    raise Unsupported('Varying ramp knot: ' + name)
                entries.append((float(pos), operand(base + 'color')))
            if not entries:
                raise Unsupported('No ramp knots: ' + name)
            # Four-corner interpolation uses the authored array order; the
            # other ramps are sorted by knot position.
            record['entries'] = entries if attrs['type'] == 7 else sorted(entries, key=lambda row: row[0])
            placement = record.get('placement')
            attrs['centerFilter'] = (name == node and 2 <= attrs['type'] <= 5
                and not attrs['uWave'] and not attrs['vWave']
                and set(links) <= {'uvCoord', 'uvFilterSize'}
                and (not placement or (
                    placement['repeatUV'] == placement['coverage'] == (1., 1.)
                    and placement['translateFrame'] == placement['offset'] == (0., 0.)
                    and placement['wrapU'] and placement['wrapV']
                    and not any(placement[k] for k in ('mirrorU', 'mirrorV', 'stagger', 'rotateUV', 'rotateFrame')))))
        if op == 'file':
            record['pixels'] = _file(name, cmds)
        record['attrs'] = attrs
        record['inputs'] = {key: operand(key) for key in inputs}
        pending.remove(name)
        idx = visited[name] = len(nodes)
        nodes.append(record)
        return idx

    return {'root': visit(node), 'nodes': tuple(nodes)}


def _rotate(uv, degrees):
    if not degrees:
        return uv
    rad = math.radians(degrees)
    co, si = math.cos(rad), math.sin(rad)
    return (uv - .5) @ np.array([[co, si], [-si, co]], np.float32) + .5


def _wrap(x):
    # Preserve Maya's upper endpoint instead of jumping back to the first knot.
    return np.where(x == 1., np.float32(.9999), x % 1.)


def _place(uv, p):
    if not p:
        return _wrap(uv)
    xy = _rotate(uv, p['rotateFrame']) - np.asarray(p['translateFrame'], np.float32)
    coverage = np.maximum(np.asarray(p['coverage'], np.float32), 1e-8)
    outside = np.any(((xy < 0.) | (xy > 1.)) & ~np.array([p['wrapU'], p['wrapV']], bool), axis=1)
    xy = _wrap(xy) / coverage
    outside |= np.any(xy > 1., axis=1)
    xy = xy * np.asarray(p['repeatUV'], np.float32) + np.asarray(p['offset'], np.float32)
    if p['stagger']:
        xy[:, 0] += .5 * (np.floor(xy[:, 1]) % 2)
    for i, field in enumerate(('mirrorU', 'mirrorV')):
        if p[field]:
            xy[:, i] = 1. - np.abs(xy[:, i] % 2. - 1.)
    xy = _wrap(_rotate(xy, p['rotateUV']))
    xy[outside] = 0.
    return xy


def _mix(a, b, f):
    return a * (1. - f) + b * f


def _gradient(t, entries, mode):
    rows = len(t)
    if len(entries) == 1:
        return np.broadcast_to(entries[0][1], (rows, 3))
    pos = np.asarray([v[0] for v in entries], np.float32)
    idx = np.searchsorted(pos, t, side='right').clip(1, len(pos)-1)
    lo, hi = pos[idx-1], pos[idx]
    x = np.clip((t - lo) / np.maximum(hi-lo, 1e-12), 0., 1.)[:, None]
    if all(v.ndim == 1 for _, v in entries):
        colors = np.asarray([v for _, v in entries], np.float32)
        a, b = colors[idx-1], colors[idx]
    else:
        # Avoid an N×knots×RGB intermediate for connected ramp colors.
        a = np.empty((rows, 3), np.float32)
        b = np.empty_like(a)
        for j, (_, c) in enumerate(entries):
            c = np.broadcast_to(c, a.shape)
            for dst, k in ((a, j+1), (b, j)):
                mask = idx == k
                dst[mask] = c[mask]
    if mode == 0:
        return np.where(t[:, None] >= pos[-1], b, a)
    if mode == 2:
        x = x*x
    elif mode == 3:
        x = 1. - (1.-x)**2
    elif mode == 4:
        x = .5 - .5 * np.cos(x * np.pi)
    elif mode in (5, 6):
        rising = b.sum(axis=1, keepdims=True) > a.sum(axis=1, keepdims=True)
        x = np.where(rising == (mode == 5), np.sin(x * (np.pi/2)), 1.-np.cos(x * (np.pi/2)))
    return _mix(a, b, x)


def _ramp(uv, a, entries):
    u, v = uv.T
    if a.get('uWave') or a.get('vWave'):
        u, v = (_wrap(u - a['uWave'] * np.sin(2*np.pi*v)),
                _wrap(v - a['vWave'] * np.sin(2*np.pi*u)))
    kind = a['type']
    if kind == 7:
        c = [row[1] for row in entries[:4]] + [np.zeros(3, np.float32)] * 4
        u, v = u[:, None], v[:, None]
        return _mix(_mix(c[0], c[1], u), _mix(c[2], c[3], u), v)
    if kind in (6, 8):
        x, y = (_gradient(np.abs(2*s-1), entries, a['interpolation']) for s in (u, v))
        return x * y if kind == 6 else (x+y)*.5
    if a.get('centerFilter'):
        # Match the CPU line renderer's filter, using the two adjacent
        # parameter values at each stroke sample. Never allocate a ramp LUT.
        if kind == 2:
            t = (u+v)*.5
        elif kind == 3:
            t = (.5 - np.arctan2(u-.5, v-.5) / (2*np.pi)) % 1.
        elif kind == 4:
            t = np.hypot(u-.5, v-.5) * math.sqrt(2.)
        else:
            t = 2.*np.maximum(np.abs(u-.5), np.abs(v-.5))

        def tap(index):
            s = (index+.5)/512.
            if kind == 3:
                s = 1.-s
            elif kind == 4:
                s *= 1.414 / math.sqrt(2.)
            return _gradient(s, entries, a['interpolation'])

        pos = np.clip(t*512.-.5, 0., 511.)
        if a['interpolation'] == 0:
            return tap(np.rint(pos))
        lo = np.floor(pos)
        return _mix(tap(lo), tap(np.minimum(lo+1., 511.)), (pos-lo)[:, None])
    if kind == 0:
        t = v
    elif kind == 1:
        t = u
    elif kind == 2:
        t = (u+v)*.5
    elif kind == 3:
        t = (.5 + np.arctan2(u-.5, v-.5) / (2*np.pi)) % 1.
        t[(u == .5) & (v == .5)] = 0.
    elif kind == 4:
        # Maya's native circular ramp uses 1.414, including when evaluated
        # along the old diagonal sample line. Using sqrt(2) shifts the edges.
        t = np.hypot(u-.5, v-.5) * 1.414
    else:
        t = 2.*np.maximum(np.abs(u-.5), np.abs(v-.5))
    return _gradient(t, entries, a['interpolation'])


def _pattern(record, xy, inp, a):
    op = record['op']
    if op == 'bulge':
        size = np.maximum(1. - np.array([a['uWidth'], a['vWidth']], np.float32), 1e-7)
        return np.clip(1.-((2.*xy-1.)/size)**2, 0., 1.).prod(axis=1, keepdims=True)
    p = record.get('placement')
    width = np.zeros(2, np.float32)
    if p and a.get('uvFilter'):
        # Maya's colorAtPoint uses an isotropic filter sized from the largest
        # placement derivative (0.005208 of a UV tile by default).
        width[:] = np.max(np.abs(np.asarray(p['repeatUV'], np.float32) /
                                 np.maximum(np.asarray(p['coverage'], np.float32), 1e-8))) * .005208
    width = np.maximum(width * a.get('filter', 1.) + a.get('filterOffset', 0.), 1e-8)
    if op == 'checker':
        dist = np.minimum(np.minimum(xy, 1.-xy), np.abs(xy-.5))
        sign = np.where(xy < .5, np.float32(1.), np.float32(-1.))
        weight = np.minimum(.5, np.min(dist/width, axis=1, keepdims=True))
        t = .5 + a['contrast'] * sign.prod(axis=1, keepdims=True) * weight
        return _mix(inp['color2'], inp['color1'], t)
    edge = .5 * np.asarray([a['uWidth'], a['vWidth']], np.float32)
    inside = np.clip(.5 + (np.minimum(xy, 1.-xy) - edge) / width, 0., 1.)
    t = .5 + a['contrast'] * (inside.prod(axis=1, keepdims=True)-.5)
    return _mix(inp['lineColor'], inp['fillerColor'], t)


def _math(op, v, a):
    if op == 'multiplyDivide':
        x, y = v['input1'], v['input2']
        mode = a['operation']
        if mode == 0:
            return x
        if mode == 1:
            return x*y
        if mode == 2:
            return np.where(y == 0, 0., x / np.where(y == 0, 1., y))
        return np.power(x, y)
    if op == 'blendColors':
        return _mix(v['color2'], v['color1'], v['blender'])
    if op == 'reverse':
        return 1.-v['input']
    if op == 'clamp':
        return np.clip(v['input'], v['min'], v['max'])
    if op == 'gammaCorrect':
        return np.power(np.maximum(v['value'], 0.), 1./np.maximum(v['gamma'], 1e-7))
    if op == 'luminance':
        return _luminance(v['value'])
    if op == 'setRange':
        span = v['oldMax']-v['oldMin']
        t = np.clip((v['value']-v['oldMin'])/np.where(span == 0, 1., span), 0., 1.)
        return np.where(span == 0, v['value'], _mix(v['min'], v['max'], t))
    if op == 'multDoubleLinear':
        return v['input1'] * v['input2']
    if op == 'addDoubleLinear':
        return v['input1'] + v['input2']
    if op == 'condition':
        compare = (np.equal, np.not_equal, np.greater, np.greater_equal, np.less, np.less_equal)
        return np.where(compare[a['operation']](v['firstTerm'], v['secondTerm']),
                        v['colorIfTrue'], v['colorIfFalse'])
    if op == 'surfaceShader':
        return v['outColor']
    raise Unsupported('Unknown operation: ' + op)


def _luminance(rgb):
    return .3*rgb[..., :1] + .59*rgb[..., 1:2] + .11*rgb[..., 2:3]


def evaluate(graph, uv):
    """Return float32 RGB at the supplied N by 2 UVs. No Maya calls or baking."""
    uv = np.asarray(uv, np.float32)
    if uv.ndim != 2 or uv.shape[1] != 2 or not np.isfinite(uv).all():
        raise ValueError('Expected finite UV pairs')
    values = []

    def operand(value):
        if not isinstance(value, dict):
            return np.asarray(value, np.float32)
        if 'components' in value:
            return np.column_stack([np.broadcast_to(operand(c), (len(uv), 1))[:, 0]
                                    for c in value['components']])
        rgb, alpha = values[value['ref']]
        port = value['port']
        if port == 'outAlpha':
            return alpha
        if port == 'outTransparency':
            return 1. - alpha
        if graph['nodes'][value['ref']]['op'] in ('luminance', 'multDoubleLinear', 'addDoubleLinear'):
            return rgb[:, :1]
        if port[-1] in 'RGBXYZ':
            k = 'RGBXYZ'.index(port[-1]) % 3
            return rgb[:, k:k+1]
        return rgb

    for record in graph['nodes']:
        op, a = record['op'], record['attrs']
        inputs = {key: operand(v) for key, v in record['inputs'].items()}
        alpha = None
        if op in _TEXTURES:
            xy = _place(uv, record.get('placement'))
            if op == 'ramp':
                rgb = _ramp(xy, a, [(p, operand(c)) for p, c in record['entries']])
            elif op == 'file':
                src = record['pixels']
                h, w = src.shape[:2]
                x, y = np.floor(xy * np.asarray([w, h], np.float32) - .5).astype(np.int64).T
                sample = src[y % h, x % w]
                rgb, alpha = sample[:, :3], sample[:, 3:4]
            else:
                rgb = _pattern(record, xy, inputs, a)
            if a.get('invert'):
                rgb = 1. - rgb
                if alpha is not None:
                    alpha = 1. - alpha
            rgb = rgb * inputs.get('colorGain', 1.) + inputs.get('colorOffset', 0.)
        else:
            rgb = _math(op, inputs, a)
        rgb = np.broadcast_to(np.asarray(rgb, np.float32), (len(uv), 3))
        if alpha is None or a.get('alphaIsLuminance'):
            alpha = _luminance(rgb)
        values.append((rgb, alpha * a.get('alphaGain', 1.) + a.get('alphaOffset', 0.)))
    result = values[graph['root']][0]
    if not np.isfinite(result).all():
        raise ValueError('Invalid values from UV graph')
    return result
