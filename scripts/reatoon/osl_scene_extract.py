"""General Maya Arnold OSL shader-graph extractor and DX12 GPU VM buffer packer.

Handles arbitrary `aiOslShader` graphs connected directly to a shadingEngine,
driving `aiStandardSurface` channels (baseColor, normalCamera, specularRoughness,
metalness, emissionColor), or layered through arbitrary `aiMixShader` / `aiSwitch` /
`aiWriteFloat` / `aiWriteColor` chains with `aiAmbientOcclusion`, `aiCurvature`,
and inter-stage OSL-to-OSL parameter buses.
"""

import os
import struct

from . import osl_vm
from .osl_runtime import SceneRequired
from . import shader_graph_compiler as _sgc

try:
    import maya.cmds as cmds
except Exception:
    cmds = None

try:
    import maya.api.OpenMaya as om2
except Exception:
    om2 = None


_PASSTHROUGH_SHADER_TYPES = frozenset((
    'aiWriteFloat', 'aiWriteColor', 'aiWriteInt', 'aiWriteVector', 'aiWriteRgba',
    'aiPassthrough', 'aiRaySwitch',
))

_KNOWN_TERMINAL_SHADERS = frozenset((
    'aiStandardSurface', 'aiToon', 'aiOslShader', 'aiMixShader', 'aiSwitch',
    'aiFlat', 'aiStandardVolume', 'aiLayerShader', 'aiLayerRgba', 'aiMatte',
    'aiShadowMatte', 'aiWireframe', 'aiTwoSided', 'aiCarPaint', 'aiStandardHair',
    'aiLambert', 'aiUtility', 'aiAmbientOcclusion', 'aiCurvature', 'aiTriplanar',
    'aiNoise', 'aiCellNoise', 'aiAxfShader', 'aiMaterialXShader',
    'aiBrushUnifiedShadow',
    'lambert', 'blinn', 'phong', 'phongE', 'standardSurface', 'surfaceShader',
))

_UNIFIED_FILL_MIX_OSL = """
shader BSUnifiedFillMix(
    float Edge = 0.0,
    float Strokes = 0.0,
    float Density = 1.0,
    float Overlay = 1.0,
    output float MixWeight = 0.0
) {
    float e = clamp(Edge, 0.0, 1.0);
    float s = (e > 0.0 && Overlay > 0.5) ? clamp(Strokes, 0.0, 1.0) : 0.0;
    float line_w = e * s;
    float fill_w = (e - line_w) * clamp(Density, 0.0, 1.0);
    MixWeight = clamp(fill_w / max(1.0 - line_w, 0.00001), 0.0, 1.0);
}
"""

_UNIFIED_LINE_MIX_OSL = """
shader BSUnifiedLineMix(
    float Edge = 0.0,
    float Strokes = 0.0,
    float Overlay = 1.0,
    output float MixWeight = 0.0
) {
    float e = clamp(Edge, 0.0, 1.0);
    float s = (e > 0.0 && Overlay > 0.5) ? clamp(Strokes, 0.0, 1.0) : 0.0;
    MixWeight = clamp(e * s, 0.0, 1.0);
}
"""

_UNIFIED_MIX_PROG_CACHE = {}


def _get_unified_mix_prog(which):
    prog = _UNIFIED_MIX_PROG_CACHE.get(which)
    if prog is None:
        src = _UNIFIED_FILL_MIX_OSL if which == 'fill' else _UNIFIED_LINE_MIX_OSL
        prog = osl_vm.compile_osl_source(src)
        _UNIFIED_MIX_PROG_CACHE[which] = prog
    return prog

_AO_NODE_TYPES = frozenset(('aiAmbientOcclusion',))
_CURV_NODE_TYPES = frozenset(('aiCurvature',))

# Pack formats matching native/rtx_engine.h & scripts/reatoon/shaders/rtx_osl_eval.hlsl
_FMT_INSTR = struct.Struct('<4I')         # 16 B
_FMT_FLOAT4 = struct.Struct('<4f')        # 16 B
_FMT_PROBE = struct.Struct('<4I16f')      # 80 B
_FMT_STAGE = struct.Struct('<12I8f')      # 80 B
_FMT_BINDING = struct.Struct('<4I')       # 16 B


def _node_type(node):
    if not node or cmds is None:
        return ''
    try:
        if not cmds.objExists(node):
            return ''
        return cmds.nodeType(node) or ''
    except Exception:
        return ''


def _src_plug(node, *attrs):
    """Return (src_node, src_attr_name, full_src_plug) for the first connected attribute."""
    if not node or cmds is None:
        return None, None, None
    for attr in attrs:
        plug = f'{node}.{attr}'
        try:
            if not cmds.objExists(plug):
                continue
            conns = cmds.listConnections(plug, s=True, d=False, plugs=True, skipConversionNodes=True)
            if not conns:
                conns = cmds.listConnections(plug, s=True, d=False, plugs=True)
            if conns:
                src = conns[0]
                if '.' in src:
                    sn, sa = src.split('.', 1)
                    return sn, sa, src
                return src, '', src
        except Exception:
            continue
    return None, None, None


def _get_float_raw(node, attr, default=0.0):
    if not node or cmds is None:
        return float(default)
    plug = f'{node}.{attr}'
    try:
        if not cmds.objExists(plug):
            return float(default)
        v = cmds.getAttr(plug)
        if isinstance(v, (list, tuple)):
            while isinstance(v, (list, tuple)) and v:
                v = v[0]
        return float(v)
    except Exception:
        return float(default)


def _get_vec3_raw(node, attr, default=(0.0, 0.0, 0.0)):
    if not node or cmds is None:
        return tuple(float(x) for x in default)
    plug = f'{node}.{attr}'
    try:
        if not cmds.objExists(plug):
            return tuple(float(x) for x in default)
        v = cmds.getAttr(plug)
        if isinstance(v, (list, tuple)) and len(v) == 1 and isinstance(v[0], (list, tuple)):
            v = v[0]
        if isinstance(v, (list, tuple)) and len(v) >= 3:
            return (float(v[0]), float(v[1]), float(v[2]))
        if isinstance(v, (int, float)):
            f = float(v)
            return (f, f, f)
    except Exception:
        pass
    return tuple(float(x) for x in default)


def _extract_channel(vec3, out_attr):
    """Extract a single float channel if out_attr ends with R/G/B/X/Y/Z, else return vec3."""
    if not out_attr:
        return vec3
    lo = out_attr.lower()
    if lo in ('outr', 'r', 'outx', 'x', 'outcolorr', 'outvaluer', 'outputx', 'outputr'):
        return float(vec3[0])
    if lo in ('outg', 'g', 'outy', 'y', 'outcolorg', 'outvalueg', 'outputy', 'outputg'):
        return float(vec3[1])
    if lo in ('outb', 'b', 'outz', 'z', 'outcolorb', 'outvalueb', 'outputz', 'outputb'):
        return float(vec3[2])
    if lo.endswith('r') and lo not in ('outcolor', 'color', 'outvector', 'vector'):
        return float(vec3[0])
    if lo.endswith('g') and lo not in ('outcolor',):
        return float(vec3[1])
    if lo.endswith('b') and lo not in ('outcolor',):
        return float(vec3[2])
    if lo.endswith('x'):
        return float(vec3[0])
    if lo.endswith('y'):
        return float(vec3[1])
    if lo.endswith('z'):
        return float(vec3[2])
    return vec3


def _eval_compare_op(a, b, op):
    if op == 0:
        return abs(a - b) < 1e-6
    if op == 1:
        return abs(a - b) >= 1e-6
    if op == 2:
        return a < b
    if op == 3:
        return a <= b
    if op == 4:
        return a > b
    if op == 5:
        return a >= b
    return False


def _eval_maya_condition_op(a, b, op):
    # Maya condition.operation: 0=Equal, 1=NotEqual, 2=Greater, 3=GreaterOrEqual, 4=Less, 5=LessOrEqual
    if op == 0:
        return abs(a - b) < 1e-6
    if op == 1:
        return abs(a - b) >= 1e-6
    if op == 2:
        return a > b
    if op == 3:
        return a >= b
    if op == 4:
        return a < b
    if op == 5:
        return a <= b
    return False


_EVAL_STATIC_MEMO = None


def eval_static_value(node, attr, default=(0.0, 0.0, 0.0), depth=0):
    """Evaluate a static/DG-computable Maya or Arnold utility plug.

    Returns (is_static: bool, value: tuple[float, float, float]).
    Returns (False, default) when the plug depends on a shading-time node
    (`aiOslShader`, `aiAmbientOcclusion`, `aiCurvature`, `file`, `aiImage`, etc.).
    """
    if depth > 12 or not node or cmds is None:
        return False, default
    memo = _EVAL_STATIC_MEMO
    mkey = (node, attr) if memo is not None else None
    if mkey is not None and mkey in memo:
        return memo[mkey]
    res = _eval_static_value_uncached(node, attr, default, depth)
    if mkey is not None:
        memo[mkey] = res
    return res


_SHADING_TIME_NODE_SET = frozenset((
    'aiOslShader', 'aiAmbientOcclusion', 'aiCurvature', 'file', 'aiImage',
    'aiNoise', 'aiCellNoise', 'aiTriplanar', 'aiFacingRatio', 'samplerInfo',
    'ramp', 'aiRampRgb', 'aiRampFloat', 'fractal', 'noise',
    'aiRange', 'aiColorCorrect', 'aiClamp', 'aiLayerRgba', 'aiComposite',
    'aiPow', 'aiAbs', 'aiMin', 'aiMax', 'aiShuffle', 'aiRgbToFloat',
    'aiFloatToRgba', 'aiComplement', 'projection', 'layeredTexture', 'fractal',
    'remapValue', 'remapColor', 'remapHsv', 'setRange', 'clamp', 'reverse',
    'aiDot', 'aiStateVector', 'aiStateFloat', 'aiStateInt',
    'blendColors', 'gammaCorrect', 'luminance', 'floatMath', 'colorMath',
))


def _has_shading_time_upstream(node, depth=0):
    """Return True if `node` or any upstream data-input node (excluding .message links) is a shading-time node."""
    if not node or depth > 6 or cmds is None:
        return False
    nt = _node_type(node)
    if nt in _SHADING_TIME_NODE_SET:
        return True
    try:
        pairs = cmds.listConnections(node, s=True, d=False, plugs=True, connections=True) or []
    except Exception:
        return False
    seen = set()
    for i in range(0, len(pairs), 2):
        dst_plug = pairs[i]
        src_plug = pairs[i + 1]
        # Skip Maya metadata/ownership .message links (e.g. BrushStudio network.members <- BS_Dabs.message)
        if src_plug.endswith('.message') or dst_plug.endswith('.message'):
            continue
        sn = src_plug.split('.', 1)[0]
        if not sn or sn in seen or sn == node:
            continue
        seen.add(sn)
        snt = _node_type(sn)
        if snt in ('defaultColorMgtGlobals', 'colorManagementGlobals', 'place2dTexture', 'place3dTexture', 'time', 'nodeGraphEditorInfo'):
            continue
        if snt in _SHADING_TIME_NODE_SET:
            return True
        if depth < 6 and _has_shading_time_upstream(sn, depth + 1):
            return True
    return False


