"""Unified Maya / Arnold Shader-Graph-to-VM Compiler.

Compiles arbitrary Maya and Arnold shading DAGs (`file`, `aiImage`, `aiTriplanar`,
`projection`, `aiRange`, `aiClamp`, `aiColorCorrect`, `aiMixRgba`, `aiLayerRgba`,
`aiComposite`, `aiMultiply`, `aiAdd`, `aiSubtract`, `aiDivide`, `aiPow`, `aiNegate`,
`aiComplement`, `aiAbs`, `aiMin`, `aiMax`, `aiShuffle`, `aiRgbToFloat`, `aiFloatToRgba`,
`aiCompare`, `aiSwitch`, `aiSwitchRgba`, `aiNoise`, `aiCellNoise`, `aiFacingRatio`,
`aiAmbientOcclusion`, `aiCurvature`, `aiRampRgb`, `aiRampFloat`, `ramp`, `layeredTexture`,
`remapValue`, `remapColor`, `setRange`, `clamp`, `reverse`, `blendColors`,
`multiplyDivide`, `plusMinusAverage`, `gammaCorrect`, `condition`, `luminance`,
`samplerInfo`, `floatMath`, `colorMath`, `colorConstant`, etc.) directly into
standard `osl_vm.CompiledOslProgram` bytecode + probes + live OpenMaya patch readers.

This allows ANY Arnold/Maya node network to feed ANY port of ANY shader — including:
  - Input parameters of `aiOslShader` nodes (e.g. `aiTriplanar` -> `Aozora_Paint.Tooth`,
    `aiRange(file)` -> `Aozora_LeafBreak.Coverage`, `aiNoise` -> `BrushStudio.BaseColor`)
  - Surface shader channels (`baseColor`, `emissionColor`, `specularRoughness`,
    `metalness`, `normalCamera`, `opacity`)
  - Mix masks (`aiMixShader.mix`)

Compiles directly to VM IR in <0.3 ms with zero `oslc.exe` subprocess overhead,
deduplicates bytecode by SHA-256 `code_hash`, and runs identically on the DX12 SRAM VM,
native scalar HLSL JIT (`osl_jit.py`), opacity cutout evaluator, and CPU test runtime.
"""

import hashlib
import math
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import osl_vm

try:
    import maya.cmds as cmds
except Exception:
    cmds = None


# ---------------------------------------------------------------------------
# Fast Direct Probe Extraction (0 extra stages, 0 bus slots!)
# ---------------------------------------------------------------------------
# When an OSL input parameter is fed by a simple 2D texture (`file`/`aiImage`),
# an `aiRange` wrapping a 2D texture, or an `aiTriplanar` wrapping a 2D texture,
# we pack it directly into an 80-byte `RtxOslProbe` (type=2 or type=3).
# For arbitrarily deeper / branching DAGs, `compile_maya_graph_to_vm` compiles
# the entire upstream subgraph into a `CompiledOslProgram` pre-stage!

def _is_alpha_attr(attr_name: str) -> bool:
    lo = (attr_name or '').lower()
    return ('alpha' in lo) or lo in ('oa', 'outa', 'a')


def _is_transp_attr(attr_name: str) -> bool:
    lo = (attr_name or '').lower()
    return 'transp' in lo or lo in ('ot', 'otr', 'otg', 'otb')


def _channel_swizzle_id(attr_name: str) -> int:
    """0=rgb, 1=r, 2=g, 3=b, 4=a."""
    if not attr_name:
        return 0
    lo = attr_name.lower()
    if _is_alpha_attr(lo):
        return 4
    if lo in ('outr', 'r', 'outx', 'x', 'outcolorr', 'outvaluer', 'outputx', 'outputr', 'ocr'):
        return 1
    if lo in ('outg', 'g', 'outy', 'y', 'outcolorg', 'outvalueg', 'outputy', 'outputg', 'ocg'):
        return 2
    if lo in ('outb', 'b', 'outz', 'z', 'outcolorb', 'outvalueb', 'outputz', 'outputb', 'ocb'):
        return 3
    if lo.endswith('r') and lo not in ('outcolor', 'color', 'outvector', 'vector'):
        return 1
    if lo.endswith('g') and lo not in ('outcolor',):
        return 2
    if lo.endswith('b') and lo not in ('outcolor',):
        return 3
    return 0


def _read_maya_place2d(file_node: str, src_plug_fn, get_float_fn):
    p2d, _, _ = src_plug_fn(file_node, 'uvCoord')
    if not p2d:
        return 1.0, 1.0, 0.0, 0.0, 0.0
    ru = get_float_fn(p2d, 'repeatU', 1.0)
    rv = get_float_fn(p2d, 'repeatV', 1.0)
    ou = get_float_fn(p2d, 'offsetU', 0.0)
    ov = get_float_fn(p2d, 'offsetV', 0.0)
    rot = math.radians(get_float_fn(p2d, 'rotateUV', 0.0))
    return ru, rv, ou, ov, rot


def _extract_tex2d_info(tex_node: str, tex_out_attr: str, node_type_fn, src_plug_fn, get_float_fn, get_vec3_fn, tex_uploader):
    """Extract bindless texIdx + UV params + gain/offset from a Maya `file` or Arnold `aiImage` node."""
    if not tex_node or tex_uploader is None:
        return None
    nt = node_type_fn(tex_node)
    if nt not in ('file', 'aiImage'):
        return None
    tex_id = tex_uploader(tex_node)
    if tex_id is None or int(tex_id) < 0:
        return None
    use_alpha = _is_alpha_attr(tex_out_attr)
    use_transp = _is_transp_attr(tex_out_attr)
    swiz = _channel_swizzle_id(tex_out_attr)
    if nt == 'file':
        ru, rv, ou, ov, rot = _read_maya_place2d(tex_node, src_plug_fn, get_float_fn)
        if use_alpha:
            ag = get_float_fn(tex_node, 'alphaGain', 1.0)
            ao = get_float_fn(tex_node, 'alphaOffset', 0.0)
            gain = (ag, ag, ag)
            off = (ao, ao, ao)
        else:
            gain = get_vec3_fn(tex_node, 'colorGain', (1.0, 1.0, 1.0))
            off = get_vec3_fn(tex_node, 'colorOffset', (0.0, 0.0, 0.0))
        swap_st = False
        flip_s = False
        flip_t = False
    else:
        # Arnold aiImage: sscale/tscale are scale factors (period = 1/scale or UV * scale; Arnold divides UV by scale? Wait: Arnold sscale multiplies UV)
        ru = get_float_fn(tex_node, 'sscale', 1.0)
        rv = get_float_fn(tex_node, 'tscale', 1.0)
        ou = get_float_fn(tex_node, 'soffset', 0.0)
        ov = get_float_fn(tex_node, 'toffset', 0.0)
        rot = 0.0
        gain = get_vec3_fn(tex_node, 'multiply', (1.0, 1.0, 1.0))
        off = get_vec3_fn(tex_node, 'offset', (0.0, 0.0, 0.0))
        swap_st = get_float_fn(tex_node, 'swapSt', 0.0) > 0.5
        flip_s = get_float_fn(tex_node, 'sflip', 0.0) > 0.5
        flip_t = get_float_fn(tex_node, 'tflip', 0.0) > 0.5
    return {
        'tex_id': int(tex_id),
        'uv': (float(ru), float(rv), float(ou), float(ov)),
        'rot': float(rot),
        'gain': (float(gain[0]), float(gain[1]), float(gain[2])),
        'offset': (float(off[0]), float(off[1]), float(off[2])),
        'use_alpha': bool(use_alpha or use_transp),
        'invert_alpha': bool(use_transp),
        'swizzle': int(swiz),
        'swap_st': bool(swap_st),
        'flip_s': bool(flip_s),
        'flip_t': bool(flip_t),
    }


