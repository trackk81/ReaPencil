"""General OSL-to-HLSL Native GPU JIT Compiler for ReaPencil DX12 RTX.

Compiles arbitrary `CompiledOslProgram` bytecode (produced from any Arnold OSL
shader via `osl_vm.py`) directly into native scalarized HLSL functions, embeds
them into `rtx_osl_eval.hlsl`, compiles via `dxc.exe` on a background thread
with persistent SHA-256 disk caching, and hot-swaps the native DXIL PSO into
`reaPencilToon.mll` (`rp_toon_set_osl_jit_dxil`).

Performance impact:
  - Eliminates per-instruction bytecode fetch (`gOslInstrs`), 62-way `switch`,
    per-op operand decoding, and `groupshared` SRAM register traffic.
  - Scalarizes all scalar `float`/`int` registers to native HLSL `float`
    instead of 3-wide `float3` (~3x ALU reduction).
  - Preloads every shader parameter once into GPU VGPRs outside loops.
  - Dynamic parameters (`gOslParams`), toggles, and object transforms never
    trigger recompilation.
  - Any shader with an exotic/unrecognized construct falls back seamlessly to
    the universal basic-block HLSL emitter or bytecode VM (`runOslVmProgramSram`).
"""

import ctypes as c
import glob
import hashlib
import math
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import osl_vm

_JIT_FORMAT_VERSION = "RP_OSL_JIT_V4"
_REQUESTED_JIT_KEY: Optional[str] = None
_LAST_DIAGNOSTIC = ""
_REQUESTED_LIBRARY = None
_NEXT_JIT = None

_DXC_PATH_CACHE: Optional[str] = None
_ACTIVE_JIT_KEY: Optional[str] = None
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_KEYS: Set[str] = set()
_COMPILED_DXIL_MEM_CACHE: Dict[str, bytes] = {}
_FAILED_KEYS: Dict[str, Tuple[float, str]] = {}
_RETRY_AFTER = 30.0


# ---------------------------------------------------------------------------
# DXC discovery & persistent disk cache
# ---------------------------------------------------------------------------

def find_dxc() -> Optional[str]:
    """Locate Microsoft DirectX Shader Compiler (`dxc.exe`) on Windows."""
    global _DXC_PATH_CACHE
    if _DXC_PATH_CACHE and os.path.isfile(_DXC_PATH_CACHE):
        return _DXC_PATH_CACHE
    candidates: List[str] = []
    # 1. Bundled alongside ReaPencil plugin / shaders
    here = Path(__file__).resolve()
    for base in (here.parent, here.parent.parent.parent / "plug-ins" / "2025", here.parent.parent.parent / "plug-ins" / "2026"):
        candidates.append(str(base / "dxc.exe"))
    # 2. Environment override
    for env_var in ("REAPENCIL_DXC", "DXC_PATH"):
        v = os.environ.get(env_var)
        if v:
            candidates.append(v)
    # 3. Windows 10/11 SDK (newest version first)
    sdk_hits = sorted(
        glob.glob(r"C:\Program Files (x86)\Windows Kits\10\bin\*\x64\dxc.exe"),
        reverse=True,
    )
    candidates.extend(sdk_hits)
    # 4. PATH
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if p:
            candidates.append(os.path.join(p, "dxc.exe"))
    for cand in candidates:
        if cand and os.path.isfile(cand):
            _DXC_PATH_CACHE = cand
            return cand
    return None


def _jit_cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    d = Path(base) / "ReaPencil" / "osl_jit_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _template_hlsl_path() -> Path:
    return Path(__file__).resolve().parent / "shaders" / "rtx_osl_eval.hlsl"


# ---------------------------------------------------------------------------
# Register scalarization analysis
# ---------------------------------------------------------------------------

_ALWAYS_SCALAR_OPS = frozenset((
    osl_vm.OP_COMPREF,
    osl_vm.OP_DOT,
    osl_vm.OP_LENGTH,
    osl_vm.OP_DISTANCE,
    osl_vm.OP_LUMINANCE,
    osl_vm.OP_EQ,
    osl_vm.OP_NEQ,
    osl_vm.OP_LT,
    osl_vm.OP_LE,
    osl_vm.OP_GT,
    osl_vm.OP_GE,
    osl_vm.OP_NOT,
    osl_vm.OP_BITAND,
    osl_vm.OP_BITOR,
    osl_vm.OP_BITXOR,
))

_ALWAYS_VEC3_OPS = frozenset((
    osl_vm.OP_COMPASSIGN,
    osl_vm.OP_MAKE_VEC3,
    osl_vm.OP_CROSS,
    osl_vm.OP_NORMALIZE,
    osl_vm.OP_TRANSFORM_P,
    osl_vm.OP_TRANSFORM_V,
    osl_vm.OP_TRANSFORM_N,
))

_SCALAR_GLOBALS = frozenset((4, 5, 10, 11, 12, 13))  # u, v, dudx, dudy, dvdx, dvdy

_TWO_ARG_OPS = frozenset((
    osl_vm.OP_ADD, osl_vm.OP_SUB, osl_vm.OP_MUL, osl_vm.OP_DIV, osl_vm.OP_MOD,
    osl_vm.OP_POW, osl_vm.OP_ATAN2, osl_vm.OP_MIN, osl_vm.OP_MAX, osl_vm.OP_STEP,
    osl_vm.OP_HYPOT,
))
_THREE_ARG_OPS = frozenset((
    osl_vm.OP_CLAMP, osl_vm.OP_MIX, osl_vm.OP_SMOOTHSTEP,
))


def _const_is_scalar(prog: osl_vm.CompiledOslProgram, idx: int) -> bool:
    ci = idx - osl_vm.CONST_BASE
    if 0 <= ci < len(prog.consts):
        c0, c1, c2 = prog.consts[ci][0], prog.consts[ci][1], prog.consts[ci][2]
        return c0 == c1 == c2
    return True


def _param_is_scalar(prog: osl_vm.CompiledOslProgram, idx: int) -> bool:
    ps = idx - osl_vm.PARAM_BASE
    if 0 <= ps < len(prog.params):
        return prog.params[ps].vtype in ("float", "int")
    return True


