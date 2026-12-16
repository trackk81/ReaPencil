"""Lower a bounded numeric subset of OSL to ReaPencil's per-hit GPU program.

The parser only consumes tokens and emits expressions. Unsupported constructs
raise Unsupported so the caller can route the whole material to Arnold.
"""
import math
from numbers import Real
from typing import NamedTuple

from .osl_expression import _tokens, _NAME, _TYPES, _TRIPLES, _CONSTANTS, _PRECEDENCE


class Unsupported(ValueError):
    """The requested program cannot be represented faithfully on the GPU."""


class Texture(NamedTuple):
    index: int
    channel: int | None = None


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
          'trunc': 69, 'round': 70, 'log2': 71, 'exp2': 72}
_COMPONENTWISE = {'mod': (14, 2), 'pow': (16, 2), 'min': (17, 2), 'max': (18, 2),
                  'mix': (34, 3), 'clamp': (35, 3), 'smoothstep': (36, 3),
                  'step': (37, 2), 'atan2': (66, 2)}
_VECTOR = {'dot': (29, 2, 'float'), 'cross': (30, 2, 'vector'),
           'length': (31, 1, 'float'), 'normalize': (32, 1, 'vector'),
           'distance': (33, 2, 'float'), 'luminance': (55, 1, 'float'),
           'reflect': (56, 2, 'vector')}
_ZERO = (0., 0., 0.)


def _check(condition, reason='unsupported OSL expression'):
    if not condition:
        raise Unsupported(reason)


def _scalar(x):
    _check(x.kind not in _TRIPLES, 'expected scalar')
    return x


def _kind(args):
    return next((v.kind for v in args if v.kind in _TRIPLES), 'float')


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

    def __init__(self):
        self.nodes = []
        self.intern = {}
        self.cache = {}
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
            _check(len(self.nodes) < 1024, 'GPU expression budget')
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
            _check(a is not None and b is not None, 'dynamic integer arithmetic')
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
        if yes == no:
            return yes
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

    def call(self, name, args):
        n = len(args)
        if name in self.functions:
            return self.inline(name, args)
        if name == 'backfacing' and n == 0:
            return self.emit(9, 'int')
        if name == 'transform':
            _check(n in (2, 3) and isinstance(args[-1], _Value))
            return self.transform(args[0] if n == 3 else '"common"', args[-2], args[-1])
        if name in ('cellnoise', 'noise', 'snoise'):
            return self.noise(name, args)
        if name in _TRIPLES and n and isinstance(args[0], str):
            space = args.pop(0)
            value = self.call(name, args)
            if name == 'color':
                _check(space == '"rgb"')
                return value
            return self.transform(space, '"common"', value)
        _check(n and all(isinstance(x, _Value) for x in args))
        if name in _TYPES and n == 1:
            return self.cast(name, args[0])
        if name in _TRIPLES and n == 3:
            fields = tuple(map(_scalar, args))
            if all(self.nodes[x.node][0] == 1 for x in fields):
                return self.constant(tuple(self.nodes[x.node][2][0] for x in fields), name)
            return self.emit(38, name, *fields)
        if name in _UNARY and n == 1:
            return self.emit(_UNARY[name], _kind(args), *args)
        if name in _VECTOR:
            op, arity, kind = _VECTOR[name]
            _check(n == arity and all(x.kind in _TRIPLES for x in args))
            return self.emit(op, kind, *args)
        if name in _COMPONENTWISE:
            op, arity = _COMPONENTWISE[name]
            _check(n == arity)
            return self.emit(op, _kind(args), *args)
        if name == 'select' and n == 3:
            return self.choose(args[2], args[1], args[0])
        raise Unsupported('unsupported OSL function or arguments')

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
                _check(len(args) < 4)
                args.append(self.take() if self.peek().startswith('"') else self.expr(depth + 1))
                if not self.accept(','):
                    break
            self.take(')')
        return self.call(t, args)

    def expr(self, depth=0, precedence=0):
        _check(depth < 32, 'expression depth')
        value = self.prefix(depth)
        component = self.component(depth)
        if component is not None:
            _check(value.kind in _TRIPLES)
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
        _check(kind in _TYPES and _NAME.fullmatch(name) and len(self.types) < 96)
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


def compile_shader(code, bindings, outputs):
    """Return (opcode, dst, a, b, c, x, y, z) tuples, or raise Unsupported.

    bindings maps inputs to numbers, triples, Texture references or Links.
    outputs maps material target indices to (shader output name, component
    index or None). The last instructions export the selected registers.
    """
    graph = _Graph()
    try:
        _check(isinstance(bindings, dict) and isinstance(outputs, dict))
        return graph.parse(code, bindings).compile(outputs)
    except Unsupported:
        raise
    except (KeyError, ValueError, TypeError, IndexError, ArithmeticError, RecursionError) as exc:
        raise Unsupported('invalid OSL source or bindings') from exc
    finally:
        # Maya can suspend cyclic GC during interactive edits. Break the
        # graph → cached shader → graph reference chain immediately.
        graph.cache.clear()
