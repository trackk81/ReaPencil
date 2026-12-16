"""Lower a bounded numeric subset of OSL to ReaPencil's per-hit GPU program.

The parser only consumes tokens and emits expressions. Unsupported constructs
raise Unsupported so the caller can report unsupported ports explicitly.
"""
import json
import math
from numbers import Real
from typing import NamedTuple

from .osl_expression import _tokens, _NAME, _TYPES, _TRIPLES, _CONSTANTS, _PRECEDENCE


class Unsupported(ValueError):
    """The requested program cannot be represented faithfully on the GPU."""


class Texture(NamedTuple):
    index: int
    channel: int | None = None


class GraphInput(NamedTuple):
    """Per-hit Maya graph result. Scalar outputs already occupy all three lanes."""
    index: int
    scalar: bool = False


class Link(NamedTuple):
    """One selected output of a connected, embedded numeric OSL program."""
    code: str
    bindings: dict
    output: str
    channel: int | None = None


class _Value(NamedTuple):
    kind: str
    node: int
    integer: int | None = None  # exact, known integer for indices and unrolling


_GLOBALS = {'P': (3, 'point'), 'N': (4, 'normal'), 'I': (5, 'vector'),
            'Ng': (6, 'normal'), 'u': (7, 'float'), 'v': (8, 'float')}
_BINARY = {'+': 10, '-': 11, '*': 12, '/': 13, '<': 43, '<=': 44,
           '>': 45, '>=': 46, '==': 47, '!=': 48}
_UNARY = {'abs': 19, 'fabs': 19, 'sqrt': 20, 'floor': 21, 'ceil': 22,
          'sin': 23, 'cos': 24, 'tan': 25, 'exp': 26, 'log': 27, 'sign': 28,
          'radians': 57, 'degrees': 58, 'atan': 59, 'asin': 67, 'acos': 68,
          'trunc': 69, 'round': 70, 'log2': 71, 'exp2': 72, 'log10': 80,
          'inversesqrt': 81, 'sinh': 82, 'cosh': 83, 'tanh': 84}
_COMPONENTWISE = {'mod': (14, 2), 'pow': (16, 2), 'min': (17, 2), 'max': (18, 2),
                  'mix': (34, 3), 'clamp': (35, 3), 'smoothstep': (36, 3),
                  'step': (37, 2), 'atan2': (66, 2), 'fmod': (85, 2)}
_VECTOR = {'dot': (29, 2, 'float'), 'cross': (30, 2, 'vector'),
           'length': (31, 1, 'float'), 'normalize': (32, 1, 'vector'),
           'distance': (33, 2, 'float'), 'luminance': (55, 1, 'float'),
           'reflect': (56, 2, 'vector')}
_ZERO = (0., 0., 0.)
_MAX_EXPRESSIONS = 1024


def _check(condition, reason='unsupported OSL expression'):
    if not condition:
        raise Unsupported(reason)


def _scalar(x):
    _check(x.kind not in _TRIPLES, 'expected scalar')
    return x


def _kind(args):
    return next((v.kind for v in args if v.kind in _TRIPLES),
                'color' if any(v.kind == 'texture' for v in args) else 'float')


def _allocate_graph(nodes, order, targets):
    """Stream Maya loads near their uses, reusing the 16 GPU registers.

    A capture can produce the base value and both differences together. Load
    these siblings consecutively if there is room. Under pressure only graph
    leaves can be discarded and requested again; arithmetic stays live.
    """
    groups = {}
    steps = []
    for index in order:
        op, args, literal = nodes[index]
        if op == 98:
            groups.setdefault(literal[0], []).append(index)
        else:
            steps.append((index, args))
    for group in groups.values():
        group.sort(key=lambda i: nodes[i][2][1])

    # Store all outputs together. A direct graph output may itself require
    # reloading, but no load may be inserted after a normal or color store.
    steps.append((None, tuple(index for _, index in targets)))
    uses = {i: [] for i in order}
    for pc in reversed(range(len(steps))):
        for arg in set(steps[pc][1]):
            uses[arg].append(pc)

    registers, free = {}, list(reversed(range(16)))
    result = []

    def reserve(count, protected=()):
        while len(free) < count:
            # Keep the inputs used soonest. All current operands must coexist
            # until their read, including repeated operands of the same op.
            candidates = (i for i in registers if nodes[i][0] == 98 and i not in protected)
            victim = max(candidates, key=lambda i: uses[i][-1], default=None)
            _check(victim is not None, 'GPU register limit')
            free.append(registers.pop(victim))

    for index, args in steps:
        unique = dict.fromkeys(args)
        missing = [i for i in unique if i not in registers]
        if missing:
            reserve(len(missing), unique)
            spare = len(free) - len(missing)
            for source in dict.fromkeys(nodes[i][2][0] for i in missing):
                for i in groups[source]:
                    if i in registers or not uses[i]:
                        continue
                    if i not in unique:
                        if not spare:
                            continue
                        spare -= 1
                    dst = registers[i] = free.pop()
                    result.append((98, dst, 0, 0, 0, *nodes[i][2]))

        reads = [registers[arg] for arg in args]
        if index is None:
            result.extend((100 + target, 0, reg, 0, 0, *_ZERO)
                          for (target, _), reg in zip(targets, reads))
            break
        for arg in unique:
            uses[arg].pop()
            if not uses[arg]:
                free.append(registers.pop(arg))
        reserve(1)
        dst = registers[index] = free.pop()
        op, _, literal = nodes[index]
        result.append((op, dst, *reads, *([0] * (3 - len(reads))), *literal))

    _check(len(result) <= _MAX_EXPRESSIONS, 'GPU instruction limit')
    return tuple(result)


