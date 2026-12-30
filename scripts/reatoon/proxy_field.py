"""Translate separable Arnold ASS emission inputs without baking a world pose.

Keep a small polynomial in the object-space light direction per source vertex.
The same proxy can be placed, rotated and scaled many times. The GPU evaluates
the polynomial after interpolation, then chooses a pre-evaluated texture band.
Unsupported networks stay on the ordinary material loader.
"""
import ctypes as ct
from functools import lru_cache

import numpy as np

from . import rtx_proxy_loader as loader


FIELD = 1 << 11
PROJECTED = 1 << 12
_TERMS = ('', 'x', 'y', 'z', 'xx', 'yy', 'zz', 'xy', 'yz', 'xz')
_WIDTH = 512


class Unsupported(ValueError):
    pass


def _const(v):
    return {'': float(v)}


def _add(a, b, factor=1.0):
    out = a.copy()
    for k, v in b.items():
        out[k] = out.get(k, 0.0) + factor*v
    return out


def _mul(a, b):
    out = {}
    for i, u in a.items():
        for j, v in b.items():
            # A product of interpolants cannot itself be interpolated.
            if len(i) + len(j) > 2 or (np.ndim(u) and np.ndim(v)):
                raise Unsupported('nonlinear vertex inputs')
            key = ''.join(sorted(i + j))
            out[key] = out.get(key, 0.0) + u*v
    return out


def _number(p):
    if p.keys() != {''} or np.ndim(p['']):
        raise Unsupported('uniform scalar required')
    return float(p[''])


def _addr(node):
    return int(ct.cast(node, ct.c_void_p).value or 0)


