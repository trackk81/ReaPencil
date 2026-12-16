"""Evaluate a bounded, straight-line subset of OSL over a 2-D sample grid.

Only declared numeric inputs can call the host's lookup. Each expression is
interpreted as data using explicit operators, never as Python or OSL code.
"""

import re
from functools import lru_cache

import numpy as np


_MAX_SIDE = 1024
_MAX_BYTES = 128 * 1024 * 1024  # Cumulative array work, including retained values.
_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}")
_TOKEN = re.compile(
    r'\s+|//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'
    r'(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?|[a-zA-Z_]\w*|'
    r'\[\[|\]\]|\+\+|--|&&|\|\||[=!<>+*/-]=|[(){}\[\],.;?:+*/%!=<>-]',
    re.ASCII | re.DOTALL,
)
_TRIPLES = {"color", "point", "normal", "vector"}
_TYPES = _TRIPLES | {"float", "int"}
_CONSTANTS = {"M_PI": np.pi, "M_2PI": 2 * np.pi, "M_PI_2": np.pi / 2,
              "M_PI_4": np.pi / 4, "M_2_PI": 2 / np.pi, "M_SQRT2": np.sqrt(2)}
_PRECEDENCE = {"||": 1, "&&": 2, "==": 3, "!=": 3, "<": 4, "<=": 4,
               ">": 4, ">=": 4, "+": 5, "-": 5, "*": 6, "/": 6, "%": 6}
_BINARY = {"+": np.add, "-": np.subtract, "*": np.multiply,
           "<": np.less, ">": np.greater, "<=": np.less_equal, ">=": np.greater_equal}
_UNARY = {
    "sin": np.sin, "cos": np.cos, "tan": np.tan, "atan": np.arctan,
    "radians": np.radians, "degrees": np.degrees, "abs": np.abs, "fabs": np.abs,
    "floor": np.floor, "ceil": np.ceil, "trunc": np.trunc, "sign": np.sign,
    "exp": np.exp, "exp2": np.exp2, "log": np.log, "log2": np.log2, "log10": np.log10,
    "round": lambda x: np.sign(x) * np.floor(np.abs(x) + 0.5),
    "sqrt": lambda x: np.sqrt(np.maximum(x, 0)),
    "asin": lambda x: np.arcsin(np.clip(x, -1, 1)),
    "acos": lambda x: np.arccos(np.clip(x, -1, 1)),
}


def _require(condition):
    if not condition:
        raise ValueError("Unsupported OSL")


@lru_cache(maxsize=64)
def _tokens(source):
    offset, tokens = 0, []
    while offset < len(source):
        match = _TOKEN.match(source, offset)
        if match is None or len(tokens) >= 1024:
            # Cache rejection too. Large Arnold programs can feed several
            # material inputs on every mouse move.
            return ()
        offset = match.end()
        token = match.group()
        if not token.isspace() and not token.startswith(("//", "/*")):
            tokens.append(token)
    return (*tokens, "")


def _cast(kind, x):
    # Scalar fields always have one channel. Triples occupy the last axis.
    if kind in _TRIPLES:
        x = np.broadcast_to(x, (*x.shape[:2], 3))
    else:
        _require(x.shape[2] == 1)
    return x.astype(np.int32 if kind == "int" else np.float32, copy=False)


def _truth(x):
    return np.any(x != 0, axis=-1, keepdims=True)


def _divide(x, y):
    return np.where(y == 0, 0, x / np.where(y == 0, 1, y))


def _binary(op, x, y):
    if op == "/":
        value = _divide(x, y)
        return np.trunc(value).astype(np.int32) if x.dtype == y.dtype == np.int32 else value
    if op == "%":
        _require(x.dtype == y.dtype == np.int32)
        return np.where(y == 0, 0, np.fmod(x, np.where(y == 0, 1, y)))
    if op in ("&&", "||"):
        return (np.logical_and if op == "&&" else np.logical_or)(_truth(x), _truth(y))
    if op in ("==", "!="):
        equal = np.all(x == y, axis=-1, keepdims=True)
        return equal if op == "==" else ~equal
    if op in ("<", ">", "<=", ">="):
        _require(x.shape[2] == y.shape[2] == 1)
    return _BINARY[op](x, y)