def _eval_static_value_uncached(node, attr, default, depth):
    src_node, src_attr, src_plug = _src_plug(node, attr)
    if not src_node:
        # Check child component connections (e.g. .X/.Y/.Z or .R/.G/.B)
        sub_sets = (('R', 'G', 'B'), ('r', 'g', 'b'), ('X', 'Y', 'Z'))
        for comps in sub_sets:
            c0 = f'{node}.{attr}{comps[0]}'
            if cmds.objExists(c0):
                any_conn = False
                vals = []
                for idx, ch in enumerate(comps):
                    cn, ca, _ = _src_plug(node, f'{attr}{ch}')
                    if cn:
                        any_conn = True
                        ok, v = eval_static_value(node, f'{attr}{ch}', (default[idx],) * 3, depth + 1)
                        if not ok:
                            return False, default
                        vals.append(float(v[0]))
                    else:
                        vals.append(_get_float_raw(node, f'{attr}{ch}', default[idx]))
                if any_conn:
                    return True, (vals[0], vals[1], vals[2])
        return True, _get_vec3_raw(node, attr, default)

    nt = _node_type(src_node)
    # Shading-time nodes cannot be folded statically
    if nt in _SHADING_TIME_NODE_SET:
        return False, default

    # Arnold utility nodes that Maya DG does NOT evaluate itself:
    if nt == 'aiMixRgba':
        ok_m, vm = eval_static_value(src_node, 'mix', (0.5, 0.5, 0.5), depth + 1)
        ok_1, v1 = eval_static_value(src_node, 'input1', (0.0, 0.0, 0.0), depth + 1)
        ok_2, v2 = eval_static_value(src_node, 'input2', (0.0, 0.0, 0.0), depth + 1)
        if not (ok_m and ok_1 and ok_2):
            return False, default
        t = max(0.0, min(1.0, float(vm[0])))
        res = tuple(v1[i] * (1.0 - t) + v2[i] * t for i in range(3))
        ch = _extract_channel(res, src_attr)
        return True, (ch, ch, ch) if isinstance(ch, float) else ch

    if nt in ('aiMultiply', 'aiAdd', 'aiSubtract', 'aiDivide'):
        ok_1, v1 = eval_static_value(src_node, 'input1', (1.0, 1.0, 1.0), depth + 1)
        ok_2, v2 = eval_static_value(src_node, 'input2', (1.0, 1.0, 1.0), depth + 1)
        if not (ok_1 and ok_2):
            return False, default
        if nt == 'aiMultiply':
            res = tuple(v1[i] * v2[i] for i in range(3))
        elif nt == 'aiAdd':
            res = tuple(v1[i] + v2[i] for i in range(3))
        elif nt == 'aiSubtract':
            res = tuple(v1[i] - v2[i] for i in range(3))
        else:
            res = tuple(v1[i] / v2[i] if abs(v2[i]) > 1e-8 else 0.0 for i in range(3))
        ch = _extract_channel(res, src_attr)
        return True, (ch, ch, ch) if isinstance(ch, float) else ch

    if nt == 'aiNegate':
        ok_1, v1 = eval_static_value(src_node, 'input', (0.0, 0.0, 0.0), depth + 1)
        if not ok_1:
            return False, default
        res = (-v1[0], -v1[1], -v1[2])
        ch = _extract_channel(res, src_attr)
        return True, (ch, ch, ch) if isinstance(ch, float) else ch

    if nt == 'aiCompare':
        ok_1, v1 = eval_static_value(src_node, 'input1', (0.0, 0.0, 0.0), depth + 1)
        ok_2, v2 = eval_static_value(src_node, 'input2', (0.0, 0.0, 0.0), depth + 1)
        if not (ok_1 and ok_2):
            return False, default
        op = int(_get_float_raw(src_node, 'test', 0))
        r = 1.0 if _eval_compare_op(float(v1[0]), float(v2[0]), op) else 0.0
        return True, (r, r, r)

    if nt in ('aiSwitch', 'aiSwitchRgba'):
        ok_i, vi = eval_static_value(src_node, 'index', (0.0, 0.0, 0.0), depth + 1)
        if not ok_i:
            return False, default
        idx = int(round(float(vi[0])))
        ok_v, vv = eval_static_value(src_node, f'input{idx}', default, depth + 1)
        if not ok_v:
            return False, default
        ch = _extract_channel(vv, src_attr)
        return True, (ch, ch, ch) if isinstance(ch, float) else ch

    if nt == 'condition':
        ok_1, v1 = eval_static_value(src_node, 'firstTerm', (0.0, 0.0, 0.0), depth + 1)
        ok_2, v2 = eval_static_value(src_node, 'secondTerm', (0.0, 0.0, 0.0), depth + 1)
        if not (ok_1 and ok_2):
            return False, default
        op = int(_get_float_raw(src_node, 'operation', 0))
        cond = _eval_maya_condition_op(float(v1[0]), float(v2[0]), op)
        ok_c, vc = eval_static_value(src_node, 'colorIfTrue' if cond else 'colorIfFalse', default, depth + 1)
        if not ok_c:
            return False, default
        ch = _extract_channel(vc, src_attr)
        return True, (ch, ch, ch) if isinstance(ch, float) else ch

    # Pass-through attribute containers (network, transform, objectSet, lights):
    # follow only the specific source attribute rather than scanning unrelated plugs on the node!
    if nt in ('network', 'objectSet', 'transform', 'directionalLight', 'pointLight', 'spotLight', 'areaLight'):
        if src_attr:
            return eval_static_value(src_node, src_attr, default, depth + 1)

    # Native Maya DG nodes (vectorProduct, multiplyDivide, plusMinusAverage, etc.)
    # Only fold statically if NO shading-time node (e.g. aiOslShader, file, aiRange) feeds them!
    if _has_shading_time_upstream(src_node):
        return False, default
    try:
        raw = cmds.getAttr(src_plug)
        if isinstance(raw, (list, tuple)) and len(raw) == 1 and isinstance(raw[0], (list, tuple)):
            raw = raw[0]
        if isinstance(raw, (list, tuple)) and len(raw) >= 3:
            return True, (float(raw[0]), float(raw[1]), float(raw[2]))
        if isinstance(raw, (int, float, bool)):
            f = float(raw)
            return True, (f, f, f)
    except Exception:
        pass
    return False, default


def eval_static_scalar(node, attr, default=0.0):
    ok, v = eval_static_value(node, attr, (default, default, default))
    return (ok, float(v[0])) if ok else (False, float(default))


def _eval_unified_shadow_gate(node, switch_checks=None):
    """Evaluate BrushStudio `aiBrushUnifiedShadow` gate matching `UnifiedShadow.cpp`.

    Active iff unified && pencil && master && (inspect <= 1) &&
               (keyCast >= 0.5) && (keyStrength > 0.0) &&
               (keyVisible >= 0.5) && (keyParent >= 0.5).
    """
    gates = (
        ('unified',     'ge_half', 1.0),
        ('pencil',      'ge_half', 1.0),
        ('master',      'ge_half', 1.0),
        ('inspect',     'le_one',  0.0),
        ('keyCast',     'ge_half', 1.0),
        ('keyStrength', 'gt_zero', 1.0),
        ('keyVisible',  'ge_half', 1.0),
        ('keyParent',   'ge_half', 1.0),
    )
    active = True
    for attr, active_kind, dflt in gates:
        ok, val = eval_static_scalar(node, attr, dflt)
        if not ok:
            val = _get_float_raw(node, attr, dflt)
        if active_kind == 'ge_half':
            cond = (val >= 0.5)
            chk_kind = 'ge_half' if cond else 'lt_half'
        elif active_kind == 'le_one':
            cond = (int(round(val)) <= 1)
            chk_kind = 'le_one' if cond else 'gt_one'
        else:
            cond = (val > 0.0)
            chk_kind = 'gt_zero' if cond else 'le_zero'
        if switch_checks is not None:
            switch_checks.append((node, attr, chk_kind, val))
        if not cond:
            active = False
    return active


def unwrap_shader_node(node, depth=0, switch_checks=None):
    """Unwrap passthrough AOV writers (`aiWriteFloat`, `aiWriteColor`, ...), constant `aiMixShader` / `aiSwitch`
    switches, gated-off `aiBrushUnifiedShadow` nodes, and unknown custom C++ shader wrapper nodes."""
    if not node or depth > 24:
        return node
    nt = _node_type(node)
    if nt in _PASSTHROUGH_SHADER_TYPES:
        if nt == 'aiRaySwitch':
            sn, _, _ = _src_plug(node, 'camera', 'beauty')
        else:
            sn, _, _ = _src_plug(node, 'beauty', 'passthrough', 'input')
        if sn:
            return unwrap_shader_node(sn, depth + 1, switch_checks=switch_checks)
        return node
    if nt == 'aiSwitch':
        ok, idx = eval_static_scalar(node, 'index', 0.0)
        if ok:
            ri = int(round(idx))
            if switch_checks is not None:
                switch_checks.append((node, 'index', 'int', ri))
            sn, _, _ = _src_plug(node, f'input{ri}')
            if sn:
                return unwrap_shader_node(sn, depth + 1, switch_checks=switch_checks)
        return node
    if nt == 'aiMixShader':
        ok, w = eval_static_scalar(node, 'mix', 0.5)
        if ok:
            if w <= 0.001:
                if switch_checks is not None:
                    switch_checks.append((node, 'mix', 'zero', 0.0))
                sn, _, _ = _src_plug(node, 'shader1')
                if sn:
                    return unwrap_shader_node(sn, depth + 1, switch_checks=switch_checks)
            elif w >= 0.999:
                if switch_checks is not None:
                    switch_checks.append((node, 'mix', 'one', 1.0))
                sn, _, _ = _src_plug(node, 'shader2')
                if sn:
                    return unwrap_shader_node(sn, depth + 1, switch_checks=switch_checks)
    if nt == 'aiBrushUnifiedShadow':
        if not _eval_unified_shadow_gate(node, switch_checks=switch_checks):
            sn, _, _ = _src_plug(node, 'legacy', 'paint')
            if sn:
                return unwrap_shader_node(sn, depth + 1, switch_checks=switch_checks)
        return node
    # General fallback for unknown custom C++ Arnold wrapper shaders: follow common closure/passthrough inputs
    if nt and nt not in _KNOWN_TERMINAL_SHADERS:
        sn, _, _ = _src_plug(node, 'legacy', 'input', 'beauty', 'passthrough', 'shader', 'shader1', 'base', 'paint', 'surface')
        if sn and sn != node:
            return unwrap_shader_node(sn, depth + 1, switch_checks=switch_checks)
    return node


def _resolve_osl_source_from_node(osl_node, include_dirs=None, *, opacity_output=None):
    if not osl_node or cmds is None:
        return None
    from . import osl_scene_extract, osl_sources
    return osl_sources.resolve(osl_node, osl_scene_extract, include_dirs, opacity_output=opacity_output)


def _match_maya_osl_attr(osl_node, osl_param_name):
    """Find the Maya attribute name on `aiOslShader` corresponding to an OSL parameter."""
    candidates = (
        osl_param_name,
        f'param{osl_param_name}',
        f'param_{osl_param_name}',
    )
    for cand in candidates:
        try:
            if cmds.attributeQuery(cand, node=osl_node, exists=True):
                return cand
        except Exception:
            continue
    return None


def _extract_probe_node(probe_node, target_param_slot):
    """Extract an `aiAmbientOcclusion` or `aiCurvature` Maya node into a probe dict."""
    nt = _node_type(probe_node)
    if nt in _AO_NODE_TYPES:
        samples = max(1, min(6, int(round(_get_float_raw(probe_node, 'samples', 3)))))
        spread = max(0.0, min(1.0, _get_float_raw(probe_node, 'spread', 1.0)))
        falloff = max(0.0, _get_float_raw(probe_node, 'falloff', 0.0))
        near_clip = max(1e-4, _get_float_raw(probe_node, 'nearClip', 1e-4))
        far_clip = max(near_clip + 1e-3, _get_float_raw(probe_node, 'farClip', 100.0))
        inv_n = int(_get_float_raw(probe_node, 'invertNormals', 0.0) > 0.5)
        self_only = int(_get_float_raw(probe_node, 'selfOnly', 0.0) > 0.5)

        ok_w, white = eval_static_value(probe_node, 'white', (1.0, 1.0, 1.0))
        if not ok_w:
            white = (1.0, 1.0, 1.0)
        ok_b, black = eval_static_value(probe_node, 'black', (0.0, 0.0, 0.0))
        if not ok_b:
            black = (0.0, 0.0, 0.0)

        # Directional custom normal (e.g., Shadow_WorldDirection -> aiAmbientOcclusion.normalCamera / .n / .normal)
        use_custom_n = 0
        custom_n = (0.0, 1.0, 0.0)
        n_attr = None
        for cand_n in ('normal', 'normalCamera', 'n'):
            nsrc, _, _ = _src_plug(probe_node, cand_n)
            if nsrc:
                n_attr = cand_n
                break
        if n_attr:
            ok_n, nv = eval_static_value(probe_node, n_attr, (0.0, 1.0, 0.0))
            if ok_n and (nv[0] * nv[0] + nv[1] * nv[1] + nv[2] * nv[2]) > 1e-8:
                use_custom_n = 1
                custom_n = nv
        else:
            for cand_n in ('normal', 'normalCamera', 'n'):
                nv = _get_vec3_raw(probe_node, cand_n, (0.0, 0.0, 0.0))
                if (nv[0] * nv[0] + nv[1] * nv[1] + nv[2] * nv[2]) > 1e-8:
                    use_custom_n = 1
                    custom_n = nv
                    break

        flags = (use_custom_n & 1) | ((inv_n & 1) << 1) | ((self_only & 1) << 2)
        return {
            'type': 0,
            'flags': flags,
            'samples': samples,
            'target_param_slot': int(target_param_slot),
            'param0': (near_clip, far_clip, spread, falloff),
            'param1': (custom_n[0], custom_n[1], custom_n[2], 0.0),
            'white': (white[0], white[1], white[2], 1.0),
            'black': (black[0], black[1], black[2], 1.0),
        }

    if nt in _CURV_NODE_TYPES:
        out_mode = int(_get_float_raw(probe_node, 'output', 0.0)) & 3  # 0=convex, 1=concave, 2=both
        samples = max(1, min(4, int(round(_get_float_raw(probe_node, 'samples', 3)))))
        radius = max(1e-3, _get_float_raw(probe_node, 'radius', 0.1))
        spread = max(0.0, min(1.0, _get_float_raw(probe_node, 'spread', 1.0)))
        threshold = _get_float_raw(probe_node, 'threshold', 0.0)
        bias = max(0.001, min(0.999, _get_float_raw(probe_node, 'bias', 0.5)))
        mult = _get_float_raw(probe_node, 'multiply', 1.0)
        self_only = int(_get_float_raw(probe_node, 'selfOnly', 0.0) > 0.5)
        flags = (out_mode & 3) | ((self_only & 1) << 2)
        return {
            'type': 1,
            'flags': flags,
            'samples': samples,
            'target_param_slot': int(target_param_slot),
            'param0': (radius, spread, threshold, bias),
            'param1': (mult, 0.0, 0.0, 0.0),
            'white': (1.0, 1.0, 1.0, 1.0),
            'black': (0.0, 0.0, 0.0, 1.0),
        }
    return None