def _allocate(nodes, targets):
    """Prune unused expressions, then free each register on its last read."""
    # Walk dependencies depth first to load uniforms near their first use,
    # so a shader with twenty parameters can fit into sixteen registers.
    order = {}
    stack = [(idx, False) for _, idx in reversed(targets)]
    while stack:
        idx, expanded = stack.pop()
        if idx not in order:
            if expanded:
                order[idx] = None
            else:
                stack.append((idx, True))
                stack.extend((arg, False) for arg in reversed(nodes[idx][1]))
    # Only a live Maya graph uses the streamed material layout. A disconnected
    # or unused input must not lift the ordinary OSL program's instruction cap.
    if any(nodes[i][0] == 98 for i in order):
        return _allocate_graph(nodes, order, targets)
    _check(len(order) + len(targets) <= 128, 'GPU instruction limit')
    used = [(i, *nodes[i]) for i in order]
    used.extend((None, 100 + target, (index,), _ZERO) for target, index in targets)
    last = {arg: pc for pc, (_, _, args, _) in enumerate(used) for arg in args}
    registers, free = {}, list(reversed(range(16)))
    result = []
    for pc, (index, op, args, literal) in enumerate(used):
        reads = [registers[arg] for arg in args]
        for arg in dict.fromkeys(args):
            if last[arg] == pc:
                free.append(registers.pop(arg))
        dst = 0
        if index is not None:
            _check(free, 'GPU register limit')
            dst = registers[index] = free.pop()
        result.append((op, dst, *reads, *([0] * (3 - len(reads))), *literal))
    return tuple(result)


class _Graph:
    """Share dataflow nodes across shader scopes, including named links."""

    def __init__(self, texture_lookup):
        self.texture_lookup = texture_lookup
        self.textures = {}
        self.nodes = []
        self.intern = {}
        self.cache = {}
        self.gradients = ({}, {})
        self.depth = 0

    def parse(self, code, bindings):
        _check(isinstance(bindings, dict), 'shader bindings')
        _check(isinstance(code, str) and len(code) <= 32768, 'source size')
        key = (code, id(bindings))
        if key in self.cache:
            _check(self.cache[key] is not None, 'cyclic shader graph')
            return self.cache[key]
        _check(self.depth < 8 and len(self.cache) < 32, 'shader graph limit')
        self.cache[key] = None
        self.depth += 1
        shader = _Compiler(self, code, bindings)
        shader.parse()
        self.depth -= 1
        self.cache[key] = shader
        return shader