def _call(name, args):
    # Check arity before calling ufuncs: extra positional arguments can be
    # writable output buffers, which must never alias an upstream texture.
    n = len(args)
    if name in _TYPES and n == 1:
        return _cast(name, args[0])
    if name in _TRIPLES and n == 3:
        _require(all(x.shape[2] == 1 for x in args))
        return np.concatenate(np.broadcast_arrays(*args), axis=2).astype(np.float32)
    if n == 1:
        x = args[0]
        if name in _UNARY:
            return _UNARY[name](x)
        if name == "luminance" and x.shape[2] == 3:
            return (x @ np.array([0.2126, 0.7152, 0.0722], np.float32))[..., None]
        if name in ("length", "normalize") and x.shape[2] == 3:
            length = np.linalg.norm(x, axis=2, keepdims=True)
            return length if name == "length" else _divide(x, length)
    if n == 2:
        x, y = args
        if name in ("min", "max", "atan2"):
            return {"min": np.minimum, "max": np.maximum, "atan2": np.arctan2}[name](x, y)
        if name == "dot" and x.shape[2] == y.shape[2] == 3:
            return (x * y).sum(axis=2, keepdims=True)
        if name == "step":
            return (y >= x).astype(np.float32)
        if name in ("mod", "fmod"):
            fn = np.mod if name == "mod" else np.fmod
            return np.where(y == 0, 0, fn(x, np.where(y == 0, 1, y))).astype(np.float32)
        if name == "pow":
            invalid = ((x < 0) & (y != np.trunc(y))) | ((x == 0) & (y < 0))
            return np.where(invalid, 0, np.power(np.where(invalid, 1, x).astype(np.float32), y))
    if n == 3:
        x, y, z = args
        if name == "mix":
            return x * (1.0 - z) + y * z
        if name == "clamp":
            return np.minimum(np.maximum(x, y), z)
        if name == "smoothstep":
            t = np.clip(_divide(z - x, y - x), 0, 1)
            return t * t * (3.0 - 2.0 * t)
        if name == "select":
            return np.where(z != 0, y, x)
    raise ValueError("Unsupported OSL call")