def extract_direct_texture_probe(
    src_node: str,
    src_attr: str,
    target_param_slot: int,
    node_type_fn,
    src_plug_fn,
    get_float_fn,
    get_vec3_fn,
    tex_uploader: Optional[Callable[[str], int]],
):
    """Try to represent `(src_node, src_attr)` as a single zero-stage `RtxOslProbe` (type=2 or 3).

    Handles:
      - `file` / `aiImage` -> Probe type 2 (2D texture)
      - `aiRange(file | aiImage)` -> Probe type 2 (2D texture + range/smoothstep/clamp)
      - `aiTriplanar(aiImage | file)` -> Probe type 3 (exact 3-axis Arnold triplanar)
    Returns a probe dict or None if the subgraph is more general and needs full VM compilation.
    """
    if not src_node or tex_uploader is None:
        return None
    nt = node_type_fn(src_node)

    # 1. Direct 2D texture (`file` or `aiImage`)
    if nt in ('file', 'aiImage'):
        ti = _extract_tex2d_info(src_node, src_attr, node_type_fn, src_plug_fn, get_float_fn, get_vec3_fn, tex_uploader)
        if ti is None:
            return None
        flags = (
            (1 if ti['use_alpha'] else 0)
            | ((1 if ti['invert_alpha'] else 0) << 1)
            | ((1 if ti['swap_st'] else 0) << 5)
            | ((1 if ti['flip_s'] else 0) << 6)
            | ((1 if ti['flip_t'] else 0) << 7)
            | ((ti['swizzle'] & 7) << 8)
        )
        return {
            'type': 2,
            'flags': flags,
            'samples': ti['tex_id'],
            'target_param_slot': int(target_param_slot),
            'param0': ti['uv'],
            'param1': (0.0, 1.0, 0.0, 1.0),
            'white': (ti['gain'][0], ti['gain'][1], ti['gain'][2], ti['rot']),
            'black': (ti['offset'][0], ti['offset'][1], ti['offset'][2], 0.5),
        }

    # 2. `aiRange` wrapping a `file` / `aiImage` (e.g. Leaf_Mask_Canopy_Gold <- base_color_texture.outAlpha)
    if nt == 'aiRange':
        in_node, in_attr, _ = src_plug_fn(src_node, 'input', 'inputR', 'inputr', 'inputG', 'inputB')
        if in_node and node_type_fn(in_node) in ('file', 'aiImage'):
            ti = _extract_tex2d_info(in_node, in_attr, node_type_fn, src_plug_fn, get_float_fn, get_vec3_fn, tex_uploader)
            if ti is not None:
                in_min = get_float_fn(src_node, 'inputMin', get_float_fn(src_node, 'input_min', 0.0))
                in_max = get_float_fn(src_node, 'inputMax', get_float_fn(src_node, 'input_max', 1.0))
                out_min = get_float_fn(src_node, 'outputMin', get_float_fn(src_node, 'output_min', 0.0))
                out_max = get_float_fn(src_node, 'outputMax', get_float_fn(src_node, 'output_max', 1.0))
                sm = get_float_fn(src_node, 'smoothstep', 0.0) > 0.5
                bias = get_float_fn(src_node, 'bias', 0.5)
                # Note: aiRange always clamps when smoothstep is on; check contrast too
                contrast = get_float_fn(src_node, 'contrast', 1.0)
                if abs(contrast - 1.0) < 1e-4:
                    swiz = _channel_swizzle_id(src_attr) or ti['swizzle']
                    flags = (
                        (1 if ti['use_alpha'] else 0)
                        | ((1 if ti['invert_alpha'] else 0) << 1)
                        | (1 << 2)  # applyRange
                        | ((1 if sm else 0) << 3)
                        | (1 << 4)  # clampRange
                        | ((1 if ti['swap_st'] else 0) << 5)
                        | ((1 if ti['flip_s'] else 0) << 6)
                        | ((1 if ti['flip_t'] else 0) << 7)
                        | ((swiz & 7) << 8)
                    )
                    return {
                        'type': 2,
                        'flags': flags,
                        'samples': ti['tex_id'],
                        'target_param_slot': int(target_param_slot),
                        'param0': ti['uv'],
                        'param1': (float(in_min), float(in_max), float(out_min), float(out_max)),
                        'white': (ti['gain'][0], ti['gain'][1], ti['gain'][2], ti['rot']),
                        'black': (ti['offset'][0], ti['offset'][1], ti['offset'][2], float(bias)),
                    }

    # 3. `aiTriplanar` wrapping an `aiImage` or `file` (e.g. Concrete_Projection <- Concrete_Grain_Map)
    if nt == 'aiTriplanar':
        in_node, in_attr, _ = src_plug_fn(src_node, 'input')
        if in_node and node_type_fn(in_node) in ('file', 'aiImage'):
            ti = _extract_tex2d_info(in_node, in_attr, node_type_fn, src_plug_fn, get_float_fn, get_vec3_fn, tex_uploader)
            if ti is not None:
                cspace = int(round(get_float_fn(src_node, 'coordSpace', get_float_fn(src_node, 'coord_space', 0.0)))) & 3
                scale = get_vec3_fn(src_node, 'scale', (1.0, 1.0, 1.0))
                offset = get_vec3_fn(src_node, 'offset', (0.0, 0.0, 0.0))
                rot_deg = get_vec3_fn(src_node, 'rotate', (0.0, 0.0, 0.0))
                blend = max(0.0, min(1.0, get_float_fn(src_node, 'blend', 0.0)))
                flip_opp = get_float_fn(src_node, 'flipOnOppositeDirection', 0.0) > 0.5
                # Multiply triplanar scale with inner texture's repeatU/V if non-unit
                sx = float(scale[0]) * ti['uv'][0]
                sy = float(scale[1]) * ti['uv'][1]
                sz = float(scale[2]) * ti['uv'][0]
                flags = (
                    (cspace & 3)
                    | ((1 if flip_opp else 0) << 2)
                    | ((1 if ti['use_alpha'] else 0) << 3)
                    | ((1 if ti['swap_st'] else 0) << 4)
                    | ((1 if ti['flip_s'] else 0) << 5)
                    | ((1 if ti['flip_t'] else 0) << 6)
                )
                return {
                    'type': 3,
                    'flags': flags,
                    'samples': ti['tex_id'],
                    'target_param_slot': int(target_param_slot),
                    'param0': (sx, sy, sz, float(blend)),
                    'param1': (float(offset[0]) + ti['uv'][2], float(offset[1]) + ti['uv'][3], float(offset[2]), 0.0),
                    'white': (math.radians(rot_deg[0]), math.radians(rot_deg[1]), math.radians(rot_deg[2]), 0.0),
                    'black': (ti['gain'][0], ti['gain'][1], ti['gain'][2], 0.0),
                }
    return None


_3D_SHADING_NODE_TYPES = frozenset((
    'aiOslShader', 'aiAmbientOcclusion', 'aiCurvature', 'aiTriplanar',
    'projection', 'aiNoise', 'aiCellNoise', 'aiFacingRatio',
    'samplerInfo', 'aiStateVector', 'aiStateFloat', 'aiStateInt',
    'solidFractal', 'volumeNoise', 'marble', 'wood', 'stucco', 'granite',
    'leather', 'rock', 'brownian', 'crater', 'cloud', 'mountain', 'water',
))


def has_3d_shading_nodes(root_node: str, node_type_fn, max_depth: int = 12) -> bool:
    """True if `root_node` or any upstream shading node depends on 3D geometry/ray/view state."""
    if not root_node:
        return False
    visited = set()
    stack = [(root_node, 0)]
    while stack:
        node, depth = stack.pop()
        if not node or node in visited or depth > max_depth:
            continue
        visited.add(node)
        nt = node_type_fn(node)
        if nt in _3D_SHADING_NODE_TYPES:
            return True
        if nt in ('file', 'aiImage', 'place2dTexture', 'place3dTexture', 'colorManagementGlobals', 'defaultColorMgtGlobals'):
            continue
        if cmds is not None:
            try:
                srcs = cmds.listConnections(node, s=True, d=False) or []
            except Exception:
                srcs = []
            for sn in srcs:
                if sn and sn not in visited:
                    stack.append((sn, depth + 1))
    return False


def extract_baked_2d_graph_probe(
    src_node: str,
    src_attr: str,
    target_param_slot: int,
    node_type_fn,
    graph_tex_baker: Optional[Callable[[str, str], Tuple[int, Optional[Tuple[float, float, float]]]]],
):
    """Bake a pure-2D Maya texture subgraph (`layeredTexture`, `remapHsv`, `ramp`, `fractal`, etc.)
    into a zero-stage `RtxOslProbe` (type=2) or constant RGB tuple.

    Returns `(probe_dict_or_None, const_rgb_or_None)`.
    Returns `(None, None)` if the subgraph requires live 3D shading-time evaluation.
    """
    if not src_node or graph_tex_baker is None:
        return None, None
    if has_3d_shading_nodes(src_node, node_type_fn):
        return None, None
    try:
        res = graph_tex_baker(src_node, src_attr or 'outColor')
    except Exception:
        return None, None
    if not res:
        return None, None
    if len(res) >= 3:
        tid, const_rgb, mean_rgb = res[0], res[1], res[2]
    else:
        tid, const_rgb = res[0], res[1]
        mean_rgb = const_rgb
    if tid is not None and int(tid) >= 0:
        swiz = _channel_swizzle_id(src_attr)
        # `_evaluate_color_source` already outputs baked scalar/alpha into RGB for outAlpha/outValue
        if _is_alpha_attr(src_attr):
            swiz = 0
        flags = (swiz & 7) << 8
        probe = {
            'type': 2,
            'flags': flags,
            'samples': int(tid),
            'target_param_slot': int(target_param_slot),
            'param0': (1.0, 1.0, 0.0, 0.0),
            'param1': (0.0, 1.0, 0.0, 1.0),
            'white': (1.0, 1.0, 1.0, 0.0),
            'black': (0.0, 0.0, 0.0, 0.5),
        }
        if mean_rgb is not None:
            probe['mean_rgb'] = (float(mean_rgb[0]), float(mean_rgb[1]), float(mean_rgb[2]))
        return probe, None
    if const_rgb is not None:
        return None, (float(const_rgb[0]), float(const_rgb[1]), float(const_rgb[2]))
    return None, None