class _Graph:
    def __init__(self, ai, mesh, nverts):
        self.ai = ai
        self.mesh = mesh
        self.count = nverts
        self.direction = None
        self.nodes = {}
        # Arnold pointers are only valid until this asset's universe closes.
        self.evaluate = lru_cache(maxsize=256)(self._evaluate)
        self.user = lru_cache(maxsize=24)(self._user)

    def kind(self, node):
        return self.ai.AiNodeEntryGetName(self.ai.AiNodeGetNodeEntry(node))

    def link(self, node, attr):
        idx = ct.c_int(-1)
        child = self.ai.AiNodeGetLink(node, attr, ct.byref(idx))
        return child, int(idx.value)

    def value(self, node, name, i):
        ai = self.ai
        desc = ai.AiNodeEntryLookUpParameter(ai.AiNodeGetNodeEntry(node), name)
        if not desc:
            raise Unsupported(name)
        return self.get(node, name, ai.AiParamGetType(desc), i)

    def get(self, node, name, t, i):
        ai = self.ai
        if t == ai.AI_TYPE_FLOAT:
            return float(ai.AiNodeGetFlt(node, name))
        if t == ai.AI_TYPE_RGB:
            return getattr(ai.AiNodeGetRGB(node, name), 'rgb'[i]) if i < 3 else 1.
        if t == ai.AI_TYPE_RGBA:
            return getattr(ai.AiNodeGetRGBA(node, name), 'rgba'[i])
        if t == ai.AI_TYPE_VECTOR and i < 3:
            return getattr(ai.AiNodeGetVec(node, name), 'xyz'[i])
        raise Unsupported('parameter type')

    def read(self, node, name, index=0, final=False, depth=0):
        ai = self.ai
        if depth > 36 or len(self.nodes) > 128:
            raise Unsupported('graph depth')
        if ai.AiNodeIsLinked(node, name):
            child, channel = self.link(node, name)
            if not child:
                desc = ai.AiNodeEntryLookUpParameter(ai.AiNodeGetNodeEntry(node), name)
                suffix = 'xyz' if ai.AiParamGetType(desc) == ai.AI_TYPE_VECTOR else 'rgba'
                child, channel = self.link(node, name + '.' + suffix[index])
                if child and channel < 0:
                    channel = 0
            if child:
                key = _addr(child)
                self.nodes[key] = child
                return self.evaluate(key, index if channel < 0 else channel, final, depth+1)
        return _const(self.value(node, name, index))

    def _user(self, name):
        ai = self.ai
        spec = ai.AiNodeLookUpUserParameter(self.mesh, name)
        if not spec:
            return None
        typ = ai.AiUserParamGetType(spec)
        size = {ai.AI_TYPE_RGBA: 4, ai.AI_TYPE_RGB: 3, ai.AI_TYPE_VECTOR: 3,
                ai.AI_TYPE_FLOAT: 1}.get(typ)
        if not size:
            raise Unsupported('user data type')
        category = ai.AiUserParamGetCategory(spec)
        if category == ai.AI_USERDEF_CONSTANT:
            return tuple(self.get(self.mesh, name, typ, i) for i in range(size))
        if category != ai.AI_USERDEF_VARYING:
            raise Unsupported('user data interpolation')
        arr = ai.AiNodeGetArray(self.mesh, name)
        if not arr or ai.AiArrayGetType(arr) != typ or ai.AiArrayGetNumElements(arr) != self.count:
            raise Unsupported('misaligned varying data')
        values = loader._arnold_array_to_numpy(ai, arr, np.float32, size)
        return tuple(values.reshape(self.count, size).T)

    def _evaluate(self, key, i, final, depth):
        node = self.nodes[key]
        t = self.kind(node)
        ai = self.ai

        def param(k, c=i, last=False):
            return self.read(node, k, c, last, depth)

        if t in ('user_data_rgba', 'user_data_rgb', 'user_data_float', 'user_data_vector'):
            values = self.user(ai.AiNodeGetStr(node, 'attribute'))
            if values is None:
                return param('default')
            if i < len(values):
                return {'': values[i]}
            if i == 3:
                return _const(1)
        if t == 'space_transform':
            if (i >= 3 or ai.AiNodeGetStr(node, 'from') != 'world'
                    or ai.AiNodeGetStr(node, 'to') != 'object'
                    or ai.AiNodeGetStr(node, 'type') != 'vector'
                    or not ai.AiNodeGetBool(node, 'normalize')):
                raise Unsupported('coordinate space')
            d = tuple(_number(param('input', j)) for j in range(3))
            if np.linalg.norm(d) < 1.e-9 or self.direction not in (None, d):
                raise Unsupported('multiple directions')
            self.direction = d
            return {'xyz'[i]: 1.}
        if t == 'dot':
            result = {}
            for j in range(3):
                result = _add(result, _mul(param('input1', j), param('input2', j)))
            return result
        if t in ('add', 'subtract'):
            return _add(param('input1'), param('input2'), -1. if t == 'subtract' else 1.)
        if t == 'multiply':
            return _mul(param('input1'), param('input2'))
        if t in ('float_to_rgba', 'float_to_rgb'):
            return param('rgba'[i], 0, final)
        if t in ('mix_rgba', 'mix_rgb', 'mix_float'):
            weight = _number(param('mix', 0))
            if weight in (0., 1.):
                return param('input2' if weight else 'input1', i, final)
            return _add(_mul(param('input1'), _const(1-weight)),
                        _mul(param('input2'), _const(weight)))
        if t == 'clamp' and final:
            # saturate() follows interpolation in the ray shader.
            color = ai.AiNodeGetStr(node, 'mode') == 'color'
            if (_number(param('min_color' if color else 'min', i)) == 0 and
                    _number(param('max_color' if color else 'max', i)) == 1):
                return param('input', i, True)
        raise Unsupported(t)

    def step(self, root):
        '''Only specialize a single active, piecewise-constant custom ramp.'''
        ai = self.ai
        stack, seen, candidate = [root], set(), None
        while stack:
            n = stack.pop()
            key = _addr(n)
            if key in seen:
                continue
            seen.add(key)
            if len(seen) > 96:
                raise Unsupported('complex emission')
            kind = self.kind(n)
            if kind == 'ramp_rgb':
                if (ai.AiNodeGetStr(n, 'type') != 'custom'
                        or ai.AiNodeGetStr(n, 'wrap') != 'clamp'
                        or ai.AiNodeIsLinked(n, 'offset') or ai.AiNodeGetFlt(n, 'offset') != 0):
                    continue
                interp = loader._arnold_array_to_numpy(
                    ai, ai.AiNodeGetArray(n, 'interpolation'), np.uint32, 1)
                if interp is not None and len(interp) and np.all(interp == 0):
                    if candidate is not None:
                        raise Unsupported('multiple stepped inputs')
                    candidate = n
                    continue
            if kind.startswith('mix_') and not ai.AiNodeIsLinked(n, 'mix'):
                blend = ai.AiNodeGetFlt(n, 'mix')
                keys = ['input1'] if blend == 0 else ['input2'] if blend == 1 else ['input1', 'input2']
            else:
                keys = ('input', 'input1', 'input2', 'r', 'g', 'b', 'a', 'mix')
            for name in keys:
                desc = ai.AiNodeEntryLookUpParameter(ai.AiNodeGetNodeEntry(n), name)
                if not desc or not ai.AiNodeIsLinked(n, name):
                    continue
                link, _ = self.link(n, name)
                if link:
                    stack.append(link)
                    continue
                suffixes = {ai.AI_TYPE_RGBA: 'rgba', ai.AI_TYPE_RGB: 'rgb',
                            ai.AI_TYPE_VECTOR: 'xyz'}.get(ai.AiParamGetType(desc), '')
                for ch in suffixes:
                    link, _ = self.link(n, name+'.'+ch)
                    if link:
                        stack.append(link)
        if candidate is None:
            raise Unsupported('no stepped input')
        return candidate