def _unwrap_osl_source_plug(node, attr, depth=0):
    """Only a direct wire is an identity. Even a multiply by one can be edited."""
    sn, sa, _ = _src_plug(node, attr)
    if sn and _node_type(sn) == 'aiOslShader':
        return sn, _normalize_osl_output_attr(sn, sa)
    return None, None


def _find_osl_driver(node, attr):
    """Locate an OSL producer without discarding intervening graph operations."""
    sn, sa, _ = _src_plug(node, attr)
    stack = [(sn, sa, 0)]
    visited = set()
    while stack:
        src, out, depth = stack.pop()
        if not src or src in visited or depth > 16:
            continue
        visited.add(src)
        nt = _node_type(src)
        if nt == 'aiOslShader':
            return src, _normalize_osl_output_attr(src, out), depth > 0
        if nt not in _sgc._SHADING_TIME_NODE_TYPES or nt in ('file', 'aiImage'):
            continue
        links = cmds.listConnections(src, s=True, d=False, plugs=True,
                                     skipConversionNodes=True) or []
        for plug in reversed(links):
            upstream, _, output = plug.partition('.')
            if output and output != 'message':
                stack.append((upstream, output, depth + 1))
    return None, None, False


def _ordered_osl_producers(stages):
    """Supply all OSL leaves used by utility graphs or other OSL nodes, in order."""
    result, available, visiting = [], set(), set()
    def append(st):
        current = st.get('osl_node')
        if current in visiting:
            raise SceneRequired(f'OSL cycle at {current}')
        if current:
            visiting.add(current)
        graph = st.get('precompiled_graph') or {}
        deps = [n for _, n, _ in graph.get('osl_deps', ())]
        if (deps or st.get('pre_plug_targets')) and graph.get('unresolved'):
            raise SceneRequired('Unresolved OSL utility input ' + graph['unresolved'][0])
        if current and not st['prog'].runtime_key:
            for p in st['prog'].params:
                ma = _match_maya_osl_attr(current, p.name)
                if ma:
                    upstream, _ = _unwrap_osl_source_plug(current, ma)
                    if upstream:
                        deps.append(upstream)
        for producer in deps:
            if producer in available:
                continue
            if len(visiting) >= 8 or producer in visiting:
                raise SceneRequired('OSL cycle or graph depth exceeds the GPU stage budget')
            program = _resolve_osl_source_from_node(producer)
            if program is None:
                raise SceneRequired(f'Cannot resolve {producer}')
            append(dict(osl_node=producer, prog=program, mode=0, out_base=255, out_norm=255,
                        out_rough=255, out_metal=255, out_mix_emit=255, flags=0, bus_outputs={},
                        overlay_color=(0.,)*4, overlay_pbr=(0.,)*4))
        if current:
            visiting.remove(current)
            available.add(current)
        result.append(st)
    for st in stages:
        append(st)
    return result


def _normalize_osl_output_attr(osl_node, attr_name):
    """Strip Maya's `param` prefix or `.R`/`.X` suffix to recover the OSL output parameter name."""
    if not attr_name:
        return ''
    name = attr_name.split('.')[0]
    if cmds is not None and osl_node:
        try:
            parent = cmds.attributeQuery(attr_name.split('.')[-1], node=osl_node, listParent=True)
        except RuntimeError:
            parent = None
        if parent:
            from . import osl_sources
            osl_sources.require_scene(osl_node, f'{osl_node}.{attr_name} selects one component')
        try:
            long_name = cmds.attributeQuery(name, node=osl_node, longName=True)
            if long_name:
                name = long_name
        except Exception:
            pass
    if name.startswith('param_'):
        return name[6:]
    if name.startswith('param') and len(name) > 5 and name[5].isupper():
        return name[5:]
    return name


_ARNOLD_STATIC_EVAL_TYPES = frozenset((
    'aiMixRgba', 'aiMultiply', 'aiAdd', 'aiSubtract', 'aiDivide', 'aiNegate',
    'aiCompare', 'aiSwitch', 'aiSwitchRgba', 'condition',
))


def _find_om_plug(node, attr):
    if om2 is None or not node or not attr:
        return None
    try:
        sl = om2.MSelectionList()
        sl.add(f'{node}.{attr}')
        return sl.getPlug(0)
    except Exception:
        return None


def _is_angle_plug(plug):
    if om2 is None or plug is None:
        return False
    try:
        a = plug.attribute()
        if a.hasFn(om2.MFn.kUnitAttribute):
            return om2.MFnUnitAttribute(a).unitType() == om2.MFnUnitAttribute.kAngle
    except Exception:
        pass
    return False


def _read_om_plug_scalar(plug, is_angle, default):
    try:
        if is_angle:
            return float(plug.asMAngle().asDegrees())
        return float(plug.asFloat())
    except Exception:
        return float(default)


def _read_om_plug_vec3(plug, is_scalar, default, is_angle=False):
    try:
        if is_scalar or not plug.isCompound:
            v = float(plug.asMAngle().asDegrees()) if is_angle else float(plug.asFloat())
            return (v, v, v)
        if plug.numChildren() >= 3:
            return (
                float(plug.child(0).asFloat()),
                float(plug.child(1).asFloat()),
                float(plug.child(2).asFloat()),
            )
    except Exception:
        pass
    return tuple(float(x) for x in default)


def _compile_om_reader(node, attr, is_scalar, default_rgb):
    """Compile a fast zero-cmds reader tuple `(kind, ref, is_scalar, is_angle, default_rgb)`."""
    sn, sa, _ = _src_plug(node, attr)
    if sn:
        nt = _node_type(sn)
        if nt in _ARNOLD_STATIC_EVAL_TYPES:
            return ('eval', (node, attr), is_scalar, False, default_rgb)
        mp = _find_om_plug(sn, sa) if sa else None
        if mp is not None:
            return ('om_plug', mp, is_scalar, _is_angle_plug(mp) if is_scalar else False, default_rgb)
        return ('eval', (node, attr), is_scalar, False, default_rgb)
    mp = _find_om_plug(node, attr)
    if mp is not None:
        return ('om_plug', mp, is_scalar, _is_angle_plug(mp) if is_scalar else False, default_rgb)
    return ('raw', (node, attr), is_scalar, False, default_rgb)


def _eval_compiled_reader(reader):
    kind, ref, is_sc, is_angle, dflt = reader
    if kind == 'const':
        return (float(dflt[0]), float(dflt[1]), float(dflt[2]))
    if kind == 'om_plug':
        return _read_om_plug_vec3(ref, is_sc, dflt, is_angle=is_angle)
    if kind == 'eval':
        ok, v3 = eval_static_value(ref[0], ref[1], dflt)
        if ok:
            return (float(v3[0]), float(v3[1]), float(v3[2]))
        return tuple(float(x) for x in dflt)
    if is_sc:
        fv = _get_float_raw(ref[0], ref[1], dflt[0])
        return (fv, fv, fv)
    return _get_vec3_raw(ref[0], ref[1], dflt)


def _compile_probe_patch(probe_node, target_param_slot):
    """Pre-compile an AO or Curvature probe's plugs into OpenMaya MPlug readers (~5us eval)."""
    nt = _node_type(probe_node)
    if nt in _AO_NODE_TYPES:
        n_reader = None
        for cand_n in ('normal', 'normalCamera', 'n'):
            nsrc, _, _ = _src_plug(probe_node, cand_n)
            if nsrc:
                n_reader = _compile_om_reader(probe_node, cand_n, False, (0.0, 0.0, 0.0))
                break
        if n_reader is None:
            for cand_n in ('normal', 'normalCamera', 'n'):
                mp = _find_om_plug(probe_node, cand_n)
                if mp is not None:
                    n_reader = ('om_plug', mp, False, False, (0.0, 0.0, 0.0))
                    break
        return (
            0, int(target_param_slot),
            _compile_om_reader(probe_node, 'samples', True, (3.0, 3.0, 3.0)),
            _compile_om_reader(probe_node, 'spread', True, (1.0, 1.0, 1.0)),
            _compile_om_reader(probe_node, 'falloff', True, (0.0, 0.0, 0.0)),
            _compile_om_reader(probe_node, 'nearClip', True, (1e-4, 1e-4, 1e-4)),
            _compile_om_reader(probe_node, 'farClip', True, (100.0, 100.0, 100.0)),
            _compile_om_reader(probe_node, 'invertNormals', True, (0.0, 0.0, 0.0)),
            _compile_om_reader(probe_node, 'selfOnly', True, (0.0, 0.0, 0.0)),
            _compile_om_reader(probe_node, 'white', False, (1.0, 1.0, 1.0)),
            _compile_om_reader(probe_node, 'black', False, (0.0, 0.0, 0.0)),
            n_reader,
        )
    if nt in _CURV_NODE_TYPES:
        return (
            1, int(target_param_slot),
            _compile_om_reader(probe_node, 'output', True, (0.0, 0.0, 0.0)),
            _compile_om_reader(probe_node, 'samples', True, (3.0, 3.0, 3.0)),
            _compile_om_reader(probe_node, 'radius', True, (0.1, 0.1, 0.1)),
            _compile_om_reader(probe_node, 'spread', True, (1.0, 1.0, 1.0)),
            _compile_om_reader(probe_node, 'threshold', True, (0.0, 0.0, 0.0)),
            _compile_om_reader(probe_node, 'bias', True, (0.5, 0.5, 0.5)),
            _compile_om_reader(probe_node, 'multiply', True, (1.0, 1.0, 1.0)),
            _compile_om_reader(probe_node, 'selfOnly', True, (0.0, 0.0, 0.0)),
        )
    return None


def _eval_compiled_probe(compiled):
    ptype = compiled[0]
    if ptype == 'static':
        return compiled[1]
    slot = compiled[1]
    if ptype == 0:
        _, _, r_samp, r_spr, r_fall, r_near, r_far, r_inv, r_self, r_w, r_b, r_n = compiled
        samples = max(1, min(6, int(round(_eval_compiled_reader(r_samp)[0]))))
        spread = max(0.0, min(1.0, _eval_compiled_reader(r_spr)[0]))
        falloff = _eval_compiled_reader(r_fall)[0]
        near_clip = max(1e-4, _eval_compiled_reader(r_near)[0])
        far_clip = max(near_clip + 1e-3, _eval_compiled_reader(r_far)[0])
        inv_n = int(_eval_compiled_reader(r_inv)[0] > 0.5)
        self_only = int(_eval_compiled_reader(r_self)[0] > 0.5)
        white = _eval_compiled_reader(r_w)
        black = _eval_compiled_reader(r_b)
        use_custom_n = 0
        custom_n = (0.0, 1.0, 0.0)
        if r_n is not None:
            nv = _eval_compiled_reader(r_n)
            if (nv[0] * nv[0] + nv[1] * nv[1] + nv[2] * nv[2]) > 1e-8:
                use_custom_n = 1
                custom_n = nv
        flags = (use_custom_n & 1) | ((inv_n & 1) << 1) | ((self_only & 1) << 2)
        return {
            'type': 0,
            'flags': flags,
            'samples': samples,
            'target_param_slot': slot,
            'param0': (near_clip, far_clip, spread, falloff),
            'param1': (custom_n[0], custom_n[1], custom_n[2], 0.0),
            'white': (white[0], white[1], white[2], 1.0),
            'black': (black[0], black[1], black[2], 1.0),
        }
    _, _, r_out, r_samp, r_rad, r_spr, r_thr, r_bias, r_mul, r_self = compiled
    out_mode = int(_eval_compiled_reader(r_out)[0]) & 3
    samples = max(1, min(4, int(round(_eval_compiled_reader(r_samp)[0]))))
    radius = max(1e-3, _eval_compiled_reader(r_rad)[0])
    spread = max(0.0, min(1.0, _eval_compiled_reader(r_spr)[0]))
    threshold = _eval_compiled_reader(r_thr)[0]
    bias = max(0.001, min(0.999, _eval_compiled_reader(r_bias)[0]))
    mult = _eval_compiled_reader(r_mul)[0]
    self_only = int(_eval_compiled_reader(r_self)[0] > 0.5)
    flags = (out_mode & 3) | ((self_only & 1) << 2)
    return {
        'type': 1,
        'flags': flags,
        'samples': samples,
        'target_param_slot': slot,
        'param0': (radius, spread, threshold, bias),
        'param1': (mult, 0.0, 0.0, 0.0),
        'white': (1.0, 1.0, 1.0, 1.0),
        'black': (0.0, 0.0, 0.0, 1.0),
    }


def _compile_overlay_patch(sh2):
    if not sh2:
        return None
    sh2 = unwrap_shader_node(sh2)
    nt = _node_type(sh2)
    if nt == 'aiStandardSurface':
        return (
            'std',
            _compile_om_reader(sh2, 'base', True, (1.0, 1.0, 1.0)),
            _compile_om_reader(sh2, 'specular', True, (1.0, 1.0, 1.0)),
            _compile_om_reader(sh2, 'emission', True, (0.0, 0.0, 0.0)),
            _compile_om_reader(sh2, 'emissionColor', False, (1.0, 1.0, 1.0)),
            _compile_om_reader(sh2, 'baseColor', False, (0.8, 0.8, 0.8)),
            _compile_om_reader(sh2, 'specularRoughness', True, (0.2, 0.2, 0.2)),
            _compile_om_reader(sh2, 'metalness', True, (0.0, 0.0, 0.0)),
        )
    if nt == 'aiFlat':
        return ('flat', _compile_om_reader(sh2, 'color', False, (1.0, 1.0, 1.0)))
    return None