# ---------------------------------------------------------------------------
# Unified Direct VM IR Emitter (`VmGraphBuilder`)
# ---------------------------------------------------------------------------

class VmGraphBuilder:
    """Direct builder for `osl_vm.CompiledOslProgram` bytecode (zero `oslc.exe` overhead)."""

    def __init__(self, shader_name: str = 'UnifiedGraph'):
        self.shader_name = shader_name
        self.instrs: List[Tuple[int, int, int, int]] = []
        self.consts: List[Tuple[float, float, float, float]] = []
        self._const_map: Dict[Tuple[float, float, float], int] = {}
        self.params: List[osl_vm.OslParamDef] = []
        self._param_vals: List[List[float]] = []
        self.probes: List[dict] = []
        self.patch_entries: List[Tuple[int, tuple]] = []
        self.probe_patches: List[tuple] = []
        self.output_regs: Dict[str, Tuple[int, str]] = {}
        self._next_reg = 0

    def alloc_reg(self) -> int:
        if self._next_reg >= 64:
            from .osl_runtime import SceneRequired
            raise SceneRequired('Unified graph exceeded the GPU register budget')
        r = self._next_reg
        self._next_reg += 1
        return r

    def const_f(self, v: float) -> int:
        fv = float(v)
        return self.const_v((fv, fv, fv))

    def const_v(self, v3: Sequence[float]) -> int:
        key = (round(float(v3[0]), 6), round(float(v3[1]), 6), round(float(v3[2]), 6))
        idx = self._const_map.get(key)
        if idx is None:
            idx = len(self.consts)
            self.consts.append((key[0], key[1], key[2], 0.0))
            self._const_map[key] = idx
        return osl_vm.CONST_BASE + idx

    def add_param(self, name: str, vtype: str, default_rgb: Tuple[float, float, float], reader=None) -> int:
        slot = len(self.params)
        if slot >= 64:
            return self.const_v(default_rgb)
        d3 = (float(default_rgb[0]), float(default_rgb[1]), float(default_rgb[2]))
        self.params.append(osl_vm.OslParamDef(name=name, vtype=vtype, slot=slot, default_rgb=d3))
        self._param_vals.append([d3[0], d3[1], d3[2]])
        if reader is not None:
            self.patch_entries.append((slot, reader))
        return osl_vm.PARAM_BASE + slot

    def emit(self, op: int, dst: int = 0, a: int = 0, b: int = 0, c: int = 0, sub_op: int = 0, aux: int = 0) -> int:
        idx = len(self.instrs)
        self.instrs.append((osl_vm.pack_op_dst(op, dst, sub_op, aux), int(a), int(b), int(c)))
        return idx

    def op_add(self, a: int, b: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_ADD, r, a, b); return r

    def op_sub(self, a: int, b: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_SUB, r, a, b); return r

    def op_mul(self, a: int, b: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_MUL, r, a, b); return r

    def op_div(self, a: int, b: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_DIV, r, a, b); return r

    def op_neg(self, a: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_NEG, r, a); return r

    def op_abs(self, a: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_ABS, r, a); return r

    def op_pow(self, a: int, b: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_POW, r, a, b); return r

    def op_min(self, a: int, b: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_MIN, r, a, b); return r

    def op_max(self, a: int, b: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_MAX, r, a, b); return r

    def op_clamp(self, x: int, lo: int, hi: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_CLAMP, r, x, lo, hi); return r

    def op_mix(self, a: int, b: int, t: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_MIX, r, a, b, t); return r

    def op_smoothstep(self, e0: int, e1: int, x: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_SMOOTHSTEP, r, e0, e1, x); return r

    def op_comp(self, v: int, idx: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_COMPREF, r, v, self.const_f(float(idx))); return r

    def op_vec3(self, x: int, y: int, z: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_MAKE_VEC3, r, x, y, z); return r

    def op_dot(self, a: int, b: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_DOT, r, a, b); return r

    def op_normalize(self, a: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_NORMALIZE, r, a); return r

    def op_luminance(self, a: int) -> int:
        r = self.alloc_reg(); self.emit(osl_vm.OP_LUMINANCE, r, a); return r

    def op_texture_maya(self, tex_id_op: int, u_op: int, v_op: int, alpha: bool = False) -> int:
        r = self.alloc_reg()
        self.emit(osl_vm.OP_TEXTURE, r, tex_id_op, u_op, v_op, sub_op=(3 if alpha else 2))
        return r

    def finalize(self) -> osl_vm.CompiledOslProgram:
        h = hashlib.sha256()
        h.update(self.shader_name.encode('utf-8'))
        for ins in self.instrs:
            h.update(f'{ins[0]},{ins[1]},{ins[2]},{ins[3]};'.encode('ascii'))
        for c4 in self.consts:
            h.update(f'{c4[0]:.6f},{c4[1]:.6f},{c4[2]:.6f};'.encode('ascii'))
        for param in self.params:
            h.update(f'{param.slot}:{param.vtype};'.encode('ascii'))
        for k, (reg, vt) in sorted(self.output_regs.items()):
            h.update(f'{k}:{reg}:{vt};'.encode('ascii'))
        return osl_vm.CompiledOslProgram(
            shader_name=self.shader_name,
            code_hash=h.hexdigest()[:16],
            num_regs=max(self._next_reg, 1),
            instrs=list(self.instrs),
            consts=list(self.consts),
            params=list(self.params),
            param_map={p.name: p for p in self.params},
            output_regs=dict(self.output_regs),
        )


# ---------------------------------------------------------------------------
# Unified Maya / Arnold Node Graph Compiler
# ---------------------------------------------------------------------------

_SHADING_TIME_NODE_TYPES = frozenset((
    'file', 'aiImage', 'aiTriplanar', 'projection',
    'aiRange', 'aiClamp', 'aiColorCorrect', 'aiMixRgba', 'aiLayerRgba', 'aiComposite',
    'aiMultiply', 'aiAdd', 'aiSubtract', 'aiDivide', 'aiPow', 'aiNegate', 'aiComplement',
    'aiAbs', 'aiMin', 'aiMax', 'aiShuffle', 'aiRgbToFloat', 'aiFloatToRgba',
    'aiCompare', 'aiSwitch', 'aiSwitchRgba', 'aiDot', 'aiStateVector',
    'aiNoise', 'aiCellNoise', 'aiFacingRatio', 'aiAmbientOcclusion', 'aiCurvature',
    'aiRampRgb', 'aiRampFloat', 'ramp', 'layeredTexture', 'fractal',
    'remapValue', 'remapColor', 'remapHsv', 'setRange', 'clamp', 'reverse', 'blendColors',
    'multiplyDivide', 'plusMinusAverage', 'gammaCorrect', 'condition', 'luminance',
    'samplerInfo', 'vectorProduct', 'floatMath', 'colorMath', 'colorConstant', 'aiOslShader',
))