class _Gradient:
    """Expand one requested screen derivative into the existing numeric DAG.

    Differentiate each expression once per axis, including upstream Links.
    The allocator can then prune values that the derivative no longer needs.
    All virtual registers have three lanes. Intermediate expressions here
    use raw lane-wise operations and recover the OSL type at the call site.
    """

    def __init__(self, shader, axis):
        self.shader = shader
        self.axis = axis
        self.cache = shader.graph.gradients[axis]
        self.zero = shader.constant(0.)
        self.one = shader.constant(1.)

    def op(self, code, *args, literal=_ZERO):
        # Fold derivative zeros locally. This keeps e.g. D(P*scale+offset)
        # independent of large translations and never subtracts two points.
        z = self.zero
        if code in (10, 11) and args[1] == z:
            return args[0]
        if code == 10 and args[0] == z:
            return args[1]
        if code in (12, 29, 30) and z in args:
            return z
        if code == 12 and self.one in args:
            return args[1] if args[0] == self.one else args[0]
        if code == 13 and (args[0] == z or args[1] == self.one):
            return args[0]
        return self.shader.emit(code, 'float', *args, literal=literal)

    def of(self, index):
        if index not in self.cache:
            self.cache[index] = self.rule(index)
        return self.cache[index]

    def rule(self, index):
        code, inputs, literal = self.shader.nodes[index]
        _check(not 90 <= code <= 97, 'nested screen derivative')
        value = _Value('float', index)
        emit, z, one = self.op, self.zero, self.one
        if code in (3, 4, 5):  # P, N, I
            return emit(90 + 2 * (code - 3) + self.axis)
        if code in (7, 8):  # u and v share one differential load
            return emit(39 + code - 7, emit(96 + self.axis))
        if code == 98:
            # The GPU evaluates the Maya graph at the hit and neighbouring samples.
            # Ask for its difference directly, even if the base load is dead.
            _check(literal[1] == 0., 'nested screen derivative')
            return emit(98, literal=(literal[0], 1. + self.axis, 0.))
        if code == 2:  # Maya image input, optional channel swizzle
            _check(not inputs, 'nested screen derivative')
            texel = emit(2, emit(96 + self.axis), literal=(*literal[:2], 1.))
            return emit(11, texel, value)
        # Piecewise constants include Ng (constant within the triangle),
        # backfacing(), comparisons, integer casts and cellnoise.
        if code in (1, 6, 9, 21, 22, 28, 37, 43, 44, 45, 46, 47, 48, 49,
                    52, 69, 70, 73, 74, 86, 87, 88):
            return z

        args = [_Value('float', i) for i in inputs]
        if code == 42:  # condition ? b : c
            return emit(code, args[0], self.of(inputs[1]), self.of(inputs[2]))
        if code == 89:  # select(a, b, condition)
            return emit(code, self.of(inputs[0]), self.of(inputs[1]), args[2])
        derivs = [self.of(i) for i in inputs]
        if all(d == z for d in derivs):
            return z
        if code in (10, 11, 15, 38, 39, 40, 41, 55, 57, 58, 60, 61, 62, 63, 64, 65):
            # A transformed point's differential has no translation.
            return emit({60: 61, 63: 64}.get(code, code), *derivs)

        def mul(a, b):
            return emit(12, a, b)

        def div(a, b):
            return emit(13, a, b)

        def add(a, b):
            return emit(10, a, b)

        def sub(a, b):
            return emit(11, a, b)

        def sq(a):
            return mul(a, a)

        k = self.shader.constant
        a, da = args[0], derivs[0]
        if len(args) > 1:
            b, db = args[1], derivs[1]
        if len(args) > 2:
            c, dc = args[2], derivs[2]
        if code in (12, 29, 30):  # multiply, dot and cross are bilinear
            return add(emit(code, da, b), emit(code, a, db))
        if code == 13:
            return div(sub(da, mul(value, db)), b)
        if code in (14, 85):
            return sub(da, mul(emit(21 if code == 14 else 69, div(a, b)), db))
        if code == 16:
            base = mul(da, mul(b, emit(16, a, sub(b, one))))
            return add(base, mul(db, mul(value, emit(27, a))))
        if code in (17, 18):  # min, max
            return emit(89, db, da, emit(37, a, b) if code == 17 else emit(37, b, a))
        if code == 19:
            return mul(emit(28, a), da)
        if code == 20:
            return div(da, mul(k(2.), value))
        if code == 23:
            return mul(emit(24, a), da)
        if code == 24:
            return mul(emit(15, emit(23, a)), da)
        if code == 25:
            return mul(add(one, sq(value)), da)
        if code in (26, 72):
            return mul(value, da if code == 26 else mul(k(math.log(2)), da))
        if code in (27, 71, 80):
            scale = {27: 1., 71: math.log(2), 80: math.log(10)}[code]
            return div(da, mul(emit(18, a, z), k(scale)))
        if code == 31:
            return div(emit(29, a, da), value)
        if code == 32:
            tangent = sub(da, mul(value, emit(29, value, da)))
            return div(tangent, emit(31, a))
        if code == 33:
            return div(emit(29, sub(a, b), sub(da, db)), value)
        if code == 34:
            return add(emit(34, da, db, c), mul(sub(b, a), dc))
        if code == 35:
            lower = emit(89, db, da, emit(37, b, a))
            return emit(89, dc, lower, emit(37, a, c))
        if code == 36:  # smoothstep with varying edges
            span = emit(18, sub(b, a), z)
            t = emit(35, div(sub(c, a), span), z, one)
            dt = div(sub(sub(dc, da), mul(t, sub(db, da))), span)
            return mul(mul(k(6.), mul(t, sub(one, t))), dt)
        if code == 56:  # reflect(I, N)
            proj = emit(29, a, b)
            dp = add(emit(29, da, b), emit(29, a, db))
            return sub(da, mul(k(2.), add(mul(dp, b), mul(proj, db))))
        if code == 59:
            return div(da, add(one, sq(a)))
        if code == 66:
            return div(sub(mul(b, da), mul(a, db)), add(sq(a), sq(b)))
        if code in (67, 68):
            return div(da if code == 67 else emit(15, da), emit(20, sub(one, sq(a))))
        if code == 76:
            return emit(76, da, b, c)
        if code == 81:
            return mul(k(-.5), mul(da, mul(value, sq(value))))
        if code in (82, 83):
            return mul(emit(83 if code == 82 else 82, a), da)
        if code == 84:
            return mul(sub(one, sq(value)), da)
        if code in (50, 51, 53, 54, 75, 77, 78, 79):
            # Perlin noise, original textures, refraction and HSV have no
            # dual instruction. Take a local one-pixel directional difference
            # at this node only, using this triangle's own coordinate steps.
            offset = [add(v, d) for v, d in zip(args, derivs)]
            return sub(emit(code, *offset, literal=literal), value)
        raise Unsupported('unsupported derivative operand')