def _eval_compiled_overlay(compiled):
    kind = compiled[0]
    if kind == 'std':
        _, r_bw, r_sw, r_ew, r_ec, r_bc, r_rough, r_metal = compiled
        bw = _eval_compiled_reader(r_bw)[0]
        sw = _eval_compiled_reader(r_sw)[0]
        ew = _eval_compiled_reader(r_ew)[0]
        if bw <= 1e-4 and sw <= 1e-4 and ew > 1e-4:
            ec = _eval_compiled_reader(r_ec)
            return 1, (ec[0], ec[1], ec[2], ew), (0.0, 0.0, 0.0, 0.0)
        bc = _eval_compiled_reader(r_bc)
        rough = _eval_compiled_reader(r_rough)[0]
        metal = _eval_compiled_reader(r_metal)[0]
        return 2, (bc[0], bc[1], bc[2], bw), (rough, metal, 0.0, 0.0)
    c3 = _eval_compiled_reader(compiled[1])
    return 1, (c3[0], c3[1], c3[2], 1.0), (0.0, 0.0, 0.0, 0.0)


def _extract_osl_stage_params(osl_node, prog, bus_lookup, tex_uploader=None, force_white_params=None, graph_tex_baker=None):
    """Read all input params, connected AO/Curvature/Texture/Triplanar probes, and inter-stage bus links for one `aiOslShader`.

    Also returns pre-compiled OpenMaya MPlug `_patch_entries` + `_probe_patches` for <0.2ms live slider patching!
    """
    param_vals = [list(p.default_rgb) for p in prog.params]
    if prog.runtime_key:
        return param_vals, list(prog.runtime_probes), [], [], []
    probes = []
    bus_inputs = []   # list of (dst_param_slot, src_bus_slot)
    patch_entries = []  # (slot, reader_tuple)
    probe_patches = []  # compiled probe tuples
    force_white = set(force_white_params or ())

    for p in prog.params:
        if p.name in force_white:
            param_vals[p.slot] = [1.0, 1.0, 1.0]
            patch_entries.append((p.slot, ('const', None, False, False, (1.0, 1.0, 1.0))))
            continue
        maya_attr = _match_maya_osl_attr(osl_node, p.name)
        if not maya_attr:
            continue
        is_sc = p.vtype in ('float', 'int')
        sn, sa, _ = _src_plug(osl_node, maya_attr)
        if sn:
            nt = _node_type(sn)
            # 1. Connected Arnold AO / Curvature probe?
            if nt in _AO_NODE_TYPES or nt in _CURV_NODE_TYPES:
                pr = _extract_probe_node(sn, p.slot)
                if pr is not None and len(probes) < 6:
                    probes.append(pr)
                    cp = _compile_probe_patch(sn, p.slot)
                    if cp is not None:
                        probe_patches.append(cp)
                    continue
            # 2. Connected output from an earlier OSL stage or compiled graph pre-stage (inter-stage bus)?
            if (osl_node, maya_attr) in bus_lookup:
                bus_inputs.append((p.slot, bus_lookup[(osl_node, maya_attr)]))
                continue
            osl_src, osl_out = _unwrap_osl_source_plug(osl_node, maya_attr)
            if osl_src and (osl_src, osl_out) in bus_lookup:
                bus_inputs.append((p.slot, bus_lookup[(osl_src, osl_out)]))
                continue
            # 3. Direct 2D texture (`file`/`aiImage`), `aiRange(file|aiImage)`, or `aiTriplanar(aiImage|file)` probe?
            if tex_uploader is not None and len(probes) < 6:
                tpr = _sgc.extract_direct_texture_probe(
                    sn, sa, p.slot, _node_type, _src_plug, _get_float_raw, _get_vec3_raw, tex_uploader
                )
                if tpr is not None:
                    probes.append(tpr)
                    probe_patches.append(('static', tpr))
                    continue
            # 4. Connected static/DG utility node (vectorProduct, condition, aiMultiply, light matrix, etc.)?
            ok, val3 = eval_static_value(osl_node, maya_attr, p.default_rgb)
            if ok:
                param_vals[p.slot] = [val3[0], val3[1], val3[2]]
                patch_entries.append((p.slot, _compile_om_reader(osl_node, maya_attr, is_sc, p.default_rgb)))
                continue
            # 5. Pure-2D Maya texture subgraph (layeredTexture, remapHsv, ramp, fractal, etc.) baked to 0-stage texture probe!
            if graph_tex_baker is not None and nt in _sgc._SHADING_TIME_NODE_TYPES:
                bpr, bconst = _sgc.extract_baked_2d_graph_probe(sn, sa, p.slot, _node_type, graph_tex_baker)
                if bpr is not None and len(probes) < 6:
                    probes.append(bpr)
                    probe_patches.append(('static', bpr))
                    continue
                if bconst is not None:
                    param_vals[p.slot] = [bconst[0], bconst[1], bconst[2]]
                    patch_entries.append((p.slot, ('const', None, False, False, bconst)))
                    continue
        # Unconnected Maya attribute value (or fallback read)
        if is_sc:
            fv = _get_float_raw(osl_node, maya_attr, p.default_rgb[0])
            param_vals[p.slot] = [fv, fv, fv]
        else:
            v3 = _get_vec3_raw(osl_node, maya_attr, p.default_rgb)
            param_vals[p.slot] = [v3[0], v3[1], v3[2]]
        patch_entries.append((p.slot, _compile_om_reader(osl_node, maya_attr, is_sc, p.default_rgb)))

    return param_vals, probes, bus_inputs, patch_entries, probe_patches


def _inspect_overlay_shader(sh2):
    """Inspect the overlay branch (`shader2`) of an `aiMixShader` driven by an OSL mask.

    Returns dict: mode (1=emissive ink, 2=lit surface), overlay_color (r,g,b,scale), overlay_pbr (rough,metal,0,0).
    """
    sh2 = unwrap_shader_node(sh2)
    nt = _node_type(sh2)
    if nt == 'aiStandardSurface':
        bw = _get_float_raw(sh2, 'base', 1.0)
        sw = _get_float_raw(sh2, 'specular', 1.0)
        ew = _get_float_raw(sh2, 'emission', 0.0)
        ok_ec, ec = eval_static_value(sh2, 'emissionColor', (1.0, 1.0, 1.0))
        if not ok_ec:
            ec = _get_vec3_raw(sh2, 'emissionColor', (1.0, 1.0, 1.0))
        ok_bc, bc = eval_static_value(sh2, 'baseColor', (0.8, 0.8, 0.8))
        if not ok_bc:
            bc = _get_vec3_raw(sh2, 'baseColor', (0.8, 0.8, 0.8))
        rough = _get_float_raw(sh2, 'specularRoughness', 0.2)
        metal = _get_float_raw(sh2, 'metalness', 0.0)
        if bw <= 1e-4 and sw <= 1e-4 and ew > 1e-4:
            return {
                'mode': 1,
                'overlay_color': (float(ec[0]), float(ec[1]), float(ec[2]), float(ew)),
                'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
            }
        return {
            'mode': 2,
            'overlay_color': (float(bc[0]), float(bc[1]), float(bc[2]), float(bw)),
            'overlay_pbr': (float(rough), float(metal), 0.0, 0.0),
        }
    if nt == 'aiFlat':
        ok_c, c3 = eval_static_value(sh2, 'color', (1.0, 1.0, 1.0))
        if not ok_c:
            c3 = _get_vec3_raw(sh2, 'color', (1.0, 1.0, 1.0))
        return {
            'mode': 1,
            'overlay_color': (float(c3[0]), float(c3[1]), float(c3[2]), 1.0),
            'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
        }
    return {
        'mode': 1,
        'overlay_color': (0.01, 0.01, 0.01, 1.0),
        'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
    }


def _find_output_reg(prog, out_name):
    """Resolve an OSL output parameter name to its VM register index (0..95), or 255 if missing."""
    if not prog or not prog.output_regs:
        return 255
    if out_name and out_name in prog.output_regs:
        return int(prog.output_regs[out_name][0])
    # Try case-insensitive match or fallback to first output (e.g. `outValue` / `Coverage`)
    if out_name:
        lo = out_name.lower()
        for k, (reg, _) in prog.output_regs.items():
            if k.lower() == lo:
                return int(reg)
    # Single-output shader (e.g. BrushHatch / BrushPencil / BrushHighlight -> `outValue` maps to sole output!)
    if len(prog.output_regs) == 1 or not out_name:
        return int(next(iter(prog.output_regs.values()))[0])
    return 255


def _stage_out_reg_is_color(prog, out_name):
    if not prog or not prog.output_regs:
        return False
    entry = prog.output_regs.get(out_name)
    if entry is None and out_name:
        lo = out_name.lower()
        for k, v in prog.output_regs.items():
            if k.lower() == lo:
                entry = v
                break
    if entry is None and len(prog.output_regs) == 1:
        entry = next(iter(prog.output_regs.values()))
    return (entry is not None) and (entry[1] in ('color', 'vector', 'point', 'normal'))


def _walk_mix_overlays(start_node, switch_checks):
    """Walk outermost -> innermost OSL-driven `aiMixShader` overlays, returning `(inner_node, overlays_top_down)`."""
    overlays_top_down = []
    cur = unwrap_shader_node(start_node, switch_checks=switch_checks)
    visited = set()
    while cur and cur not in visited and len(overlays_top_down) < 12:
        visited.add(cur)
        nt = _node_type(cur)
        if nt != 'aiMixShader':
            break
        mix_osl, mix_out = _unwrap_osl_source_plug(cur, 'mix')
        sh1_raw, _, _ = _src_plug(cur, 'shader1')
        sh2_raw, _, _ = _src_plug(cur, 'shader2')
        sh1 = unwrap_shader_node(sh1_raw, switch_checks=switch_checks) if sh1_raw else None
        sh2 = unwrap_shader_node(sh2_raw, switch_checks=switch_checks) if sh2_raw else None

        if not mix_osl:
            break

        # BrushStudio `BS_Preview` mixes `BS_Painted` (shader1) and `BS_Inspect` (shader2)
        # using `BS_Dabs.PreviewWeight` where `BS_Dabs` is ALSO driving `BS_Painted`.
        if sh1 and _node_type(sh1) == 'aiStandardSurface':
            sh1_bc_osl, _ = _unwrap_osl_source_plug(sh1, 'baseColor')
            if sh1_bc_osl == mix_osl:
                insp_attr = _match_maya_osl_attr(mix_osl, 'Inspect') or _match_maya_osl_attr(mix_osl, 'InspectMode')
                insp_val = _get_float_raw(mix_osl, insp_attr, 0.0) if insp_attr else 0.0
                if insp_attr:
                    switch_checks.append((mix_osl, insp_attr, 'le_half' if insp_val <= 0.5 else 'gt_half', insp_val))
                if insp_val <= 0.5:
                    cur = sh1
                    continue
                elif sh2:
                    cur = sh2
                    continue

        if sh2:
            overlays_top_down.append((mix_osl, mix_out, _inspect_overlay_shader(sh2), sh2))
        cur = sh1
    return cur, overlays_top_down


def _append_overlay_specs(raw_stages, overlays_top_down):
    for mix_osl, mix_out, ov_info, ov_shader in reversed(overlays_top_down):
        prog = _resolve_osl_source_from_node(mix_osl)
        if prog is None:
            continue
        r_mix = _find_output_reg(prog, mix_out)
        if r_mix >= 96:
            continue
        is_col = _stage_out_reg_is_color(prog, mix_out)
        raw_stages.append({
            'osl_node': mix_osl,
            'prog': prog,
            'mode': int(ov_info['mode']),
            'out_base': 255,
            'out_norm': 255,
            'out_rough': 255,
            'out_metal': 255,
            'out_mix_emit': r_mix,
            'overlay_color': ov_info['overlay_color'],
            'overlay_pbr': ov_info['overlay_pbr'],
            'overlay_shader': ov_shader,
            'flags': (2 if is_col else 0),
            'bus_outputs': {},
        })


_ARNOLD_CHAN_TABLE = {
    'aiStandardSurface': (
        ('base', 'baseColor', (0.8, 0.8, 0.8)),
        ('norm', 'normalCamera', (0.0, 0.0, 1.0)),
        ('rough', 'specularRoughness', (0.2, 0.2, 0.2)),
        ('metal', 'metalness', (0.0, 0.0, 0.0)),
        ('emit', 'emissionColor', (0.0, 0.0, 0.0)),
    ),
    'aiMatte': (
        ('emit', 'color', (0.0, 0.0, 0.0)),
    ),
    'aiFlat': (
        ('emit', 'color', (0.0, 0.0, 0.0)),
    ),
    'aiToon': (
        ('base', 'baseColor', (0.8, 0.8, 0.8)),
        ('norm', 'normalCamera', (0.0, 0.0, 1.0)),
        ('rough', 'specularRoughness', (0.2, 0.2, 0.2)),
        ('emit', 'emissionColor', (0.0, 0.0, 0.0)),
    ),
    'aiCarPaint': (
        ('base', 'baseColor', (0.8, 0.8, 0.8)),
        ('norm', 'normalCamera', (0.0, 0.0, 1.0)),
        ('rough', 'specularRoughness', (0.2, 0.2, 0.2)),
    ),
    'aiStandardHair': (
        ('base', 'baseColor', (0.8, 0.8, 0.8)),
        ('emit', 'emissionColor', (0.0, 0.0, 0.0)),
    ),
    'aiWireframe': (
        ('emit', 'fillColor', (1.0, 1.0, 1.0)),
    ),
    'aiShadowMatte': (
        ('emit', 'backgroundColor', (0.0, 0.0, 0.0)),
        ('rough', 'specularRoughness', (0.2, 0.2, 0.2)),
    ),
}