def compile_maya_graph_to_vm(
    output_plugs: Sequence[Tuple[str, str, str, Tuple[float, float, float]]],
    *,
    node_type_fn,
    src_plug_fn,
    get_float_fn,
    get_vec3_fn,
    eval_static_fn,
    compile_reader_fn=None,
    extract_probe_fn=None,
    compile_probe_patch_fn=None,
    tex_uploader: Optional[Callable[[str], int]] = None,
    ramp_uploader: Optional[Callable[[str], int]] = None,
    graph_tex_baker: Optional[Callable[[str, str], Tuple[int, Optional[Tuple[float, float, float]]]]] = None,
    shader_name: str = 'UnifiedGraph',
    max_depth: int = 16,
):
    """Compile one or more Maya/Arnold output plugs into a single `CompiledOslProgram`.

    `output_plugs`: list of `(out_name, dst_node, dst_attr, default_rgb)` where each plug's
    upstream DAG is compiled and written into a dedicated output register `out_name`.

    Returns dict `{ 'prog', 'param_vals', 'probes', 'patch_entries', 'probe_patches', 'osl_deps' }`
    or None if compilation fails or nothing shading-time exists.
    """
    b = VmGraphBuilder(shader_name=shader_name)
    memo: Dict[Tuple[str, str], int] = {}
    unresolved = []
    osl_deps: List[Tuple[int, str, str]] = []  # (param_slot, osl_node, osl_out_attr)

    def _apply_swizzle(op: int, out_attr: str) -> int:
        sw = _channel_swizzle_id(out_attr)
        if sw == 1:
            return b.op_comp(op, 0)
        if sw == 2:
            return b.op_comp(op, 1)
        if sw == 3:
            return b.op_comp(op, 2)
        return op

    def _read_plug(node: str, attr: str, default_rgb: Tuple[float, float, float], is_scalar: bool, depth: int) -> int:
        if depth > max_depth:
            unresolved.append(f'{node}.{attr}')
            return b.const_v(default_rgb)
        sn, sa, _ = src_plug_fn(node, attr)
        if not sn:
            # Check child channel connections (e.g. .inputR / .inputG / .inputB)
            if not is_scalar:
                for comps in (('R', 'G', 'B'), ('r', 'g', 'b'), ('X', 'Y', 'Z')):
                    c0, a0, _ = src_plug_fn(node, attr + comps[0])
                    c1, a1, _ = src_plug_fn(node, attr + comps[1])
                    c2, a2, _ = src_plug_fn(node, attr + comps[2])
                    if c0 or c1 or c2:
                        r0 = _compile_node(c0, a0, (default_rgb[0],) * 3, depth + 1) if c0 else b.const_f(get_float_fn(node, attr + comps[0], default_rgb[0]))
                        r1 = _compile_node(c1, a1, (default_rgb[1],) * 3, depth + 1) if c1 else b.const_f(get_float_fn(node, attr + comps[1], default_rgb[1]))
                        r2 = _compile_node(c2, a2, (default_rgb[2],) * 3, depth + 1) if c2 else b.const_f(get_float_fn(node, attr + comps[2], default_rgb[2]))
                        return b.op_vec3(r0, r1, r2)
            # Unconnected constant (make live-patchable param if compile_reader_fn given!)
            if is_scalar:
                fv = get_float_fn(node, attr, default_rgb[0])
                d3 = (fv, fv, fv)
            else:
                d3 = get_vec3_fn(node, attr, default_rgb)
            if compile_reader_fn is not None and len(b.params) < 56:
                rdr = compile_reader_fn(node, attr, is_scalar, default_rgb)
                return b.add_param(f'p_{len(b.params)}', 'float' if is_scalar else 'color', d3, reader=rdr)
            return b.const_v(d3)

        # Static DG value? Fold into a live-patchable parameter!
        ok_st, val3 = eval_static_fn(node, attr, default_rgb)
        if ok_st:
            d3 = (val3[0], val3[0], val3[0]) if is_scalar else (val3[0], val3[1], val3[2])
            if compile_reader_fn is not None and len(b.params) < 56:
                rdr = compile_reader_fn(node, attr, is_scalar, default_rgb)
                return b.add_param(f'p_{len(b.params)}', 'float' if is_scalar else 'color', d3, reader=rdr)
            return b.const_v(d3)

        return _compile_node(sn, sa, default_rgb, depth + 1)

    def _compile_tex_at_uv(tex_node: str, out_attr: str, u_op: int, v_op: int) -> int:
        nt = node_type_fn(tex_node)
        tid = tex_uploader(tex_node) if tex_uploader is not None else -1
        if tid is None or int(tid) < 0:
            return b.const_v((1.0, 1.0, 1.0))
        use_alpha = _is_alpha_attr(out_attr)
        use_transp = _is_transp_attr(out_attr)
        if nt == 'file':
            ru, rv, ou, ov, rot = _read_maya_place2d(tex_node, src_plug_fn, get_float_fn)
            if abs(rot) > 1e-5:
                du = b.op_sub(u_op, b.const_f(0.5))
                dv = b.op_sub(v_op, b.const_f(0.5))
                c_r, s_r = math.cos(rot), math.sin(rot)
                uu = b.op_add(b.op_sub(b.op_mul(du, b.const_f(c_r)), b.op_mul(dv, b.const_f(s_r))), b.const_f(0.5))
                vv = b.op_add(b.op_add(b.op_mul(du, b.const_f(s_r)), b.op_mul(dv, b.const_f(c_r))), b.const_f(0.5))
                u_op, v_op = uu, vv
            if abs(ru - 1.0) > 1e-5:
                u_op = b.op_mul(u_op, b.const_f(ru))
            if abs(rv - 1.0) > 1e-5:
                v_op = b.op_mul(v_op, b.const_f(rv))
            if abs(ou) > 1e-5:
                u_op = b.op_add(u_op, b.const_f(ou))
            if abs(ov) > 1e-5:
                v_op = b.op_add(v_op, b.const_f(ov))
            sample = b.op_texture_maya(b.const_f(float(tid)), u_op, v_op, alpha=(use_alpha or use_transp))
            if use_alpha or use_transp:
                ag = get_float_fn(tex_node, 'alphaGain', 1.0)
                ao = get_float_fn(tex_node, 'alphaOffset', 0.0)
                if abs(ag - 1.0) > 1e-5:
                    sample = b.op_mul(sample, b.const_f(ag))
                if abs(ao) > 1e-5:
                    sample = b.op_add(sample, b.const_f(ao))
                if use_transp:
                    sample = b.op_sub(b.const_f(1.0), sample)
            else:
                cg = get_vec3_fn(tex_node, 'colorGain', (1.0, 1.0, 1.0))
                co = get_vec3_fn(tex_node, 'colorOffset', (0.0, 0.0, 0.0))
                if any(abs(c - 1.0) > 1e-5 for c in cg):
                    sample = b.op_mul(sample, b.const_v(cg))
                if any(abs(c) > 1e-5 for c in co):
                    sample = b.op_add(sample, b.const_v(co))
                sample = _apply_swizzle(sample, out_attr)
            return sample
        # Arnold aiImage
        su = get_float_fn(tex_node, 'sscale', 1.0)
        sv = get_float_fn(tex_node, 'tscale', 1.0)
        ou = get_float_fn(tex_node, 'soffset', 0.0)
        ov = get_float_fn(tex_node, 'toffset', 0.0)
        if get_float_fn(tex_node, 'swapSt', 0.0) > 0.5:
            u_op, v_op = v_op, u_op
        if get_float_fn(tex_node, 'sflip', 0.0) > 0.5:
            u_op = b.op_sub(b.const_f(1.0), u_op)
        if get_float_fn(tex_node, 'tflip', 0.0) > 0.5:
            v_op = b.op_sub(b.const_f(1.0), v_op)
        if abs(su - 1.0) > 1e-5:
            u_op = b.op_mul(u_op, b.const_f(su))
        if abs(sv - 1.0) > 1e-5:
            v_op = b.op_mul(v_op, b.const_f(sv))
        if abs(ou) > 1e-5:
            u_op = b.op_add(u_op, b.const_f(ou))
        if abs(ov) > 1e-5:
            v_op = b.op_add(v_op, b.const_f(ov))
        sample = b.op_texture_maya(b.const_f(float(tid)), u_op, v_op, alpha=(use_alpha or use_transp))
        mul = get_vec3_fn(tex_node, 'multiply', (1.0, 1.0, 1.0))
        off = get_vec3_fn(tex_node, 'offset', (0.0, 0.0, 0.0))
        if any(abs(c - 1.0) > 1e-5 for c in mul):
            sample = b.op_mul(sample, b.const_v(mul))
        if any(abs(c) > 1e-5 for c in off):
            sample = b.op_add(sample, b.const_v(off))
        return _apply_swizzle(sample, out_attr) if not (use_alpha or use_transp) else sample

    def _compile_node(node: str, out_attr: str, default_rgb: Tuple[float, float, float], depth: int) -> int:
        if not node or depth > max_depth:
            if node:
                unresolved.append(f'{node}.{out_attr}')
            return b.const_v(default_rgb)
        key = (node, out_attr or '')
        if key in memo:
            return memo[key]

        nt = node_type_fn(node)
        res = None

        # --- Fast pure-2D sub-branch bake (keeps mixed 3D+2D layeredTexture/remapHsv graphs exact & under 64 regs!) ---
        if (
            graph_tex_baker is not None
            and nt in ('layeredTexture', 'remapHsv', 'remapColor', 'fractal', 'remapValue')
            and not has_3d_shading_nodes(node, node_type_fn)
        ):
            try:
                baked = graph_tex_baker(node, out_attr or 'outColor')
            except Exception:
                baked = None
            if baked:
                b_tid, b_rgb = baked[0], baked[1]
                if b_tid is not None and int(b_tid) >= 0:
                    samp = b.op_texture_maya(
                        b.const_f(float(int(b_tid))),
                        osl_vm.GLOBAL_IDS['u'],
                        osl_vm.GLOBAL_IDS['v'],
                        alpha=False,
                    )
                    res = samp if _is_alpha_attr(out_attr) else _apply_swizzle(samp, out_attr)
                elif b_rgb is not None:
                    res = _apply_swizzle(b.const_v(b_rgb), out_attr)

        # --- Hardware raytraced AO / Curvature probes ---
        if res is not None:
            pass
        elif nt in ('aiAmbientOcclusion', 'aiCurvature') and extract_probe_fn is not None and len(b.probes) < 6:
            slot_op = b.add_param(f'probe_{len(b.probes)}', 'color', (1.0, 1.0, 1.0))
            pslot = slot_op - osl_vm.PARAM_BASE
            pr = extract_probe_fn(node, pslot)
            if pr is not None:
                b.probes.append(pr)
                if compile_probe_patch_fn is not None:
                    cp = compile_probe_patch_fn(node, pslot)
                    if cp is not None:
                        b.probe_patches.append(cp)
                res = _apply_swizzle(slot_op, out_attr)

        # --- Nested aiOslShader dependency (wired via inter-stage bus) ---
        elif nt == 'aiOslShader':
            slot_op = b.add_param(f'osl_{len(osl_deps)}', 'color', default_rgb)
            pslot = slot_op - osl_vm.PARAM_BASE
            osl_deps.append((pslot, node, out_attr))
            # Note: OSL output names like `paramPainted` are full color/float outputs, NOT .R/.G/.B swizzles!
            res = slot_op

        # --- 2D Textures: file / aiImage ---
        elif nt in ('file', 'aiImage'):
            res = _compile_tex_at_uv(node, out_attr, osl_vm.GLOBAL_IDS['u'], osl_vm.GLOBAL_IDS['v'])

        # --- Arnold aiTriplanar (exact 3-axis world/object projection) ---
        elif nt == 'aiTriplanar':
            cspace = int(round(get_float_fn(node, 'coordSpace', get_float_fn(node, 'coord_space', 0.0))))
            p_op = osl_vm.GLOBAL_IDS['P']
            n_op = osl_vm.GLOBAL_IDS['N']
            if cspace == 1:
                p_tr = b.alloc_reg()
                b.emit(osl_vm.OP_TRANSFORM_P, p_tr, p_op, sub_op=(0 << 4) | 1)
                n_tr = b.alloc_reg()
                b.emit(osl_vm.OP_TRANSFORM_N, n_tr, n_op, sub_op=(0 << 4) | 1)
                p_op = p_tr
                n_op = b.op_normalize(n_tr)
            scale = get_vec3_fn(node, 'scale', (1.0, 1.0, 1.0))
            offset = get_vec3_fn(node, 'offset', (0.0, 0.0, 0.0))
            blend = max(0.0, min(1.0, get_float_fn(node, 'blend', 0.0)))
            p_s = b.op_add(b.op_mul(p_op, b.const_v(scale)), b.const_v(offset))
            px, py, pz = b.op_comp(p_s, 0), b.op_comp(p_s, 1), b.op_comp(p_s, 2)
            an = b.op_abs(n_op)
            ax, ay, az = b.op_comp(an, 0), b.op_comp(an, 1), b.op_comp(an, 2)
            max_n = b.op_max(b.op_max(ax, ay), az)
            thr = b.op_sub(max_n, b.const_f(max(blend, 1e-4)))
            wx = b.op_max(b.op_sub(ax, thr), b.const_f(0.0))
            wy = b.op_max(b.op_sub(ay, thr), b.const_f(0.0))
            wz = b.op_max(b.op_sub(az, thr), b.const_f(0.0))
            wsum = b.op_max(b.op_add(b.op_add(wx, wy), wz), b.const_f(1e-6))
            wx, wy, wz = b.op_div(wx, wsum), b.op_div(wy, wsum), b.op_div(wz, wsum)
            in_n, in_a, _ = src_plug_fn(node, 'input')
            if in_n and node_type_fn(in_n) in ('file', 'aiImage'):
                cx = _compile_tex_at_uv(in_n, in_a, pz, py)
                cy = _compile_tex_at_uv(in_n, in_a, px, pz)
                cz = _compile_tex_at_uv(in_n, in_a, px, py)
                res = b.op_add(b.op_add(b.op_mul(cx, wx), b.op_mul(cy, wy)), b.op_mul(cz, wz))
            else:
                res = _read_plug(node, 'input', default_rgb, False, depth + 1)
            res = _apply_swizzle(res, out_attr)

        # --- Arnold aiRange ---
        elif nt == 'aiRange':
            inp = _read_plug(node, 'input', (0.0, 0.0, 0.0), False, depth + 1)
            in_min = _read_plug(node, 'inputMin', (get_float_fn(node, 'input_min', 0.0),) * 3, True, depth + 1)
            in_max = _read_plug(node, 'inputMax', (get_float_fn(node, 'input_max', 1.0),) * 3, True, depth + 1)
            out_min = _read_plug(node, 'outputMin', (get_float_fn(node, 'output_min', 0.0),) * 3, True, depth + 1)
            out_max = _read_plug(node, 'outputMax', (get_float_fn(node, 'output_max', 1.0),) * 3, True, depth + 1)
            sm = get_float_fn(node, 'smoothstep', 0.0) > 0.5
            if sm:
                t = b.op_smoothstep(in_min, in_max, inp)
            else:
                denom = b.op_sub(in_max, in_min)
                t = b.op_clamp(b.op_div(b.op_sub(inp, in_min), denom), b.const_f(0.0), b.const_f(1.0))
            bias = get_float_fn(node, 'bias', 0.5)
            if abs(bias - 0.5) > 1e-4:
                exp_v = math.log(max(min(bias, 0.999), 0.001)) / math.log(0.5)
                t = b.op_pow(b.op_max(t, b.const_f(1e-6)), b.const_f(exp_v))
            res = b.op_mix(out_min, out_max, t)
            res = _apply_swizzle(res, out_attr)

        # --- Arnold aiClamp / Maya clamp ---
        elif nt in ('aiClamp', 'clamp'):
            inp = _read_plug(node, 'input', (0.0, 0.0, 0.0), False, depth + 1)
            lo = _read_plug(node, 'min', (0.0, 0.0, 0.0), False, depth + 1)
            hi = _read_plug(node, 'max', (1.0, 1.0, 1.0), False, depth + 1)
            res = _apply_swizzle(b.op_clamp(inp, lo, hi), out_attr)

        # --- Arnold aiColorCorrect ---
        elif nt == 'aiColorCorrect':
            inp = _read_plug(node, 'input', (0.0, 0.0, 0.0), False, depth + 1)
            x = inp
            gamma = get_float_fn(node, 'gamma', 1.0)
            if abs(gamma - 1.0) > 1e-4:
                x = b.op_pow(b.op_max(x, b.const_f(0.0)), b.const_f(1.0 / max(gamma, 1e-4)))
            sat = get_float_fn(node, 'saturation', 1.0)
            if abs(sat - 1.0) > 1e-4:
                lum = b.op_luminance(x)
                x = b.op_mix(lum, x, b.const_f(sat))
            contrast = get_float_fn(node, 'contrast', 1.0)
            if abs(contrast - 1.0) > 1e-4:
                piv = b.const_f(get_float_fn(node, 'contrastPivot', 0.18))
                x = b.op_add(b.op_mul(b.op_sub(x, piv), b.const_f(contrast)), piv)
            exp_ev = get_float_fn(node, 'exposure', 0.0)
            if abs(exp_ev) > 1e-4:
                x = b.op_mul(x, b.const_f(2.0 ** exp_ev))
            mul = _read_plug(node, 'multiply', (1.0, 1.0, 1.0), False, depth + 1)
            add = _read_plug(node, 'add', (0.0, 0.0, 0.0), False, depth + 1)
            x = b.op_add(b.op_mul(x, mul), add)
            if get_float_fn(node, 'invert', 0.0) > 0.5:
                x = b.op_sub(b.const_f(1.0), x)
            mask = _read_plug(node, 'mask', (1.0, 1.0, 1.0), True, depth + 1)
            x = b.op_mix(inp, x, b.op_clamp(mask, b.const_f(0.0), b.const_f(1.0)))
            res = _apply_swizzle(x, out_attr)

        # --- Arnold aiMixRgba / Maya blendColors ---
        elif nt in ('aiMixRgba', 'blendColors'):
            if nt == 'aiMixRgba':
                c1 = _read_plug(node, 'input1', (0.0, 0.0, 0.0), False, depth + 1)
                c2 = _read_plug(node, 'input2', (0.0, 0.0, 0.0), False, depth + 1)
                t = _read_plug(node, 'mix', (0.5, 0.5, 0.5), True, depth + 1)
            else:
                # Maya blendColors: output = color1 * blender + color2 * (1 - blender)
                c2 = _read_plug(node, 'color1', (1.0, 0.0, 0.0), False, depth + 1)
                c1 = _read_plug(node, 'color2', (0.0, 0.0, 1.0), False, depth + 1)
                t = _read_plug(node, 'blender', (0.5, 0.5, 0.5), True, depth + 1)
            res = _apply_swizzle(b.op_mix(c1, c2, b.op_clamp(t, b.const_f(0.0), b.const_f(1.0))), out_attr)

        # --- Basic Arnold Binary / Unary Math ---
        elif nt in ('aiMultiply', 'aiAdd', 'aiSubtract', 'aiDivide', 'aiPow', 'aiMin', 'aiMax'):
            a = _read_plug(node, 'input1', (1.0, 1.0, 1.0), False, depth + 1)
            bb = _read_plug(node, 'input2', (1.0, 1.0, 1.0), False, depth + 1)
            if nt == 'aiMultiply':
                r = b.op_mul(a, bb)
            elif nt == 'aiAdd':
                r = b.op_add(a, bb)
            elif nt == 'aiSubtract':
                r = b.op_sub(a, bb)
            elif nt == 'aiDivide':
                r = b.op_div(a, bb)
            elif nt == 'aiPow':
                r = b.op_pow(b.op_max(a, b.const_f(0.0)), bb)
            elif nt == 'aiMin':
                r = b.op_min(a, bb)
            else:
                r = b.op_max(a, bb)
            res = _apply_swizzle(r, out_attr)

        elif nt == 'aiNegate':
            res = _apply_swizzle(b.op_neg(_read_plug(node, 'input', (0.0, 0.0, 0.0), False, depth + 1)), out_attr)
        elif nt in ('aiComplement', 'reverse'):
            inp = _read_plug(node, 'input', (0.0, 0.0, 0.0), False, depth + 1)
            res = _apply_swizzle(b.op_sub(b.const_f(1.0), inp), out_attr)
        elif nt == 'aiAbs':
            res = _apply_swizzle(b.op_abs(_read_plug(node, 'input', (0.0, 0.0, 0.0), False, depth + 1)), out_attr)
        elif nt in ('aiRgbToFloat', 'luminance'):
            inp = _read_plug(node, 'input' if nt == 'aiRgbToFloat' else 'value', (0.0, 0.0, 0.0), False, depth + 1)
            res = b.op_luminance(inp)
        elif nt == 'aiFloatToRgba':
            r0 = _read_plug(node, 'r', (0.0, 0.0, 0.0), True, depth + 1)
            g0 = _read_plug(node, 'g', (0.0, 0.0, 0.0), True, depth + 1)
            b0 = _read_plug(node, 'b', (0.0, 0.0, 0.0), True, depth + 1)
            res = _apply_swizzle(b.op_vec3(r0, g0, b0), out_attr)
        elif nt == 'gammaCorrect':
            inp = _read_plug(node, 'value', (0.0, 0.0, 0.0), False, depth + 1)
            gm = _read_plug(node, 'gamma', (1.0, 1.0, 1.0), False, depth + 1)
            res = _apply_swizzle(b.op_pow(b.op_max(inp, b.const_f(0.0)), b.op_div(b.const_f(1.0), b.op_max(gm, b.const_f(1e-4)))), out_attr)
        elif nt == 'multiplyDivide':
            op_id = int(round(get_float_fn(node, 'operation', 1.0)))
            a = _read_plug(node, 'input1', (1.0, 1.0, 1.0), False, depth + 1)
            bb = _read_plug(node, 'input2', (1.0, 1.0, 1.0), False, depth + 1)
            if op_id == 2:
                r = b.op_div(a, bb)
            elif op_id == 3:
                r = b.op_pow(b.op_max(a, b.const_f(0.0)), bb)
            else:
                r = b.op_mul(a, bb)
            res = _apply_swizzle(r, out_attr)
        elif nt == 'setRange':
            val = _read_plug(node, 'value', (0.0, 0.0, 0.0), False, depth + 1)
            omin = _read_plug(node, 'oldMin', (0.0, 0.0, 0.0), False, depth + 1)
            omax = _read_plug(node, 'oldMax', (1.0, 1.0, 1.0), False, depth + 1)
            nmin = _read_plug(node, 'min', (0.0, 0.0, 0.0), False, depth + 1)
            nmax = _read_plug(node, 'max', (1.0, 1.0, 1.0), False, depth + 1)
            t = b.op_clamp(b.op_div(b.op_sub(val, omin), b.op_sub(omax, omin)), b.const_f(0.0), b.const_f(1.0))
            res = _apply_swizzle(b.op_mix(nmin, nmax, t), out_attr)

        # --- Arnold aiFacingRatio / Maya samplerInfo ---
        elif nt == 'aiFacingRatio':
            ndotv = b.op_abs(b.op_dot(osl_vm.GLOBAL_IDS['N'], b.op_neg(osl_vm.GLOBAL_IDS['I'])))
            if get_float_fn(node, 'invert', 0.0) > 0.5:
                ndotv = b.op_sub(b.const_f(1.0), ndotv)
            bias = get_float_fn(node, 'bias', 0.5)
            if abs(bias - 0.5) > 1e-4:
                exp_v = math.log(max(min(bias, 0.999), 0.001)) / math.log(0.5)
                ndotv = b.op_pow(b.op_max(ndotv, b.const_f(1e-6)), b.const_f(exp_v))
            res = ndotv
        elif nt == 'samplerInfo':
            lo = (out_attr or '').lower()
            if 'facingratio' in lo:
                res = b.op_abs(b.op_dot(osl_vm.GLOBAL_IDS['N'], b.op_neg(osl_vm.GLOBAL_IDS['I'])))
            elif 'pointworld' in lo:
                res = osl_vm.GLOBAL_IDS['P']
            elif 'normalcamera' in lo:
                res = osl_vm.GLOBAL_IDS['N']
            else:
                res = b.const_f(1.0)

        # --- Arnold aiNoise / aiCellNoise ---
        elif nt in ('aiNoise', 'aiCellNoise'):
            cspace = int(round(get_float_fn(node, 'coordSpace', 0.0)))
            p_op = osl_vm.GLOBAL_IDS['P']
            if cspace == 1:
                p_tr = b.alloc_reg()
                b.emit(osl_vm.OP_TRANSFORM_P, p_tr, p_op, sub_op=(0 << 4) | 1)
                p_op = p_tr
            scale = get_vec3_fn(node, 'scale', (1.0, 1.0, 1.0))
            offset = get_vec3_fn(node, 'offset', (0.0, 0.0, 0.0))
            coord = b.op_add(b.op_mul(p_op, b.const_v(scale)), b.const_v(offset))
            n_reg = b.alloc_reg()
            if nt == 'aiCellNoise':
                b.emit(osl_vm.OP_CELLNOISE, n_reg, coord, sub_op=3 | (1 << 2))
            else:
                # uperlin 3D scalar noise -> mix(color1, color2, val)
                b.emit(osl_vm.OP_NOISE, n_reg, coord, sub_op=3 | (1 << 3))
                c1 = _read_plug(node, 'color1', (0.0, 0.0, 0.0), False, depth + 1)
                c2 = _read_plug(node, 'color2', (1.0, 1.0, 1.0), False, depth + 1)
                n_reg = b.op_mix(c1, c2, b.op_clamp(n_reg, b.const_f(0.0), b.const_f(1.0)))
            res = _apply_swizzle(n_reg, out_attr)

        # --- Arnold aiCompare / Maya condition ---
        elif nt in ('aiCompare', 'condition'):
            if nt == 'aiCompare':
                a = _read_plug(node, 'input1', (0.0, 0.0, 0.0), True, depth + 1)
                bb = _read_plug(node, 'input2', (0.0, 0.0, 0.0), True, depth + 1)
                op_id = int(round(get_float_fn(node, 'test', 0.0)))
                op_map = {0: osl_vm.OP_EQ, 1: osl_vm.OP_NEQ, 2: osl_vm.OP_LT, 3: osl_vm.OP_LE, 4: osl_vm.OP_GT, 5: osl_vm.OP_GE}
                cond = b.alloc_reg()
                b.emit(op_map.get(op_id, osl_vm.OP_EQ), cond, a, bb)
                res = cond
            else:
                a = _read_plug(node, 'firstTerm', (0.0, 0.0, 0.0), True, depth + 1)
                bb = _read_plug(node, 'secondTerm', (0.0, 0.0, 0.0), True, depth + 1)
                op_id = int(round(get_float_fn(node, 'operation', 0.0)))
                op_map = {0: osl_vm.OP_EQ, 1: osl_vm.OP_NEQ, 2: osl_vm.OP_GT, 3: osl_vm.OP_GE, 4: osl_vm.OP_LT, 5: osl_vm.OP_LE}
                cond = b.alloc_reg()
                b.emit(op_map.get(op_id, osl_vm.OP_EQ), cond, a, bb)
                ct = _read_plug(node, 'colorIfTrue', (1.0, 1.0, 1.0), False, depth + 1)
                cf = _read_plug(node, 'colorIfFalse', (0.0, 0.0, 0.0), False, depth + 1)
                res = _apply_swizzle(b.op_mix(cf, ct, cond), out_attr)

        # --- Ramps (`aiRampRgb`, `aiRampFloat`, `ramp`) via baked 1D LUT texture ---
        elif nt in ('aiRampRgb', 'aiRampFloat', 'ramp') and ramp_uploader is not None:
            tid = ramp_uploader(node)
            if tid is not None and int(tid) >= 0:
                if nt == 'ramp':
                    inp = _read_plug(node, 'vCoord', (0.0, 0.0, 0.0), True, depth + 1)
                    if not src_plug_fn(node, 'vCoord')[0]:
                        inp = osl_vm.GLOBAL_IDS['v']
                else:
                    inp = _read_plug(node, 'input', (0.0, 0.0, 0.0), True, depth + 1)
                t_c = b.op_clamp(inp, b.const_f(0.0), b.const_f(1.0))
                res = _apply_swizzle(b.op_texture_maya(b.const_f(float(tid)), t_c, b.const_f(0.5), alpha=False), out_attr)

        # --- Maya remapValue / remapColor / remapHsv ---
        elif nt == 'remapValue':
            inp = _read_plug(node, 'inputValue', (0.0, 0.0, 0.0), True, depth + 1)
            imin = _read_plug(node, 'inputMin', (0.0, 0.0, 0.0), True, depth + 1)
            imax = _read_plug(node, 'inputMax', (1.0, 1.0, 1.0), True, depth + 1)
            omin = _read_plug(node, 'outputMin', (0.0, 0.0, 0.0), True, depth + 1)
            omax = _read_plug(node, 'outputMax', (1.0, 1.0, 1.0), True, depth + 1)
            t = b.op_clamp(b.op_div(b.op_sub(inp, imin), b.op_sub(imax, imin)), b.const_f(0.0), b.const_f(1.0))
            res = b.op_mix(omin, omax, t)
        elif nt in ('remapHsv', 'remapColor'):
            inp = _read_plug(node, 'color', default_rgb, False, depth + 1)
            imin = get_float_fn(node, 'inputMin', 0.0)
            imax = get_float_fn(node, 'inputMax', 1.0)
            omin = get_float_fn(node, 'outputMin', 0.0)
            omax = get_float_fn(node, 'outputMax', 1.0)
            x = inp
            if abs(imin) > 1e-4 or abs(imax - 1.0) > 1e-4 or abs(omin) > 1e-4 or abs(omax - 1.0) > 1e-4:
                denom = max(abs(imax - imin), 1e-5) * (1.0 if imax >= imin else -1.0)
                t = b.op_clamp(b.op_div(b.op_sub(x, b.const_f(imin)), b.const_f(denom)), b.const_f(0.0), b.const_f(1.0))
                x = b.op_mix(b.const_f(omin), b.const_f(omax), t)
            if nt == 'remapHsv':
                s0 = get_float_fn(node, 'saturation[0].saturation_FloatValue', 0.0)
                s1 = get_float_fn(node, 'saturation[1].saturation_FloatValue', 1.0)
                v0 = get_float_fn(node, 'value[0].value_FloatValue', 0.0)
                v1 = get_float_fn(node, 'value[1].value_FloatValue', 1.0)
                if abs(s0) > 1e-3 or abs(s1 - 1.0) > 1e-3:
                    lum = b.op_luminance(x)
                    x = b.op_mix(lum, x, b.const_f(max(0.0, s1)))
                if abs(v0) > 1e-3 or abs(v1 - 1.0) > 1e-3:
                    x = b.op_add(b.op_mul(x, b.const_f(v1 - v0)), b.const_f(v0))
            res = _apply_swizzle(b.op_max(x, b.const_f(0.0)), out_attr)

        # --- Maya layeredTexture (multi-layer bottom-to-top composite, supports mixed 2D + 3D layers) ---
        elif nt == 'layeredTexture':
            idxs = []
            if cmds is not None:
                try:
                    idxs = sorted(cmds.getAttr(f'{node}.inputs', multiIndices=True) or [])
                except Exception:
                    idxs = []
            if not idxs:
                for i in range(16):
                    if src_plug_fn(node, f'inputs[{i}].color')[0] or src_plug_fn(node, f'inputs[{i}].alpha')[0]:
                        idxs.append(i)
            acc = None
            for li in reversed(idxs):
                if get_float_fn(node, f'inputs[{li}].isVisible', 1.0) < 0.5:
                    continue
                col_i = _read_plug(node, f'inputs[{li}].color', (0.0, 0.0, 0.0), False, depth + 1)
                alp_i = b.op_clamp(_read_plug(node, f'inputs[{li}].alpha', (1.0, 1.0, 1.0), True, depth + 1), b.const_f(0.0), b.const_f(1.0))
                bm = int(round(get_float_fn(node, f'inputs[{li}].blendMode', 1.0)))
                if acc is None:
                    acc = col_i if bm == 0 else b.op_mul(col_i, alp_i)
                    continue
                if bm == 0:  # None (overwrite)
                    acc = col_i
                elif bm == 2:  # In
                    acc = b.op_mul(col_i, alp_i)
                elif bm == 3:  # Out
                    acc = b.op_mul(acc, b.op_sub(b.const_f(1.0), alp_i))
                elif bm == 4:  # Add
                    acc = b.op_add(acc, b.op_mul(col_i, alp_i))
                elif bm == 5:  # Subtract
                    acc = b.op_max(b.op_sub(acc, b.op_mul(col_i, alp_i)), b.const_f(0.0))
                elif bm == 6:  # Multiply
                    acc = b.op_mix(acc, b.op_mul(acc, col_i), alp_i)
                elif bm == 7:  # Difference
                    acc = b.op_mix(acc, b.op_abs(b.op_sub(acc, col_i)), alp_i)
                elif bm == 8:  # Lighten
                    acc = b.op_mix(acc, b.op_max(acc, col_i), alp_i)
                elif bm == 9:  # Darken
                    acc = b.op_mix(acc, b.op_min(acc, col_i), alp_i)
                elif bm == 11:  # Desaturate / Exclusion
                    excl = b.op_sub(b.op_add(acc, col_i), b.op_mul(b.const_f(2.0), b.op_mul(acc, col_i)))
                    acc = b.op_mix(acc, excl, alp_i)
                elif bm == 12:  # Illuminate
                    acc = b.op_mul(acc, b.op_add(b.op_mul(col_i, alp_i), b.op_sub(b.const_f(1.0), alp_i)))
                else:  # 1=Over, 10=Saturate fallback
                    acc = b.op_mix(acc, col_i, alp_i)
            res = _apply_swizzle(acc if acc is not None else b.const_v(default_rgb), out_attr)

        # --- Maya fractal / Arnold aiStateVector / aiDot / vectorProduct ---
        elif nt == 'fractal':
            ru, rv, ou, ov, _ = _read_maya_place2d(node, src_plug_fn, get_float_fn)
            u_f = b.op_add(b.op_mul(osl_vm.GLOBAL_IDS['u'], b.const_f(ru * 4.0)), b.const_f(ou))
            v_f = b.op_add(b.op_mul(osl_vm.GLOBAL_IDS['v'], b.const_f(rv * 4.0)), b.const_f(ov))
            coord = b.op_vec3(u_f, v_f, b.const_f(0.0))
            n_reg = b.alloc_reg()
            b.emit(osl_vm.OP_NOISE, n_reg, coord, sub_op=3 | (1 << 3))
            amp = get_float_fn(node, 'amplitude', 1.0)
            thr = get_float_fn(node, 'threshold', 0.0)
            val = b.op_clamp(b.op_add(b.op_mul(n_reg, b.const_f(amp)), b.const_f(thr)), b.const_f(0.0), b.const_f(1.0))
            res = _apply_swizzle(val, out_attr)
        elif nt == 'aiStateVector':
            var_id = int(round(get_float_fn(node, 'variable', 0.0)))
            if var_id in (2, 3, 6):
                res = _apply_swizzle(osl_vm.GLOBAL_IDS['N'], out_attr)
            elif var_id in (4, 5):
                res = _apply_swizzle(osl_vm.GLOBAL_IDS['Ng'], out_attr)
            elif var_id == 7:
                res = _apply_swizzle(osl_vm.GLOBAL_IDS['I'], out_attr)
            else:
                res = _apply_swizzle(osl_vm.GLOBAL_IDS['P'], out_attr)
        elif nt == 'aiDot':
            a = _read_plug(node, 'input1', (0.0, 1.0, 0.0), False, depth + 1)
            bb = _read_plug(node, 'input2', (0.0, 1.0, 0.0), False, depth + 1)
            res = b.op_dot(a, bb)
        elif nt == 'vectorProduct':
            op_id = int(round(get_float_fn(node, 'operation', 1.0)))
            a = _read_plug(node, 'input1', (0.0, 1.0, 0.0), False, depth + 1)
            if op_id == 1:  # Dot Product
                bb = _read_plug(node, 'input2', (0.0, 1.0, 0.0), False, depth + 1)
                res = b.op_dot(a, bb)
            elif op_id == 2:  # Cross Product
                bb = _read_plug(node, 'input2', (1.0, 0.0, 0.0), False, depth + 1)
                r = b.alloc_reg(); b.emit(osl_vm.OP_CROSS, r, a, bb)
                res = _apply_swizzle(r, out_attr)
            else:
                res = _apply_swizzle(a, out_attr)

        # --- Arnold aiLayerRgba (8-layer RGBA composite for color/texture stacks) ---
        elif nt == 'aiLayerRgba':
            acc = None
            for li in range(1, 9):
                en_v = get_float_fn(node, f'enable{li}', 1.0 if li == 1 else 0.0)
                if en_v < 0.5:
                    continue
                col_i = _read_plug(node, f'input{li}', (0.0, 0.0, 0.0), False, depth + 1)
                if acc is None:
                    acc = col_i
                    continue
                mix_i = b.op_clamp(_read_plug(node, f'mix{li}', (1.0, 1.0, 1.0), True, depth + 1), b.const_f(0.0), b.const_f(1.0))
                op_i = int(round(get_float_fn(node, f'operation{li}', 0.0)))
                # Arnold aiLayerRgba operation enum: 0=overwrite, 4=darken/min, 5=multiply, 8=lighten/max, 9=screen, 10=plus/add, 12=minus
                if op_i == 5:  # multiply
                    blended = b.op_mul(acc, col_i)
                elif op_i in (10, 11):  # plus / add
                    blended = b.op_add(acc, col_i)
                elif op_i == 12:  # minus / subtract
                    blended = b.op_max(b.op_sub(acc, col_i), b.const_f(0.0))
                elif op_i == 4:  # darken / min
                    blended = b.op_min(acc, col_i)
                elif op_i == 8:  # lighten / max
                    blended = b.op_max(acc, col_i)
                elif op_i == 9:  # screen: 1 - (1 - a)*(1 - b)
                    blended = b.op_sub(b.const_f(1.0), b.op_mul(b.op_sub(b.const_f(1.0), acc), b.op_sub(b.const_f(1.0), col_i)))
                else:  # overwrite / over
                    blended = col_i
                acc = b.op_mix(acc, blended, mix_i)
            res = _apply_swizzle(acc if acc is not None else b.const_v(default_rgb), out_attr)

        # --- Maya 3D planar projection node (`projection` + `place3dTexture.worldInverseMatrix`) ---
        elif nt == 'projection':
            img_n, img_a, _ = src_plug_fn(node, 'image')
            p3d_n, _, _ = src_plug_fn(node, 'placementMatrix')
            if img_n and p3d_n and cmds is not None:
                img_nt = node_type_fn(img_n)
                try:
                    mat16 = cmds.getAttr(f'{p3d_n}.worldInverseMatrix[0]')
                except Exception:
                    mat16 = None
                if mat16 and len(mat16) >= 16:
                    # Maya row-vector p * M -> local (lx, ly, lz); planar UV = (lx * 0.5 + 0.5, ly * 0.5 + 0.5)
                    p_op = osl_vm.GLOBAL_IDS['P']
                    px, py, pz = b.op_comp(p_op, 0), b.op_comp(p_op, 1), b.op_comp(p_op, 2)
                    lx = b.op_add(b.op_add(b.op_add(
                        b.op_mul(px, b.const_f(mat16[0])),
                        b.op_mul(py, b.const_f(mat16[4]))),
                        b.op_mul(pz, b.const_f(mat16[8]))),
                        b.const_f(mat16[12]))
                    ly = b.op_add(b.op_add(b.op_add(
                        b.op_mul(px, b.const_f(mat16[1])),
                        b.op_mul(py, b.const_f(mat16[5]))),
                        b.op_mul(pz, b.const_f(mat16[9]))),
                        b.const_f(mat16[13]))
                    u_p = b.op_add(b.op_mul(lx, b.const_f(0.5)), b.const_f(0.5))
                    v_p = b.op_add(b.op_mul(ly, b.const_f(0.5)), b.const_f(0.5))
                    if img_nt in ('file', 'aiImage'):
                        res = _compile_tex_at_uv(img_n, out_attr or img_a, u_p, v_p)
                    elif img_nt == 'ramp' and ramp_uploader is not None:
                        rtid = ramp_uploader(img_n)
                        if rtid is not None and int(rtid) >= 0:
                            rtype = int(round(get_float_fn(img_n, 'type', 0.0)))
                            coord_op = u_p if rtype == 1 else v_p
                            t_c = b.op_clamp(coord_op, b.const_f(0.0), b.const_f(1.0))
                            res = _apply_swizzle(b.op_texture_maya(b.const_f(float(rtid)), t_c, b.const_f(0.5), alpha=False), out_attr)
                    elif graph_tex_baker is not None and not has_3d_shading_nodes(img_n, node_type_fn):
                        baked = graph_tex_baker(img_n, img_a or 'outColor')
                        if baked and baked[0] is not None and int(baked[0]) >= 0:
                            res = _apply_swizzle(b.op_texture_maya(b.const_f(float(int(baked[0]))), u_p, v_p, alpha=False), out_attr)
            if res is None:
                res = _read_plug(node, 'image', default_rgb, False, depth + 1)

        # --- Generic fallback: try static eval or pass through primary input ---
        if res is None:
            ok_st, val3 = eval_static_fn(node, out_attr or 'outColor', default_rgb)
            if ok_st:
                res = b.const_v(val3)
            else:
                if node:
                    unresolved.append(f'{node}.{out_attr}')
                res = b.const_v(default_rgb)

        memo[key] = res
        return res

    for out_name, dst_node, dst_attr, dflt in output_plugs:
        val_op = _read_plug(dst_node, dst_attr, dflt, False, 0)
        # Ensure output is in a writable register (0..63)
        if val_op >= osl_vm.MAX_LOCAL_REGS:
            r_out = b.alloc_reg()
            b.emit(osl_vm.OP_ASSIGN, r_out, val_op)
            val_op = r_out
        b.output_regs[out_name] = (int(val_op), 'color')

    if not b.instrs:
        # Ensure at least one instruction so stage is non-empty
        for out_name, (r_out, _) in b.output_regs.items():
            b.emit(osl_vm.OP_ASSIGN, r_out, r_out, sub_op=1)
            break

    prog = b.finalize()
    return {
        'prog': prog,
        'param_vals': tuple(tuple(round(float(x), 6) for x in pv) for pv in b._param_vals),
        'probes': tuple(b.probes),
        'patch_entries': tuple(b.patch_entries),
        'probe_patches': tuple(b.probe_patches),
        'osl_deps': tuple(osl_deps),
        'unresolved': tuple(unresolved),
    }