class _Compiler:
    def __init__(self, graph, code, bindings):
        self.graph = graph
        self.tokens = _tokens(code)
        _check(self.tokens, 'token limit or lexical error')
        self.bindings = bindings
        self.pos = self.steps = 0
        self.env = {}
        self.types = {}
        self.readonly = set()
        self.nodes = graph.nodes
        self.intern = graph.intern
        self.ports = set()
        self.functions = {}
        self.calls = set()

    def peek(self):
        return self.tokens[self.pos]

    def take(self, expected=None):
        token = self.peek()
        self.steps += 1
        _check(self.steps <= 8192 and token and (expected is None or token == expected),
               'unsupported syntax or statement limit')
        self.pos += 1
        return token

    def accept(self, token):
        if self.peek() != token:
            return False
        self.take()
        return True

    def metadata(self):
        if self.accept('[['):
            while not self.accept(']]'):
                _check(self.take() not in ('[[', ';', '{', '}'))

    def emit(self, op, kind, *args, literal=_ZERO, integer=None):
        node = (op, tuple(v.node for v in args), literal)
        index = self.intern.get(node)
        if index is None:
            _check(len(self.nodes) < _MAX_EXPRESSIONS, 'GPU expression budget')
            index = self.intern[node] = len(self.nodes)
            self.nodes.append(node)
        return _Value(kind, index, integer)

    def constant(self, value, kind='float'):
        values = value if isinstance(value, (tuple, list)) else (value,) * 3
        _check(len(values) == 3 and all(isinstance(v, Real) and abs(v) <= 3.4028234e38
                                         for v in values), 'invalid numeric binding')
        integer = None
        if kind == 'int':
            _check(abs(value) <= 2**24 and int(value) == value, 'inexact GPU integer')
            integer = int(value)
        return self.emit(1, kind, literal=tuple(map(float, values)), integer=integer)

    def cast(self, kind, value):
        _check(isinstance(value, _Value), 'expected numeric value')
        if kind not in _TRIPLES and value.kind == 'texture':
            # The scalar texture overload samples the first channel.
            value = self.emit(39, 'float', value)
        if kind not in _TRIPLES:
            _scalar(value)
        if kind == 'int' and value.kind != 'int':
            op, _, literal = self.nodes[value.node]
            if op == 1:
                return self.constant(math.trunc(literal[0]), 'int')
            return self.emit(69, 'int', value)
        if kind in _TRIPLES and value.kind == 'cell':
            _, (point,), _ = self.nodes[value.node]
            return self.emit(73, kind, _Value('point', point))
        if kind in _TRIPLES:
            _check(value.kind != 'noise', 'unsupported vector noise overload')
        return _Value(kind, value.node, value.integer if kind == 'int' else None)

    def input(self, name, kind, default):
        if name not in self.bindings:
            return self.cast(kind, default)
        value = self.bindings[name]
        if isinstance(value, Link):
            shader = self.graph.parse(value.code, value.bindings)
            return self.cast(kind, shader.output(value.output, value.channel))
        if isinstance(value, GraphInput):
            index, scalar = value
            _check(type(index) is int and 0 <= index < 2**24 and type(scalar) is bool,
                   'invalid Maya graph input')
            result = self.emit(98, 'float' if scalar else 'color', literal=(float(index), 0., 0.))
            return self.cast(kind, result)
        if isinstance(value, Texture):
            index, channel = value
            _check(type(index) is int and 0 <= index < 2**24 and kind != 'int')
            if channel is None:
                _check(kind in _TRIPLES, 'texture scalar channel required')
                channel = -1
            else:
                _check(type(channel) is int and 0 <= channel <= 3)
            return self.emit(2, kind, literal=(float(index), float(channel), 0.))
        _check(kind in _TRIPLES or isinstance(value, Real), 'scalar binding')
        return self.constant(value, kind)

    def read(self, name):
        if name in _GLOBALS:
            return self.emit(*_GLOBALS[name])
        if name in _CONSTANTS:
            return self.constant(_CONSTANTS[name])
        _check(name in self.env, 'unknown or uninitialized name')
        return self.env[name]

    def binary(self, op, x, y):
        if isinstance(x, str) or isinstance(y, str):
            _check(isinstance(x, str) and isinstance(y, str) and op in ('==', '!='),
                   'only static string comparisons are supported')
            return self.constant(int((op == '==') == (x == y)), 'int')
        if op in ('&&', '||'):
            zero = self.constant(0.)
            a = self.emit(48, 'int', _scalar(x), zero)
            b = self.emit(48, 'int', _scalar(y), zero)
            return self.emit(17 if op == '&&' else 18, 'int', a, b)
        if op in ('==', '!='):
            return self.emit(_BINARY[op], 'int', x, y)
        if op in ('<', '<=', '>', '>='):
            return self.emit(_BINARY[op], 'int', _scalar(x), _scalar(y))
        if x.kind == y.kind == 'int':
            a, b = x.integer, y.integer
            if a is None or b is None:
                if op == '%':
                    return self.emit(85, 'int', x, y)
                _check(op in ('+', '-', '*', '/'), 'integer operator')
                value = self.emit(_BINARY[op], 'int', x, y)
                return self.emit(69, 'int', value) if op == '/' else value
            if op in ('/', '%'):
                _check(b != 0)
                div = math.trunc(a / b)
                return self.constant(div if op == '/' else a - div * b, 'int')
            return self.constant({'+': a + b, '-': a - b, '*': a * b}[op], 'int')
        _check(op in _BINARY)
        kind = _kind((x, y))
        if op == '-' and x.kind == y.kind == 'point':
            kind = 'vector'
        return self.emit(_BINARY[op], kind, x, y)

    def choose(self, condition, yes, no):
        _scalar(condition)
        if condition.integer is not None:
            return yes if condition.integer else no
        if yes == no:
            return yes
        _check(isinstance(yes, _Value) and isinstance(no, _Value), 'dynamic strings')
        kind = 'int' if yes.kind == no.kind == 'int' else _kind((yes, no))
        return self.emit(42, kind, condition, yes, no)

    def transform(self, src, dst, value):
        spaces = ('"common"', '"world"', '"object"')
        _check(src in spaces and dst in spaces, 'unsupported coordinate space')
        _check(value.kind in ('point', 'vector', 'normal'))
        if (src == spaces[2]) == (dst == spaces[2]):
            return value
        op = {'point': 60, 'vector': 61, 'normal': 62}[value.kind]
        return self.emit(op + (3 if src == spaces[2] else 0), value.kind, value)

    def noise(self, name, args):
        if args and isinstance(args[0], str):
            _check(name == 'noise')
            name = args.pop(0)[1:-1]
        _check(all(isinstance(x, _Value) for x in args))
        cell = name in ('cell', 'cellnoise')
        signed = name in ('perlin', 'snoise')
        _check(cell or signed or name in ('uperlin', 'noise'), 'noise family')
        if len(args) == 1 and args[0].kind in ('vector', 'point', 'normal'):
            return self.emit(74 if cell else 51 if signed else 50,
                             'cell' if cell else 'noise', *args)
        _check(len(args) == 2)
        return self.emit(52 if cell else 54 if signed else 53,
                         'noise', _scalar(args[0]), _scalar(args[1]))

    def image(self, args):
        _check(len(args) in (3, 5) and isinstance(args[0], str)
               and self.graph.texture_lookup is not None, 'texture arguments')
        path = json.loads(args[0])
        _check(isinstance(path, str) and len(path) <= 4096 and '\0' not in path, 'texture path')
        wrap = 0
        if len(args) == 5:
            _check(args[3] == '"wrap"', 'texture keyword')
            wrap = {'"default"':0, '"black"':0, '"periodic"':1, '"mirror"':2, '"clamp"':3}.get(args[4])
            _check(wrap is not None, 'texture wrap')
        graph = self.graph
        if path not in graph.textures:
            _check(len(graph.textures) < 16, 'texture limit')
            graph.textures[path] = len(graph.textures)
        idx = graph.textures[path]
        return self.emit(75, 'texture', _scalar(args[1]), _scalar(args[2]), literal=(idx, wrap, 0.))

    def call(self, name, args):
        n = len(args)
        if name in self.functions:
            return self.inline(name, args)
        if name == 'backfacing' and n == 0:
            return self.emit(9, 'int')
        if name == 'texture':
            return self.image(args)
        if name == 'transformc' and n in (2,3):
            src, dst = (args[0] if n == 3 else '"rgb"'), args[-2]
            _check(isinstance(args[-1], _Value) and args[-1].kind in _TRIPLES | {'texture'})
            _check(src in ('"rgb"', '"hsv"') and dst in ('"rgb"', '"hsv"'), 'color space')
            if src == dst:
                return self.cast('color', args[-1])
            return self.emit(78 if src == '"hsv"' else 79, 'color', args[-1])
        if name == 'transform':
            _check(n in (2, 3) and isinstance(args[-1], _Value))
            return self.transform(args[0] if n == 3 else '"common"', args[-2], args[-1])
        if name in ('cellnoise', 'noise', 'snoise'):
            return self.noise(name, args)
        if name in _TRIPLES and n and isinstance(args[0], str):
            space = args.pop(0)
            value = self.call(name, args)
            if name == 'color':
                return self.call('transformc', [space, '"rgb"', value])
            return self.transform(space, '"common"', value)
        _check(n and all(isinstance(x, _Value) for x in args))
        if name in ('Dx', 'Dy', 'filterwidth') and n == 1:
            arg = args[0]
            # Preserve the texture overload until the enclosing assignment
            # selects the scalar (red) or color result.
            kind = {'point': 'vector', 'texture': 'texture'}.get(arg.kind, _kind(args))
            if name == 'filterwidth':
                dx, dy = (_Gradient(self, axis).of(arg.node) for axis in (0, 1))
                xx = self.emit(12, kind, dx, dx)
                yy = self.emit(12, kind, dy, dy)
                return self.emit(20, kind, self.emit(10, kind, xx, yy))
            d = _Gradient(self, int(name == 'Dy')).of(arg.node)
            return d._replace(kind=kind)
        if name in _TYPES and n == 1:
            return self.cast(name, args[0])
        if name in _TRIPLES and n == 3:
            fields = tuple(map(_scalar, args))
            if all(self.nodes[x.node][0] == 1 for x in fields):
                return self.constant(tuple(self.nodes[x.node][2][0] for x in fields), name)
            return self.emit(38, name, *fields)
        if name in ('isnan', 'isinf', 'isfinite') and n == 1:
            return self.emit({'isnan':86, 'isinf':87, 'isfinite':88}[name], 'int', _scalar(args[0]))
        if name == 'log' and n == 2:
            return self.binary('/', self.call('log', args[:1]), self.call('log', args[1:]))
        if name == 'hypot' and n in (2,3):
            return self.emit(31, 'float', self.emit(38, 'vector', *map(_scalar, args),
                                                     *([self.constant(0.)] if n == 2 else [])))
        if name == 'faceforward' and n in (2, 3):
            _check(all(x.kind in _TRIPLES for x in args))
            return self.emit(76, 'vector', args[0], args[1], args[2] if n == 3 else self.read('Ng'))
        if name == 'refract' and n == 3:
            _check(all(x.kind in _TRIPLES for x in args[:2]))
            return self.emit(77, 'vector', args[0], args[1], _scalar(args[2]))
        if name in _UNARY and n == 1:
            return self.emit(_UNARY[name], _kind(args), *args)
        if name in _VECTOR:
            op, arity, kind = _VECTOR[name]
            _check(n == arity and all(x.kind in _TRIPLES or x.kind == 'texture' for x in args))
            return self.emit(op, kind, *args)
        if name in _COMPONENTWISE:
            op, arity = _COMPONENTWISE[name]
            _check(n == arity)
            return self.emit(op, _kind(args), *args)
        if name == 'select' and n == 3:
            if args[2].kind in _TRIPLES:
                return self.emit(89, _kind(args), *args)
            return self.choose(args[2], args[1], args[0])
        raise Unsupported('unsupported OSL function or arguments: ' + name)

    def component(self, depth=0):
        if self.accept('['):
            index = self.expr(depth + 1).integer
            _check(index in (0, 1, 2), 'dynamic or invalid component')
            self.take(']')
            return index
        if self.accept('.'):
            field = self.take()
            _check(len(field) == 1 and field in 'rgbxyz')
            return 'rgbxyz'.index(field) % 3
        return None

    def prefix(self, depth):
        t = self.take()
        if t.startswith('"'):
            return t
        if t in ('+', '-', '!'):
            x = self.expr(depth + 1, 7)
            if t == '!':
                return self.emit(49, 'int', x)
            if t == '+':
                return x
            if x.integer is not None:
                return self.constant(-x.integer, 'int')
            op, _, literal = self.nodes[x.node]
            if op == 1 and x.kind == 'float':
                return self.constant(-literal[0])
            return self.emit(15, 'float' if x.kind == 'cell' else x.kind, x)
        if t == '(':
            if self.peek() in _TYPES and self.tokens[self.pos + 1] == ')':
                kind = self.take()
                self.take(')')
                return self.cast(kind, self.expr(depth + 1, 7))
            value = self.expr(depth + 1)
            self.take(')')
            return value
        if t[0].isdigit() or t[0] == '.':
            _check(len(t) <= 64)
            return self.constant(int(t), 'int') if t.isdigit() else self.constant(float(t))
        _check(_NAME.fullmatch(t))
        if not self.accept('('):
            return self.read(t)
        args = []
        if not self.accept(')'):
            while True:
                _check(len(args) < 12)
                args.append(self.expr(depth + 1))
                if not self.accept(','):
                    break
            self.take(')')
        return self.call(t, args)

    def expr(self, depth=0, precedence=0):
        _check(depth < 32, 'expression depth')
        value = self.prefix(depth)
        component = self.component(depth)
        if component is not None:
            _check(value.kind in _TRIPLES or value.kind == 'texture')
            value = self.emit(39 + component, 'float', value)
        while _PRECEDENCE.get(self.peek(), -1) >= precedence:
            op = self.take()
            right = self.expr(depth + 1, _PRECEDENCE[op] + 1)
            value = self.binary(op, value, right)
        if not precedence and self.accept('?'):
            yes = self.expr(depth + 1)
            self.take(':')
            value = self.choose(value, yes, self.expr(depth + 1))
        return value

    def declare(self, kind):
        name = self.take()
        # Read-only shader inputs do not consume writable local storage.
        # The existing lexical and expression limits still account for them.
        _check(kind in _TYPES and _NAME.fullmatch(name) and len(self.types) - len(self.readonly) < 96)
        _check(name not in self.types and name not in _GLOBALS and name not in _CONSTANTS)
        self.types[name] = kind
        return name

    def assignment(self):
        name = self.take()
        _check(name in self.types and name not in self.readonly, 'not writable')
        index = self.component()
        op = self.take()
        _check(op in ('=', '+=', '-=', '*=', '/='))
        value = self.expr()
        kind = self.types[name]
        if index is not None:
            _check(kind in _TRIPLES)
            fields = [self.emit(39 + i, 'float', self.read(name)) for i in range(3)]
            fields[index] = _scalar(value) if op == '=' else self.binary(op[0], fields[index], _scalar(value))
            value = self.emit(38, kind, *fields)
        elif op != '=':
            value = self.binary(op[0], self.read(name), value)
        self.env[name] = self.cast(kind, value)

    def scoped(self, depth):
        previous = self.types.copy()
        self.statement(depth + 1)
        self.types = previous
        self.env = {k: v for k, v in self.env.items() if k in previous}

    def branch(self, depth):
        self.take('(')
        condition = _scalar(self.expr())
        self.take(')')
        original = self.env.copy()
        self.scoped(depth)
        yes = self.env
        self.env = original
        if self.accept('else'):
            self.scoped(depth)
        no = self.env
        self.env = {k: self.choose(condition, yes[k], no[k]) for k in yes if k in no}

    def loop(self, depth):
        # Only induction variables with statically known bounds and unit
        # steps qualify. There is no loop or user-controlled jump in the VM.
        self.take('(')
        self.take('int')
        index = self.declare('int')
        self.take('=')
        start = self.expr().integer
        self.take(';')
        self.take(index)
        relation = self.take()
        bound = self.pos
        stop = self.expr().integer
        _check(start is not None and stop is not None and relation in ('<', '<=', '>', '>='))
        # A local variable referenced here could be changed by the body.
        # Only literals, read-only inputs and outer induction variables are safe.
        _check(not (self.types.keys() - self.readonly).intersection(self.tokens[bound:self.pos]))
        self.take(';')
        if self.peek() in ('++', '--'):
            increment = self.take()
            self.take(index)
        else:
            self.take(index)
            increment = self.take()
            if increment in ('+=', '-='):
                self.take('1')
        self.take(')')
        step = 1 if relation in ('<', '<=') else -1
        _check(increment in (('++', '+=') if step == 1 else ('--', '-=')))
        span = range(start, stop + (step if '=' in relation else 0), step)
        _check(1 <= len(span) <= 16, 'loop bounds')
        body = self.pos
        self.readonly.add(index)
        for i in span:
            self.pos = body
            self.env[index] = self.constant(i, 'int')
            self.scoped(depth)
        self.readonly.remove(index)
        del self.types[index], self.env[index]

    def statement(self, depth):
        _check(depth < 16, 'statement depth')
        if self.accept('{'):
            previous = self.types.copy()
            while not self.accept('}'):
                self.statement(depth + 1)
            self.types = previous
            self.env = {k: v for k, v in self.env.items() if k in previous}
        elif self.accept('if'):
            self.branch(depth)
        elif self.accept('for'):
            self.loop(depth)
        elif self.peek() in _TYPES:
            kind = self.take()
            while True:
                name = self.declare(kind)
                if self.accept('='):
                    self.env[name] = self.cast(kind, self.expr())
                if not self.accept(','):
                    break
            self.take(';')
        else:
            self.assignment()
            self.take(';')

    def function(self):
        kind, name = self.take(), self.take()
        _check(_NAME.fullmatch(name) and name not in self.functions and len(self.functions) < 16)
        self.take('(')
        if not self.accept(')'):
            while True:
                self.declare(self.take())
                if not self.accept(','):
                    break
            self.take(')')
        self.take('{')
        self.functions[name] = kind, self.types, self.pos
        self.types = {}
        braces = 1
        while braces:
            token = self.take()
            braces += int(token == '{') - int(token == '}')

    def inline(self, name, args):
        # Inline only non-recursive, numeric helpers with one final return.
        kind, params, body = self.functions[name]
        _check(len(args) == len(params) and name not in self.calls and len(self.calls) < 4)
        _check(all(isinstance(x, _Value) for x in args))
        previous = self.pos, self.types, self.env, self.readonly
        self.calls.add(name)
        self.pos = body
        self.types = params.copy()
        self.env = {k: self.cast(params[k], v) for k, v in zip(params, args)}
        self.readonly = set(params)
        while not self.accept('return'):
            self.statement(0)
        value = self.cast(kind, self.expr())
        self.take(';')
        self.take('}')
        self.calls.remove(name)
        self.pos, self.types, self.env, self.readonly = previous
        return value

    def parse(self):
        while self.peek() in _TYPES:
            self.function()
        _check(self.take() in ('shader', 'surface') and _NAME.fullmatch(self.take()))
        self.metadata()
        self.take('(')
        while True:
            output = self.accept('output')
            kind = self.take()
            if kind == 'string':
                _check(not output, 'string output')
                name = self.take()
                _check(_NAME.fullmatch(name) and name not in self.types and name not in _GLOBALS)
                self.take('=')
                default = self.take()
                _check(default.startswith('"'), 'non-literal string parameter')
                value = self.bindings.get(name, json.loads(default))
                _check(isinstance(value, str) and len(value) <= 4096, 'non-constant string')
                self.types[name] = kind
                self.env[name] = json.dumps(value)
                self.readonly.add(name)
                self.metadata()
                if not self.accept(','):
                    break
                continue
            name = self.declare(kind)
            self.take('=')
            default = self.expr()
            if output:
                self.ports.add(name)
                self.env[name] = self.cast(kind, default)
            else:
                self.readonly.add(name)
                self.env[name] = self.input(name, kind, default)
            self.metadata()
            if not self.accept(','):
                break
        self.take(')')
        self.take('{')
        while not self.accept('}'):
            self.statement(0)
        _check(not self.peek() and self.bindings.keys() <= self.readonly)

    def output(self, name, channel):
        _check(name in self.ports, 'invalid output name')
        value = self.read(name)
        if channel is not None:
            _check(type(channel) is int and 0 <= channel <= 2 and value.kind in _TRIPLES)
            value = self.emit(39 + channel, 'float', value)
        return value

    def compile(self, outputs):
        _check(0 < len(outputs) <= 7)
        targets = []
        for target, (name, channel) in sorted(outputs.items()):
            _check(type(target) is int and 0 <= target <= 6)
            value = self.output(name, channel)
            if target in (1, 2, 3):
                _scalar(value)
            if target == 4:
                _check(value.kind in _TRIPLES, 'expected signed normal')
            targets.append((target, value.node))
        return _allocate(self.nodes, targets)