def _resolve_primary_osl_surface(node, depth=0):
    """Walk composite Arnold shader wrappers (aiLayerShader, aiTwoSided, aiRaySwitch, aiPassthrough)
    to locate the primary leaf surface shader for OSL channel inspection."""
    if not node or depth > 5:
        return node
    nt = _node_type(node)
    if nt in _ARNOLD_CHAN_TABLE or nt == 'aiOslShader':
        return node
    if nt == 'aiLayerShader':
        first_enabled = None
        for i in range(1, 9):
            if _get_float_raw(node, f'enable{i}', 1.0 if i == 1 else 0.0) < 0.5:
                continue
            sn, _, _ = _src_plug(node, f'input{i}')
            if not sn:
                continue
            resolved = _resolve_primary_osl_surface(sn, depth + 1)
            if first_enabled is None:
                first_enabled = resolved
            if resolved and _node_type(resolved) in _ARNOLD_CHAN_TABLE:
                for _, attr_name, _ in _ARNOLD_CHAN_TABLE[_node_type(resolved)]:
                    on, _ = _unwrap_osl_source_plug(resolved, attr_name)
                    if on:
                        return resolved
        return first_enabled or node
    if nt == 'aiMixShader':
        mv = _get_float_raw(node, 'mix', 0.5)
        order = ('shader2', 'shader1') if mv > 0.5 else ('shader1', 'shader2')
        first_s = None
        for attr in order:
            sn, _, _ = _src_plug(node, attr)
            if not sn:
                continue
            resolved = _resolve_primary_osl_surface(sn, depth + 1)
            if first_s is None:
                first_s = resolved
            if resolved and _node_type(resolved) in _ARNOLD_CHAN_TABLE:
                for _, attr_name, _ in _ARNOLD_CHAN_TABLE[_node_type(resolved)]:
                    on, _ = _unwrap_osl_source_plug(resolved, attr_name)
                    if on:
                        return resolved
        return first_s or node
    if nt == 'aiTwoSided':
        for attr in ('front', 'back'):
            sn, _, _ = _src_plug(node, attr)
            if sn:
                return _resolve_primary_osl_surface(sn, depth + 1)
    elif nt == 'aiRaySwitch':
        sn, _, _ = _src_plug(node, 'camera')
        if sn:
            return _resolve_primary_osl_surface(sn, depth + 1)
    elif nt == 'aiPassthrough':
        sn, _, _ = _src_plug(node, 'passthrough')
        if sn:
            return _resolve_primary_osl_surface(sn, depth + 1)
    return node


def _hsv_program(curves, limits):
    """Compile a Maya remapHsv as a per-hit VM pass. Its input comes from an OSL output."""
    b = _sgc.VmGraphBuilder(shader_name='RemapHsvAfterOsl')
    f = b.const_f
    zero, one = f(0), f(1)
    rgb = b.add_param('InputColor', 'color', (0., 0., 0.))

    def step(edge, x):
        reg = b.alloc_reg()
        b.emit(osl_vm.OP_STEP, reg, edge, x)
        return reg

    def curve(x, keys):
        if not keys:
            return x
        y = f(keys[0][1])
        for (lo, _, mode), (hi, value, _) in zip(keys, keys[1:]):
            if mode == 0 or hi <= lo:
                t = step(f(hi), x)
            elif mode == 1:
                t = b.op_clamp(b.op_div(b.op_sub(x, f(lo)), f(hi - lo)), zero, one)
            elif mode == 2:
                t = b.op_smoothstep(f(lo), f(hi), x)
            else:
                raise ValueError('Unsupported HSV spline')
            y = b.op_mix(y, f(value), t)
        return y

    # Select the largest component and the corresponding hue sector.
    r, g, blue = (b.op_comp(rgb, j) for j in range(3))
    high, low = b.op_max(g, blue), b.op_min(g, blue)
    g_first, r_first = step(blue, g), step(high, r)
    v = b.op_max(r, high)
    chroma = b.op_sub(v, b.op_min(r, low))
    offset = b.op_mix(b.op_mix(f(2/3), f(-1/3), g_first),
                      b.op_mix(f(-1), zero, g_first), r_first)
    delta = b.op_sub(b.op_mix(r, high, r_first), low)
    h = b.op_abs(b.op_add(offset, b.op_div(delta, b.op_max(b.op_mul(f(6), chroma), f(1e-6)))))
    s = b.op_div(chroma, b.op_max(v, f(1e-6)))
    imin, imax, omin, omax = limits
    if abs(imax - imin) < 1e-6:
        raise ValueError('Empty HSV input range')
    norm = b.op_clamp(b.op_div(b.op_sub(v, f(imin)), f(imax - imin)), zero, one)
    h, s = curve(h, curves[0]), curve(s, curves[1])
    v = b.op_mix(f(omin), f(omax), curve(norm, curves[2]))
    # The three hue ramps are shifted by a third of one revolution.
    phase = b.op_add(h, b.const_v((0., 2/3, 1/3)))
    floor = b.alloc_reg()
    b.emit(osl_vm.OP_FLOOR, floor, phase)
    wave = b.op_abs(b.op_sub(b.op_mul(b.op_sub(phase, floor), f(6)), f(3)))
    tint = b.op_clamp(b.op_sub(wave, one), zero, one)
    out = b.op_mul(v, b.op_mix(one, tint, s))
    b.output_regs['base'] = (out, 'color')
    return b.finalize()


def _base_hsv_stage(surface):
    """Recognize a direct OSL color -> remapHsv -> surface baseColor connection."""
    node, out, _ = _src_plug(surface, 'baseColor')
    if not node or out != 'outColor' or _node_type(node) != 'remapHsv':
        return None
    source, attr, _ = _src_plug(node, 'color')
    if not source or _node_type(source) != 'aiOslShader':
        return None
    try:
        keys = []
        for name in ('hue', 'saturation', 'value'):
            points = []
            for i in cmds.getAttr(f'{node}.{name}', multiIndices=True) or ():
                stem = f'{name}[{i}].{name}_'
                points.append((_get_float_raw(node, stem + 'Position'),
                               _get_float_raw(node, stem + 'FloatValue'),
                               int(_get_float_raw(node, stem + 'Interp', 1))))
            keys.append(sorted(points))
        limits = [_get_float_raw(node, key, default) for key, default in
                  (('inputMin', 0.), ('inputMax', 1.), ('outputMin', 0.), ('outputMax', 1.))]
        prog = _hsv_program(keys, limits)
    except (ValueError, RuntimeError):
        # Preserve the existing fallback for unsupported splines or a graph over the VM budget.
        return None
    dep = (source, _normalize_osl_output_attr(source, attr))
    graph = dict(prog=prog, param_vals=((0., 0., 0.),), probes=(), patch_entries=(),
                 probe_patches=(), osl_deps=((0, *dep),))
    return dep, dict(osl_node=None, prog=prog, mode=0, out_base=prog.output_regs['base'][0],
                     out_norm=255, out_rough=255, out_metal=255, out_mix_emit=255,
                     overlay_color=(0.,)*4, overlay_pbr=(0.,)*4, flags=1,
                     bus_outputs={}, precompiled_graph=graph)


def _check_surface_connections(node, node_type):
    """Do not silently drop a non-colour socket, a component, or a dynamic
    weight just because the five GPU material registers cannot address it.
    """
    from . import osl_sources
    eligible = {attr for _, attr, _ in _ARNOLD_CHAN_TABLE.get(node_type, ())}
    if node_type in ('aiStandardSurface', 'aiMatte', 'aiToon', 'aiStandardHair'):
        eligible.add('opacity')
    connections = cmds.listConnections(node, source=True, destination=False, connections=True,
                                       plugs=True, skipConversionNodes=True) or ()
    for dst, src in zip(connections[::2], connections[1::2]):
        upstream, _, output = src.partition('.')
        attr = dst.partition('.')[2]
        if not output or output == 'message' or attr == 'message':
            continue
        if attr in eligible:
            if _node_type(upstream) != 'aiOslShader':
                continue
            parent = cmds.attributeQuery(output.split('.')[-1], node=upstream, listParent=True)
            if not parent:
                continue
            driver = upstream
        elif _node_type(upstream) == 'aiOslShader':
            driver = upstream
        else:
            driver, _, _ = _find_osl_driver(node, attr)
        if driver:
            osl_sources.require_scene(driver, f'{node}.{attr} uses {src}')


def _build_osl_bus(raw_stages):
    """Allocate outputs grouped by producer. The GPU stores only the first
    slot for each pair. Discovery order across consumers need not be adjacent.
    """
    stage_by_node = {}
    for si, st in enumerate(raw_stages):
        if st.get('osl_node'):
            stage_by_node.setdefault(st['osl_node'], si)

    requests = [{} for _ in raw_stages]
    for si, st in enumerate(raw_stages):
        for out_name, dst_osl, dst_ma in st.get('pre_plug_targets', ()):
            requests[si].setdefault(out_name, []).append((dst_osl, dst_ma))

    def _alloc_bus_edge(prod_node, prod_out, consumer_idx):
        if not prod_node:
            return
        producer_idx = stage_by_node.get(prod_node)
        if producer_idx is None or producer_idx >= consumer_idx:
            raise SceneRequired(f'Missing or unordered OSL input {prod_node}.{prod_out}')
        requests[producer_idx].setdefault(prod_out, []).append((prod_node, prod_out))

    for si, st in enumerate(raw_stages):
        osl_node = st.get('osl_node')
        prog = st['prog']
        if osl_node and not prog.runtime_key:
            for p in prog.params:
                maya_attr = _match_maya_osl_attr(osl_node, p.name)
                if not maya_attr:
                    continue
                prod_node, prod_out = _unwrap_osl_source_plug(osl_node, maya_attr)
                _alloc_bus_edge(prod_node, prod_out, si)
        for _, prod_node, prod_out in st.get('synthetic_bus_links', ()):
            _alloc_bus_edge(prod_node, prod_out, si)
        cg_bus = st.get('precompiled_graph')
        if cg_bus is not None:
            for _, dep_osl, dep_out in cg_bus.get('osl_deps', ()):
                _alloc_bus_edge(dep_osl, _normalize_osl_output_attr(dep_osl, dep_out), si)

    lookup = {}
    slot = 0
    for st, outputs in zip(raw_stages, requests):
        if len(outputs) > 2 or slot + len(outputs) > 4:
            raise SceneRequired('OSL graph exceeds the GPU inter-stage output budget')
        for name, targets in outputs.items():
            reg = _find_output_reg(st['prog'], name)
            if not 0 <= reg < 96:
                raise SceneRequired(f'OSL output {name} is unavailable')
            for key in targets:
                lookup[key] = slot
            st['bus_outputs'][name] = (slot, reg)
            slot += 1
    return lookup