def _field_data(graph, root, matrix, directory, upload, alpha_sources=None):
    ai = graph.ai
    ramp = graph.step(root)
    if not 0 < graph.count <= 2048*_WIDTH:
        raise Unsupported('vertex address range')
    coeff = graph.read(ramp, 'input', 0, True)
    if not any(np.ndim(x) for x in coeff.values()):
        raise Unsupported('no varying data')
    positions = loader._arnold_array_to_numpy(ai, ai.AiNodeGetArray(ramp, 'position'), np.float32)
    colors = loader._arnold_array_to_numpy(ai, ai.AiNodeGetArray(ramp, 'color'), np.float32, 3)
    if (positions is None or colors is None or not 2 <= len(positions) <= 4
            or len(colors) != len(positions) or np.any(np.diff(positions) <= 0)
            or np.any(positions < 0.) or np.any(positions > 1.)):
        raise Unsupported('ramp layout')
    # Rows of 512 source vertices. These coordinates and the texture ids
    # are integers exactly representable in the existing half-float layout.
    tex = np.zeros((1+(graph.count+_WIDTH-1)//_WIDTH, 3*_WIDTH, 4), np.float32)
    tex[0, 0, :3] = graph.direction or (0., 1., 0.)
    tex[0, 1] = 2.
    tex[0, 1, :len(positions)-1] = positions.flatten()[1:]
    tex[0, 3:6, :3] = np.linalg.inv(matrix[:3, :3]).T
    block = tex[1:].reshape(-1, 12)[:graph.count]
    for i, term in enumerate(_TERMS):
        block[:, i] = coeff.get(term, 0.)
    if not np.isfinite(tex).all() or np.max(np.abs(tex)) > 65504:
        raise Unsupported('coefficient range')
    variants = {}
    for i, rgb in enumerate(colors):
        color = tuple(map(float, rgb)) + (1.,)
        if color not in variants:
            evaluated = {_addr(ramp): (color, None)}
            value, array = loader._eval_arnold_node(ai, root, directory, evaluated)
            if array is None:
                array = np.array(value, np.float32).reshape(1, 1, 4)
            for key, coverage in (alpha_sources or {}).items():
                size = array.shape[0]
                if (key not in evaluated or size < 4 or size & (size-1)
                        or array.shape != (size, size, 4) or coverage.shape != (size, size, 1)):
                    continue
                from . import toon_viewport
                array = toon_viewport._band_mip_atlas(array, coverage)
                tex[0, 0, 3] = 1.
                break
            tid = upload(array, 'band%d' % i)
            if not 0 <= tid <= 2048:
                raise Unsupported('texture capacity')
            variants[color] = tid
        tex[0, 2, i] = variants[color]
    meta = upload(tex, 'emission_field')
    if meta < 0:
        raise Unsupported('metadata capacity')
    return meta, int(tex[0, 2, 0])



_noise_gradients = None


def _uv_gradients(ai, sample):
    """One shared integer lattice for all placements using scalar UV noise.

    The SDK is queried only at load time. A forward difference of 2**-13
    is representable across this entire lattice. At integer coordinates the
    derivatives are integral, so rounding removes the small sampling error.
    """
    global _noise_gradients
    if _noise_gradients is None:
        delta = 2.**-13
        vector = ai.AtVector2
        data = np.zeros((256, 256, 4), np.float32)
        for axis in (0, 1):
            dx, dy = (delta, 0.) if axis == 0 else (0., delta)
            slopes = np.fromiter((sample(vector(x+dx, y+dy), 1, 0., 1.92)
                                  for y in range(256) for x in range(256)),
                                 np.float32, count=65536) / delta
            rounded = np.rint(slopes)
            if np.max(np.abs(slopes-rounded)) > 1.e-4 or np.max(np.abs(rounded)) > 1:
                raise Unsupported('UV noise basis')
            data[..., axis] = rounded.reshape(256, 256)
        _noise_gradients = data
    return _noise_gradients


def _projected_offset(graph, node, info, upload):
    """Move a shared noise-driven UV offset before the texture wrap.

    Only commute the transform through a custom ramp with a single UV
    source. Other networks keep their ordinary bounded texture bake.
    """
    ai = graph.ai
    if (graph.kind(node) not in ('ramp_rgb', 'ramp_float') or
            ai.AiNodeGetStr(node, 'type') != 'custom'):
        return None
    transform, _ = graph.link(node, 'input')
    if not transform or graph.kind(transform) != 'uv_transform':
        return None
    source, _ = graph.link(transform, 'passthrough')
    if (not source or graph.kind(source) != 'ramp_float' or
            ai.AiNodeGetStr(source, 'type') not in ('u', 'v') or
            ai.AiNodeGetStr(transform, 'uvset') or
            any(ai.AiNodeGetStr(transform, 'wrap_frame_' + k) != 'periodic' for k in 'uv') or
            any(ai.AiNodeIsLinked(transform, k) for k in ('repeat', 'rotate', 'rotate_frame')) or
            any(ai.AiNodeGetFlt(transform, k) != 0 for k in ('rotate', 'rotate_frame'))):
        return None
    repeat = ai.AiNodeGetVec2(transform, 'repeat')
    offset = ai.AiNodeGetVec2(transform, 'offset')
    if (repeat.x, repeat.y, offset.x, offset.y) != (1., 1., 0., 0.):
        return None
    delta = np.zeros(4, np.float32)
    noise = None
    for i, key in enumerate(('offset.x', 'offset.y')):
        child, component = graph.link(transform, key)
        if not child:
            continue
        if (not 0 <= component < 3 or (noise and _addr(noise) != _addr(child))
                or graph.kind(child) != 'noise'):
            return None
        noise = child
        comp = 'rgb'[component]
        lo, hi = (getattr(ai.AiNodeGetRGB(child, k), comp) for k in ('color1', 'color2'))
        delta[i] = ai.AiNodeGetFlt(child, 'amplitude') * (hi - lo)
        delta[i+2] = lo
    if (not noise or ai.AiNodeGetInt(noise, 'octaves') != 1 or
            ai.AiNodeGetFlt(noise, 'distortion') != 0):
        return None
    sample = loader._scalar_uv_noise(ai, noise)
    if sample is None:
        return None
    scale = ai.AiNodeGetVec(noise, 'scale')
    origin = ai.AiNodeGetVec(noise, 'offset')
    mapping = np.array([scale.x, scale.y, origin.x, origin.y], np.float32)
    if not np.all(np.abs([mapping, delta]) <= 65504):
        return None
    tid = upload(_uv_gradients(ai, sample), 'uv_gradients')
    if not 0 <= tid < 2048:
        return None
    info[0, 3] = tid + 1
    info[1] = mapping.astype(np.float16)
    info[6] = mapping - info[1]
    info[7] = delta
    return _addr(transform)


def _layer_entries(graph, layer):
    ai = graph.ai
    entries = []
    for i in range(1, 9):
        if not ai.AiNodeGetBool(layer, 'enable%d' % i):
            continue
        if ai.AiNodeGetStr(layer, 'operation%d' % i) != 'overwrite':
            raise Unsupported('layer operation')
        for name in ('input%d' % i, 'mix%d' % i):
            node, channel = graph.link(layer, name)
            if not node and ai.AiNodeIsLinked(layer, name):
                raise Unsupported('component assembly')
            entries.append((layer, name, node, channel, None))
    if not entries:
        raise Unsupported('no layers')
    return entries


def _planar(graph, node):
    ai = graph.ai
    if (ai.AiNodeGetStr(node, 'projection_type') != 'planar' or
            ai.AiNodeGetBool(node, 'clamp') or ai.AiNodeIsLinked(node, 'P')):
        raise Unsupported('projection type')
    space = ai.AiNodeGetStr(node, 'coord_space').lower()
    if (space != 'world' and (space != 'pref' or
            ai.AiNodeLookUpUserParameter(graph.mesh, ai.AiNodeGetStr(node, 'pref_name')))):
        raise Unsupported('projection space')
    axes = loader._arnold_node_matrix(ai, node)[:, :2].T
    source, component = graph.link(node, 'projection_color')
    if not source or component >= 0:
        raise Unsupported('projection input')
    return source, axes


def _expand_base(graph, entries):
    """A full-weight overwrite at the bottom starts with black in both stacks.

    The inner colors and masks may use different rotations, so projecting
    the already composited unit tile would repeat the wrong pattern.
    """
    ai = graph.ai
    layer, _, node, component, _ = entries[0]
    if (not node or component >= 0 or graph.kind(node) != 'uv_projection' or
            entries[1][2] or graph.value(layer, entries[1][1], 0) != 1):
        return entries
    source, axes = _planar(graph, node)
    if graph.kind(source) != 'layer_rgba' or ai.AiNodeGetBool(source, 'clamp'):
        return entries
    try:
        inner = _layer_entries(graph, source)
    except Unsupported:
        return entries
    if (len(inner)+len(entries)-2 > 16 or
            any(n and graph.kind(n) == 'uv_projection' for _, _, n, _, _ in inner)):
        return entries
    return [(p, k, n, c, axes) for p, k, n, c, _ in inner] + entries[2:]


def _texture_transform(graph, node):
    """Look through pointwise remaps for a single shared UV transform."""
    ai = graph.ai
    pending, seen, found = [node], set(), {}
    while pending:
        child = pending.pop()
        key = _addr(child)
        if key in seen:
            continue
        if len(seen) >= 64:
            return None
        seen.add(key)
        kind = graph.kind(child)
        if kind == 'uv_transform':
            src, channel = graph.link(child, 'passthrough')
            if (not src or graph.kind(src) != 'image' or channel >= 0 or
                    ai.AiNodeGetStr(child, 'uvset') or
                    any(ai.AiNodeGetStr(child, 'wrap_frame_' + k) != 'periodic' for k in 'uv') or
                    any(ai.AiNodeIsLinked(child, k) for k in ('repeat', 'offset', 'rotate', 'rotate_frame')) or
                    ai.AiNodeGetFlt(child, 'rotate_frame') != 0):
                return None
            found[key] = child, src
            continue
        if kind in ('ramp_float', 'ramp_rgb'):
            if ai.AiNodeGetStr(child, 'type') != 'custom':
                return None
        elif kind not in ('color_convert', 'range'):
            return None
        source, _ = graph.link(child, 'input')
        if source:
            pending.append(source)
        elif kind in ('color_convert', 'range'):
            for k in 'rgb':
                source, _ = graph.link(child, 'input.' + k)
                if source:
                    pending.append(source)
    return next(iter(found.values())) if len(found) == 1 else None


def _project_uv(axes, repeat, offset, angle):
    # uv = (axes * P + 1)/2. The frame is transformed first, then
    # repeat and offset, then a rotation about the texture centre.
    r = np.deg2rad(angle)
    c, s = np.cos(r), np.sin(r)
    out = axes.astype(np.float64) * np.asarray(repeat)[:, None]
    out[:, 3] += np.asarray(repeat) + 2*np.asarray(offset) - 1
    return np.array([[c, -s], [s, c]]) @ out


def _project_layers(graph, root, directory, upload):
    """Retain independent spaces for colors and masks on overwrite layers."""
    ai = graph.ai
    entries = _layer_entries(graph, root)
    if not any(node and graph.kind(node) == 'uv_projection' for _, _, node, _, _ in entries):
        raise Unsupported('UV only')
    entries = _expand_base(graph, entries)
    table = np.zeros((1+len(entries), 8, 4), np.float32)
    table[0, 0, :2] = len(entries)//2, int(ai.AiNodeGetBool(root, 'clamp'))
    cache = {}
    first = None
    for row, (parent, name, node, channel, axes) in enumerate(entries, 1):
        info = table[row]
        info[0, :2] = -1, channel
        if not node:
            info[1, :] = [graph.value(parent, name, i) for i in range(4)]
            continue
        local_cache = cache
        res = 512
        if graph.kind(node) == 'uv_projection':
            node, axes = _planar(graph, node)
        if axes is not None:
            shifted = _projected_offset(graph, node, info, upload)
            affine = None if shifted else _texture_transform(graph, node)
            if shifted:
                local_cache = {'projected_offset': shifted}
            elif affine:
                transform, image = affine
                repeat = ai.AiNodeGetVec2(transform, 'repeat')
                offset = ai.AiNodeGetVec2(transform, 'offset')
                axes = _project_uv(axes, (repeat.x, repeat.y), (offset.x, offset.y),
                                   ai.AiNodeGetFlt(transform, 'rotate'))
                res = 1024
                image_value = loader._eval_arnold_node(ai, image, directory, {}, bake_res=res)
                local_cache = {_addr(transform): image_value}
            # High and residual halves prevent drift far from the origin.
            if not np.all(np.abs(axes) <= 65504):
                raise Unsupported('projection range')
            info[0, 2] = 1
            info[2:4] = axes.astype(np.float16)
            info[4:6] = axes - info[2:4]
        value, array = loader._eval_arnold_node(ai, node, directory, local_cache, bake_res=res)
        if array is None:
            info[0, 3] = 0
            info[1] = value
        else:
            tid = upload(array, 'proj_%d_%s' % (row, name))
            if not 0 <= tid < 2048:
                raise Unsupported('texture capacity')
            info[0, 0] = tid
            if first is None:
                first = tid
    if first is None:
        raise Unsupported('no spatial variation')
    meta = upload(table, 'emission_layers')
    if meta < 0:
        raise Unsupported('metadata capacity')
    return meta, first


def apply(ai, root, cache, directory, upload, material):
    mesh, vertices, matrix = cache['projection_mesh']
    graph = _Graph(ai, mesh, len(vertices))
    try:
        if graph.kind(root) == 'layer_rgba':
            meta, first = _project_layers(graph, root, directory, upload)
            material.flags |= PROJECTED
        else:
            meta, first = _field_data(graph, root, matrix, directory, upload, cache.get("alpha_sources"))
            material.flags |= FIELD
            cache['field_width'] = _WIDTH
        material.pad2 = meta
        material.emissionTexIdx = first
        material.emissionColor[:] = (1., 1., 1.)
        return True
    except (Unsupported, np.linalg.LinAlgError):
        return False
    finally:
        graph.evaluate.cache_clear()
        graph.user.cache_clear()
