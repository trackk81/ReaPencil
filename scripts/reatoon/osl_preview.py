"""Translate MtoA aiOslShader ports into ReaPencil colors, maps and RTX programs.

Scene code is data. Never exec it, compile it at runtime or load external
OSL plugins. Specialized GPU implementations require matching source, not
a particular Maya scene, node name or folder.
"""
import hashlib
import re
from functools import lru_cache

import numpy as np
from maya import cmds
from . import osl_expression
from . import toon_viewport as tv


# Hash the OSL embedded in the node, ignoring comments, CRLF and indentation.
_PAINT = '845a235a859854b8e8098b666474d04fe986a49c839c211501aacb55ad19d46a'
_LEAF = '7f8c7fd4025e3a8435995c25864e811a0f9bfd4716f8fb91276eef3dde0eb18f'
_WHITE = (1., 1., 1.)
_GRAY = (.5, .5, .5)


@lru_cache(maxsize=32)
def _fingerprint(text):
    text = re.sub(r'//[^\n]*|/\*.*?\*/', '', text, flags=re.S)
    return hashlib.sha256(re.sub(r'\s+', '', text).encode('utf8')).hexdigest()


def _code(node):
    if not tv._attr_exists(node, 'code'):
        return ''
    code = cmds.getAttr(node + '.code') or ''
    return code if len(code) < 131072 else ''


def _value(node, name, depth):
    if not tv._attr_exists(node, name):
        return None
    upstream, plug = tv._source_node(node, name)
    source_type = (tv._om_type(upstream) or '') if upstream else ''
    if (upstream and source_type not in ('transform', 'network', 'joint', 'time', 'unitConversion')
            and not source_type.startswith('animCurve')):
        rgb, pixels, _ = tv._evaluate_color_source(upstream, depth + 1, plug)
        if source_type != 'aiOslShader' and (plug == 'outAlpha' or (plug or '').endswith(('R', 'G', 'B', 'X', 'Y', 'Z'))):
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
    text = _code(node)
    key = _fingerprint(text)
    if key not in (_PAINT, _LEAF):
        rgb = osl_expression.evaluate(text, port, lambda name: _value(node, name, depth))
        if rgb is not None:
            if rgb.shape[:2] == (1, 1):
                col = tuple(map(float, rgb[0, 0]))
                return col, None, ('osl-constant', key, port, col)
            arr = np.ones((*rgb.shape[:2], 4), np.float32)
            arr[..., :3] = rgb
            return _WHITE, arr, ('osl-uv', key, port, arr.shape, hashlib.sha256(arr).digest())
    # OSL closures and unsupported functions: retain the artist's input,
    # including a file's alpha, rather than treating the material as white.
    mask = any(token in port.lower() for token in ('alpha', 'opacity', 'mask', 'coverage'))
    names = ('Coverage', 'Opacity', 'Alpha', 'Mask') if mask else (
        'Pigment', 'BaseColor', 'Base_Color', 'Albedo', 'DiffuseColor', 'Color',
        'Tint', 'InputColor', 'Input', 'Kd', 'Cs')
    attrs = {a.lower(): a for a in (cmds.listAttr(node, userDefined=True) or [])}
    outputs = set(re.findall(r'\boutput\s+\w+\s+(\w+)', text))
    for name in names:
        attr = attrs.get(name.lower())
        if not attr or attr == port or attr in outputs:
            continue
        upstream, plug = tv._source_node(node, attr)
        if upstream:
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