def extract_osl_chain(root_shader, tex_uploader=None, ramp_uploader=None, graph_tex_baker=None):
    """Analyze a Maya shader graph rooted at `root_shader` for unified GPU OSL/Graph execution.

    Returns None if the active (unwrapped) shader chain does not use any `aiOslShader`.
    Otherwise returns a dict:
      {
        'base_shader': str,        # resolved underlying aiStandardSurface (or aiOslShader)
        'stages': [ ... ],         # ordered bottom-to-top list of stage dicts (max 8)
        'binding_flags': int,      # bit 0 = skipDirectShadow, bit 1 = hasOslOpacity
        'opacity_stage_idx': int,  # stage index (0..7) for mode==3 opacity cutout stage
        'signature': tuple,        # hashable change-detection key
      }
    """
    if not root_shader or cmds is None:
        return None

    # Walk outermost -> innermost `aiMixShader` overlays driven by OSL masks
    switch_checks = []
    cur, overlays_top_down = _walk_mix_overlays(root_shader, switch_checks)

    binding_flags = 0
    paint_overlays_top_down = []
    unified_stages = []

    # Native BrushStudio `aiBrushUnifiedShadow` support (mirrors UnifiedShadow.cpp exactly):
    #   paint * (1 - line - fill) + fillShader * fill + inkShader * line  +  sg->skip_shadow = true
    if cur and _node_type(cur) == 'aiBrushUnifiedShadow':
        us_node = cur
        binding_flags |= 1  # bit 0: skipDirectShadow on camera ray
        paint_raw, _, _ = _src_plug(us_node, 'paint')
        if paint_raw:
            cur, paint_overlays_top_down = _walk_mix_overlays(paint_raw, switch_checks)
        else:
            cur = None

        boundary_osl, boundary_out = _unwrap_osl_source_plug(us_node, 'boundary')
        strokes_osl, strokes_out = _unwrap_osl_source_plug(us_node, 'strokes')
        fill_raw, _, _ = _src_plug(us_node, 'fill')
        ink_raw, _, _ = _src_plug(us_node, 'ink')
        fill_sh = unwrap_shader_node(fill_raw, switch_checks=switch_checks) if fill_raw else None
        ink_sh = unwrap_shader_node(ink_raw, switch_checks=switch_checks) if ink_raw else None

        prog_boundary = _resolve_osl_source_from_node(boundary_osl) if boundary_osl else None
        prog_strokes = _resolve_osl_source_from_node(strokes_osl) if strokes_osl else None
        if prog_boundary is not None:
            # Stage A: evaluate unified boundary OSL into inter-stage bus (no-op overlay: out_mix_emit=255)
            unified_stages.append({
                'osl_node': boundary_osl,
                'prog': prog_boundary,
                'mode': 1,
                'out_base': 255, 'out_norm': 255, 'out_rough': 255, 'out_metal': 255,
                'out_mix_emit': 255,
                'overlay_color': (0.0, 0.0, 0.0, 0.0),
                'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                'flags': 0,
                'bus_outputs': {},
            })
            if prog_strokes is not None:
                # Stage B: evaluate unified strokes OSL into inter-stage bus (no-op overlay)
                unified_stages.append({
                    'osl_node': strokes_osl,
                    'prog': prog_strokes,
                    'mode': 1,
                    'out_base': 255, 'out_norm': 255, 'out_rough': 255, 'out_metal': 255,
                    'out_mix_emit': 255,
                    'overlay_color': (0.0, 0.0, 0.0, 0.0),
                    'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                    'flags': 0,
                    'bus_outputs': {},
                })
            # Stage C: apply fill closure with w_fill = fill / max(1 - line, 1e-5)
            if fill_sh:
                prog_fill = _get_unified_mix_prog('fill')
                fill_ov = _inspect_overlay_shader(fill_sh)
                syn_bus = [('Edge', boundary_osl, boundary_out)]
                if prog_strokes is not None:
                    syn_bus.append(('Strokes', strokes_osl, strokes_out))
                unified_stages.append({
                    'osl_node': None,
                    'prog': prog_fill,
                    'mode': int(fill_ov['mode']),
                    'out_base': 255, 'out_norm': 255, 'out_rough': 255, 'out_metal': 255,
                    'out_mix_emit': _find_output_reg(prog_fill, 'MixWeight'),
                    'overlay_color': fill_ov['overlay_color'],
                    'overlay_pbr': fill_ov['overlay_pbr'],
                    'overlay_shader': fill_sh,
                    'flags': 0,
                    'bus_outputs': {},
                    'synthetic_bus_links': syn_bus,
                    'synthetic_param_links': (
                        ('Density', us_node, 'density', 1.0),
                        ('Overlay', us_node, 'overlay', 1.0),
                    ),
                })
            # Stage D: apply ink closure with w_ink = line = edge * strokes
            if ink_sh and prog_strokes is not None:
                prog_line = _get_unified_mix_prog('line')
                ink_ov = _inspect_overlay_shader(ink_sh)
                unified_stages.append({
                    'osl_node': None,
                    'prog': prog_line,
                    'mode': int(ink_ov['mode']),
                    'out_base': 255, 'out_norm': 255, 'out_rough': 255, 'out_metal': 255,
                    'out_mix_emit': _find_output_reg(prog_line, 'MixWeight'),
                    'overlay_color': ink_ov['overlay_color'],
                    'overlay_pbr': ink_ov['overlay_pbr'],
                    'overlay_shader': ink_sh,
                    'flags': 0,
                    'bus_outputs': {},
                    'synthetic_bus_links': (
                        ('Edge', boundary_osl, boundary_out),
                        ('Strokes', strokes_osl, strokes_out),
                    ),
                    'synthetic_param_links': (
                        ('Overlay', us_node, 'overlay', 1.0),
                    ),
                })

    # Inspect the base shader (`cur`) for direct or channel-connected `aiOslShader` (+ post-OSL channels + opacity cutout!)
    base_node = cur
    surface_node = _resolve_primary_osl_surface(base_node) if base_node else None
    base_nt = _node_type(surface_node) if surface_node else ''
    base_stage_spec = None
    post_channel_stage_spec = None
    hsv_stage = None
    opacity_stage_spec = None
    toon_base_override = None

    if base_nt == 'aiOslShader':
        prog = _resolve_osl_source_from_node(surface_node)
        if prog is not None:
            r_out = _find_output_reg(prog, '')
            base_stage_spec = {
                'osl_node': surface_node,
                'prog': prog,
                'mode': 0,
                'out_base': 255,
                'out_norm': 255,
                'out_rough': 255,
                'out_metal': 255,
                'out_mix_emit': r_out,
                'overlay_color': (0.0, 0.0, 0.0, 0.0),
                'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                'flags': 1,
                'bus_outputs': {},  # (osl_node, out_name) -> bus_slot
            }
    elif base_nt in _ARNOLD_CHAN_TABLE:
        _check_surface_connections(surface_node, base_nt)
        chan_map = {}  # channel -> (osl_node, out_name)
        post_chan_plugs = []  # (ch_key, surface_node, attr_name, default_rgb) for post-OSL utility graphs
        _CHAN_DEFS = _ARNOLD_CHAN_TABLE[base_nt]
        indirect = set()
        if base_nt == 'aiStandardSurface':
            remapped = _base_hsv_stage(surface_node)
            if remapped:
                chan_map['base'], hsv_stage = remapped
        for ch_key, attr_name, dflt_rgb in _CHAN_DEFS:
            if ch_key in chan_map:
                continue
            onode, oattr, via_graph = _find_osl_driver(surface_node, attr_name)
            if onode:
                chan_map[ch_key] = (onode, oattr)
                if via_graph:
                    indirect.add(ch_key)
        if chan_map:
            # Group by primary OSL driver node (typically one node like BS_Dabs drives base/norm/rough/metal or emit)
            primary_osl = chan_map.get('base', chan_map.get('emit', next(iter(chan_map.values()))))[0]
            prog = _resolve_osl_source_from_node(primary_osl)
            if prog is not None:
                def _reg_for(k):
                    if k in chan_map and k not in indirect and chan_map[k][0] == primary_osl:
                        return _find_output_reg(prog, chan_map[k][1])
                    return 255

                # Detect studio layered toon (`aiMatte` or converted unlit `aiStandardSurface`) feeding `BS_Dabs.Pigment`
                # via `aiLayerRgba` or `aiToon`: run BS_Dabs with white Pigment to compute multiplicative brush modulation
                # over `evalToonSurface` (bit 3 = post-toon brush modulation)!
                post_toon_mod = False
                is_unlit_emit = (base_nt in ('aiMatte', 'aiFlat')) or (
                    base_nt == 'aiStandardSurface'
                    and _get_float_raw(surface_node, 'base', 1.0) <= 1e-4
                    and _get_float_raw(surface_node, 'emission', 0.0) > 1e-4
                )
                if is_unlit_emit and 'emit' in chan_map and chan_map['emit'][0] == primary_osl:
                    pig_attr = _match_maya_osl_attr(primary_osl, 'Pigment')
                    if pig_attr:
                        pig_src, _, _ = _src_plug(primary_osl, pig_attr)
                        if pig_src and _node_type(pig_src) in ('aiLayerRgba', 'aiToon'):
                            post_toon_mod = True
                            if base_node == surface_node:
                                toon_base_override = (pig_src, surface_node)
                            binding_flags |= 8  # bit 3: post-toon brush modulation

                if base_nt == 'aiToon':
                    binding_flags |= 4  # bit 2: pre-toon OSL baseColor/normal/roughness

                base_stage_spec = {
                    'osl_node': primary_osl,
                    'prog': prog,
                    'mode': 0,
                    'out_base': (_reg_for('emit') if post_toon_mod else _reg_for('base')),
                    'out_norm': _reg_for('norm'),
                    'out_rough': _reg_for('rough'),
                    'out_metal': _reg_for('metal'),
                    'out_mix_emit': (255 if post_toon_mod else _reg_for('emit')),
                    'overlay_color': (0.0, 0.0, 0.0, 0.0),
                    'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                    'flags': 1,  # bit0: normal is world-space
                    'bus_outputs': {},
                    'force_white_params': ({'Pigment'} if post_toon_mod else None),
                }
                # Check remaining channels for post-OSL or dynamic shading-time graphs
                for ch_key, attr_name, dflt_rgb in _CHAN_DEFS:
                    if ch_key == 'norm' and ch_key not in chan_map:
                        continue
                    if ch_key in chan_map and ch_key not in indirect and chan_map[ch_key][0] == primary_osl:
                        continue
                    sn_c, _, _ = _src_plug(surface_node, attr_name)
                    if sn_c and (ch_key in chan_map or _has_shading_time_upstream(sn_c)):
                        post_chan_plugs.append((ch_key, surface_node, attr_name, dflt_rgb))
                if post_chan_plugs:
                    compiled_post = _sgc.compile_maya_graph_to_vm(
                        post_chan_plugs,
                        node_type_fn=_node_type,
                        src_plug_fn=_src_plug,
                        get_float_fn=_get_float_raw,
                        get_vec3_fn=_get_vec3_raw,
                        eval_static_fn=eval_static_value,
                        compile_reader_fn=_compile_om_reader,
                        extract_probe_fn=_extract_probe_node,
                        compile_probe_patch_fn=_compile_probe_patch,
                        tex_uploader=tex_uploader,
                        ramp_uploader=ramp_uploader,
                        graph_tex_baker=graph_tex_baker,
                        shader_name='UnifiedPostChannelGraph',
                    )
                    if compiled_post is None and indirect:
                        raise SceneRequired(f'{surface_node} needs a shading utility')
                    if compiled_post is not None:
                        if indirect and not compiled_post['osl_deps']:
                            raise SceneRequired(f'{surface_node} lost an OSL utility input')
                        p_prog = compiled_post['prog']
                        def _post_reg(k):
                            return _find_output_reg(p_prog, k) if k in p_prog.output_regs else 255
                        post_channel_stage_spec = {
                            'osl_node': None,
                            'prog': p_prog,
                            'mode': 0,
                            'out_base': _post_reg('base'),
                            'out_norm': _post_reg('norm'),
                            'out_rough': _post_reg('rough'),
                            'out_metal': _post_reg('metal'),
                            'out_mix_emit': _post_reg('emit'),
                            'overlay_color': (0.0, 0.0, 0.0, 0.0),
                            'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                            'flags': 1,
                            'bus_outputs': {},
                            'precompiled_graph': compiled_post,
                        }
        # Unified opacity cutout inspection: handles BOTH aiOslShader on opacity (e.g. Aozora_LeafBreak)
        # AND arbitrary Maya/Arnold shading graphs on opacity (e.g. aiRange(file.outAlpha) on aiStandardSurface / aiMatte / aiToon)!
        if base_nt in ('aiStandardSurface', 'aiMatte', 'aiToon', 'aiStandardHair'):
            op_osl, op_osl_out = _unwrap_osl_source_plug(surface_node, 'opacity')
            if not op_osl:
                op_osl, op_osl_out = _unwrap_osl_source_plug(surface_node, 'opacityR')
            if op_osl:
                op_prog = _resolve_osl_source_from_node(op_osl, opacity_output=op_osl_out or '')
                if op_prog is not None:
                    r_op = _find_output_reg(op_prog, op_osl_out)
                    if r_op < 96:
                        opacity_stage_spec = {
                            'osl_node': op_osl,
                            'prog': op_prog,
                            'mode': 3,  # unified opacity cutout stage
                            'out_base': 255, 'out_norm': 255, 'out_rough': 255, 'out_metal': 255,
                            'out_mix_emit': r_op,
                            'overlay_color': (0.0, 0.0, 0.0, 0.0),
                            'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                            # Bit 2 evaluates spatial opacity for shadow and GI
                            # queries too. A precomputed UV mask uses the fast probe.
                            'flags': ((2 if _stage_out_reg_is_color(op_prog, op_osl_out) else 0)
                                      | (0 if op_prog.runtime_key else 4)),
                            'bus_outputs': {},
                        }
            elif _find_osl_driver(surface_node, 'opacity')[0] or _find_osl_driver(surface_node, 'opacityR')[0]:
                from . import osl_sources
                driver = _find_osl_driver(surface_node, 'opacity')[0] or _find_osl_driver(surface_node, 'opacityR')[0]
                osl_sources.require_scene(driver, 'OSL opacity uses a shading utility')
            elif (base_stage_spec is not None or overlays_top_down or paint_overlays_top_down or unified_stages) and tex_uploader is not None:
                op_src, op_attr, _ = _src_plug(surface_node, 'opacity', 'opacityR')
                if op_src and _has_shading_time_upstream(op_src):
                    direct_op_pr = _sgc.extract_direct_texture_probe(
                        op_src, op_attr, 0, _node_type, _src_plug, _get_float_raw, _get_vec3_raw, tex_uploader
                    )
                    if direct_op_pr is not None:
                        vb = _sgc.VmGraphBuilder(shader_name='UnifiedProbeOpacity')
                        p0 = vb.add_param('Mask', 'color', (1.0, 1.0, 1.0))
                        r0 = vb.alloc_reg()
                        vb.emit(osl_vm.OP_ASSIGN, r0, p0)
                        vb.output_regs['Opacity'] = (r0, 'color')
                        op_prog = vb.finalize()
                        opacity_stage_spec = {
                            'osl_node': None,
                            'prog': op_prog,
                            'mode': 3,
                            'out_base': 255, 'out_norm': 255, 'out_rough': 255, 'out_metal': 255,
                            'out_mix_emit': r0,
                            'overlay_color': (0.0, 0.0, 0.0, 0.0),
                            'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                            'flags': 2,
                            'bus_outputs': {},
                            'precompiled_graph': {
                                'prog': op_prog,
                                'param_vals': ((1.0, 1.0, 1.0),),
                                'probes': (direct_op_pr,),
                                'patch_entries': (),
                                'probe_patches': (('static', direct_op_pr),),
                                'osl_deps': (),
                            },
                        }
                    else:
                        compiled_op = _sgc.compile_maya_graph_to_vm(
                            [('Opacity', surface_node, 'opacity', (1.0, 1.0, 1.0))],
                            node_type_fn=_node_type,
                            src_plug_fn=_src_plug,
                            get_float_fn=_get_float_raw,
                            get_vec3_fn=_get_vec3_raw,
                            eval_static_fn=eval_static_value,
                            compile_reader_fn=_compile_om_reader,
                            extract_probe_fn=_extract_probe_node,
                            compile_probe_patch_fn=_compile_probe_patch,
                            tex_uploader=tex_uploader,
                            ramp_uploader=ramp_uploader,
                            graph_tex_baker=graph_tex_baker,
                            shader_name='UnifiedOpacityGraph',
                        )
                        if compiled_op is not None:
                            op_prog = compiled_op['prog']
                            r_op = _find_output_reg(op_prog, 'Opacity')
                            if r_op < 96:
                                opacity_stage_spec = {
                                    'osl_node': None,
                                    'prog': op_prog,
                                    'mode': 3,
                                    'out_base': 255, 'out_norm': 255, 'out_rough': 255, 'out_metal': 255,
                                    'out_mix_emit': r_op,
                                    'overlay_color': (0.0, 0.0, 0.0, 0.0),
                                    'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                                    'flags': 2,
                                    'bus_outputs': {},
                                    'precompiled_graph': compiled_op,
                                }

    if base_stage_spec is None and opacity_stage_spec is None and not overlays_top_down and not paint_overlays_top_down and not unified_stages:
        return None

    # Build ordered bottom-to-top stage list: base -> post-channel -> paint overlays -> unified shadow -> outer overlays -> opacity
    raw_stages = []
    if base_stage_spec is not None:
        raw_stages.append(base_stage_spec)
        if hsv_stage is not None:
            raw_stages.append(hsv_stage)
    if post_channel_stage_spec is not None:
        raw_stages.append(post_channel_stage_spec)
    _append_overlay_specs(raw_stages, paint_overlays_top_down)
    raw_stages.extend(unified_stages)
    _append_overlay_specs(raw_stages, overlays_top_down)

    # Propagate force_white_params to any secondary/preview stage referencing the same BS_Dabs node
    # (prevents BS_Preview from compiling a redundant UnifiedInputGraph pre-stage for aiLayerRgba!)
    raw_stages = _ordered_osl_producers(raw_stages)
    _fw_by_node = {}
    for st in raw_stages:
        if st.get('osl_node') and st.get('force_white_params'):
            _fw_by_node[st['osl_node']] = set(st['force_white_params'])
    if _fw_by_node:
        for st in raw_stages:
            on = st.get('osl_node')
            if on in _fw_by_node and not st.get('force_white_params'):
                st['force_white_params'] = set(_fw_by_node[on])

    # General unified graph pre-stage discovery: if ANY OSL stage has an input parameter driven by
    # a complex shading-time Maya/Arnold DAG (not AO/Curvature, not static, not direct tex/triplanar probe,
    # not an earlier OSL stage), compile that upstream DAG into a pre-stage feeding the OSL param via bus!
    _baked_cache = {}
    def _cached_baker(sn_, sa_):
        k_ = (sn_, sa_)
        if k_ not in _baked_cache:
            _baked_cache[k_] = graph_tex_baker(sn_, sa_)
        return _baked_cache[k_]
    _eff_baker = _cached_baker if graph_tex_baker is not None else None

    if tex_uploader is not None:
        pre_plugs = []  # (out_name, osl_node, maya_attr, default_rgb)
        for st in raw_stages:
            onode = st.get('osl_node')
            if not onode or st['prog'].runtime_key:
                continue
            for p in st['prog'].params:
                if p.name in (st.get('force_white_params') or ()):
                    continue
                ma = _match_maya_osl_attr(onode, p.name)
                if not ma:
                    continue
                sn, sa, _ = _src_plug(onode, ma)
                if not sn:
                    continue
                nt = _node_type(sn)
                if nt in _AO_NODE_TYPES or nt in _CURV_NODE_TYPES:
                    continue
                u_osl, _ = _unwrap_osl_source_plug(onode, ma)
                if u_osl:
                    continue
                if _sgc.extract_direct_texture_probe(sn, sa, p.slot, _node_type, _src_plug, _get_float_raw, _get_vec3_raw, tex_uploader) is not None:
                    continue
                ok_st, _ = eval_static_value(onode, ma, p.default_rgb)
                if ok_st:
                    continue
                if _eff_baker is not None and nt in _sgc._SHADING_TIME_NODE_TYPES:
                    bpr, bconst = _sgc.extract_baked_2d_graph_probe(sn, sa, p.slot, _node_type, _eff_baker)
                    if bpr is not None or bconst is not None:
                        continue
                if nt in _sgc._SHADING_TIME_NODE_TYPES:
                    if len(pre_plugs) >= 2:
                        raise SceneRequired('OSL graph exceeds the GPU utility input budget')
                    pre_plugs.append((f'Pre_{len(pre_plugs)}', onode, ma, p.default_rgb))
        if pre_plugs:
            compiled_pre = _sgc.compile_maya_graph_to_vm(
                pre_plugs,
                node_type_fn=_node_type,
                src_plug_fn=_src_plug,
                get_float_fn=_get_float_raw,
                get_vec3_fn=_get_vec3_raw,
                eval_static_fn=eval_static_value,
                compile_reader_fn=_compile_om_reader,
                extract_probe_fn=_extract_probe_node,
                compile_probe_patch_fn=_compile_probe_patch,
                tex_uploader=tex_uploader,
                ramp_uploader=ramp_uploader,
                graph_tex_baker=_eff_baker,
                shader_name='UnifiedInputGraph',
            )
            if compiled_pre is None:
                raise SceneRequired('Unsupported shading input to OSL')
            raw_stages.insert(0, {
                'osl_node': None,
                'prog': compiled_pre['prog'],
                'mode': 1,  # no-op bus producer (out_mix_emit=255)
                'out_base': 255, 'out_norm': 255, 'out_rough': 255, 'out_metal': 255,
                'out_mix_emit': 255,
                'overlay_color': (0.0, 0.0, 0.0, 0.0),
                'overlay_pbr': (0.0, 0.0, 0.0, 0.0),
                'flags': 0,
                'bus_outputs': {},
                'precompiled_graph': compiled_pre,
                'pre_plug_targets': [(out_name, onode, ma) for out_name, onode, ma, _ in pre_plugs],
            })

    raw_stages = _ordered_osl_producers(raw_stages)
    opacity_stage_idx = 0
    if opacity_stage_spec is not None:
        opacity_stage_idx = len(raw_stages)
        raw_stages.append(opacity_stage_spec)
        binding_flags |= 2  # bit 1: hasOslOpacity (stage index stored in RtxOslBinding.pad)

    if not raw_stages:
        return None

    if len(raw_stages) > 8:
        raise SceneRequired(f'{root_shader} needs {len(raw_stages)} OSL stages (GPU limit 8)')

    # Discover inter-stage OSL-to-OSL bus dependencies (e.g. BS_Dabs.BrushNormal -> BS_Lines.PaintedNormal,
    # BS_UnifiedEdge.Coverage / BS_UnifiedStrokes.Coverage -> BSUnifiedFillMix / BSUnifiedLineMix,
    # or UnifiedInputGraph pre-stage -> OSL input parameters)
    bus_lookup = _build_osl_bus(raw_stages)

    # Compute PBR base/emission ownership bits so overlay-only chains (e.g. Hatch on textured surfaceShader/aiMatte/aiStandardSurface)
    # preserve evaluateMaterial's textured/projected base & emission instead of overwriting with untextured defaults!
    for st in raw_stages:
        if st['mode'] == 0:
            if st['out_mix_emit'] < 96:
                binding_flags |= 16  # bit 4: OSL owns emission directly
            if st['out_base'] < 96 or st['out_rough'] < 96 or st['out_metal'] < 96 or st['out_norm'] < 96:
                binding_flags |= 32  # bit 5: OSL owns PBR base/normal/rough/metal
        elif st['mode'] == 2:
            binding_flags |= 32

    # Finalize stage params, probes, bus inputs, and compact signature
    final_stages = []
    sig_parts = [base_node or '', int(binding_flags), int(opacity_stage_idx)]
    for st in raw_stages:
        if st.get('osl_node'):
            param_vals, probes, bus_inputs, patch_entries, probe_patches = _extract_osl_stage_params(
                st['osl_node'], st['prog'], bus_lookup, tex_uploader=tex_uploader,
                force_white_params=st.get('force_white_params'),
                graph_tex_baker=_eff_baker,
            )
        elif st.get('precompiled_graph') is not None:
            cg = st['precompiled_graph']
            param_vals = [list(pv) for pv in cg['param_vals']]
            probes = list(cg['probes'])
            bus_inputs = []
            patch_entries = list(cg['patch_entries'])
            probe_patches = list(cg['probe_patches'])
            for pslot, dep_osl, dep_out in cg.get('osl_deps', ()):
                norm_out = _normalize_osl_output_attr(dep_osl, dep_out)
                key = (dep_osl, norm_out)
                if key not in bus_lookup:
                    key = (dep_osl, dep_out)
                if key in bus_lookup:
                    bus_inputs.append((pslot, bus_lookup[key]))
        else:
            prog = st['prog']
            param_vals = [list(p.default_rgb) for p in prog.params]
            probes = []
            bus_inputs = []
            patch_entries = []
            probe_patches = []
            slot_by_name = {p.name: p.slot for p in prog.params}
            for pname, prod_node, prod_out in st.get('synthetic_bus_links', ()):
                pslot = slot_by_name.get(pname)
                key = (prod_node, prod_out)
                if pslot is not None and key in bus_lookup:
                    bus_inputs.append((pslot, bus_lookup[key]))
            for pname, src_node, src_attr, dflt in st.get('synthetic_param_links', ()):
                pslot = slot_by_name.get(pname)
                if pslot is not None:
                    reader = _compile_om_reader(src_node, src_attr, True, (dflt, dflt, dflt))
                    v3 = _eval_compiled_reader(reader)
                    param_vals[pslot] = [v3[0], v3[1], v3[2]]
                    patch_entries.append((pslot, reader))
        if any(not 0 <= slot < len(param_vals) for slot, _ in bus_inputs):
            raise SceneRequired('OSL graph exceeds the available parameter slots')
        if len(bus_inputs) > 4:
            raise SceneRequired('OSL graph exceeds the GPU inter-stage input budget')
        if st['mode'] == 3 and (bus_inputs or len(probes) > 1):
            raise SceneRequired('OSL opacity needs multiple shading inputs')
        if st['mode'] == 3 and (st['flags'] & 4) and any(
                pr['type'] not in (2, 3) or pr['target_param_slot'] >= 64 for pr in probes):
            raise SceneRequired('OSL opacity needs an unsupported hit probe')
        # Pack up to 2 bus outputs (must occupy consecutive bus slots busSlot0 and busSlot0+1)
        bus_items = sorted(st['bus_outputs'].values(), key=lambda x: x[0])
        r_bus0, r_bus1, bus_slot0 = 255, 255, 0
        if len(bus_items) >= 1:
            bus_slot0 = int(bus_items[0][0]) & 7
            r_bus0 = int(bus_items[0][1]) & 0xFF
        if len(bus_items) >= 2:
            r_bus1 = int(bus_items[1][1]) & 0xFF

        ov_patch = _compile_overlay_patch(st.get('overlay_shader')) if st['mode'] in (1, 2) else None
        stage_out = {
            'prog': st['prog'],
            'mode': st['mode'],
            'flags': (int(st['flags']) & 0xFF) | ((min(int(st['prog'].num_regs), 96) & 0xFF) << 8),
            'out_regs': (
                st['out_base'], st['out_norm'], st['out_rough'], st['out_metal'],
                st['out_mix_emit'], r_bus0, r_bus1, bus_slot0,
            ),
            'bus_inputs': tuple(bus_inputs),
            'param_vals': tuple(tuple(round(float(x), 6) for x in pv) for pv in param_vals),
            'probes': tuple(probes),
            'overlay_color': tuple(round(float(x), 6) for x in st['overlay_color']),
            'overlay_pbr': tuple(round(float(x), 6) for x in st['overlay_pbr']),
            '_patch_entries': tuple(patch_entries),
            '_probe_patches': tuple(probe_patches),
            '_overlay_patch': ov_patch,
        }
        final_stages.append(stage_out)
        sig_parts.append((
            st['prog'].code_hash,
            st['mode'],
            st['flags'],
            stage_out['out_regs'],
            stage_out['bus_inputs'],
            stage_out['param_vals'],
            tuple((pr['type'], pr['flags'], pr['samples'], pr['target_param_slot'],
                   pr['param0'], pr['param1'], pr['white'], pr['black']) for pr in probes),
            stage_out['overlay_color'],
            stage_out['overlay_pbr'],
        ))

    # Cache OpenMaya MPlugs for switch_checks so live slider drags verify switch invariance in <20us
    compiled_switches = []
    for sw_node, sw_attr, sw_kind, sw_val in switch_checks:
        sn, sa, _ = _src_plug(sw_node, sw_attr)
        sw_mp = None
        if sn and _node_type(sn) not in _ARNOLD_STATIC_EVAL_TYPES:
            sw_mp = _find_om_plug(sn, sa) if sa else None
        elif not sn:
            sw_mp = _find_om_plug(sw_node, sw_attr)
        compiled_switches.append((sw_node, sw_attr, sw_kind, sw_val, sw_mp))

    return {
        'base_shader': base_node,
        'toon_base_override': toon_base_override,
        'stages': final_stages,
        'binding_flags': int(binding_flags),
        'opacity_stage_idx': int(opacity_stage_idx),
        'signature': tuple(sig_parts),
        # Curve knots are compiled constants. Re-extract on edits instead of patching OSL inputs only.
        '_switch_checks': None if (hsv_stage or any(st['prog'].runtime_key for st in final_stages))
                          else tuple(compiled_switches),
    }


