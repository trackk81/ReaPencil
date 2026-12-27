# -*- coding: utf-8 -*-
"""General Arnold OSL (.osl / .oso) compiler, static auto-diff, and GPU VM bytecode emitter.

Compiles any Arnold aiOslShader code (via Arnold's oslc.exe with persistent SHA-256 disk cache)
or precompiled .oso bytecode into compact 16-byte GPU VM instructions (RtxOslInstr) executed
by ReaPencil's dedicated DX12 compute shader (rtx_osl_eval.hlsl) with zero per-OSL PSO rebuilds.
"""
from __future__ import annotations

import glob
import hashlib
import math
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# VM Binary Contract (must match native/rtx_engine.h and rtx_osl_eval.hlsl)
# ---------------------------------------------------------------------------

MAX_LOCAL_REGS = 96
PARAM_BASE = 96        # 96..191 (up to 96 per-instance params)
GLOBAL_BASE = 192      # 192..223 (built-in OSL globals)
CONST_BASE = 256       # 256..65535 (shared constant pool)

# Built-in OSL global operand IDs
GLOBAL_IDS = {
    "P":     GLOBAL_BASE + 0,
    "N":     GLOBAL_BASE + 1,
    "Ng":    GLOBAL_BASE + 2,
    "I":     GLOBAL_BASE + 3,
    "u":     GLOBAL_BASE + 4,
    "v":     GLOBAL_BASE + 5,
    "dPdx":  GLOBAL_BASE + 6,
    "dPdy":  GLOBAL_BASE + 7,
    "dNdx":  GLOBAL_BASE + 8,
    "dNdy":  GLOBAL_BASE + 9,
    "dudx":  GLOBAL_BASE + 10,
    "dudy":  GLOBAL_BASE + 11,
    "dvdx":  GLOBAL_BASE + 12,
    "dvdy":  GLOBAL_BASE + 13,
    "dNgdx": GLOBAL_BASE + 14,
    "dNgdy": GLOBAL_BASE + 15,
    "dIdx":  GLOBAL_BASE + 16,
    "dIdy":  GLOBAL_BASE + 17,
    "Ps":    GLOBAL_BASE + 18,
    "time":  GLOBAL_BASE + 19,
}

# Coordinate space enum (packed in subOp: (from_space << 4) | to_space)
SPACE_IDS = {
    "common": 0,
    "world":  0,
    "object": 1,
    "shader": 1,
    "camera": 2,
    "screen": 3,
    "NDC":    4,
    "ndc":    4,
    "raster": 5,
}

# Noise kind enum (packed in subOp bits[3..5])
NOISE_KINDS = {
    "perlin":   0,
    "snoise":   0,
    "uperlin":  1,
    "noise":    1,
    "cell":     2,
    "simplex":  3,
    "usimplex": 4,
    "hash":     5,
    "gabor":    0,
}

# Opcodes (0..63)
OP_NOP        = 0
OP_ASSIGN     = 1
OP_ADD        = 2
OP_SUB        = 3
OP_MUL        = 4
OP_DIV        = 5
OP_NEG        = 6
OP_MOD        = 7
OP_COMPREF    = 8
OP_COMPASSIGN = 9
OP_MAKE_VEC3  = 10

OP_ABS        = 11
OP_FLOOR      = 12
OP_CEIL       = 13
OP_ROUND      = 14
OP_TRUNC      = 15
OP_SQRT       = 16
OP_POW        = 17
OP_EXP        = 18
OP_EXP2       = 19
OP_LOG        = 20
OP_LOG2       = 21
OP_SIN        = 22
OP_COS        = 23
OP_TAN        = 24
OP_ASIN       = 25
OP_ACOS       = 26
OP_ATAN       = 27
OP_ATAN2      = 28
OP_SIGN       = 29
OP_MIN        = 30
OP_MAX        = 31
OP_CLAMP      = 32
OP_MIX        = 33
OP_STEP       = 34
OP_SMOOTHSTEP = 35

OP_DOT        = 36
OP_CROSS      = 37
OP_LENGTH     = 38
OP_DISTANCE   = 39
OP_NORMALIZE  = 40
OP_LUMINANCE  = 41

OP_EQ         = 42
OP_NEQ        = 43
OP_LT         = 44
OP_LE         = 45
OP_GT         = 46
OP_GE         = 47
OP_NOT        = 48
OP_BITAND     = 49
OP_BITOR      = 50
OP_BITXOR     = 51

OP_JMP        = 52
OP_JZ         = 53
OP_RET        = 54

OP_TRANSFORM_P = 55
OP_TRANSFORM_V = 56
OP_TRANSFORM_N = 57

OP_CELLNOISE  = 58
OP_NOISE      = 59
OP_TEXTURE    = 60
OP_HYPOT      = 61
OP_EXT_MATH   = 62  # subOp: 0=sinh,1=cosh,2=tanh,3=cbrt,4=inversesqrt,5=fmod,6=select

_VEC3_TYPES = {"point", "vector", "normal", "color"}
_SCALAR_TYPES = {"float", "int"}


def pack_op_dst(op: int, dst: int = 0, sub_op: int = 0, aux: int = 0) -> int:
    return (
        (int(op) & 0xFF)
        | ((int(dst) & 0xFF) << 8)
        | ((int(sub_op) & 0xFF) << 16)
        | ((int(aux) & 0xFF) << 24)
    )


@dataclass
class OslSymbol:
    kind: str            # param, oparam, global, local, temp, const
    vtype: str           # float, int, string, point, vector, normal, color, matrix
    name: str
    default_val: Any = None
    read_range: Tuple[int, int] = (2147483647, -1)
    write_range: Tuple[int, int] = (2147483647, -1)


@dataclass
class OslParamDef:
    name: str
    vtype: str
    slot: int            # 0-based index into stage's param slice
    default_rgb: Tuple[float, float, float]


@dataclass
class CompiledOslProgram:
    shader_name: str
    code_hash: str
    instrs: List[Tuple[int, int, int, int]]            # (opDst, a, b, c)
    consts: List[Tuple[float, float, float, float]]    # float4 pool
    params: List[OslParamDef]                          # ordered input params
    param_map: Dict[str, OslParamDef]                  # name -> OslParamDef
    output_regs: Dict[str, Tuple[int, str]]            # oparam name -> (reg_idx, vtype)
    num_regs: int
    uses_derivatives: bool = False
    warnings: List[str] = field(default_factory=list)
    runtime_means: Optional[dict] = None
    runtime_key: str = ''
    runtime_probes: tuple = ()


# ---------------------------------------------------------------------------
# oslc.exe discovery & persistent SHA-256 .oso disk cache
# ---------------------------------------------------------------------------

_OSLC_CACHE: Optional[str] = None
_PROGRAM_MEM_CACHE: Dict[str, CompiledOslProgram] = {}


def find_oslc() -> Optional[str]:
    global _OSLC_CACHE
    if _OSLC_CACHE and os.path.isfile(_OSLC_CACHE):
        return _OSLC_CACHE
    candidates = []
    for env_var in ("MTOA_PATH", "ARNOLD_ROOT", "ARNOLD_BIN"):
        v = os.environ.get(env_var)
        if v:
            candidates.append(os.path.join(v, "bin", "oslc.exe"))
            candidates.append(os.path.join(v, "oslc.exe"))
    # Prefer the host's SDK over a newer or older MtoA installed in parallel.
    candidates.append(r"C:\Program Files\Autodesk\Arnold\maya2025\bin\oslc.exe")
    for p in sorted(glob.glob(r"C:\Program Files\Autodesk\Arnold\maya*\bin\oslc.exe"), reverse=True):
        candidates.append(p)
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if p:
            candidates.append(os.path.join(p, "oslc.exe"))
    for c in candidates:
        if c and os.path.isfile(c):
            _OSLC_CACHE = c
            return c
    return None


def _osl_cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    d = Path(base) / "ReaPencil" / "osl_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _collect_include_dirs(extra_dirs: Sequence[str] = ()) -> List[str]:
    dirs: List[str] = []
    seen = set()
    def _add(p: str):
        if not p:
            return
        np = os.path.normpath(p)
        k = np.lower()
        if k not in seen and os.path.isdir(np):
            seen.add(k)
            dirs.append(np)

    for d in extra_dirs:
        _add(d)
    for env_var in ("ARNOLD_PLUGIN_PATH", "OSL_SHADER_PATH", "MTOA_EXTENSIONS_PATH"):
        raw = os.environ.get(env_var, "")
        for part in raw.split(os.pathsep):
            _add(part)
            _add(os.path.join(part, "src"))
            _add(os.path.join(os.path.dirname(part), "src"))
    _add(str(Path(__file__).resolve().parent / "brush_studio" / "src"))
    oslc = find_oslc()
    if oslc:
        arnold_root = os.path.dirname(os.path.dirname(oslc))
        _add(os.path.join(arnold_root, "shaders"))
        _add(os.path.join(arnold_root, "include"))
    return dirs