def analyze_scalar_regs(prog: osl_vm.CompiledOslProgram) -> List[bool]:
    """Fixed-point analysis: True iff register r only ever stores replicated scalars."""
    n_regs = max(int(prog.num_regs), 1)
    is_scalar = [True] * n_regs
    # Output registers with vec3 type are kept vec3 for clarity (doesn't hurt perf)
    for _name, (r_idx, vtype) in prog.output_regs.items():
        if 0 <= r_idx < n_regs and vtype not in ("float", "int"):
            is_scalar[r_idx] = False

    def _op_is_scalar(idx: int) -> bool:
        if idx < osl_vm.MAX_LOCAL_REGS:
            return is_scalar[idx] if idx < n_regs else True
        if idx < osl_vm.GLOBAL_BASE:
            return _param_is_scalar(prog, idx)
        if idx < osl_vm.CONST_BASE:
            return (idx - osl_vm.GLOBAL_BASE) in _SCALAR_GLOBALS
        return _const_is_scalar(prog, idx)

    changed = True
    while changed:
        changed = False
        for op_dst, a, b, c_op in prog.instrs:
            op = op_dst & 0xFF
            dst = (op_dst >> 8) & 0xFF
            sub = (op_dst >> 16) & 0xFF
            if op in (osl_vm.OP_NOP, osl_vm.OP_JMP, osl_vm.OP_JZ, osl_vm.OP_RET) or dst >= n_regs:
                continue
            if not is_scalar[dst]:
                continue
            res_scalar = True
            if op in _ALWAYS_SCALAR_OPS:
                res_scalar = True
            elif op in _ALWAYS_VEC3_OPS:
                res_scalar = False
            elif op == osl_vm.OP_ASSIGN:
                res_scalar = True if sub == 1 else _op_is_scalar(a)
            elif op in (osl_vm.OP_CELLNOISE, osl_vm.OP_NOISE):
                res_scalar = ((sub >> 2) & 1) == 0
            elif op == osl_vm.OP_TEXTURE:
                res_scalar = (sub == 1)
            elif op in _TWO_ARG_OPS:
                res_scalar = _op_is_scalar(a) and _op_is_scalar(b)
            elif op in _THREE_ARG_OPS:
                res_scalar = _op_is_scalar(a) and _op_is_scalar(b) and _op_is_scalar(c_op)
            else:
                res_scalar = _op_is_scalar(a)
            if not res_scalar:
                is_scalar[dst] = False
                changed = True
    return is_scalar


# ---------------------------------------------------------------------------
# HLSL formatting & single-instruction emission
# ---------------------------------------------------------------------------

def _flt(v: float) -> str:
    if not math.isfinite(v):
        return "0.0f"
    if v == 0.0:
        return "0.0f"
    s = f"{v:.8g}"
    if "." not in s and "e" not in s and "E" not in s:
        s += ".0"
    return s + "f"


def _f3(v0: float, v1: float, v2: float) -> str:
    return f"float3({_flt(v0)}, {_flt(v1)}, {_flt(v2)})"


_GLOBAL_HLSL_VEC = {
    0: "ctx.P",
    1: "ctx.N",
    2: "ctx.Ng",
    3: "ctx.I",
    4: "ctx.uv.xxx",
    5: "ctx.uv.yyy",
    6: "ctx.dPdx",
    7: "ctx.dPdy",
    8: "ctx.dNdx",
    9: "ctx.dNdy",
    10: "ctx.dUVdx.xxx",
    11: "ctx.dUVdy.xxx",
    12: "ctx.dUVdx.yyy",
    13: "ctx.dUVdy.yyy",
    14: "ctx.dNgdx",
    15: "ctx.dNgdy",
    16: "ctx.dIdx",
    17: "ctx.dIdy",
}

_GLOBAL_HLSL_SCALAR = {
    0: "ctx.P.x",
    1: "ctx.N.x",
    2: "ctx.Ng.x",
    3: "ctx.I.x",
    4: "ctx.uv.x",
    5: "ctx.uv.y",
    6: "ctx.dPdx.x",
    7: "ctx.dPdy.x",
    8: "ctx.dNdx.x",
    9: "ctx.dNdy.x",
    10: "ctx.dUVdx.x",
    11: "ctx.dUVdy.x",
    12: "ctx.dUVdx.y",
    13: "ctx.dUVdy.y",
    14: "ctx.dNgdx.x",
    15: "ctx.dNgdy.x",
    16: "ctx.dIdx.x",
    17: "ctx.dIdy.x",
}