class _Shader:
    def __init__(self, code, lookup, resolution):
        self.tokens = _tokens(code)
        _require(self.tokens)
        self.i = 0
        self.lookup = lookup
        self.resolution = resolution
        self.grid = None
        self.types = {}
        self.values = {}
        self.remaining = _MAX_BYTES

    def _value(self, x):
        self.remaining -= x.nbytes
        _require(self.remaining >= 0)
        if x.dtype.kind in "bi":
            return x.astype(np.int32, copy=False)
        return x.astype(np.float32, copy=False)

    def _accept(self, token):
        if self.tokens[self.i] == token:
            self.i += 1
            return True
        return False

    def _take(self, expected=None):
        token = self.tokens[self.i]
        _require(token and (expected is None or token == expected))
        self.i += 1
        return token

    def _metadata(self):
        if self._accept("[["):
            while not self._accept("]]"):
                _require(self._take() not in {"[[", "{", "}", ";"})

    def _input(self, kind, name, default):
        value = self.lookup(name)
        if value is None:
            return default
        if isinstance(value, np.ndarray):
            _require(value.ndim == 3 and value.shape[2] in (1, 3) and
                     value.dtype.kind in "fiu" and 0 < min(value.shape) and
                     max(value.shape) <= _MAX_SIDE)
            if value.shape[:2] != (1, 1):
                self.grid = self.grid or value.shape[:2]
                _require(self.grid == value.shape[:2])
            # The host replicates upstream scalar samples into RGB.
            value = value[..., :1] if kind not in _TRIPLES else value
        else:
            if isinstance(value, (list, tuple)):
                _require(len(value) == 3)
            value = np.asarray(value, dtype=np.float32).reshape(1, 1, -1)
            _require(value.shape[2] in (1, 3))
        _require(np.isfinite(value).all())
        return value

    def _read(self, name):
        if name in ("u", "v"):
            self.grid = self.grid or (self.resolution, self.resolution)
            h, w = self.grid
            size = w if name == "u" else h
            axis = (np.arange(size, dtype=np.float32) + 0.5) / size
            return np.broadcast_to(axis.reshape((1, w, 1) if name == "u" else (h, 1, 1)), (h, w, 1))
        if name in _CONSTANTS:
            return np.full((1, 1, 1), _CONSTANTS[name], np.float32)
        return self.values[name]

    def _prefix(self, depth):
        token = self._take()
        if token in ("-", "+", "!"):
            x = self._expr(depth + 1, 7)
            if token == "!":
                return self._value(~_truth(x))
            return self._value(-x) if token == "-" else x
        if token == "(":
            if self.tokens[self.i] in _TYPES and self.tokens[self.i + 1] == ")":
                kind = self._take()
                self._take(")")
                return self._value(_cast(kind, self._expr(depth + 1, 7)))
            x = self._expr(depth + 1)
            self._take(")")
            return x
        if token[0].isdigit() or token[0] == ".":
            _require(len(token) < 64)
            if token.isdigit():
                value = int(token)
                _require(value <= np.iinfo(np.int32).max)
                return np.full((1, 1, 1), value, np.int32)
            value = float(token)
            _require(value <= float(np.finfo(np.float32).max))
            return np.full((1, 1, 1), value, np.float32)
        _require(_NAME.fullmatch(token))
        if not self._accept("("):
            return self._read(token)
        if token == "color" and self._accept('"rgb"'):
            self._take(",")
        args = [self._expr(depth + 1)]
        while self._accept(","):
            _require(len(args) < 3)
            args.append(self._expr(depth + 1))
        self._take(")")
        return self._value(_call(token, args))

    def _expr(self, depth=0, precedence=0):
        _require(depth < 32)
        x = self._prefix(depth)
        if self._accept("["):
            index = self._take()
            _require(index in ("0", "1", "2") and x.shape[2] == 3)
            self._take("]")
            x = x[..., int(index):int(index) + 1]
        elif self._accept("."):
            component = self._take()
            _require(len(component) == 1 and component in "rgbxyz" and x.shape[2] == 3)
            index = "rgbxyz".index(component) % 3
            x = x[..., index:index + 1]
        while _PRECEDENCE.get(self.tokens[self.i], -1) >= precedence:
            op = self._take()
            rhs = self._expr(depth + 1, _PRECEDENCE[op] + 1)
            x = self._value(_binary(op, x, rhs))
        if not precedence and self._accept("?"):
            yes = self._expr(depth + 1)
            self._take(":")
            no = self._expr(depth + 1)
            x = self._value(np.where(_truth(x), yes, no))
        return x

    def _declare(self, kind):
        name = self._take()
        _require(kind in _TYPES and _NAME.fullmatch(name) and len(self.types) < 64)
        _require(name not in self.types and name not in _CONSTANTS and name not in ("u", "v"))
        self.types[name] = kind
        return name

    def _assign(self, name, value):
        self.values[name] = self._value(_cast(self.types[name], value))

    def execute(self, output):
        _require(self._take() in ("shader", "surface") and _NAME.fullmatch(self._take()))
        self._metadata()
        self._take("(")
        outputs = set()
        while True:
            is_output = self._accept("output")
            kind = self._take()
            name = self._declare(kind)
            self._take("=")
            default = self._expr()
            if is_output:
                outputs.add(name)
                self._assign(name, default)
            else:
                self._assign(name, self._input(kind, name, default))
            self._metadata()
            if not self._accept(","):
                break
        _require(output in outputs)
        self._take(")")
        self._take("{")
        while not self._accept("}"):
            token = self._take()
            if token in _TYPES:
                while True:
                    name = self._declare(token)
                    if self._accept("="):
                        self._assign(name, self._expr())
                    if not self._accept(","):
                        break
            else:
                _require(token in self.types)
                op = self._take()
                _require(op in ("=", "+=", "-=", "*=", "/="))
                value = self._expr()
                if op != "=":
                    value = _binary(op[0], self.values[token], value)
                self._assign(token, value)
            self._take(";")
        _require(self.tokens[self.i] == "")
        result = _cast("color", self.values[output])
        _require(np.isfinite(result).all())
        return result.copy()


def evaluate(code, output, lookup, resolution=128):
    """Return independent float32 H×W×3 samples, or None outside the subset.

    Constants are 1×1. Uniform inputs are numbers or RGB triples. Texture
    inputs share one H×W grid (up to 1024 per side), overriding the square
    procedural resolution. UV increases from the first row and column.
    """
    if not isinstance(code, str) or len(code) > 32768:
        return None
    if not isinstance(resolution, int) or not 1 <= resolution <= _MAX_SIDE:
        return None
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise", under="ignore"):
            return _Shader(code, lookup, resolution).execute(output)
    except (ArithmeticError, LookupError, TypeError, ValueError, RuntimeError):
        return None