def compile_shader(code, bindings, outputs, *, texture_lookup=None):
    """Return (opcode, dst, a, b, c, x, y, z) tuples, or raise Unsupported.

    bindings maps inputs to numbers, triples, Texture, GraphInput or Link.
    outputs maps material target indices to (shader output name, component
    index or None). The last instructions export the selected registers.
    """
    graph = _Graph(texture_lookup)
    try:
        _check(isinstance(bindings, dict) and isinstance(outputs, dict))
        ops = graph.parse(code, bindings).compile(outputs)
        if not graph.textures:
            return ops
        # Pull only images reachable from the surviving outputs. A disabled
        # texture branch may be empty or missing without stalling a slider.
        images = tuple(graph.textures)
        bound = {}
        result = []
        for op in ops:
            if op[0] == 75:
                path = images[op[5]]
                if path not in bound:
                    _check(path, 'empty image path')
                    idx = texture_lookup(path)
                    _check(type(idx) is int and 0 <= idx < 2**24, 'missing texture')
                    bound[path] = idx
                op = (*op[:5], bound[path], *op[6:])
            result.append(op)
        return tuple(result)
    except Unsupported:
        raise
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise Unsupported('invalid OSL source or bindings') from exc
    finally:
        # Maya can suspend cyclic GC during interactive edits. Break the
        # graph → cached shader → graph reference chain immediately.
        graph.cache.clear()