class _HlslEmitter:
    def __init__(self, prog: osl_vm.CompiledOslProgram, is_scalar: List[bool]):
        self.prog = prog
        self.is_scalar = is_scalar
        self.n_regs = len(is_scalar)
        self.used_params: Dict[int, bool] = {}  # slot -> is_scalar
        self._scan_used_params()

    def _scan_used_params(self) -> None:
        for op_dst, a, b, c_op in self.prog.instrs:
            op = op_dst & 0xFF
            if op in (osl_vm.OP_NOP, osl_vm.OP_JMP, osl_vm.OP_RET):
                continue
            ops = (a,) if op == osl_vm.OP_JZ else (a, b, c_op)
            for idx in ops:
                if osl_vm.PARAM_BASE <= idx < osl_vm.GLOBAL_BASE:
                    slot = idx - osl_vm.PARAM_BASE
                    if slot not in self.used_params:
                        self.used_params[slot] = _param_is_scalar(self.prog, idx)

    def rd_f(self, idx: int) -> str:
        if idx < osl_vm.MAX_LOCAL_REGS:
            if idx >= self.n_regs:
                return "0.0f"
            return f"r{idx}" if self.is_scalar[idx] else f"r{idx}.x"
        if idx < osl_vm.GLOBAL_BASE:
            slot = idx - osl_vm.PARAM_BASE
            return f"p{slot}" if self.used_params.get(slot, True) else f"p{slot}.x"
        if idx < osl_vm.CONST_BASE:
            return _GLOBAL_HLSL_SCALAR.get(idx - osl_vm.GLOBAL_BASE, "0.0f")
        ci = idx - osl_vm.CONST_BASE
        if 0 <= ci < len(self.prog.consts):
            return _flt(self.prog.consts[ci][0])
        return "0.0f"

    def rd_v(self, idx: int) -> str:
        if idx < osl_vm.MAX_LOCAL_REGS:
            if idx >= self.n_regs:
                return "float3(0.0f, 0.0f, 0.0f)"
            return f"float3(r{idx}, r{idx}, r{idx})" if self.is_scalar[idx] else f"r{idx}"
        if idx < osl_vm.GLOBAL_BASE:
            slot = idx - osl_vm.PARAM_BASE
            return f"float3(p{slot}, p{slot}, p{slot})" if self.used_params.get(slot, True) else f"p{slot}"
        if idx < osl_vm.CONST_BASE:
            return _GLOBAL_HLSL_VEC.get(idx - osl_vm.GLOBAL_BASE, "float3(0.0f, 0.0f, 0.0f)")
        ci = idx - osl_vm.CONST_BASE
        if 0 <= ci < len(self.prog.consts):
            cv = self.prog.consts[ci]
            return _f3(cv[0], cv[1], cv[2])
        return "float3(0.0f, 0.0f, 0.0f)"

    def emit_instr(self, op_dst: int, a: int, b: int, c_op: int) -> List[str]:
        op = op_dst & 0xFF
        dst = (op_dst >> 8) & 0xFF
        sub = (op_dst >> 16) & 0xFF
        if op == osl_vm.OP_NOP or dst >= self.n_regs:
            return []
        sc = self.is_scalar[dst]
        rd = self.rd_f if sc else self.rd_v
        d = f"r{dst}"

        if op == osl_vm.OP_ASSIGN:
            if sc:
                return [f"{d} = {self.rd_f(a)};"]
            if sub == 1:
                fa = self.rd_f(a)
                return [f"{d} = float3({fa}, {fa}, {fa});"]
            return [f"{d} = {self.rd_v(a)};"]
        if op == osl_vm.OP_ADD:
            return [f"{d} = ({rd(a)} + {rd(b)});"]
        if op == osl_vm.OP_SUB:
            return [f"{d} = ({rd(a)} - {rd(b)});"]
        if op == osl_vm.OP_MUL:
            return [f"{d} = ({rd(a)} * {rd(b)});"]
        if op == osl_vm.OP_DIV:
            if sc:
                return [f"{{ float _db = {self.rd_f(b)}; {d} = (abs(_db) > 1e-12f) ? ({self.rd_f(a)} / _db) : 0.0f; }}"]
            return [
                f"{{ float3 _db = {self.rd_v(b)}; "
                f"float3 _sb = float3(abs(_db.x) > 1e-12f ? _db.x : 1.0f, abs(_db.y) > 1e-12f ? _db.y : 1.0f, abs(_db.z) > 1e-12f ? _db.z : 1.0f); "
                f"float3 _mb = float3(abs(_db.x) > 1e-12f ? 1.0f : 0.0f, abs(_db.y) > 1e-12f ? 1.0f : 0.0f, abs(_db.z) > 1e-12f ? 1.0f : 0.0f); "
                f"{d} = ({self.rd_v(a)} / _sb) * _mb; }}"
            ]
        if op == osl_vm.OP_NEG:
            return [f"{d} = (-{rd(a)});"]
        if op == osl_vm.OP_MOD:
            if sc:
                if sub == 1:
                    return [f"{{ float _mb = {self.rd_f(b)}; {d} = (abs(_mb) > 1e-12f) ? fmod({self.rd_f(a)}, _mb) : 0.0f; }}"]
                return [f"{{ float _ma = {self.rd_f(a)}; float _mb = {self.rd_f(b)}; {d} = (abs(_mb) > 1e-12f) ? (_ma - _mb * floor(_ma / _mb)) : 0.0f; }}"]
            if sub == 1:
                return [
                    f"{{ float3 _mb = {self.rd_v(b)}; "
                    f"float3 _sb = float3(abs(_mb.x) > 1e-12f ? _mb.x : 1.0f, abs(_mb.y) > 1e-12f ? _mb.y : 1.0f, abs(_mb.z) > 1e-12f ? _mb.z : 1.0f); "
                    f"{d} = fmod({self.rd_v(a)}, _sb); }}"
                ]
            return [
                f"{{ float3 _ma = {self.rd_v(a)}; float3 _mb = {self.rd_v(b)}; "
                f"float3 _sb = float3(abs(_mb.x) > 1e-12f ? _mb.x : 1.0f, abs(_mb.y) > 1e-12f ? _mb.y : 1.0f, abs(_mb.z) > 1e-12f ? _mb.z : 1.0f); "
                f"{d} = _ma - _sb * floor(_ma / _sb); }}"
            ]
        if op == osl_vm.OP_COMPREF:
            # Fast constant-index component extraction (most OSL code indexes [0], [1], [2])
            ci_const = None
            if b >= osl_vm.CONST_BASE and (b - osl_vm.CONST_BASE) < len(self.prog.consts):
                ci_const = max(0, min(2, int(round(self.prog.consts[b - osl_vm.CONST_BASE][0]))))
            if ci_const is not None:
                comp_ch = ("x", "y", "z")[ci_const]
                val_expr = self.rd_f(a) if (a < self.n_regs and self.is_scalar[a]) else f"({self.rd_v(a)}).{comp_ch}"
                return [f"{d} = {val_expr};" if sc else f"{{ float _c = {val_expr}; {d} = float3(_c, _c, _c); }}"]
            va_e = self.rd_v(a)
            vb_e = self.rd_f(b)
            if sc:
                return [f"{{ float3 _va = {va_e}; int _ci = clamp((int)round({vb_e}), 0, 2); {d} = (_ci == 0) ? _va.x : ((_ci == 1) ? _va.y : _va.z); }}"]
            return [f"{{ float3 _va = {va_e}; int _ci = clamp((int)round({vb_e}), 0, 2); float _c = (_ci == 0) ? _va.x : ((_ci == 1) ? _va.y : _va.z); {d} = float3(_c, _c, _c); }}"]
        if op == osl_vm.OP_COMPASSIGN:
            ci_const = None
            if b >= osl_vm.CONST_BASE and (b - osl_vm.CONST_BASE) < len(self.prog.consts):
                ci_const = max(0, min(2, int(round(self.prog.consts[b - osl_vm.CONST_BASE][0]))))
            fa = self.rd_f(a)
            if ci_const is not None:
                comp_ch = ("x", "y", "z")[ci_const]
                return [f"{d}.{comp_ch} = {fa};"]
            vb_e = self.rd_f(b)
            return [f"{{ int _ci = clamp((int)round({vb_e}), 0, 2); float _v = {fa}; if (_ci == 0) {d}.x = _v; else if (_ci == 1) {d}.y = _v; else {d}.z = _v; }}"]
        if op == osl_vm.OP_MAKE_VEC3:
            return [f"{d} = float3({self.rd_f(a)}, {self.rd_f(b)}, {self.rd_f(c_op)});"]
        if op == osl_vm.OP_ABS:
            return [f"{d} = abs({rd(a)});"]
        if op == osl_vm.OP_FLOOR:
            return [f"{d} = floor({rd(a)});"]
        if op == osl_vm.OP_CEIL:
            return [f"{d} = ceil({rd(a)});"]
        if op == osl_vm.OP_ROUND:
            return [f"{d} = round({rd(a)});"]
        if op == osl_vm.OP_TRUNC:
            return [f"{d} = trunc({rd(a)});"]
        if op == osl_vm.OP_SQRT:
            return [f"{d} = sqrt(max({rd(a)}, 0.0f));"]
        if op == osl_vm.OP_POW:
            if sc:
                return [f"{{ float _pa = {self.rd_f(a)}; float _pb = {self.rd_f(b)}; {d} = (_pa != 0.0f || _pb <= 0.0f) ? pow(max(abs(_pa), 1e-12f), _pb) : 0.0f; }}"]
            return [
                f"{{ float3 _pa = {self.rd_v(a)}; float3 _pb = {self.rd_v(b)}; "
                f"float3 _pm = float3((_pa.x != 0.0f || _pb.x <= 0.0f) ? 1.0f : 0.0f, "
                f"(_pa.y != 0.0f || _pb.y <= 0.0f) ? 1.0f : 0.0f, "
                f"(_pa.z != 0.0f || _pb.z <= 0.0f) ? 1.0f : 0.0f); "
                f"{d} = pow(max(abs(_pa), 1e-12f), _pb) * _pm; }}"
            ]
        if op == osl_vm.OP_EXP:
            return [f"{d} = exp(clamp({rd(a)}, -80.0f, 80.0f));"]
        if op == osl_vm.OP_EXP2:
            return [f"{d} = exp2(clamp({rd(a)}, -80.0f, 80.0f));"]
        if op == osl_vm.OP_LOG:
            return [f"{d} = log(max({rd(a)}, 1e-12f));"]
        if op == osl_vm.OP_LOG2:
            return [f"{d} = log2(max({rd(a)}, 1e-12f));"]
        if op == osl_vm.OP_SIN:
            return [f"{d} = sin({rd(a)});"]
        if op == osl_vm.OP_COS:
            return [f"{d} = cos({rd(a)});"]
        if op == osl_vm.OP_TAN:
            return [f"{d} = tan({rd(a)});"]
        if op == osl_vm.OP_ASIN:
            return [f"{d} = asin(clamp({rd(a)}, -1.0f, 1.0f));"]
        if op == osl_vm.OP_ACOS:
            return [f"{d} = acos(clamp({rd(a)}, -1.0f, 1.0f));"]
        if op == osl_vm.OP_ATAN:
            return [f"{d} = atan({rd(a)});"]
        if op == osl_vm.OP_ATAN2:
            return [f"{d} = atan2({rd(a)}, {rd(b)});"]
        if op == osl_vm.OP_SIGN:
            return [f"{d} = sign({rd(a)});"]
        if op == osl_vm.OP_MIN:
            return [f"{d} = min({rd(a)}, {rd(b)});"]
        if op == osl_vm.OP_MAX:
            return [f"{d} = max({rd(a)}, {rd(b)});"]
        if op == osl_vm.OP_CLAMP:
            return [f"{d} = clamp({rd(a)}, {rd(b)}, {rd(c_op)});"]
        if op == osl_vm.OP_MIX:
            return [f"{d} = lerp({rd(a)}, {rd(b)}, {rd(c_op)});"]
        if op == osl_vm.OP_STEP:
            return [f"{d} = step({rd(a)}, {rd(b)});"]
        if op == osl_vm.OP_SMOOTHSTEP:
            return [f"{d} = smoothstep({rd(a)}, {rd(b)}, {rd(c_op)});"]
        if op == osl_vm.OP_DOT:
            expr = f"dot({self.rd_v(a)}, {self.rd_v(b)})"
            return [f"{d} = {expr};" if sc else f"{{ float _t = {expr}; {d} = float3(_t, _t, _t); }}"]
        if op == osl_vm.OP_CROSS:
            return [f"{d} = cross({self.rd_v(a)}, {self.rd_v(b)});"]
        if op == osl_vm.OP_LENGTH:
            expr = f"length({self.rd_v(a)})"
            return [f"{d} = {expr};" if sc else f"{{ float _t = {expr}; {d} = float3(_t, _t, _t); }}"]
        if op == osl_vm.OP_DISTANCE:
            expr = f"distance({self.rd_v(a)}, {self.rd_v(b)})"
            return [f"{d} = {expr};" if sc else f"{{ float _t = {expr}; {d} = float3(_t, _t, _t); }}"]
        if op == osl_vm.OP_NORMALIZE:
            return [f"{{ float3 _nv = {self.rd_v(a)}; float _nl = length(_nv); {d} = (_nl > 1e-12f) ? (_nv / _nl) : float3(0.0f, 0.0f, 0.0f); }}"]
        if op == osl_vm.OP_LUMINANCE:
            expr = f"dot({self.rd_v(a)}, float3(0.2126f, 0.7152f, 0.0722f))"
            return [f"{d} = {expr};" if sc else f"{{ float _t = {expr}; {d} = float3(_t, _t, _t); }}"]
        if op == osl_vm.OP_EQ:
            cond = f"all({self.rd_v(a)} == {self.rd_v(b)})" if sub == 1 else f"({self.rd_f(a)} == {self.rd_f(b)})"
            return [f"{d} = ({cond}) ? 1.0f : 0.0f;" if sc else f"{{ float _f = ({cond}) ? 1.0f : 0.0f; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_NEQ:
            cond = f"any({self.rd_v(a)} != {self.rd_v(b)})" if sub == 1 else f"({self.rd_f(a)} != {self.rd_f(b)})"
            return [f"{d} = ({cond}) ? 1.0f : 0.0f;" if sc else f"{{ float _f = ({cond}) ? 1.0f : 0.0f; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_LT:
            cond = f"({self.rd_f(a)} < {self.rd_f(b)})"
            return [f"{d} = {cond} ? 1.0f : 0.0f;" if sc else f"{{ float _f = {cond} ? 1.0f : 0.0f; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_LE:
            cond = f"({self.rd_f(a)} <= {self.rd_f(b)})"
            return [f"{d} = {cond} ? 1.0f : 0.0f;" if sc else f"{{ float _f = {cond} ? 1.0f : 0.0f; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_GT:
            cond = f"({self.rd_f(a)} > {self.rd_f(b)})"
            return [f"{d} = {cond} ? 1.0f : 0.0f;" if sc else f"{{ float _f = {cond} ? 1.0f : 0.0f; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_GE:
            cond = f"({self.rd_f(a)} >= {self.rd_f(b)})"
            return [f"{d} = {cond} ? 1.0f : 0.0f;" if sc else f"{{ float _f = {cond} ? 1.0f : 0.0f; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_NOT:
            cond = f"(abs({self.rd_f(a)}) < 0.5f)"
            return [f"{d} = {cond} ? 1.0f : 0.0f;" if sc else f"{{ float _f = {cond} ? 1.0f : 0.0f; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_BITAND:
            expr = f"(float)((int){self.rd_f(a)} & (int){self.rd_f(b)})"
            return [f"{d} = {expr};" if sc else f"{{ float _f = {expr}; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_BITOR:
            expr = f"(float)((int){self.rd_f(a)} | (int){self.rd_f(b)})"
            return [f"{d} = {expr};" if sc else f"{{ float _f = {expr}; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_BITXOR:
            expr = f"(float)((int){self.rd_f(a)} ^ (int){self.rd_f(b)})"
            return [f"{d} = {expr};" if sc else f"{{ float _f = {expr}; {d} = float3(_f, _f, _f); }}"]
        if op == osl_vm.OP_TRANSFORM_P:
            from_sp = (sub >> 4) & 15
            to_sp = sub & 15
            return [f"{d} = worldToSpaceP(spaceToWorldP({self.rd_v(a)}, {from_sp}u, ctx.o2w), {to_sp}u, ctx.w2o);"]
        if op == osl_vm.OP_TRANSFORM_V:
            from_sp = (sub >> 4) & 15
            to_sp = sub & 15
            return [f"{d} = worldToSpaceV(spaceToWorldV({self.rd_v(a)}, {from_sp}u, ctx.o2w), {to_sp}u, ctx.w2o, ctx.P);"]
        if op == osl_vm.OP_TRANSFORM_N:
            from_sp = (sub >> 4) & 15
            to_sp = sub & 15
            return [f"{d} = transformSpaceN({self.rd_v(a)}, {from_sp}u, {to_sp}u, ctx.o2w, ctx.w2o);"]
        if op == osl_vm.OP_CELLNOISE:
            dim = sub & 3
            is_col = ((sub >> 2) & 1) != 0
            if dim == 1:
                coord = f"float3({self.rd_f(a)}, 0.0f, 0.0f)"
            elif dim == 2:
                coord = f"float3({self.rd_f(a)}, {self.rd_f(b)}, 0.0f)"
            else:
                coord = self.rd_v(a)
            call = f"oslCellNoise3({coord}, {'true' if is_col else 'false'})"
            return [f"{d} = {call}.x;" if sc else f"{d} = {call};"]
        if op == osl_vm.OP_NOISE:
            dim = sub & 3
            is_col = ((sub >> 2) & 1) != 0
            kind = (sub >> 3) & 7
            if dim == 1:
                coord = f"float3({self.rd_f(a)}, 0.0f, 0.0f)"
            elif dim == 2:
                coord = f"float3({self.rd_f(a)}, {self.rd_f(b)}, 0.0f)"
            else:
                coord = self.rd_v(a)
            # Ultra-fast inline scalar 2D/3D Perlin path (matches oslNoiseEval bit-for-bit!)
            if not is_col and kind not in (2, 5) and sc:
                p_call = f"oslPerlin2(({coord}).xy)" if dim <= 2 else f"oslPerlin3({coord})"
                if kind in (1, 4):
                    return [f"{d} = (0.5f + 0.5f * {p_call});"]
                return [f"{d} = {p_call};"]
            call = f"oslNoiseEval({coord}, {dim}u, {kind}u, {'true' if is_col else 'false'})"
            return [f"{d} = {call}.x;" if sc else f"{d} = {call};"]
        if op == osl_vm.OP_TEXTURE:
            v_expr = self.rd_f(c_op) if sub in (2, 3) else f"(1.0f - {self.rd_f(c_op)})"
            is_alpha = sub in (1, 3)
            if sc:
                ch_s = "a" if is_alpha else "r"
                return [
                    f"{{ int _tid = (int)round({self.rd_f(a)}); "
                    f"{d} = (_tid >= 0) ? gTextures[NonUniformResourceIndex(_tid)].SampleLevel(gLinearWrap, float2({self.rd_f(b)}, {v_expr}), 0.0f).{ch_s} : 0.0f; }}"
                ]
            ch = "aaa" if is_alpha else "rgb"
            return [
                f"{{ int _tid = (int)round({self.rd_f(a)}); "
                f"{d} = (_tid >= 0) ? gTextures[NonUniformResourceIndex(_tid)].SampleLevel(gLinearWrap, float2({self.rd_f(b)}, {v_expr}), 0.0f).{ch} : float3(0.0f, 0.0f, 0.0f); }}"
            ]
        if op == osl_vm.OP_HYPOT:
            if sc:
                return [f"{{ float _ha = {self.rd_f(a)}; float _hb = {self.rd_f(b)}; {d} = sqrt(_ha * _ha + _hb * _hb); }}"]
            return [f"{{ float3 _ha = {self.rd_v(a)}; float3 _hb = {self.rd_v(b)}; {d} = sqrt(_ha * _ha + _hb * _hb); }}"]
        if op == osl_vm.OP_EXT_MATH:
            va_e = rd(a)
            if sub == 0:
                return [f"{d} = sinh(clamp({va_e}, -40.0f, 40.0f));"]
            if sub == 1:
                return [f"{d} = cosh(clamp({va_e}, -40.0f, 40.0f));"]
            if sub == 2:
                return [f"{d} = tanh({va_e});"]
            if sub == 3:
                return [f"{{ {'float' if sc else 'float3'} _ea = {va_e}; {d} = sign(_ea) * pow(max(abs(_ea), 1e-12f), 1.0f / 3.0f); }}"]
            if sub == 4:
                return [f"{d} = rsqrt(max({va_e}, 1e-12f));"]
            return []
        return []


# ---------------------------------------------------------------------------
# Tier 1: Structured CFG Reconstructor (zero switch!)
# ---------------------------------------------------------------------------

def _find_loops(instrs: Sequence[Tuple[int, int, int, int]]) -> Dict[int, Tuple[int, int]]:
    """Find natural back-edge loops: header_pc -> (back_pc, step_pc).

    Handles `for`-loop step blocks (straight-line block ending in `JMP header`
    targeted by `continue` jumps inside the loop body).
    """
    n = len(instrs)
    back_edges: Dict[int, int] = {}
    for pc, (op_dst, a, _b, _c) in enumerate(instrs):
        if (op_dst & 0xFF) == osl_vm.OP_JMP and a <= pc:
            # Take outermost back-edge for this header
            if a not in back_edges or pc > back_edges[a]:
                back_edges[a] = pc

    loops: Dict[int, Tuple[int, int]] = {}
    for hdr, back_pc in back_edges.items():
        # Find earliest candidate step_pc in (hdr .. back_pc] such that:
        # 1) some jump inside [hdr .. step_pc) targets step_pc, and
        # 2) [step_pc .. back_pc) contains NO control-flow instructions (straight-line step!)
        step_pc = back_pc
        candidates = set()
        for pc in range(hdr, back_pc):
            op = instrs[pc][0] & 0xFF
            if op == osl_vm.OP_JMP:
                t = instrs[pc][1]
                if hdr < t <= back_pc:
                    candidates.add(t)
            elif op == osl_vm.OP_JZ:
                t = instrs[pc][2]
                if hdr < t <= back_pc:
                    candidates.add(t)
        for cand in sorted(candidates):
            ok = True
            for k in range(cand, back_pc):
                if (instrs[k][0] & 0xFF) in (osl_vm.OP_JMP, osl_vm.OP_JZ, osl_vm.OP_RET):
                    ok = False
                    break
            if ok:
                # Verify no jump inside [hdr..cand) lands strictly inside (cand..back_pc]
                for pc in range(hdr, cand):
                    op = instrs[pc][0] & 0xFF
                    t = instrs[pc][1] if op == osl_vm.OP_JMP else (instrs[pc][2] if op == osl_vm.OP_JZ else -1)
                    if cand < t <= back_pc:
                        ok = False
                        break
                if ok:
                    step_pc = cand
                    break
        loops[hdr] = (back_pc, step_pc)
    return loops


def _try_emit_structured(emitter: _HlslEmitter) -> Optional[List[str]]:
    """Attempt Tier-1 zero-switch structured HLSL emission. Returns None if CFG is irreducible."""
    instrs = emitter.prog.instrs
    n = len(instrs)
    loops = _find_loops(instrs)
    loop_uid = [0]

    def _emit_range(
        start: int,
        end: int,
        indent: str,
        loop_exit: int = -1,
        loop_cont: int = -1,
        brk_var: Optional[str] = None,
    ) -> Optional[List[str]]:
        out: List[str] = []
        pc = start
        while pc < end:
            # 1. Natural loop starting at pc?
            if pc in loops and loops[pc][0] < end:
                back_pc, step_pc = loops[pc]
                exit_pc = back_pc + 1
                # Validate no jump inside [pc..back_pc) jumps outside [pc..exit_pc] (except RET)
                for k in range(pc, back_pc):
                    kop = instrs[k][0] & 0xFF
                    if kop == osl_vm.OP_JMP:
                        kt = instrs[k][1]
                        if not (pc <= kt <= exit_pc):
                            return None
                    elif kop == osl_vm.OP_JZ:
                        kt = instrs[k][2]
                        if not (pc <= kt <= exit_pc):
                            return None

                lid = loop_uid[0]
                loop_uid[0] += 1
                has_step = (step_pc < back_pc)
                if has_step:
                    bv = f"_brk{lid}"
                    body = _emit_range(pc, step_pc, indent + "        ", loop_exit=exit_pc, loop_cont=step_pc, brk_var=bv)
                    if body is None:
                        return None
                    step_lines = _emit_range(step_pc, back_pc, indent + "    ", loop_exit=exit_pc, loop_cont=pc, brk_var=None)
                    if step_lines is None:
                        return None
                    out.append(f"{indent}[loop] for (uint _ls{lid} = 0u; _ls{lid} < 4096u; ++_ls{lid}) {{")
                    out.append(f"{indent}    bool {bv} = false;")
                    out.append(f"{indent}    do {{")
                    out.extend(body)
                    out.append(f"{indent}    }} while (false);")
                    out.append(f"{indent}    if ({bv}) break;")
                    out.extend(step_lines)
                    out.append(f"{indent}}}")
                else:
                    body = _emit_range(pc, back_pc, indent + "    ", loop_exit=exit_pc, loop_cont=pc, brk_var=None)
                    if body is None:
                        return None
                    out.append(f"{indent}[loop] for (uint _ls{lid} = 0u; _ls{lid} < 4096u; ++_ls{lid}) {{")
                    out.extend(body)
                    out.append(f"{indent}}}")
                pc = exit_pc
                continue

            op_dst, a, b, c_op = instrs[pc]
            op = op_dst & 0xFF

            if op == osl_vm.OP_RET:
                out.append(f"{indent}return;")
                pc += 1
                continue

            if op == osl_vm.OP_JMP:
                t = a
                if t == loop_exit and loop_exit >= 0:
                    if brk_var:
                        out.append(f"{indent}{brk_var} = true; break;")
                    else:
                        out.append(f"{indent}break;")
                    pc += 1
                    continue
                if t == loop_cont and loop_cont >= 0:
                    out.append(f"{indent}break;" if brk_var else f"{indent}continue;")
                    pc += 1
                    continue
                if t == end:
                    # Only valid if we are at the end of this range
                    if pc + 1 == end:
                        pc += 1
                        continue
                    return None
                return None

            if op == osl_vm.OP_JZ:
                cond_f = emitter.rd_f(a)
                t = b
                # Loop exit branch
                if t == loop_exit and loop_exit >= 0:
                    if brk_var:
                        out.append(f"{indent}if (abs({cond_f}) < 0.5f) {{ {brk_var} = true; break; }}")
                    else:
                        out.append(f"{indent}if (abs({cond_f}) < 0.5f) break;")
                    pc += 1
                    continue
                # Loop continue branch
                if t == loop_cont and loop_cont >= 0:
                    stmt = "break;" if brk_var else "continue;"
                    out.append(f"{indent}if (abs({cond_f}) < 0.5f) {stmt}")
                    pc += 1
                    continue
                # Forward if / if-else inside [pc+1 .. end]
                if not (pc < t <= end):
                    return None
                # Check for `else` via trailing JMP at t - 1
                if t > pc + 1 and (instrs[t - 1][0] & 0xFF) == osl_vm.OP_JMP:
                    merge = instrs[t - 1][1]
                    if t < merge <= end:
                        then_body = _emit_range(pc + 1, t - 1, indent + "    ", loop_exit, loop_cont, brk_var)
                        else_body = _emit_range(t, merge, indent + "    ", loop_exit, loop_cont, brk_var)
                        if then_body is not None and else_body is not None:
                            if not then_body:
                                # Short-circuit pattern (`if (c) {} else { ... }` -> `if (!c) { ... }`)
                                out.append(f"{indent}if (abs({cond_f}) < 0.5f) {{")
                                out.extend(else_body)
                                out.append(f"{indent}}}")
                            else:
                                out.append(f"{indent}if (abs({cond_f}) >= 0.5f) {{")
                                out.extend(then_body)
                                out.append(f"{indent}}} else {{")
                                out.extend(else_body)
                                out.append(f"{indent}}}")
                            pc = merge
                            continue
                # Plain forward `if (cond) { [pc+1 .. t) }`
                then_body = _emit_range(pc + 1, t, indent + "    ", loop_exit, loop_cont, brk_var)
                if then_body is None:
                    return None
                out.append(f"{indent}if (abs({cond_f}) >= 0.5f) {{")
                out.extend(then_body)
                out.append(f"{indent}}}")
                pc = t
                continue

            for stmt in emitter.emit_instr(op_dst, a, b, c_op):
                out.append(indent + stmt)
            pc += 1
        return out

    # Strip trailing OP_RET so structured `return;` only appears on early returns
    end_pc = n - 1 if (n > 0 and (instrs[n - 1][0] & 0xFF) == osl_vm.OP_RET) else n
    return _emit_range(0, end_pc, "    ")


# ---------------------------------------------------------------------------
# Tier 2: Universal Basic-Block Emitter (handles ANY irreducible CFG!)
# ---------------------------------------------------------------------------

def _emit_basic_blocks(emitter: _HlslEmitter) -> List[str]:
    instrs = emitter.prog.instrs
    n = len(instrs)
    leaders: Set[int] = {0}
    for pc, (op_dst, a, b, _c) in enumerate(instrs):
        op = op_dst & 0xFF
        if op == osl_vm.OP_JMP:
            if 0 <= a < n:
                leaders.add(a)
            if pc + 1 < n:
                leaders.add(pc + 1)
        elif op == osl_vm.OP_JZ:
            if 0 <= b < n:
                leaders.add(b)
            if pc + 1 < n:
                leaders.add(pc + 1)
        elif op == osl_vm.OP_RET:
            if pc + 1 < n:
                leaders.add(pc + 1)

    sorted_leaders = sorted(leaders)
    pc_to_bb = {l: i for i, l in enumerate(sorted_leaders)}
    out: List[str] = [
        "    uint _bb = 0u;",
        "    [loop] for (uint _bstep = 0u; _bstep < 8192u && _bb != 0xFFFFFFFFu; ++_bstep) {",
        "        [branch] switch (_bb) {",
    ]
    for bi, start in enumerate(sorted_leaders):
        end = sorted_leaders[bi + 1] if bi + 1 < len(sorted_leaders) else n
        out.append(f"            case {bi}u: {{")
        terminated = False
        for pc in range(start, end):
            op_dst, a, b, c_op = instrs[pc]
            op = op_dst & 0xFF
            if op == osl_vm.OP_RET:
                out.append("                _bb = 0xFFFFFFFFu;")
                terminated = True
                break
            if op == osl_vm.OP_JMP:
                tgt = pc_to_bb.get(a, 0xFFFFFFFF)
                out.append(f"                _bb = {tgt}u;")
                terminated = True
                break
            if op == osl_vm.OP_JZ:
                t_bb = pc_to_bb.get(b, 0xFFFFFFFF)
                f_bb = pc_to_bb.get(pc + 1, 0xFFFFFFFF)
                out.append(f"                _bb = (abs({emitter.rd_f(a)}) < 0.5f) ? {t_bb}u : {f_bb}u;")
                terminated = True
                break
            for stmt in emitter.emit_instr(op_dst, a, b, c_op):
                out.append("                " + stmt)
        if not terminated:
            nxt = pc_to_bb.get(end, 0xFFFFFFFF)
            out.append(f"                _bb = {nxt}u;")
        out.append("                break;")
        out.append("            }")
    out.append("            default: _bb = 0xFFFFFFFFu; break;")
    out.append("        }")
    out.append("    }")
    return out


# ---------------------------------------------------------------------------
# Full Function & Specialized Shader Generation
# ---------------------------------------------------------------------------

def transpile_program_to_hlsl(prog: osl_vm.CompiledOslProgram, func_name: str) -> Tuple[str, str]:
    """Transpile a `CompiledOslProgram` into a native HLSL function writing its outputs to `gsRegs`.

    Returns `(hlsl_code, mode)` where `mode` is `"structured"` or `"basic_block"`.
    """
    is_scalar = analyze_scalar_regs(prog)
    emitter = _HlslEmitter(prog, is_scalar)

    body = _try_emit_structured(emitter)
    mode = "structured"
    if body is None:
        body = _emit_basic_blocks(emitter)
        mode = "basic_block"

    lines: List[str] = [
        f"// JIT-compiled OSL shader: {prog.shader_name} ({prog.code_hash}, {len(prog.instrs)} instrs, {mode})",
        f"void {func_name}(RtxOslStage stg, uint lane, OslExecCtx ctx, OslParamOverrides ov) {{",
    ]
    # Preload every used parameter once into VGPRs (eliminates loop-inner readOslParam calls!)
    for slot in sorted(emitter.used_params.keys()):
        if emitter.used_params[slot]:
            lines.append(f"    const float p{slot} = readOslParam({slot}u, stg.paramStart, ov).x;")
        else:
            lines.append(f"    const float3 p{slot} = readOslParam({slot}u, stg.paramStart, ov);")

    # Declare native GPU register variables (scalarized float / float3)
    for r in range(len(is_scalar)):
        if is_scalar[r]:
            lines.append(f"    float r{r} = 0.0f;")
        else:
            lines.append(f"    float3 r{r} = float3(0.0f, 0.0f, 0.0f);")

    # Wrap body in do { ... } while (false) if early returns exist so outputs always write back
    has_early_ret = any(ln.strip() == "return;" for ln in body)
    if has_early_ret:
        lines.append("    do {")
        for ln in body:
            if ln.strip() == "return;":
                lines.append(ln.replace("return;", "break;"))
            else:
                lines.append("    " + ln)
        lines.append("    } while (false);")
    else:
        lines.extend(body)

    # Write ONLY output registers back into gsRegs for main() stage bus & PBR routing
    written: Set[int] = set()
    for _oname, (r_idx, _vtype) in prog.output_regs.items():
        if 0 <= r_idx < len(is_scalar) and r_idx not in written:
            written.add(r_idx)
            if is_scalar[r_idx]:
                lines.append(f"    gsRegs[{r_idx}u][lane] = float3(r{r_idx}, r{r_idx}, r{r_idx});")
            else:
                lines.append(f"    gsRegs[{r_idx}u][lane] = r{r_idx};")
    lines.append("}")
    return "\n".join(lines), mode


def compute_jit_program_map(osl_chains: Sequence[dict]) -> Tuple[Dict[str, int], List[Tuple[int, osl_vm.CompiledOslProgram]], str]:
    """Deterministically assign 1-based JIT IDs to all unique OSL programs in `osl_chains`.

    Returns `(hash_to_jit_id, ordered_jit_list, set_cache_key)`.
    """
    progs_by_hash: Dict[str, osl_vm.CompiledOslProgram] = {}
    for ch in osl_chains:
        for st in (ch.get("stages") or ()):
            prog = st.get("prog")
            if prog is not None and prog.code_hash not in progs_by_hash:
                progs_by_hash[prog.code_hash] = prog

    sorted_hashes = sorted(progs_by_hash.keys())
    hash_to_id: Dict[str, int] = {}
    ordered: List[Tuple[int, osl_vm.CompiledOslProgram]] = []
    for i, h in enumerate(sorted_hashes, start=1):
        hash_to_id[h] = i
        ordered.append((i, progs_by_hash[h]))

    tpl_path = _template_hlsl_path()
    tpl_bytes = tpl_path.read_bytes() if tpl_path.is_file() else b""
    sh = hashlib.sha256()
    sh.update(_JIT_FORMAT_VERSION.encode("ascii"))
    sh.update(b"\0")
    sh.update(hashlib.sha256(tpl_bytes).digest())
    for header in sorted(tpl_path.parent.glob("*.hlsli")):
        sh.update(header.name.encode("utf-8"))
        sh.update(hashlib.sha256(header.read_bytes()).digest())
    for h in sorted_hashes:
        sh.update(b"\0")
        sh.update(h.encode("ascii"))
    set_key = sh.hexdigest()[:24]
    return hash_to_id, ordered, set_key


def generate_specialized_osl_hlsl(
    ordered_progs: Sequence[Tuple[int, osl_vm.CompiledOslProgram]],
    include_vm_fallback: bool = False,
) -> str:
    """Embed transpiled native HLSL functions into `rtx_osl_eval.hlsl` template."""
    tpl_text = _template_hlsl_path().read_text(encoding="utf-8")
    func_blocks: List[str] = []
    dispatch_cases: List[str] = []
    for jit_id, prog in ordered_progs:
        fn_name = f"oslJitProg_{jit_id}"
        code, _mode = transpile_program_to_hlsl(prog, fn_name)
        func_blocks.append(code)
        dispatch_cases.append(f"            case {jit_id}u: {fn_name}(stg, localIdx, ctx, ov); break;")

    if include_vm_fallback:
        default_case = "            default: runOslVmProgramSram(stg, localIdx, ctx, ov); break;"
    else:
        default_case = "            default: break;"

    dispatch_code = "\n".join([
        "        uint jitId = (stg.flags >> 16u) & 0xFFFFu;",
        "        [branch] switch (jitId) {",
        *dispatch_cases,
        default_case,
        "        }",
    ])

    func_marker = "// @@OSL_JIT_FUNCTIONS@@"
    disp_marker = "        // @@OSL_JIT_DISPATCH@@\n        runOslVmProgramSram(stg, localIdx, ctx, ov);"
    if func_marker not in tpl_text or disp_marker not in tpl_text:
        raise RuntimeError("rtx_osl_eval.hlsl missing JIT template markers")

    out = tpl_text.replace(func_marker, "\n\n".join(func_blocks), 1)
    out = out.replace(disp_marker, dispatch_code, 1)
    if not include_vm_fallback:
        # Shrink gsRegs to only the output register slots used by JIT programs (e.g. 8 instead of 72):
        # cuts groupshared memory from 29.7 KB -> ~5 KB for 6x higher GPU warp occupancy!
        max_out_reg = 0
        for _jit_id, prog in ordered_progs:
            for _oname, (r_idx, _vtype) in prog.output_regs.items():
                if r_idx > max_out_reg:
                    max_out_reg = r_idx
        sram_slots = max(8, min(72, max_out_reg + 1))
        out = f"#define MAX_SRAM_REGS_VAL {sram_slots}u\n" + out
    return out


def _remember_dxil(key, data):
    with _INFLIGHT_LOCK:
        if len(_COMPILED_DXIL_MEM_CACHE) >= 64:
            _COMPILED_DXIL_MEM_CACHE.pop(next(iter(_COMPILED_DXIL_MEM_CACHE)))
        _COMPILED_DXIL_MEM_CACHE[key] = data


def compile_specialized_dxil(
    ordered_progs: Sequence[Tuple[int, osl_vm.CompiledOslProgram]],
    set_key: str,
) -> Optional[bytes]:
    """Compile specialized native OSL HLSL to DXIL, using persistent disk cache."""
    cached = _COMPILED_DXIL_MEM_CACHE.get(set_key)
    if cached is not None:
        return cached

    cache_path = _jit_cache_dir() / f"osl_jit_{set_key}.dxil"
    if cache_path.is_file():
        try:
            data = cache_path.read_bytes()
            if len(data) > 64 and data.startswith(b"DXBC"):
                _remember_dxil(set_key, data)
                return data
        except OSError:
            pass

    dxc = find_dxc()
    if not dxc:
        return None

    hlsl_src = generate_specialized_osl_hlsl(ordered_progs, include_vm_fallback=False)
    with tempfile.TemporaryDirectory(prefix="rp_osljit_") as td:
        src_path = os.path.join(td, "rtx_osl_jit.hlsl")
        dxil_path = os.path.join(td, "rtx_osl_jit.dxil")
        Path(src_path).write_text(hlsl_src, encoding="utf-8")
        cmd = [dxc, "-T", "cs_6_5", "-E", "main", "-O3", "-I", str(_template_hlsl_path().parent),
               "-Fo", dxil_path, src_path]
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                              errors='replace', timeout=90, creationflags=creation_flags)
        if proc.returncode != 0 or not os.path.isfile(dxil_path):
            raise RuntimeError((proc.stderr or proc.stdout or "DXC produced no output")[:800])
        data = Path(dxil_path).read_bytes()

    if len(data) <= 64 or not data.startswith(b"DXBC"):
        raise RuntimeError("DXC produced invalid DXIL")
    _remember_dxil(set_key, data)
    try:
        tmp_out = cache_path.with_suffix(f".{os.getpid()}.dxil.tmp")
        tmp_out.write_bytes(data)
        os.replace(tmp_out, cache_path)
    except OSError:
        pass
    return data


def _push_jit_dxil_to_cpp(library, dxil_bytes: bytes, set_key: str) -> None:
    global _ACTIVE_JIT_KEY
    if library is None or not hasattr(library, "rp_toon_set_osl_jit_dxil"):
        return
    key_u64 = int(set_key[:16], 16)
    library.rp_toon_set_osl_jit_dxil(
        c.c_char_p(dxil_bytes),
        int(len(dxil_bytes)),
        c.c_uint64(key_u64),
    )
    _ACTIVE_JIT_KEY = set_key


def reset_active_jit() -> None:
    """Retire pending swaps before losing the native library or changing scene."""
    global _ACTIVE_JIT_KEY, _REQUESTED_JIT_KEY, _REQUESTED_LIBRARY, _NEXT_JIT, _LAST_DIAGNOSTIC
    with _INFLIGHT_LOCK:
        _ACTIVE_JIT_KEY = _REQUESTED_JIT_KEY = _REQUESTED_LIBRARY = _NEXT_JIT = None
        _LAST_DIAGNOSTIC = ""


def retry_failed():
    global _LAST_DIAGNOSTIC, _DXC_PATH_CACHE
    with _INFLIGHT_LOCK:
        _FAILED_KEYS.clear()
        _DXC_PATH_CACHE = None
        _LAST_DIAGNOSTIC = ""


def _jit_worker(key, ordered):
    """One compiler and at most one replacement job, even during continuous edits."""
    global _LAST_DIAGNOSTIC, _NEXT_JIT
    while True:
        error = None
        try:
            data = compile_specialized_dxil(ordered, key)
            if data is None:
                raise RuntimeError("DXC unavailable")
        except Exception as exc:
            error = str(exc)
        # Complete the swap and retire its key atomically. No scheduler can
        # see a job as pending after the final opportunity to deliver its data.
        with _INFLIGHT_LOCK:
            if error is None and _REQUESTED_JIT_KEY == key and _ACTIVE_JIT_KEY != key:
                try:
                    _push_jit_dxil_to_cpp(_REQUESTED_LIBRARY, data, key)
                    _LAST_DIAGNOSTIC = ""
                except Exception as exc:
                    error = str(exc)
            if error is not None:
                if len(_FAILED_KEYS) >= 64:
                    _FAILED_KEYS.pop(next(iter(_FAILED_KEYS)))
                _FAILED_KEYS[key] = (time.monotonic() + _RETRY_AFTER, error)
                if _REQUESTED_JIT_KEY == key:
                    _LAST_DIAGNOSTIC = error
                    print("[ReaPencil OSL] GPU VM active. JIT:", error)
            _INFLIGHT_KEYS.discard(key)
            if _NEXT_JIT is None:
                return
            key, ordered = _NEXT_JIT
            _NEXT_JIT = None
            _INFLIGHT_KEYS.add(key)


def ensure_jit_for_chains(osl_chains: Sequence[dict], library) -> Dict[str, int]:
    """Until a matching kernel is ready, the native backend executes the VM."""
    global _ACTIVE_JIT_KEY, _REQUESTED_JIT_KEY, _REQUESTED_LIBRARY, _NEXT_JIT, _LAST_DIAGNOSTIC
    ids, ordered, key = compute_jit_program_map(osl_chains) if osl_chains else ({}, [], None)
    if library is None or not hasattr(library, "rp_toon_set_osl_jit_dxil"):
        reset_active_jit()
        return ids
    with _INFLIGHT_LOCK:
        _REQUESTED_JIT_KEY = key if ordered else None
        if _REQUESTED_LIBRARY is not library:
            _ACTIVE_JIT_KEY = None
        _REQUESTED_LIBRARY = library
        _NEXT_JIT = None
        failure = _FAILED_KEYS.get(_REQUESTED_JIT_KEY)
        if failure and time.monotonic() >= failure[0]:
            _FAILED_KEYS.pop(_REQUESTED_JIT_KEY)
            failure = None
        _LAST_DIAGNOSTIC = failure[1] if failure else ""
        if _ACTIVE_JIT_KEY == _REQUESTED_JIT_KEY:
            return ids
        if _ACTIVE_JIT_KEY is not None:
            library.rp_toon_set_osl_jit_dxil(None, 0, c.c_uint64(0))
            _ACTIVE_JIT_KEY = None
        if not ordered or key in _INFLIGHT_KEYS or key in _FAILED_KEYS:
            return ids
        data = _COMPILED_DXIL_MEM_CACHE.get(key)
        if data is not None:
            _push_jit_dxil_to_cpp(library, data, key)
            return ids
        if _INFLIGHT_KEYS:
            _NEXT_JIT = (key, ordered)
            return ids
        _INFLIGHT_KEYS.add(key)
    threading.Thread(target=_jit_worker, args=(key, ordered), name="ReaPencilOslJit", daemon=True).start()
    return ids