def fast_patch_osl_chain(osl_chain, eval_memo=None):
    """Sub-millisecond in-place parameter/probe/overlay refresh for an already extracted OSL chain.

    Returns True if the shader graph topology & switch states are unchanged and all live values
    were refreshed in-place (~0.2ms per SG via OpenMaya MPlug). Returns False when a switch
    toggled (e.g. BrushEnabled / HatchEnabled / ShadowEnabled / HighlightEnabled / Inspect)
    so the caller falls back to full `extract_osl_chain()`.
    """
    global _EVAL_STATIC_MEMO
    if not osl_chain or cmds is None:
        return False
    prev_memo = _EVAL_STATIC_MEMO
    _EVAL_STATIC_MEMO = eval_memo if eval_memo is not None else {}
    try:
        return _fast_patch_osl_chain_impl(osl_chain)
    finally:
        _EVAL_STATIC_MEMO = prev_memo


def _fast_patch_osl_chain_impl(osl_chain):
    switches = osl_chain.get('_switch_checks')
    if switches is None:
        return False
    for sw_node, sw_attr, sw_kind, sw_val, sw_mp in switches:
        try:
            if sw_mp is not None:
                cur_v = float(sw_mp.asFloat())
            else:
                ok, cur_v = eval_static_scalar(sw_node, sw_attr, float(sw_val))
                if not ok:
                    return False
        except Exception:
            return False
        if sw_kind == 'zero' and cur_v > 0.001:
            return False
        if sw_kind == 'one' and cur_v < 0.999:
            return False
        if sw_kind == 'int' and int(round(cur_v)) != int(sw_val):
            return False
        if sw_kind == 'le_half' and cur_v > 0.5:
            return False
        if sw_kind == 'gt_half' and cur_v <= 0.5:
            return False
        if sw_kind == 'ge_half' and cur_v < 0.5:
            return False
        if sw_kind == 'lt_half' and cur_v >= 0.5:
            return False
        if sw_kind == 'le_one' and int(round(cur_v)) > 1:
            return False
        if sw_kind == 'gt_one' and int(round(cur_v)) <= 1:
            return False
        if sw_kind == 'gt_zero' and cur_v <= 0.0:
            return False
        if sw_kind == 'le_zero' and cur_v > 0.0:
            return False

    sig_parts = [
        osl_chain.get('base_shader') or '',
        int(osl_chain.get('binding_flags', 0)),
        int(osl_chain.get('opacity_stage_idx', 0)),
    ]
    for st in osl_chain.get('stages') or ():
        prog = st['prog']
        pvals = [list(p.default_rgb) for p in prog.params]
        for slot, reader in st.get('_patch_entries', ()):
            v3 = _eval_compiled_reader(reader)
            pvals[slot] = [v3[0], v3[1], v3[2]]

        probes = [_eval_compiled_probe(cp) for cp in st.get('_probe_patches', ())]

        ov_patch = st.get('_overlay_patch')
        if ov_patch is not None and st.get('mode', 0) in (1, 2):
            ov_mode, ov_col, ov_pbr = _eval_compiled_overlay(ov_patch)
            st['mode'] = int(ov_mode)
            st['overlay_color'] = tuple(round(float(x), 6) for x in ov_col)
            st['overlay_pbr'] = tuple(round(float(x), 6) for x in ov_pbr)

        st['param_vals'] = tuple(tuple(round(float(x), 6) for x in pv) for pv in pvals)
        st['probes'] = tuple(probes)
        sig_parts.append((
            prog.code_hash,
            st['mode'],
            st['flags'] & 0xFF,
            st['out_regs'],
            st['bus_inputs'],
            st['param_vals'],
            tuple((pr['type'], pr['flags'], pr['samples'], pr['target_param_slot'],
                   pr['param0'], pr['param1'], pr['white'], pr['black']) for pr in probes),
            st['overlay_color'],
            st['overlay_pbr'],
        ))

    osl_chain['signature'] = tuple(sig_parts)
    return True