def include_files(code: str, include_dirs=(), *, include_missing=False):
    """Collect direct and nested includes, in compiler search order."""
    seen = set()

    def visit(text, dirs, depth):
        if depth > 64:
            raise RuntimeError('OSL header nesting exceeds 64')
        for match in re.finditer(r'(?m)^[ \t]*#[ \t]*include\s*(["<])([^">\r\n]+)[">]', text):
            name = match.group(2)
            for directory in dirs:
                path = Path(directory) / name
                if not path.is_file():
                    continue
                path = path.resolve()
                if path not in seen:
                    seen.add(path)
                    data = path.read_bytes()
                    yield path, data
                    yield from visit(data.decode('utf-8', errors='replace'),
                                     (path.parent, *include_dirs), depth + 1)
                break
            else:
                if include_missing:
                    for directory in dirs:
                        path = (Path(directory) / name).resolve()
                        if path not in seen:
                            seen.add(path)
                            yield path, None

    yield from visit(code, tuple(include_dirs), 0)


def compile_osl_code_to_oso(code: str, include_dirs: Sequence[str] = ()) -> Tuple[str, str]:
    """The compiler, source and dependencies are the cache identity."""
    inc = _collect_include_dirs(include_dirs)
    h = hashlib.sha256(b"RP_OSL_V2\0")
    h.update(code.encode('utf-8'))
    oslc = find_oslc()
    if oslc:
        h.update(repr((oslc, os.stat(oslc).st_mtime_ns)).encode('utf-8'))
    for path, data in include_files(code, inc):
        h.update(str(path).encode('utf-8'))
        h.update(hashlib.sha256(data).digest())
    code_hash = h.hexdigest()[:24]
    cache_path = _osl_cache_dir() / f"{code_hash}.oso"
    if cache_path.is_file():
        return cache_path.read_text(encoding="utf-8", errors="replace"), code_hash

    if not oslc:
        raise RuntimeError("Arnold oslc.exe not found; cannot compile inline OSL shader")

    with tempfile.TemporaryDirectory(prefix="rp_osl_") as td:
        src_path = os.path.join(td, "shader.osl")
        oso_path = os.path.join(td, "shader.oso")
        Path(src_path).write_text(code, encoding="utf-8")
        cmd = [oslc, "-q"]
        for d in inc:
            cmd.append("-I" + d)
        cmd.extend(["-o", oso_path, src_path])
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=35, creationflags=creation_flags)
        if proc.returncode != 0 or not os.path.isfile(oso_path):
            raise RuntimeError(f"oslc failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        oso_text = Path(oso_path).read_text(encoding="utf-8", errors="replace")

    try:
        tmp_out = cache_path.with_suffix(f".{os.getpid()}.oso.tmp")
        tmp_out.write_text(oso_text, encoding="utf-8")
        os.replace(tmp_out, cache_path)
    except OSError:
        pass
    return oso_text, code_hash


# ---------------------------------------------------------------------------
# .oso Parser
# ---------------------------------------------------------------------------

_SYM_KINDS = {"param", "oparam", "global", "local", "temp", "const"}
_META_RE = re.compile(r"%(\w+)\{([^}]*)\}")


def _parse_oso_value(vtype: str, tokens: List[str]) -> Any:
    if vtype == "string":
        raw = " ".join(tokens).strip()
        if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            return raw[1:-1]
        return raw
    if vtype == "int":
        return int(float(tokens[0])) if tokens else 0
    if vtype == "float":
        return float(tokens[0]) if tokens else 0.0
    if vtype in _VEC3_TYPES:
        vals = [float(t) for t in tokens[:3]]
        while len(vals) < 3:
            vals.append(vals[0] if vals else 0.0)
        return (vals[0], vals[1], vals[2])
    return 0.0


def _tokenize_oso_line(line: str) -> List[str]:
    """Tokenize an OSO instruction/symbol line preserving quoted strings."""
    tokens: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        while i < n and line[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        if line[i] == '"':
            j = i + 1
            while j < n:
                if line[j] == '\\' and j + 1 < n:
                    j += 2
                elif line[j] == '"':
                    j += 1
                    break
                else:
                    j += 1
            tokens.append(line[i:j])
            i = j
        else:
            j = i
            while j < n and line[j] not in " \t\r\n":
                j += 1
            tokens.append(line[i:j])
            i = j
    return tokens


def parse_oso(oso_text: str) -> Tuple[str, Dict[str, OslSymbol], List[OslSymbol], List[Tuple[str, List[str]]]]:
    """Parse OpenShadingLanguage 1.00 .oso text into (shader_name, sym_dict, sym_list, main_code_ops)."""
    shader_name = "osl_shader"
    symbols: Dict[str, OslSymbol] = {}
    sym_list: List[OslSymbol] = []
    code_sections: Dict[str, List[Tuple[str, List[str]]]] = {}
    cur_section: Optional[str] = None

    for raw_line in oso_text.splitlines():
        s = raw_line.strip()
        if not s or s.startswith("#") or s.startswith("OpenShadingLanguage"):
            continue
        if s.startswith("shader ") or s.startswith("surface ") or s.startswith("displacement "):
            parts = s.split()
            if len(parts) >= 2:
                shader_name = parts[1]
            continue
        if s.startswith("code "):
            cur_section = s.split(None, 1)[1].strip()
            code_sections[cur_section] = []
            continue
        if s == "end":
            cur_section = None
            continue

        # Strip trailing %meta{...}
        # A quoted texture name or printf format may also contain a percent.
        metadata = re.search(r'(?<!\S)%\w+\{', s)
        meta_str = s[metadata.start():] if metadata else ""
        core = s[:metadata.start()].strip() if metadata else s
        if not core:
            continue

        if cur_section is not None:
            toks = _tokenize_oso_line(core)
            if toks:
                code_sections[cur_section].append((toks[0], toks[1:]))
            continue

        toks = _tokenize_oso_line(core)
        if not toks or toks[0] not in _SYM_KINDS:
            continue
        kind = toks[0]
        vtype = toks[1]
        name = toks[2]
        val_toks = toks[3:]
        default_val = _parse_oso_value(vtype, val_toks) if val_toks else _parse_oso_value(vtype, [])
        read_r = (2147483647, -1)
        write_r = (2147483647, -1)
        for mm in _META_RE.finditer(meta_str):
            mk, mv = mm.group(1), mm.group(2)
            if mk == "read":
                p = mv.split(",")
                if len(p) == 2:
                    read_r = (int(p[0]), int(p[1]))
            elif mk == "write":
                p = mv.split(",")
                if len(p) == 2:
                    write_r = (int(p[0]), int(p[1]))
        sym = OslSymbol(kind=kind, vtype=vtype, name=name, default_val=default_val,
                        read_range=read_r, write_range=write_r)
        symbols[name] = sym
        sym_list.append(sym)

    main_ops = code_sections.get("___main___", [])
    return shader_name, symbols, sym_list, main_ops


# ---------------------------------------------------------------------------
# Compiler: .oso -> GPU VM bytecode (with static Dx/Dy auto-diff + reg alloc)
# ---------------------------------------------------------------------------

def _val_to_float4(vtype: str, val: Any) -> Tuple[float, float, float, float]:
    if vtype in _VEC3_TYPES:
        t = val if isinstance(val, (tuple, list)) and len(val) >= 3 else (0.0, 0.0, 0.0)
        return (float(t[0]), float(t[1]), float(t[2]), 0.0)
    if vtype == "int":
        f = float(int(val or 0))
        return (f, f, f, 0.0)
    if vtype == "float":
        f = float(val or 0.0)
        return (f, f, f, 0.0)
    return (0.0, 0.0, 0.0, 0.0)


def compile_oso_to_vm(oso_text: str, code_hash: str = "") -> CompiledOslProgram:
    """Compile .oso bytecode text into GPU VM instructions + const/param tables."""
    shader_name, symbols, sym_list, ops = parse_oso(oso_text)
    if not code_hash:
        code_hash = hashlib.sha256(oso_text.encode("utf-8", errors="replace")).hexdigest()[:24]

    warnings: List[str] = []
    # A valid .oso can carry initializers, arrays, string operations and other
    # semantics that aren't represented by a float3 bytecode interpreter.
    if re.search(r'(?m)^\s*code\s+(?!___main___\b)\w+', oso_text):
        warnings.append("OSL parameter initializer")
    for sym in sym_list:
        if sym.kind == 'global' and (sym.name not in GLOBAL_IDS or sym.name in ('time', 'Ps')):
            warnings.append(f"OSL global {sym.name}")
        if sym.vtype not in _VEC3_TYPES | _SCALAR_TYPES | {"string"}:
            warnings.append(f"OSL type {sym.vtype}")

    # Helper to query string constant values
    def _str_val(sym_name: str) -> str:
        s = symbols.get(sym_name)
        if s and s.vtype == "string":
            return str(s.default_val or "")
        if len(sym_name) >= 2 and sym_name[0] == '"' and sym_name[-1] == '"':
            return sym_name[1:-1]
        return ""

    def _is_vec3(sym_name: str) -> bool:
        s = symbols.get(sym_name)
        return bool(s and s.vtype in _VEC3_TYPES)

    # 1. Static backward-slice taint analysis for Dx / Dy automatic differentiation
    # Only symbols whose values feed into a Dx(...) or Dy(...) instruction get shadow dx_/dy_ registers.
    tainted_syms = set()
    has_dxdy = any(op in ("Dx", "Dy") for op, _ in ops)
    if has_dxdy:
        seed_syms = set()
        for op, args in ops:
            if op in ("Dx", "Dy") and len(args) >= 2:
                seed_syms.add(args[1])
        # Build reverse dependency graph: dst -> set(input syms)
        rev_deps: Dict[str, set] = {}
        for op, args in ops:
            if op in ("if", "for", "while", "dowhile", "functioncall", "continue", "break", "return", "exit", "nop"):
                continue
            if not args:
                continue
            dst = args[0]
            ins = [a for a in args[1:] if a in symbols and symbols[a].kind != "const"]
            rev_deps.setdefault(dst, set()).update(ins)
        stack = list(seed_syms)
        while stack:
            cur = stack.pop()
            if cur in tainted_syms:
                continue
            tainted_syms.add(cur)
            for dep in rev_deps.get(cur, ()):
                if dep not in tainted_syms:
                    stack.append(dep)

    # 2. Build constant table & parameter layout
    consts: List[Tuple[float, float, float, float]] = []
    const_key_to_op: Dict[Tuple[float, float, float, float], int] = {}

    def _intern_const(v: Tuple[float, float, float, float]) -> int:
        k = (float(v[0]), float(v[1]), float(v[2]), float(v[3]))
        idx = const_key_to_op.get(k)
        if idx is None:
            idx = CONST_BASE + len(consts)
            consts.append(k)
            const_key_to_op[k] = idx
        return idx

    ZERO_CONST = _intern_const((0.0, 0.0, 0.0, 0.0))
    ONE_CONST = _intern_const((1.0, 1.0, 1.0, 0.0))

    params: List[OslParamDef] = []
    param_map: Dict[str, OslParamDef] = {}
    sym_to_operand: Dict[str, int] = {}

    for sym in sym_list:
        if sym.kind == "const":
            if sym.vtype != "string":
                sym_to_operand[sym.name] = _intern_const(_val_to_float4(sym.vtype, sym.default_val))
        elif sym.kind == "global":
            sym_to_operand[sym.name] = GLOBAL_IDS.get(sym.name, ZERO_CONST)
        elif sym.kind == "param":
            if sym.vtype == "string":
                continue
            slot = len(params)
            v4 = _val_to_float4(sym.vtype, sym.default_val)
            pdef = OslParamDef(name=sym.name, vtype=sym.vtype, slot=slot, default_rgb=(v4[0], v4[1], v4[2]))
            params.append(pdef)
            param_map[sym.name] = pdef
            sym_to_operand[sym.name] = PARAM_BASE + slot

    # 3. Linear-scan register allocation for local/temp/oparam (+ shadow dx_/dy_ regs for tainted syms)
    # Output params (oparam) stay live for the entire shader so final outputs can be read at RET.
    n_ops = len(ops)
    # Expand live ranges across loops (any symbol live inside a loop stays live across the whole loop)
    loop_spans: List[Tuple[int, int]] = []
    for idx, (op, args) in enumerate(ops):
        if op == "for" and len(args) >= 5:
            loop_spans.append((idx, int(args[4])))
        elif op == "while" and len(args) >= 3:
            loop_spans.append((idx, int(args[2])))
        elif op == "dowhile" and len(args) >= 3:
            loop_spans.append((idx, int(args[2])))

    # Compute exact read/write intervals by scanning ops (handles symbols whose metadata may be approximate)
    intervals: Dict[str, List[int]] = {}
    def _touch(name: str, pc: int):
        iv = intervals.get(name)
        if iv is None:
            intervals[name] = [pc, pc]
        else:
            if pc < iv[0]:
                iv[0] = pc
            if pc > iv[1]:
                iv[1] = pc

    for sym in sym_list:
        if sym.kind == "oparam":
            intervals[sym.name] = [0, max(n_ops, 1)]

    for pc, (op, args) in enumerate(ops):
        for a in args:
            s = symbols.get(a)
            if s and s.kind in ("local", "temp", "oparam"):
                _touch(a, pc)
                if a in tainted_syms:
                    _touch(f"__dx__{a}", pc)
                    _touch(f"__dy__{a}", pc)

    # Extend intervals ONLY for variables that cross a loop boundary (live-in or live-out of a loop).
    # Loop-local temporaries (defined and last-used strictly inside a single iteration) keep tight intervals!
    for name, iv in intervals.items():
        changed = True
        while changed:
            changed = False
            for ls, le in loop_spans:
                live_in = (iv[0] < ls <= iv[1])
                live_out = (iv[0] <= le < iv[1])
                if live_in or live_out:
                    if ls < iv[0]:
                        iv[0] = ls
                        changed = True
                    if le > iv[1]:
                        iv[1] = le
                        changed = True

    # Allocate registers: oparams first (pinned 0..K-1), then remaining sorted by start pc
    reg_alloc: Dict[str, int] = {}
    output_regs: Dict[str, Tuple[int, str]] = {}
    pinned_count = 0
    for sym in sym_list:
        if sym.kind == "oparam" and sym.vtype != "string":
            reg_alloc[sym.name] = pinned_count
            output_regs[sym.name] = (pinned_count, sym.vtype)
            pinned_count += 1

    # Reserve 2 scratch registers contiguously right above allocated registers
    # so shaders stay compact and fit in on-chip GPU groupshared SRAM (<= 72 regs).
    avail_pool = list(range(pinned_count, MAX_LOCAL_REGS - 2))
    active: List[Tuple[int, int, str]] = []  # (end_pc, reg, name)
    max_reg_used = pinned_count

    to_alloc = sorted(
        [(iv[0], iv[1], name) for name, iv in intervals.items() if name not in reg_alloc],
        key=lambda x: (x[0], x[1]),
    )
    free_regs = list(avail_pool)
    for start_pc, end_pc, name in to_alloc:
        # Expire finished intervals
        still_active = []
        for a_end, a_reg, a_name in active:
            if a_end < start_pc:
                free_regs.append(a_reg)
            else:
                still_active.append((a_end, a_reg, a_name))
        active = still_active
        free_regs.sort()
        if not free_regs:
            raise RuntimeError(f"OSL shader '{shader_name}' exceeds {MAX_LOCAL_REGS - 2} concurrent registers")
        r = free_regs.pop(0)
        reg_alloc[name] = r
        active.append((end_pc, r, name))
        if r + 1 > max_reg_used:
            max_reg_used = r + 1

    scratch_regs = [max_reg_used, max_reg_used + 1]
    max_reg_used = min(MAX_LOCAL_REGS, max_reg_used + 2)

    for name, r in reg_alloc.items():
        sym_to_operand[name] = r

    def _op_of(sym_name: str) -> int:
        if sym_name in sym_to_operand:
            return sym_to_operand[sym_name]
        # Numeric literal fallback
        try:
            f = float(sym_name)
            return _intern_const((f, f, f, 0.0))
        except ValueError:
            return ZERO_CONST

    def _dx_op(sym_name: str) -> int:
        if sym_name == "P":
            return GLOBAL_IDS["dPdx"]
        if sym_name == "N":
            return GLOBAL_IDS["dNdx"]
        if sym_name == "Ng":
            return GLOBAL_IDS["dNgdx"]
        if sym_name == "I":
            return GLOBAL_IDS["dIdx"]
        if sym_name == "u":
            return GLOBAL_IDS["dudx"]
        if sym_name == "v":
            return GLOBAL_IDS["dvdx"]
        k = f"__dx__{sym_name}"
        if k in sym_to_operand:
            return sym_to_operand[k]
        return ZERO_CONST

    def _dy_op(sym_name: str) -> int:
        if sym_name == "P":
            return GLOBAL_IDS["dPdy"]
        if sym_name == "N":
            return GLOBAL_IDS["dNdy"]
        if sym_name == "Ng":
            return GLOBAL_IDS["dNgdy"]
        if sym_name == "I":
            return GLOBAL_IDS["dIdy"]
        if sym_name == "u":
            return GLOBAL_IDS["dudy"]
        if sym_name == "v":
            return GLOBAL_IDS["dvdy"]
        k = f"__dy__{sym_name}"
        if k in sym_to_operand:
            return sym_to_operand[k]
        return ZERO_CONST

    # 4. Control-flow structure analysis (map OSO pc -> emitted VM pc, resolve if/for/while/continue/break/return)
    # Build enclosing functioncall & loop stacks for each OSO pc
    func_ends: List[Tuple[int, int]] = []
    loop_infos: List[Tuple[int, int, int, int, str]] = []  # (start, cond_start, step_start, after_end, kind)
    before_hooks: Dict[int, List[Tuple[str, Any]]] = {}
    after_hooks: Dict[int, List[Tuple[str, Any]]] = {}
    else_entries: Dict[int, List[Tuple[int, int]]] = {}  # else_pc -> [(if_pc, after_pc), ...]

    for pc, (op, args) in enumerate(ops):
        if op == "functioncall" and len(args) >= 2:
            func_ends.append((pc, int(args[1])))
        elif op == "if" and len(args) >= 3:
            cond_sym = args[0]
            else_pc = int(args[1])
            after_pc = int(args[2])
            if else_pc < after_pc:
                else_entries.setdefault(else_pc, []).append((pc, after_pc))
        elif op == "for" and len(args) >= 5:
            cond_sym = args[0]
            cond_start = int(args[1])
            body_start = int(args[2])
            step_start = int(args[3])
            after_end = int(args[4])
            loop_infos.append((pc, cond_start, step_start, after_end, "for"))
            before_hooks.setdefault(body_start, []).append(("jz", (cond_sym, after_end)))
            after_hooks.setdefault(after_end - 1, []).append(("jmp", cond_start))
        elif op == "while" and len(args) >= 3:
            cond_sym = args[0]
            body_start = int(args[1])
            after_end = int(args[2])
            loop_infos.append((pc, pc + 1, pc + 1, after_end, "while"))
            before_hooks.setdefault(body_start, []).append(("jz", (cond_sym, after_end)))
            after_hooks.setdefault(after_end - 1, []).append(("jmp", pc + 1))
        elif op == "dowhile" and len(args) >= 3:
            cond_sym = args[0]
            cond_start = int(args[1])
            after_end = int(args[2])
            loop_infos.append((pc, cond_start, cond_start, after_end, "dowhile"))
            after_hooks.setdefault(after_end - 1, []).append(("jnz", (cond_sym, pc + 1)))

    def _enclosing_loop(pc: int) -> Optional[Tuple[int, int, int, int, str]]:
        best = None
        for info in loop_infos:
            if info[0] < pc < info[3]:
                if best is None or info[0] > best[0]:
                    best = info
        return best

    def _enclosing_func_end(pc: int) -> Optional[int]:
        best = None
        for fs, fe in func_ends:
            if fs < pc < fe:
                if best is None or fs > best[0]:
                    best = (fs, fe)
        return best[1] if best is not None else None

    # 5. Emit VM instructions with symbolic jump patches (resolved in pass 2)
    emitted: List[Tuple[int, int, int, int]] = []
    patches: List[Tuple[int, int, Any]] = []  # (vm_idx, field_1or2, oso_target_key)
    oso_to_vm_pc: Dict[Any, int] = {}

    def _emit(op: int, dst: int = 0, a: int = 0, b: int = 0, c: int = 0, sub_op: int = 0, aux: int = 0) -> int:
        idx = len(emitted)
        emitted.append((pack_op_dst(op, dst, sub_op, aux), int(a), int(b), int(c)))
        return idx

    def _emit_jmp(oso_target: int):
        idx = _emit(OP_JMP, 0, 0, 0, 0)
        patches.append((idx, 1, oso_target))

    def _emit_jz(cond_op: int, oso_target: int):
        idx = _emit(OP_JZ, 0, cond_op, 0, 0)
        patches.append((idx, 2, oso_target))

    # Initialize output params to their OSL default values
    for sym in sym_list:
        if sym.kind == "oparam" and sym.name in output_regs:
            r, vt = output_regs[sym.name]
            c_op = _intern_const(_val_to_float4(vt, sym.default_val))
            _emit(OP_ASSIGN, r, c_op)

    # Emit chain-rule derivative instructions for a tainted destination symbol
    def _emit_derivs(op: str, args: List[str]):
        if not args or args[0] not in tainted_syms:
            return
        dst_name = args[0]
        dx_r = reg_alloc.get(f"__dx__{dst_name}")
        dy_r = reg_alloc.get(f"__dy__{dst_name}")
        if dx_r is None or dy_r is None:
            return
        s0, s1 = scratch_regs[0], scratch_regs[1]
        for d_reg, d_fn in ((dx_r, _dx_op), (dy_r, _dy_op)):
            if op == "assign" and len(args) >= 2:
                _emit(OP_ASSIGN, d_reg, d_fn(args[1]))
            elif op == "neg" and len(args) >= 2:
                _emit(OP_NEG, d_reg, d_fn(args[1]))
            elif op == "add" and len(args) >= 3:
                _emit(OP_ADD, d_reg, d_fn(args[1]), d_fn(args[2]))
            elif op == "sub" and len(args) >= 3:
                _emit(OP_SUB, d_reg, d_fn(args[1]), d_fn(args[2]))
            elif op == "mul" and len(args) >= 3:
                # d(a*b) = da*b + a*db
                _emit(OP_MUL, s0, d_fn(args[1]), _op_of(args[2]))
                _emit(OP_MUL, s1, _op_of(args[1]), d_fn(args[2]))
                _emit(OP_ADD, d_reg, s0, s1)
            elif op == "div" and len(args) >= 3:
                # d(a/b) = (da*b - a*db) / (b*b)
                _emit(OP_MUL, s0, d_fn(args[1]), _op_of(args[2]))
                _emit(OP_MUL, s1, _op_of(args[1]), d_fn(args[2]))
                _emit(OP_SUB, s0, s0, s1)
                _emit(OP_MUL, s1, _op_of(args[2]), _op_of(args[2]))
                _emit(OP_DIV, d_reg, s0, s1)
            elif op == "compref" and len(args) >= 3:
                _emit(OP_COMPREF, d_reg, d_fn(args[1]), _op_of(args[2]))
            elif op == "compassign" and len(args) >= 3:
                _emit(OP_COMPASSIGN, d_reg, d_fn(args[2]), _op_of(args[1]))
            elif op in ("point", "vector", "normal", "color") and len(args) >= 4:
                if len(args) >= 5 and symbols.get(args[1]) and symbols[args[1]].vtype == "string":
                    _emit(OP_MAKE_VEC3, d_reg, d_fn(args[2]), d_fn(args[3]), d_fn(args[4]))
                    fsp = SPACE_IDS.get(_str_val(args[1]), 0)
                    if fsp != 0:
                        t_op = OP_TRANSFORM_N if op == "normal" else OP_TRANSFORM_V
                        _emit(t_op, d_reg, d_reg, sub_op=(fsp << 4) | 0)
                else:
                    _emit(OP_MAKE_VEC3, d_reg, d_fn(args[1]), d_fn(args[2]), d_fn(args[3]))
            elif op in ("transform", "transformv", "transformn") and len(args) >= 4:
                fsp = SPACE_IDS.get(_str_val(args[1]), 0)
                tsp = SPACE_IDS.get(_str_val(args[2]), 0)
                # Derivative of point/vector transform is linear vector transform (translation cancels!)
                t_op = OP_TRANSFORM_N if op == "transformn" else OP_TRANSFORM_V
                _emit(t_op, d_reg, d_fn(args[3]), sub_op=(fsp << 4) | tsp)
            elif op == "normalize" and len(args) >= 2:
                # d(v/|v|) = (dv - n*dot(n, dv)) / |v|
                n_op = _op_of(dst_name)
                v_op = _op_of(args[1])
                dv_op = d_fn(args[1])
                _emit(OP_DOT, s0, n_op, dv_op)
                _emit(OP_MUL, s0, n_op, s0)
                _emit(OP_SUB, s0, dv_op, s0)
                _emit(OP_LENGTH, s1, v_op)
                _emit(OP_DIV, d_reg, s0, s1)
            elif op == "dot" and len(args) >= 3:
                _emit(OP_DOT, s0, d_fn(args[1]), _op_of(args[2]))
                _emit(OP_DOT, s1, _op_of(args[1]), d_fn(args[2]))
                _emit(OP_ADD, d_reg, s0, s1)
            elif op == "mix" and len(args) >= 4:
                # d(mix(a,b,t)) = mix(da, db, t) + (b - a) * dt
                _emit(OP_MIX, s0, d_fn(args[1]), d_fn(args[2]), _op_of(args[3]))
                _emit(OP_SUB, s1, _op_of(args[2]), _op_of(args[1]))
                _emit(OP_MUL, s1, s1, d_fn(args[3]))
                _emit(OP_ADD, d_reg, s0, s1)
            elif op == "abs" and len(args) >= 2:
                _emit(OP_SIGN, s0, _op_of(args[1]))
                _emit(OP_MUL, d_reg, s0, d_fn(args[1]))
            else:
                _emit(OP_ASSIGN, d_reg, ZERO_CONST)

    # Simple 1-to-1 unary/binary/ternary opcode maps
    _UNARY = {
        "neg": OP_NEG, "abs": OP_ABS, "floor": OP_FLOOR, "ceil": OP_CEIL,
        "round": OP_ROUND, "trunc": OP_TRUNC, "sqrt": OP_SQRT, "exp": OP_EXP,
        "exp2": OP_EXP2, "log": OP_LOG, "log2": OP_LOG2, "sin": OP_SIN,
        "cos": OP_COS, "tan": OP_TAN, "asin": OP_ASIN, "acos": OP_ACOS,
        "atan": OP_ATAN, "sign": OP_SIGN, "length": OP_LENGTH,
        "normalize": OP_NORMALIZE, "luminance": OP_LUMINANCE, "not": OP_NOT,
    }
    _BINARY = {
        "add": OP_ADD, "sub": OP_SUB, "mul": OP_MUL, "div": OP_DIV,
        "mod": OP_MOD, "pow": OP_POW, "atan2": OP_ATAN2, "min": OP_MIN,
        "max": OP_MAX, "step": OP_STEP, "dot": OP_DOT, "cross": OP_CROSS,
        "distance": OP_DISTANCE, "lt": OP_LT, "le": OP_LE, "gt": OP_GT,
        "ge": OP_GE, "bitand": OP_BITAND, "bitor": OP_BITOR, "xor": OP_BITXOR,
        "hypot": OP_HYPOT,
    }
    _TERNARY = {
        "clamp": OP_CLAMP, "mix": OP_MIX, "smoothstep": OP_SMOOTHSTEP,
    }

    for pc, (op, args) in enumerate(ops):
        oso_to_vm_pc[pc] = len(emitted)

        # If this OSO pc starts an `else` block, emit the `then`-exit JMP to after_pc FIRST
        # so any inner `if`/branch exiting the `then` block to `pc` skips the `else` block,
        # while the enclosing `if`'s own JZ targets ("else", if_pc) right after the JMP!
        if pc in else_entries:
            for if_pc, after_pc in else_entries[pc]:
                _emit_jmp(after_pc)
                oso_to_vm_pc[("else", if_pc)] = len(emitted)

        # Before-hooks (e.g. loop condition check right before body_start)
        for hk, hv in before_hooks.get(pc, ()):
            if hk == "jz":
                _emit_jz(_op_of(hv[0]), hv[1])

        if op in ("nop", "functioncall", "for", "while", "dowhile"):
            pass
        elif op == "if":
            else_pc = int(args[1])
            after_pc = int(args[2])
            _emit_jz(_op_of(args[0]), ("else", pc) if else_pc < after_pc else else_pc)
        elif op == "continue":
            lp = _enclosing_loop(pc)
            if lp is not None:
                _emit_jmp(lp[2])
        elif op == "break":
            lp = _enclosing_loop(pc)
            if lp is not None:
                _emit_jmp(lp[3])
        elif op == "return":
            fe = _enclosing_func_end(pc)
            if fe is not None:
                _emit_jmp(fe)
            else:
                _emit(OP_RET)
        elif op == "exit":
            _emit(OP_RET)
        elif op == "assign":
            dst = reg_alloc[args[0]]
            sub = 1 if (_is_vec3(args[0]) and not _is_vec3(args[1])) else 0
            cast_int = symbols[args[0]].vtype == "int" and symbols[args[1]].vtype == "float"
            _emit(OP_TRUNC if cast_int else OP_ASSIGN, dst, _op_of(args[1]), sub_op=sub)
            _emit_derivs(op, args)
        elif op == "compref":
            dst = reg_alloc[args[0]]
            _emit(OP_COMPREF, dst, _op_of(args[1]), _op_of(args[2]))
            _emit_derivs(op, args)
        elif op == "compassign":
            # OSO syntax: compassign dst_vec idx_int src_float
            dst = reg_alloc[args[0]]
            _emit(OP_COMPASSIGN, dst, _op_of(args[2]), _op_of(args[1]))
            _emit_derivs(op, args)
        elif op in ("point", "vector", "normal", "color"):
            dst = reg_alloc[args[0]]
            if len(args) == 2:
                _emit(OP_ASSIGN, dst, _op_of(args[1]), sub_op=1)
            elif len(args) >= 4:
                # 5-arg form has leading coordinate space string: e.g. point dst "camera" 0 0 0
                if len(args) >= 5 and symbols.get(args[1]) and symbols[args[1]].vtype == "string":
                    _emit(OP_MAKE_VEC3, dst, _op_of(args[2]), _op_of(args[3]), _op_of(args[4]))
                    fsp = SPACE_IDS.get(_str_val(args[1]), 0)
                    if op == "color" and _str_val(args[1]) not in ("rgb", "RGB"):
                        warnings.append("OSL color space conversion")
                    if op != "color" and _str_val(args[1]) not in SPACE_IDS:
                        warnings.append("OSL named coordinate space")
                    if fsp != 0 and op != "color":
                        t_op = OP_TRANSFORM_P if op == "point" else (OP_TRANSFORM_N if op == "normal" else OP_TRANSFORM_V)
                        _emit(t_op, dst, dst, sub_op=(fsp << 4) | 0)
                else:
                    _emit(OP_MAKE_VEC3, dst, _op_of(args[1]), _op_of(args[2]), _op_of(args[3]))
            _emit_derivs(op, args)
        elif op == "fmod":
            _emit(OP_MOD, reg_alloc[args[0]], _op_of(args[1]), _op_of(args[2]), sub_op=1)
        elif op in ("eq", "neq"):
            if any(symbols[t].vtype == "string" for t in args[1:] if t in symbols):
                warnings.append("OSL string comparison")
            is_v = 1 if (_is_vec3(args[1]) or _is_vec3(args[2])) else 0
            _emit(OP_EQ if op == "eq" else OP_NEQ, reg_alloc[args[0]], _op_of(args[1]), _op_of(args[2]), sub_op=is_v)
        elif op in ("sinh", "cosh", "tanh", "cbrt", "inversesqrt"):
            sub_map = {"sinh": 0, "cosh": 1, "tanh": 2, "cbrt": 3, "inversesqrt": 4}
            _emit(OP_EXT_MATH, reg_alloc[args[0]], _op_of(args[1]), sub_op=sub_map[op])
        elif op == "log10":
            r = scratch_regs[0]
            _emit(OP_LOG, r, _op_of(args[1]))
            k = math.log10(math.e)
            _emit(OP_MUL, reg_alloc[args[0]], r, _intern_const((k, k, k, 0.0)))
        elif op in ("erf", "erfc"):
            # Abramowitz & Stegun 7.1.26. Lower to existing scalar/vector
            # primitives so VM, CPU and JIT use the same expression on P/N too.
            x = _op_of(args[1])
            t, poly = scratch_regs
            def coeff(value):
                return _intern_const((value, value, value, 0.0))
            _emit(OP_ABS, t, x)
            _emit(OP_MUL, t, t, coeff(0.3275911))
            _emit(OP_ADD, t, t, ONE_CONST)
            _emit(OP_DIV, t, ONE_CONST, t)
            _emit(OP_ASSIGN, poly, coeff(1.061405429))
            for val in (-1.453152027, 1.421413741, -0.284496736, 0.254829592):
                _emit(OP_MUL, poly, poly, t)
                _emit(OP_ADD, poly, poly, coeff(val))
            _emit(OP_MUL, poly, poly, t)
            _emit(OP_MUL, t, x, x)
            _emit(OP_NEG, t, t)
            _emit(OP_EXP, t, t)
            _emit(OP_MUL, poly, poly, t)
            _emit(OP_SUB, poly, ONE_CONST, poly)
            _emit(OP_SIGN, t, x)
            _emit(OP_MUL, reg_alloc[args[0]], poly, t)
            if op == "erfc":
                _emit(OP_SUB, reg_alloc[args[0]], ONE_CONST, reg_alloc[args[0]])
        elif op in _UNARY:
            _emit(_UNARY[op], reg_alloc[args[0]], _op_of(args[1]))
            _emit_derivs(op, args)
        elif op in _BINARY:
            _emit(_BINARY[op], reg_alloc[args[0]], _op_of(args[1]), _op_of(args[2]))
            if op == "div" and symbols[args[0]].vtype == "int":
                _emit(OP_TRUNC, reg_alloc[args[0]], reg_alloc[args[0]])
            _emit_derivs(op, args)
        elif op in _TERNARY:
            _emit(_TERNARY[op], reg_alloc[args[0]], _op_of(args[1]), _op_of(args[2]), _op_of(args[3]))
            _emit_derivs(op, args)
        elif op in ("transform", "transformv", "transformn"):
            dst = reg_alloc[args[0]]
            # 3-arg: transform dst to_space src  | 4-arg: transform dst from_space to_space src
            if any(_str_val(space) not in SPACE_IDS for space in args[1:-1]):
                warnings.append("OSL named coordinate space")
            if len(args) == 3:
                fsp = 0
                tsp = SPACE_IDS.get(_str_val(args[1]), 0)
                src_s = args[2]
            else:
                fsp = SPACE_IDS.get(_str_val(args[1]), 0)
                tsp = SPACE_IDS.get(_str_val(args[2]), 0)
                src_s = args[3]
            t_op = OP_TRANSFORM_P if op == "transform" else (OP_TRANSFORM_V if op == "transformv" else OP_TRANSFORM_N)
            _emit(t_op, dst, _op_of(src_s), sub_op=(fsp << 4) | tsp)
            _emit_derivs(op, [args[0], args[1] if len(args) >= 4 else '"common"', args[2] if len(args) >= 4 else args[1], src_s])
        elif op == "Dx":
            _emit(OP_ASSIGN, reg_alloc[args[0]], _dx_op(args[1]))
        elif op == "Dy":
            _emit(OP_ASSIGN, reg_alloc[args[0]], _dy_op(args[1]))
        elif op == "cellnoise":
            dst = reg_alloc[args[0]]
            is_col = 1 if _is_vec3(args[0]) else 0
            if len(args) == 2:
                dim = 3 if _is_vec3(args[1]) else 1
                _emit(OP_CELLNOISE, dst, _op_of(args[1]), 0, 0, sub_op=dim | (is_col << 2))
            else:
                # 2D cellnoise(x, y)
                _emit(OP_CELLNOISE, dst, _op_of(args[1]), _op_of(args[2]), 0, sub_op=2 | (is_col << 2))
        elif op in ("noise", "snoise", "hashnoise"):
            dst = reg_alloc[args[0]]
            is_col = 1 if _is_vec3(args[0]) else 0
            kind = 0 if op == "snoise" else (5 if op == "hashnoise" else 1)
            coord_args = args[1:]
            if op == "noise" and coord_args and symbols.get(coord_args[0]) and symbols[coord_args[0]].vtype == "string":
                name = _str_val(coord_args[0]).lower()
                if name not in NOISE_KINDS or name == 'gabor' or symbols[coord_args[0]].kind != 'const':
                    warnings.append("OSL noise implementation")
                kind = NOISE_KINDS.get(name, 0)
                coord_args = coord_args[1:]
            if len(coord_args) > 2 or (len(coord_args) == 2 and _is_vec3(coord_args[0])):
                warnings.append("OSL noise dimensions or options")
            if len(coord_args) == 1:
                dim = 3 if _is_vec3(coord_args[0]) else 1
                _emit(OP_NOISE, dst, _op_of(coord_args[0]), 0, 0, sub_op=dim | (is_col << 2) | (kind << 3))
            elif len(coord_args) >= 2:
                _emit(OP_NOISE, dst, _op_of(coord_args[0]), _op_of(coord_args[1]), 0, sub_op=2 | (is_col << 2) | (kind << 3))
        elif op == "or":
            # Logical OR: (a != 0 || b != 0)
            s0 = scratch_regs[0]
            _emit(OP_ABS, s0, _op_of(args[1]))
            _emit(OP_ABS, reg_alloc[args[0]], _op_of(args[2]))
            _emit(OP_ADD, s0, s0, reg_alloc[args[0]])
            _emit(OP_NEQ, reg_alloc[args[0]], s0, ZERO_CONST)
        elif op == "and":
            s0 = scratch_regs[0]
            _emit(OP_NEQ, s0, _op_of(args[1]), ZERO_CONST)
            _emit(OP_NEQ, reg_alloc[args[0]], _op_of(args[2]), ZERO_CONST)
            _emit(OP_MUL, reg_alloc[args[0]], s0, reg_alloc[args[0]])
        elif op == "useparam":
            pass
        else:
            warnings.append(f"Unsupported OSL opcode '{op}' at pc={pc}")

        # After-hooks (loop back-edge jumps, if-then skip-else jumps)
        for hk, hv in after_hooks.get(pc, ()):
            if hk == "jmp":
                _emit_jmp(hv)
            elif hk == "jnz":
                s0 = scratch_regs[0]
                _emit(OP_NOT, s0, _op_of(hv[0]))
                _emit_jz(s0, hv[1])

    # Sentinel label at end of OSO stream
    end_vm_pc = len(emitted)
    oso_to_vm_pc[n_ops] = end_vm_pc
    _emit(OP_RET)

    # Resolve symbolic jump targets
    for vm_idx, field_pos, oso_target in patches:
        target_vm = oso_to_vm_pc.get(oso_target, end_vm_pc)
        op_dst, a, b, c = emitted[vm_idx]
        if field_pos == 1:
            emitted[vm_idx] = (op_dst, target_vm, b, c)
        else:
            emitted[vm_idx] = (op_dst, a, target_vm, c)

    if max_reg_used > 72 or len(params) > 96 or len(emitted) > 8192:
        warnings.append("OSL program exceeds GPU resources")
    return CompiledOslProgram(
        shader_name=shader_name,
        code_hash=code_hash,
        instrs=emitted,
        consts=consts,
        params=params,
        param_map=param_map,
        output_regs=output_regs,
        num_regs=max_reg_used,
        uses_derivatives=has_dxdy,
        warnings=warnings,
    )


def compile_osl_source(code: str, include_dirs: Sequence[str] = ()) -> CompiledOslProgram:
    """Compile inline OSL source string into a cached CompiledOslProgram."""
    oso_text, code_hash = compile_osl_code_to_oso(code, include_dirs=include_dirs)
    cached = _PROGRAM_MEM_CACHE.get(code_hash)
    if cached is not None:
        return cached
    prog = compile_oso_to_vm(oso_text, code_hash=code_hash)
    _PROGRAM_MEM_CACHE[code_hash] = prog
    return prog


# ---------------------------------------------------------------------------
# CPU Reference VM Interpreter (for deterministic unit testing & validation)
# ---------------------------------------------------------------------------

def _hash31(ix: int, iy: int, iz: int) -> float:
    n = ((ix * 1619 + iy * 31337 + iz * 6971 + 1013904223) & 0xFFFFFFFF)
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    n = (n ^ (n >> 16)) & 0xFFFFFFFF
    return (n & 0x00FFFFFF) / 16777216.0


def _cellnoise3(x: float, y: float, z: float, is_col: bool) -> Tuple[float, float, float]:
    ix, iy, iz = math.floor(x), math.floor(y), math.floor(z)
    r = _hash31(ix, iy, iz)
    if not is_col:
        return (r, r, r)
    g = _hash31(ix + 17, iy + 31, iz + 53)
    b = _hash31(ix + 67, iy + 89, iz + 113)
    return (r, g, b)


def _perlin3(x: float, y: float, z: float) -> float:
    ix, iy, iz = math.floor(x), math.floor(y), math.floor(z)
    fx, fy, fz = x - ix, y - iy, z - iz
    ux = fx * fx * fx * (fx * (fx * 6.0 - 15.0) + 10.0)
    uy = fy * fy * fy * (fy * (fy * 6.0 - 15.0) + 10.0)
    uz = fz * fz * fz * (fz * (fz * 6.0 - 15.0) + 10.0)

    def _grad(gx: int, gy: int, gz: int, dx: float, dy: float, dz: float) -> float:
        h = int(_hash31(gx, gy, gz) * 16.0) & 15
        u = dx if h < 8 else dy
        v = dy if h < 4 else (dx if h in (12, 14) else dz)
        return (u if (h & 1) == 0 else -u) + (v if (h & 2) == 0 else -v)

    c000 = _grad(ix, iy, iz, fx, fy, fz)
    c100 = _grad(ix + 1, iy, iz, fx - 1, fy, fz)
    c010 = _grad(ix, iy + 1, iz, fx, fy - 1, fz)
    c110 = _grad(ix + 1, iy + 1, iz, fx - 1, fy - 1, fz)
    c001 = _grad(ix, iy, iz + 1, fx, fy, fz - 1)
    c101 = _grad(ix + 1, iy, iz + 1, fx - 1, fy, fz - 1)
    c011 = _grad(ix, iy + 1, iz + 1, fx, fy - 1, fz - 1)
    c111 = _grad(ix + 1, iy + 1, iz + 1, fx - 1, fy - 1, fz - 1)
    x00 = c000 + (c100 - c000) * ux
    x10 = c010 + (c110 - c010) * ux
    x01 = c001 + (c101 - c001) * ux
    x11 = c011 + (c111 - c011) * ux
    y0 = x00 + (x10 - x00) * uy
    y1 = x01 + (x11 - x01) * uy
    return y0 + (y1 - y0) * uz


def eval_program_cpu(
    prog: CompiledOslProgram,
    param_overrides: Optional[Dict[str, Any]] = None,
    globals_map: Optional[Dict[str, Tuple[float, float, float]]] = None,
    max_steps: int = 8192,
) -> Dict[str, Tuple[float, float, float]]:
    """Reference CPU execution of CompiledOslProgram (mirrors rtx_osl_eval.hlsl VM)."""
    regs = [[0.0, 0.0, 0.0] for _ in range(MAX_LOCAL_REGS)]
    param_vals = [list(p.default_rgb) for p in prog.params]
    if param_overrides:
        for k, v in param_overrides.items():
            pdef = prog.param_map.get(k)
            if pdef is not None:
                if isinstance(v, (tuple, list)):
                    param_vals[pdef.slot] = [float(v[0]), float(v[1]), float(v[2])]
                else:
                    f = float(v)
                    param_vals[pdef.slot] = [f, f, f]

    g_vals = {
        "P": (0.0, 0.0, 0.0), "N": (0.0, 1.0, 0.0), "Ng": (0.0, 1.0, 0.0),
        "I": (0.0, 0.0, -1.0), "u": (0.5, 0.5, 0.5), "v": (0.5, 0.5, 0.5),
        "dPdx": (0.01, 0.0, 0.0), "dPdy": (0.0, 0.01, 0.0),
        "dNdx": (0.0, 0.0, 0.0), "dNdy": (0.0, 0.0, 0.0),
        "dudx": (0.01, 0.01, 0.01), "dudy": (0.0, 0.0, 0.0),
        "dvdx": (0.0, 0.0, 0.0), "dvdy": (0.01, 0.01, 0.01),
    }
    if globals_map:
        g_vals.update(globals_map)
    gid_to_val = {GLOBAL_IDS[k]: list(v) for k, v in g_vals.items() if k in GLOBAL_IDS}

    def _rd(idx: int) -> List[float]:
        if idx < MAX_LOCAL_REGS:
            return regs[idx]
        if idx < GLOBAL_BASE:
            s = idx - PARAM_BASE
            return param_vals[s] if 0 <= s < len(param_vals) else [0.0, 0.0, 0.0]
        if idx < CONST_BASE:
            return gid_to_val.get(idx, [0.0, 0.0, 0.0])
        c = prog.consts[idx - CONST_BASE]
        return [c[0], c[1], c[2]]

    pc = 0
    steps = 0
    n_ins = len(prog.instrs)
    while 0 <= pc < n_ins and steps < max_steps:
        steps += 1
        op_dst, a, b, c = prog.instrs[pc]
        op = op_dst & 0xFF
        dst = (op_dst >> 8) & 0xFF
        sub = (op_dst >> 16) & 0xFF
        pc += 1

        if op == OP_RET:
            break
        if op == OP_JMP:
            pc = a
            continue
        if op == OP_JZ:
            if abs(_rd(a)[0]) < 0.5:
                pc = b
            continue
        if op == OP_NOP:
            continue

        va = _rd(a)
        vb = _rd(b) if b or op in (OP_ADD, OP_SUB, OP_MUL, OP_DIV, OP_MOD, OP_COMPREF, OP_COMPASSIGN, OP_POW, OP_ATAN2, OP_MIN, OP_MAX, OP_CLAMP, OP_MIX, OP_STEP, OP_SMOOTHSTEP, OP_DOT, OP_CROSS, OP_DISTANCE, OP_EQ, OP_NEQ, OP_LT, OP_LE, OP_GT, OP_GE, OP_BITAND, OP_BITOR, OP_BITXOR, OP_HYPOT, OP_MAKE_VEC3, OP_CELLNOISE, OP_NOISE) else [0.0, 0.0, 0.0]
        vc = _rd(c) if op in (OP_MAKE_VEC3, OP_CLAMP, OP_MIX, OP_SMOOTHSTEP, OP_TEXTURE) else [0.0, 0.0, 0.0]

        if op == OP_ASSIGN:
            regs[dst] = [va[0], va[0], va[0]] if sub == 1 else [va[0], va[1], va[2]]
        elif op == OP_ADD:
            regs[dst] = [va[0] + vb[0], va[1] + vb[1], va[2] + vb[2]]
        elif op == OP_SUB:
            regs[dst] = [va[0] - vb[0], va[1] - vb[1], va[2] - vb[2]]
        elif op == OP_MUL:
            regs[dst] = [va[0] * vb[0], va[1] * vb[1], va[2] * vb[2]]
        elif op == OP_DIV:
            regs[dst] = [va[k] / vb[k] if abs(vb[k]) > 1e-12 else 0.0 for k in range(3)]
        elif op == OP_NEG:
            regs[dst] = [-va[0], -va[1], -va[2]]
        elif op == OP_MOD:
            if sub == 1:
                regs[dst] = [math.fmod(va[k], vb[k]) if abs(vb[k]) > 1e-12 else 0.0 for k in range(3)]
            else:
                regs[dst] = [va[k] - vb[k] * math.floor(va[k] / vb[k]) if abs(vb[k]) > 1e-12 else 0.0 for k in range(3)]
        elif op == OP_COMPREF:
            ci = max(0, min(2, int(round(vb[0]))))
            v = va[ci]
            regs[dst] = [v, v, v]
        elif op == OP_COMPASSIGN:
            ci = max(0, min(2, int(round(vb[0]))))
            regs[dst][ci] = va[0]
        elif op == OP_MAKE_VEC3:
            regs[dst] = [va[0], vb[0], vc[0]]
        elif op == OP_ABS:
            regs[dst] = [abs(x) for x in va]
        elif op == OP_FLOOR:
            regs[dst] = [float(math.floor(x)) for x in va]
        elif op == OP_CEIL:
            regs[dst] = [float(math.ceil(x)) for x in va]
        elif op == OP_ROUND:
            regs[dst] = [float(round(x)) for x in va]
        elif op == OP_TRUNC:
            regs[dst] = [float(math.trunc(x)) for x in va]
        elif op == OP_SQRT:
            regs[dst] = [math.sqrt(max(x, 0.0)) for x in va]
        elif op == OP_POW:
            regs[dst] = [math.pow(max(abs(va[k]), 1e-12), vb[k]) if va[k] != 0.0 or vb[k] <= 0.0 else 0.0 for k in range(3)]
        elif op == OP_EXP:
            regs[dst] = [math.exp(max(-80.0, min(80.0, x))) for x in va]
        elif op == OP_EXP2:
            regs[dst] = [math.pow(2.0, max(-80.0, min(80.0, x))) for x in va]
        elif op == OP_LOG:
            regs[dst] = [math.log(max(x, 1e-12)) for x in va]
        elif op == OP_LOG2:
            regs[dst] = [math.log2(max(x, 1e-12)) for x in va]
        elif op == OP_SIN:
            regs[dst] = [math.sin(x) for x in va]
        elif op == OP_COS:
            regs[dst] = [math.cos(x) for x in va]
        elif op == OP_TAN:
            regs[dst] = [math.tan(x) for x in va]
        elif op == OP_ASIN:
            regs[dst] = [math.asin(max(-1.0, min(1.0, x))) for x in va]
        elif op == OP_ACOS:
            regs[dst] = [math.acos(max(-1.0, min(1.0, x))) for x in va]
        elif op == OP_ATAN:
            regs[dst] = [math.atan(x) for x in va]
        elif op == OP_ATAN2:
            regs[dst] = [math.atan2(va[k], vb[k]) for k in range(3)]
        elif op == OP_SIGN:
            regs[dst] = [1.0 if x > 0 else (-1.0 if x < 0 else 0.0) for x in va]
        elif op == OP_MIN:
            regs[dst] = [min(va[k], vb[k]) for k in range(3)]
        elif op == OP_MAX:
            regs[dst] = [max(va[k], vb[k]) for k in range(3)]
        elif op == OP_CLAMP:
            regs[dst] = [max(vb[k], min(vc[k], va[k])) for k in range(3)]
        elif op == OP_MIX:
            regs[dst] = [va[k] + (vb[k] - va[k]) * vc[k] for k in range(3)]
        elif op == OP_STEP:
            regs[dst] = [1.0 if vb[k] >= va[k] else 0.0 for k in range(3)]
        elif op == OP_SMOOTHSTEP:
            out = []
            for k in range(3):
                e0, e1, x = va[k], vb[k], vc[k]
                t = max(0.0, min(1.0, (x - e0) / (e1 - e0) if abs(e1 - e0) > 1e-12 else (1.0 if x >= e1 else 0.0)))
                out.append(t * t * (3.0 - 2.0 * t))
            regs[dst] = out
        elif op == OP_DOT:
            d = va[0] * vb[0] + va[1] * vb[1] + va[2] * vb[2]
            regs[dst] = [d, d, d]
        elif op == OP_CROSS:
            regs[dst] = [
                va[1] * vb[2] - va[2] * vb[1],
                va[2] * vb[0] - va[0] * vb[2],
                va[0] * vb[1] - va[1] * vb[0],
            ]
        elif op == OP_LENGTH:
            l = math.sqrt(va[0] * va[0] + va[1] * va[1] + va[2] * va[2])
            regs[dst] = [l, l, l]
        elif op == OP_DISTANCE:
            dx, dy, dz = va[0] - vb[0], va[1] - vb[1], va[2] - vb[2]
            l = math.sqrt(dx * dx + dy * dy + dz * dz)
            regs[dst] = [l, l, l]
        elif op == OP_NORMALIZE:
            l = math.sqrt(va[0] * va[0] + va[1] * va[1] + va[2] * va[2])
            regs[dst] = [va[0] / l, va[1] / l, va[2] / l] if l > 1e-12 else [0.0, 0.0, 0.0]
        elif op == OP_LUMINANCE:
            lm = 0.2126 * va[0] + 0.7152 * va[1] + 0.0722 * va[2]
            regs[dst] = [lm, lm, lm]
        elif op == OP_EQ:
            f = 1.0 if ((va == vb) if sub == 1 else (va[0] == vb[0])) else 0.0
            regs[dst] = [f, f, f]
        elif op == OP_NEQ:
            f = 1.0 if ((va != vb) if sub == 1 else (va[0] != vb[0])) else 0.0
            regs[dst] = [f, f, f]
        elif op == OP_LT:
            f = 1.0 if va[0] < vb[0] else 0.0
            regs[dst] = [f, f, f]
        elif op == OP_LE:
            f = 1.0 if va[0] <= vb[0] else 0.0
            regs[dst] = [f, f, f]
        elif op == OP_GT:
            f = 1.0 if va[0] > vb[0] else 0.0
            regs[dst] = [f, f, f]
        elif op == OP_GE:
            f = 1.0 if va[0] >= vb[0] else 0.0
            regs[dst] = [f, f, f]
        elif op == OP_NOT:
            f = 1.0 if abs(va[0]) < 0.5 else 0.0
            regs[dst] = [f, f, f]
        elif op == OP_BITAND:
            f = float(int(va[0]) & int(vb[0]))
            regs[dst] = [f, f, f]
        elif op == OP_BITOR:
            f = float(int(va[0]) | int(vb[0]))
            regs[dst] = [f, f, f]
        elif op == OP_BITXOR:
            f = float(int(va[0]) ^ int(vb[0]))
            regs[dst] = [f, f, f]
        elif op == OP_TRANSFORM_P:
            fsp = (sub >> 4) & 0xF
            tsp = sub & 0xF
            cam_pos = g_vals.get("cam_pos", (0.0, 0.0, 0.0))
            wx, wy, wz = va[0], va[1], va[2]
            if fsp == 2:
                wx, wy, wz = cam_pos[0] + wx, cam_pos[1] + wy, cam_pos[2] - wz
            if tsp == 2:
                wx, wy, wz = wx - cam_pos[0], wy - cam_pos[1], -(wz - cam_pos[2])
            regs[dst] = [wx, wy, wz]
        elif op in (OP_TRANSFORM_V, OP_TRANSFORM_N):
            regs[dst] = [va[0], va[1], va[2]]
        elif op == OP_TEXTURE:
            tid = int(round(va[0]))
            sample_fn = g_vals.get("sample_tex")
            if tid >= 0 and callable(sample_fn):
                tu = vb[0]
                tv = (1.0 - vc[0]) if sub in (0, 1) else vc[0]
                s4 = sample_fn(tid, tu, tv)
                if sub in (1, 3):
                    a_v = float(s4[3]) if len(s4) >= 4 else float(s4[0])
                    regs[dst] = [a_v, a_v, a_v]
                else:
                    regs[dst] = [float(s4[0]), float(s4[1]), float(s4[2])]
            else:
                regs[dst] = [0.0, 0.0, 0.0]
        elif op == OP_CELLNOISE:
            dim = sub & 3
            is_col = bool((sub >> 2) & 1)
            if dim == 1:
                r = _cellnoise3(va[0], 0.0, 0.0, is_col)
            elif dim == 2:
                r = _cellnoise3(va[0], vb[0], 0.0, is_col)
            else:
                r = _cellnoise3(va[0], va[1], va[2], is_col)
            regs[dst] = [r[0], r[1], r[2]]
        elif op == OP_NOISE:
            dim = sub & 3
            is_col = bool((sub >> 2) & 1)
            kind = (sub >> 3) & 7
            px, py, pz = (va[0], 0.0, 0.0) if dim == 1 else ((va[0], vb[0], 0.0) if dim == 2 else (va[0], va[1], va[2]))
            if kind == 2:
                r = _cellnoise3(px, py, pz, is_col)
                regs[dst] = [r[0], r[1], r[2]]
            else:
                v0 = _perlin3(px, py, pz)
                if kind in (1, 4):
                    v0 = 0.5 + 0.5 * v0
                if not is_col:
                    regs[dst] = [v0, v0, v0]
                else:
                    v1 = _perlin3(px + 31.7, py + 17.3, pz + 11.1)
                    v2 = _perlin3(px + 63.1, py + 47.9, pz + 29.3)
                    if kind in (1, 4):
                        v1 = 0.5 + 0.5 * v1
                        v2 = 0.5 + 0.5 * v2
                    regs[dst] = [v0, v1, v2]
        elif op == OP_HYPOT:
            regs[dst] = [math.hypot(va[k], vb[k]) for k in range(3)]
        elif op == OP_EXT_MATH:
            if sub == 0:
                regs[dst] = [math.sinh(max(-40.0, min(40.0, x))) for x in va]
            elif sub == 1:
                regs[dst] = [math.cosh(max(-40.0, min(40.0, x))) for x in va]
            elif sub == 2:
                regs[dst] = [math.tanh(x) for x in va]
            elif sub == 3:
                regs[dst] = [math.copysign(abs(x) ** (1.0 / 3.0), x) for x in va]
            elif sub == 4:
                regs[dst] = [1.0 / math.sqrt(max(x, 1e-12)) for x in va]

    return {name: tuple(regs[r]) for name, (r, _) in prog.output_regs.items()}