def uniform_value(code, bindings, output, channel=None):
    """Read a uniform output even if other ports depend on UVs or hit data.

    The compiler prunes unused branches first. Only literal arithmetic can
    run here. Encountering a texture, global, or unknown operation rejects
    the expression instead of substituting a fabricated shading point.
    """
    try:
        ops = compile_shader(code, bindings, {0: (output, channel)}, texture_lookup=lambda _: 0)
        registers = [_ZERO] * 16
        for op, dst, i, j, k, *literal in ops:
            a, b, c = registers[i], registers[j], registers[k]
            if op == 100:
                return a
            if op == 1:
                value = tuple(literal)
            elif op in _LITERAL_UNARY:
                value = tuple(map(_LITERAL_UNARY[op], a))
            elif op in _LITERAL_BINARY:
                value = tuple(map(_LITERAL_BINARY[op], a, b))
            elif op == 34:
                value = tuple(x*(1.-z)+y*z for x,y,z in zip(a,b,c))
            elif op == 35:
                value = tuple(max(y,min(x,z)) for x,y,z in zip(a,b,c))
            elif op == 38:
                value = a[0], b[0], c[0]
            elif 39 <= op <= 41:
                value = (a[op-39],)*3
            elif op == 42:
                value = b if a[0] else c
            elif op in (47,48):
                value = (float((a == b) == (op == 47)),)*3
            elif op == 49:
                value = (float(not any(a)),)*3
            elif op == 55:
                value = (sum(x*y for x,y in zip(a,(.2126,.7152,.0722))),)*3
            elif op == 89:
                value = tuple(y if z else x for x,y,z in zip(a,b,c))
            else:
                return None
            if not all(math.isfinite(x) and abs(x) < 3.4028235e38 for x in value):
                return None
            registers[dst] = value
    except (ArithmeticError, ValueError):
        return None


_LITERAL_UNARY = {
    15: lambda x:-x, 19: abs, 20: math.sqrt, 21: math.floor, 22: math.ceil,
    23: math.sin, 24: math.cos, 25: math.tan, 26: math.exp, 27: math.log,
    28: lambda x: (x>0)-(x<0), 57: math.radians, 58: math.degrees, 59: math.atan,
    67: math.asin, 68: math.acos, 69: math.trunc, 71: math.log2, 80: math.log10,
    81: lambda x:1./math.sqrt(x), 82: math.sinh, 83: math.cosh, 84: math.tanh,
}
_LITERAL_BINARY = {
    10: lambda x,y:x+y, 11: lambda x,y:x-y, 12: lambda x,y:x*y,
    13: lambda x,y:x/y if y else 0., 14: lambda x,y:x%y if y else x,
    16: math.pow, 17: min, 18: max, 37: lambda x,y:float(y>=x),
    43: lambda x,y:float(x<y), 44: lambda x,y:float(x<=y),
    45: lambda x,y:float(x>y), 46: lambda x,y:float(x>=y),
    66: math.atan2, 85: math.fmod,
}