def evaluate_pbr_channels(chain, cache):
    """Evaluate representative PBR values in graph order for secondary rays.

    Respect the four-slot bus and channel ownership, including post-processing.
    UV-only Arnold programs already provide the mean of each sampled output.
    """
    result = {}
    bus = {}
    for st in chain['stages']:
        if st['mode'] == 3:
            continue
        base, _, rough, metal, emit, reg0, reg1, bus0 = st['out_regs']
        if st['mode'] != 0 and reg0 == 255:
            continue
        prog = st['prog']
        vals = list(st['param_vals'])
        for pr in st['probes']:
            slot = pr['target_param_slot']
            if 0 <= slot < len(vals):
                if pr['type'] == 0:
                    vals[slot] = tuple(pr.get('white', (1., 1., 1.))[:3])
                elif pr['type'] in (2, 3):
                    vals[slot] = tuple(pr.get('mean_rgb', (.5, .5, .5))[:3])
                else:
                    vals[slot] = (0., 0., 0.)
        for slot, source in st['bus_inputs']:
            if source in bus and 0 <= slot < len(vals):
                vals[slot] = bus[source]
        key = (prog.code_hash, prog.runtime_key, tuple(vals))
        registers = cache.get(key)
        if registers is None:
            evaluated = prog.runtime_means or osl_vm.eval_program_cpu(
                prog, {p.name: vals[p.slot] for p in prog.params if p.slot < len(vals)})
            registers = {reg: evaluated[name] for name, (reg, _) in prog.output_regs.items()
                         if name in evaluated}
            if len(cache) >= 256:
                cache.clear()
            cache[key] = registers
        for idx, reg in enumerate((reg0, reg1)):
            if reg in registers:
                bus[(bus0 + idx) % 4] = registers[reg]
        if st['mode'] != 0:
            continue
        for name, reg in (('base_color', base), ('emission_color', emit)):
            if reg in registers:
                result[name] = tuple(max(0., float(c)) for c in registers[reg][:3])
        for name, reg, lo in (('spec_roughness', rough, .02), ('pbr_metalness', metal, 0.)):
            if reg in registers:
                result[name] = max(lo, min(1., float(registers[reg][0])))
    return result


def pack_osl_scene_buffers(bindings_list, jit_id_map=None):
    """Pack a list of extracted OSL chains into contiguous binary buffers for `rp_toon_set_osl_data`.

    Deduplicates bytecode (`instrs`) and constant pools (`consts`) by `prog.code_hash`,
    so 100 shader instances sharing 4 OSL programs only upload those 4 bytecode blocks once!

    Returns dict with:
      instr_bytes, instr_count,
      const_floats, const_count,
      param_floats, param_count,
      probe_bytes, probe_count,
      stage_bytes, stage_count,
      binding_bytes, binding_count
    """
    instr_chunks = []
    instr_count = 0
    const_floats = []
    const_count = 0
    param_floats = []
    param_count = 0
    probe_chunks = []
    probe_count = 0
    stage_chunks = []
    stage_count = 0
    binding_chunks = []
    binding_count = 0

    prog_offsets = {}  # code_hash -> (instr_start, instr_count, const_start)

    for chain in bindings_list:
        stages = chain.get('stages') or ()
        b_stage_start = stage_count
        b_stage_count = 0

        for st in stages:
            prog = st['prog']
            po = prog_offsets.get(prog.code_hash)
            if po is None:
                i_start = instr_count
                i_cnt = len(prog.instrs)
                for ins in prog.instrs:
                    instr_chunks.append(_FMT_INSTR.pack(
                        int(ins[0]) & 0xFFFFFFFF,
                        int(ins[1]) & 0xFFFFFFFF,
                        int(ins[2]) & 0xFFFFFFFF,
                        int(ins[3]) & 0xFFFFFFFF,
                    ))
                instr_count += i_cnt

                c_start = const_count
                for cv in prog.consts:
                    const_floats.extend((float(cv[0]), float(cv[1]), float(cv[2]), float(cv[3]) if len(cv) > 3 else 0.0))
                const_count += len(prog.consts)
                po = (i_start, i_cnt, c_start)
                prog_offsets[prog.code_hash] = po

            i_start, i_cnt, c_start = po

            # Per-stage instance params (pad to at least 64 float4s if fewer, or exact count if >64;
            # C++ also pads +64 at tail so stageParams[0..63] load is always 100% in-bounds)
            p_start = param_count
            pvals = st['param_vals']
            n_p = max(len(pvals), 64)
            for pi in range(n_p):
                if pi < len(pvals):
                    pv = pvals[pi]
                    param_floats.extend((float(pv[0]), float(pv[1]), float(pv[2]), 0.0))
                else:
                    param_floats.extend((0.0, 0.0, 0.0, 0.0))
            param_count += n_p

            # Probes
            pr_start = probe_count
            pr_list = st['probes']
            for pr in pr_list:
                probe_chunks.append(_FMT_PROBE.pack(
                    int(pr['type']) & 0xFFFFFFFF,
                    int(pr['flags']) & 0xFFFFFFFF,
                    int(pr['samples']) & 0xFFFFFFFF,
                    int(pr['target_param_slot']) & 0xFFFFFFFF,
                    float(pr['param0'][0]), float(pr['param0'][1]), float(pr['param0'][2]), float(pr['param0'][3]),
                    float(pr['param1'][0]), float(pr['param1'][1]), float(pr['param1'][2]), float(pr['param1'][3]),
                    float(pr['white'][0]), float(pr['white'][1]), float(pr['white'][2]), float(pr['white'][3]),
                    float(pr['black'][0]), float(pr['black'][1]), float(pr['black'][2]), float(pr['black'][3]),
                ))
            probe_count += len(pr_list)

            r_base, r_norm, r_rough, r_metal, r_mix_em, r_bus0, r_bus1, bus_slot0 = st['out_regs']
            out_regs0 = (r_base & 0xFF) | ((r_norm & 0xFF) << 8) | ((r_rough & 0xFF) << 16) | ((r_metal & 0xFF) << 24)
            out_regs1 = (r_mix_em & 0xFF) | ((r_bus0 & 0xFF) << 8) | ((r_bus1 & 0xFF) << 16) | ((bus_slot0 & 7) << 24)

            bi_entries = [0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF]
            for bi_i, (dst_slot, src_bus) in enumerate(st['bus_inputs'][:4]):
                bi_entries[bi_i] = ((int(dst_slot) & 63) << 8) | (int(src_bus) & 7)
            bus_in_0 = (bi_entries[0] & 0xFFFF) | ((bi_entries[1] & 0xFFFF) << 16)
            bus_in_1 = (bi_entries[2] & 0xFFFF) | ((bi_entries[3] & 0xFFFF) << 16)

            oc = st['overlay_color']
            op = st['overlay_pbr']
            jit_id = int((jit_id_map or {}).get(prog.code_hash, 0)) & 0xFFFF
            stage_flags = (int(st['flags']) & 0xFFFF) | (jit_id << 16)
            stage_chunks.append(_FMT_STAGE.pack(
                i_start, i_cnt, c_start, p_start,
                pr_start, len(pr_list), int(st['mode']), stage_flags,
                out_regs0, out_regs1, bus_in_0, bus_in_1,
                float(oc[0]), float(oc[1]), float(oc[2]), float(oc[3]),
                float(op[0]), float(op[1]), float(op[2]), float(op[3]),
            ))
            stage_count += 1
            b_stage_count += 1

        b_flags = int(chain.get('binding_flags', 0)) & 0xFFFFFFFF
        b_op_idx = int(chain.get('opacity_stage_idx', 0)) & 0xFFFFFFFF
        binding_chunks.append(_FMT_BINDING.pack(b_stage_start, b_stage_count, b_flags, b_op_idx))
        binding_count += 1

    return {
        'instr_bytes': b''.join(instr_chunks),
        'instr_count': instr_count,
        'const_floats': const_floats,
        'const_count': const_count,
        'param_floats': param_floats,
        'param_count': param_count,
        'probe_bytes': b''.join(probe_chunks),
        'probe_count': probe_count,
        'stage_bytes': b''.join(stage_chunks),
        'stage_count': stage_count,
        'binding_bytes': b''.join(binding_chunks),
        'binding_count': binding_count,
    }
