"""Compile an Arnold ramp coordinate into a bias and per-color-set RGB weights."""
from functools import cache

import numpy as np


_MAX_SETS = 8
_BASIS = np.eye(1 + 3 * _MAX_SETS)
_CHANNELS = dict(zip('RGBXYZ', (0, 1, 2, 0, 1, 2)))


def _uniform(value):
    if value[1:].any():
        raise ValueError('Expected a shape constant')
    return float(value[0])


def _multiply(a, b):
    # At most one operand may depend on vertex colors.
    return a * _uniform(b) if a[1:].any() else a[0] * b


class _Graph:
    """Share topology and plug reads across shapes for one compilation only."""

    def __init__(self, tv):
        self.tv = tv
        self.source = cache(tv._source_node)
        self.number = cache(tv._get_float)
        self.kind = cache(tv._om_type)
        self.color = cache(tv._get_rgb)
        self.attribute = cache(tv.cmds.getAttr)
        self.names = []


class _Shape:
    def __init__(self, graph, path):
        self.graph = graph
        self.path = path
        self.values = {}
        self.active = set()
        self.defaults = {}
        self.vectors = {}

    def read(self, node, attr, index=None, channels='RGB', final=False):
        """Read one scalar, following either a compound or a child connection."""
        source, plug = self.graph.source(node, attr)
        if not source and index is not None:
            attr += channels[index]
            source, plug = self.graph.source(node, attr)
        if not source:
            return _BASIS[0] * self.graph.number(node, attr)
        if plug in ('outColor', 'outValue', 'output'):
            channel = index if index is not None else 0
        elif plug[:-1] in ('outColor', 'outValue', 'output') and plug[-1] in _CHANNELS:
            channel = _CHANNELS[plug[-1]]
        else:
            raise ValueError('Unsupported output')
        key = (source, channel, final)
        if key not in self.values:
            if key in self.active or len(self.active) >= 64:
                raise ValueError('Cyclic or excessive field graph')
            self.active.add(key)
            try:
                self.values[key] = self.evaluate(source, channel, final)
            finally:
                self.active.remove(key)
        return self.values[key]

    def user_color(self, node):
        graph = self.graph
        name = graph.attribute(node + '.colorAttrName')
        default = graph.color(node, 'defaultValue')
        if not name:
            return np.outer(default, _BASIS[0])
        attr = 'mtoa_constant_' + name
        if graph.tv._attr_exists(self.path, attr):
            return np.outer(graph.tv._get_rgb(self.path, attr, default), _BASIS[0])
        if name not in graph.names:
            if len(graph.names) == _MAX_SETS:
                raise ValueError('Too many color sets')
            graph.names.append(name)
        if self.defaults.setdefault(name, default) != default:
            raise ValueError('Conflicting missing-color defaults')
        start = 1 + 3 * graph.names.index(name)
        return _BASIS[start:start + 3]

    def transform(self, node):
        graph = self.graph
        if tuple(graph.number(node, a) for a in ('from', 'to', 'type')) != (0, 1, 1):
            raise ValueError('Expected a world-to-object vector')
        om = graph.tv.om
        selected = om.MSelectionList()
        selected.add(self.path)
        inverse = selected.getDagPath(0).inclusiveMatrixInverse()
        vector = om.MVector(*(_uniform(self.read(node, 'input', i, 'XYZ')) for i in range(3)))
        vector = vector * inverse
        if graph.number(node, 'normalize'):
            vector = vector.normal()
        return np.outer(tuple(vector), _BASIS[0])

    def evaluate(self, node, i, final):
        kind = self.graph.kind(node)
        read = self.read
        if kind in ('aiUserDataColor', 'aiSpaceTransform'):
            if node not in self.vectors:
                self.vectors[node] = (self.user_color(node) if kind == 'aiUserDataColor'
                                      else self.transform(node))
            return self.vectors[node][i]
        if kind == 'aiDot':
            return sum(_multiply(read(node, 'input1', j, 'XYZ'), read(node, 'input2', j, 'XYZ'))
                       for j in range(3))
        if kind in ('aiAdd', 'aiSubtract', 'aiMultiply'):
            a, b = read(node, 'input1', i), read(node, 'input2', i)
            if kind == 'aiMultiply':
                return _multiply(a, b)
            return a + b if kind == 'aiAdd' else a - b
        if kind == 'multiplyDivide':
            op = self.graph.number(node, 'operation')
            a = read(node, 'input1', i, 'XYZ', final and op == 0)
            if op == 0:
                return a
            b = read(node, 'input2', i, 'XYZ')
            if op == 1:
                return _multiply(a, b)
            if op == 2 and _uniform(b) != 0:
                return a / b[0]
            if op == 3:
                return _BASIS[0] * np.power(_uniform(a), _uniform(b))
        if kind == 'aiFloatToRgba':
            return read(node, 'rgb'[i], final=final)
        if kind == 'blendColors':
            weight = read(node, 'blender')
            # A switch selecting a single branch preserves its terminal clamp.
            if not weight[1:].any() and weight[0] in (0, 1):
                return read(node, 'color1' if weight[0] else 'color2', i, final=final)
            a, b = read(node, 'color1', i), read(node, 'color2', i)
            return b + _multiply(weight, a - b)
        if kind == 'clamp' and final:
            if _uniform(read(node, 'min', i)) == 0 and _uniform(read(node, 'max', i)) == 1:
                # The shader saturates the interpolated field at the ramp input.
                return read(node, 'input', i)
        raise ValueError('Unsupported or nonlinear field')


def compile_fields(tv, ramp, paths):
    """Return common names and float32 rows [bias, (weights, fallback RGB)...].

    Each row follows the supplied shape path order. Return None if the graph
    cannot be represented exactly before the final [0, 1] clamp.
    """
    if not ramp or not paths:
        return None
    graph = _Graph(tv)
    rows = np.zeros((len(paths), 1 + 6 * _MAX_SETS), dtype=np.float32)
    try:
        if graph.kind(ramp) != 'aiRampRgb' or not graph.source(ramp, 'input')[0]:
            return None
        with np.errstate(invalid='raise', over='raise', divide='raise'):
            for row, path in zip(rows, paths):
                shape = _Shape(graph, path)
                value = shape.read(ramp, 'input', final=True)
                row[0] = value[0]
                fields = row[1:].reshape(_MAX_SETS, 6)
                fields[:, :3] = value[1:].reshape(_MAX_SETS, 3)
                for name, default in shape.defaults.items():
                    fields[graph.names.index(name), 3:] = default
    except (ArithmeticError, RuntimeError, TypeError, ValueError):
        return None
    if not graph.names or not np.isfinite(rows).all():
        return None
    return graph.names, np.ascontiguousarray(rows[:, :1 + 6 * len(graph.names)])
