"""Real-time Proxy Asset Extractor (aiStandIn .ass/.abc/.usd, gpuCache .abc, mayaUsdProxyShape)
for ReaPencil Preview Hardware DXR 1.1 Path Tracer.

Uses an isolated Arnold AiUniverse() (zero interference with MtoA active sessions) to extract
geometry, UVs, normals, nested ginstances, and internal Arnold materials/textures into compact
NumPy buffers cached per file, which C++ builds into 1 shared DXR 1.1 BLAS per unique asset
and instantiates across N hardware TLAS instances (including MASH Instancer!).
"""
from __future__ import annotations

import ctypes as c
import math
import os
import re
from pathlib import Path

import numpy as np
from maya import cmds
from maya.api import OpenMaya as om

# In-memory cache: (abs_path, mtime_ns, frame_key, geom_path) -> dict of numpy arrays & materials
_PROXY_ASSET_CACHE = {}
_ARNOLD_PLUGINS_LOADED = False


class RtxMaterialC(c.Structure):
    """Exact 256-byte binary match for reatoon_rtx::RtxMaterial in native/rtx_engine.h."""
    _fields_ = [
        ("baseColor", c.c_float * 3),
        ("baseWeight", c.c_float),
        ("specColor", c.c_float * 3),
        ("specWeight", c.c_float),
        ("specRoughness", c.c_float),
        ("specIOR", c.c_float),
        ("metalness", c.c_float),
        ("diffRoughness", c.c_float),
        ("coatColor", c.c_float * 3),
        ("coatWeight", c.c_float),
        ("coatRoughness", c.c_float),
        ("coatIOR", c.c_float),
        ("sssWeight", c.c_float),
        ("transmission", c.c_float),
        ("sssColor", c.c_float * 3),
        ("opacity", c.c_float),
        ("emissionColor", c.c_float * 3),
        ("emissionWeight", c.c_float),
        ("baseTexIdx", c.c_int32),
        ("pbrTexIdx", c.c_int32),
        ("opacityTexIdx", c.c_int32),
        ("normalTexIdx", c.c_int32),
        ("emissionTexIdx", c.c_int32),
        ("flags", c.c_uint32),
        ("normalStrength", c.c_float),
        ("detailTexIdx", c.c_int32),
        ("detailBlendMode", c.c_uint32),
        ("detailAlpha", c.c_float),
        ("transExtraRough", c.c_float),
        ("transDepth", c.c_float),
        ("transColor", c.c_float * 3),
        ("transScatterAniso", c.c_float),
        ("transScatter", c.c_float * 3),
        ("sssScale", c.c_float),
        ("sssRadius", c.c_float * 3),
        ("sssAniso", c.c_float),
        ("sssTexIdx", c.c_int32),
        ("transTexIdx", c.c_int32),
        ("sssType", c.c_uint32),
        ("coatTexIdx", c.c_int32),
        ("projLayerStart", c.c_uint32),
        ("projLayerCount", c.c_uint32),
        ("transProjLayer", c.c_int32),
        ("thinFilmThickness", c.c_float),
        ("thinFilmIOR", c.c_float),
        ("transDispersion", c.c_float),
        ("pad2", c.c_float),
        ("pad3", c.c_float),
    ]


assert c.sizeof(RtxMaterialC) == 256, f"RtxMaterialC size mismatch: {c.sizeof(RtxMaterialC)}"


def clear_cache():
    _PROXY_ASSET_CACHE.clear()


def _make_default_mat(arnold_owned=True):
    m = RtxMaterialC()
    m.baseColor[0] = m.baseColor[1] = m.baseColor[2] = 0.65
    m.baseWeight = 0.85
    m.specColor[0] = m.specColor[1] = m.specColor[2] = 1.0
    m.specWeight = 0.5
    m.specRoughness = 0.35
    m.specIOR = 1.5
    m.metalness = 0.0
    m.diffRoughness = 0.0
    m.coatColor[0] = m.coatColor[1] = m.coatColor[2] = 1.0
    m.coatWeight = 0.0
    m.coatRoughness = 0.1
    m.coatIOR = 1.5
    m.sssWeight = 0.0
    m.transmission = 0.0
    m.sssColor[0] = m.sssColor[1] = m.sssColor[2] = 1.0
    m.opacity = 1.0
    m.emissionColor[0] = m.emissionColor[1] = m.emissionColor[2] = 0.0
    m.emissionWeight = 0.0
    m.baseTexIdx = -1
    m.pbrTexIdx = -1
    m.opacityTexIdx = -1
    m.normalTexIdx = -1
    m.emissionTexIdx = -1
    m.flags = 2 if arnold_owned else 0  # bit1 = arnoldOwned
    m.normalStrength = 1.0
    m.detailTexIdx = -1
    m.detailBlendMode = 1
    m.detailAlpha = 1.0
    m.transExtraRough = 0.0
    m.transDepth = 0.0
    m.transColor[0] = m.transColor[1] = m.transColor[2] = 1.0
    m.transScatterAniso = 0.0
    m.transScatter[0] = m.transScatter[1] = m.transScatter[2] = 0.0
    m.sssScale = 1.0
    m.sssRadius[0] = m.sssRadius[1] = m.sssRadius[2] = 1.0
    m.sssAniso = 0.0
    m.sssTexIdx = -1
    m.transTexIdx = -1
    m.sssType = 1
    m.coatTexIdx = -1
    m.projLayerStart = 0
    m.projLayerCount = 0
    m.transProjLayer = -1
    m.thinFilmThickness = 0.0
    m.thinFilmIOR = 1.5
    m.transDispersion = 0.0
    m.pad2 = 0.0
    m.pad3 = 0.0
    return m


def _resolve_proxy_path(raw_path, frame_num=None, use_frame_ext=False):
    if not raw_path:
        return ""
    p = str(raw_path).strip().strip('"').strip("'")
    if not p:
        return ""
    p = os.path.expandvars(p)

    # Expand Arnold / Maya frame tokens when sequence is active or tokens are present
    if frame_num is not None:
        f_int = int(round(float(frame_num)))
        if "<frame>" in p.lower():
            p = re.sub(r"<frame>", f"{f_int:04d}", p, flags=re.IGNORECASE)
        if "#" in p:
            p = re.sub(r"(#+)", lambda m: f"{f_int:0{len(m.group(1))}d}", p)
        elif use_frame_ext:
            # Replace trailing frame digits before extension: e.g. hero.0001.ass -> hero.0025.ass
            m = re.match(r"^(.*?)(\d+)(\.[a-zA-Z0-9]+(?:\.gz)?)$", p)
            if m:
                prefix, digits, ext = m.groups()
                p = f"{prefix}{f_int:0{len(digits)}d}{ext}"

    if os.path.exists(p):
        return os.path.abspath(p)
    try:
        expanded = cmds.workspace(expandName=p)
        if expanded and os.path.exists(expanded):
            return os.path.abspath(expanded)
    except Exception:
        pass
    try:
        rd = cmds.workspace(q=True, rootDirectory=True)
        cand = os.path.join(rd, p)
        if os.path.exists(cand):
            return os.path.abspath(cand)
    except Exception:
        pass
    return p


def _ensure_arnold():
    global _ARNOLD_PLUGINS_LOADED
    try:
        import arnold
        return arnold
    except Exception:
        pass
    try:
        if not cmds.pluginInfo("mtoa", q=True, loaded=True):
            cmds.loadPlugin("mtoa", quiet=True)
        import arnold
        return arnold
    except Exception:
        return None


def _load_texture_array_for_proxy(tex_path, color_space="srgb", base_dir="", max_res=512):
    """Load an external texture referenced inside a proxy .ass/.usd as float32 RGBA (H, W, 4) linear array."""
    from . import toon_viewport as tv

    if not tex_path:
        return None, ""
    p = str(tex_path).strip()
    if "<udim>" in p.lower():
        p = re.sub(r"<udim>", "1001", p, flags=re.IGNORECASE)
    if not os.path.exists(p):
        if base_dir:
            cand = os.path.join(base_dir, p)
            if os.path.exists(cand):
                p = cand
            else:
                cand2 = os.path.join(base_dir, os.path.basename(p))
                if os.path.exists(cand2):
                    p = cand2
    if not os.path.exists(p):
        try:
            exp = cmds.workspace(expandName=p)
            if exp and os.path.exists(exp):
                p = exp
        except Exception:
            pass
    if not os.path.exists(p):
        return None, ""

    abs_p = os.path.abspath(p)
    cs = (color_space or "srgb").lower()
    acescg = tv._is_acescg_workspace()
    try:
        mtime = os.path.getmtime(abs_p)
    except OSError:
        mtime = 0.0
    raw_key = ("proxy_raw", abs_p, cs, acescg, mtime, max_res)
    cached_arr = tv._file_raw_cache.get(raw_key)
    if cached_arr is not None:
        return cached_arr, abs_p

    arr = tv._decode_image_worker(abs_p, cs, acescg)
    if arr is None:
        try:
            img = om.MImage()
            img.readFromFile(abs_p)
            w, h = img.getSize()
            if w > 0 and h > 0:
                if max(w, h) > max_res:
                    scale = float(max_res) / float(max(w, h))
                    nw = max(1, int(round(w * scale)))
                    nh = max(1, int(round(h * scale)))
                    img.resize(nw, nh, False)
                    w, h = nw, nh
                if img.isRGBA():
                    raw = img.pixels()
                    buf = np.frombuffer((c.c_ubyte * (w * h * 4)).from_address(int(raw)), dtype=np.uint8)
                    u8 = buf.reshape((h, w, 4))
                    arr = tv._decode_u8_rgba_to_linear(u8, cs, acescg)
        except Exception:
            arr = None
    if arr is None:
        return None, ""
    if arr.shape[0] > max_res or arr.shape[1] > max_res:
        # Downsample cleanly to max_res
        h, w = arr.shape[:2]
        scale = float(max_res) / float(max(h, w))
        nh = max(1, int(round(h * scale)))
        nw = max(1, int(round(w * scale)))
        ys = np.clip(np.round(np.linspace(0, h - 1, nh)).astype(np.int32), 0, h - 1)
        xs = np.clip(np.round(np.linspace(0, w - 1, nw)).astype(np.int32), 0, w - 1)
        arr = np.ascontiguousarray(arr[ys[:, None], xs[None, :]], dtype=np.float32)
    tv._file_raw_cache[raw_key] = arr
    return arr, abs_p


def _load_texture_file_for_proxy(tex_path, color_space="srgb", base_dir=""):
    """Load an external texture referenced inside a proxy .ass/.usd into toon_viewport's texture cache."""
    from . import toon_viewport as tv

    arr, abs_p = _load_texture_array_for_proxy(tex_path, color_space=color_space, base_dir=base_dir, max_res=1024)
    if arr is None:
        return -1
    cs = (color_space or "srgb").lower()
    acescg = tv._is_acescg_workspace()
    try:
        mtime = os.path.getmtime(abs_p)
    except OSError:
        mtime = 0.0
    cache_key = ("proxy_tex", abs_p, cs, acescg, mtime)
    if cache_key in tv._tex_cache:
        return tv._tex_cache[cache_key][0]
    return tv._upload_texture_array(arr, cache_key)


def _resample_2d_uv(arr, repeat_u=1.0, repeat_v=1.0, off_u=0.0, off_v=0.0, rot_deg=0.0, out_res=256):
    """Vectorized UV-transformed 2D resample matching Arnold uv_transform (repeat/offset/rotate)."""
    h, w = arr.shape[:2]
    oh = min(out_res, max(h, 64))
    ow = min(out_res, max(w, 64))
    u = np.linspace(0.0, 1.0, ow, endpoint=False, dtype=np.float32) + (0.5 / ow)
    v = np.linspace(0.0, 1.0, oh, endpoint=False, dtype=np.float32) + (0.5 / oh)
    uu, vv = np.meshgrid(u, v)
    if abs(rot_deg) > 1e-4:
        rad = math.radians(rot_deg)
        ca, sa = math.cos(rad), math.sin(rad)
        du, dv = uu - 0.5, vv - 0.5
        uu = du * ca - dv * sa + 0.5
        vv = du * sa + dv * ca + 0.5
    uu = np.mod(uu * float(repeat_u) + float(off_u), 1.0)
    vv = np.mod(vv * float(repeat_v) + float(off_v), 1.0)
    xs = np.clip((uu * (w - 1)).astype(np.int32), 0, w - 1)
    ys = np.clip((vv * (h - 1)).astype(np.int32), 0, h - 1)
    return np.ascontiguousarray(arr[ys, xs], dtype=np.float32)


def _match_2d(tex, ref_shape):
    if tex is None:
        return None
    if tex.shape[:2] == ref_shape:
        return tex
    h, w = tex.shape[:2]
    th, tw = ref_shape
    ys = np.clip(np.round(np.linspace(0, h - 1, th)).astype(np.int32), 0, h - 1)
    xs = np.clip(np.round(np.linspace(0, w - 1, tw)).astype(np.int32), 0, w - 1)
    return np.ascontiguousarray(tex[ys[:, None], xs[None, :]], dtype=np.float32)


def _to_grid(val, tex, shape):
    if tex is not None:
        return _match_2d(tex, shape)
    out = np.empty((shape[0], shape[1], 4), dtype=np.float32)
    out[..., 0] = val[0]
    out[..., 1] = val[1]
    out[..., 2] = val[2]
    out[..., 3] = val[3]
    return out


def _eval_arnold_node(arnold, node, base_dir, eval_cache, depth=0, bake_res=256):
    """Evaluate an Arnold shader graph node inside a proxy .ass into (rgba_tuple, tex_2d_or_None)."""
    if not node or depth > 12:
        return (0.0, 0.0, 0.0, 1.0), None
    nid = int(c.cast(node, c.c_void_p).value or 0)
    if nid in eval_cache:
        return eval_cache[nid]

    entry = arnold.AiNodeGetNodeEntry(node)
    ename = arnold.AiNodeEntryGetName(entry) if entry else ""

    def _has(p):
        return bool(entry and arnold.AiNodeEntryLookUpParameter(entry, p))

    def _eval_param_rgba(pname, default=(0.0, 0.0, 0.0, 1.0)):
        if not _has(pname):
            return default, None
        lk = arnold.AiNodeGetLink(node, pname)
        if lk:
            return _eval_arnold_node(arnold, lk, base_dir, eval_cache, depth + 1, bake_res)
        p = arnold.AiNodeEntryLookUpParameter(entry, pname)
        pt = arnold.AiParamGetType(p)
        if pt == arnold.AI_TYPE_RGBA:
            v = arnold.AiNodeGetRGBA(node, pname)
            return (float(v.r), float(v.g), float(v.b), float(v.a)), None
        if pt == arnold.AI_TYPE_RGB:
            v = arnold.AiNodeGetRGB(node, pname)
            return (float(v.r), float(v.g), float(v.b), 1.0), None
        if pt == arnold.AI_TYPE_FLOAT:
            f = float(arnold.AiNodeGetFlt(node, pname))
            return (f, f, f, f), None
        return default, None

    def _eval_param_float(pname, default=0.0):
        if not _has(pname):
            return float(default), None
        lk = arnold.AiNodeGetLink(node, pname)
        if lk:
            cv, tx = _eval_arnold_node(arnold, lk, base_dir, eval_cache, depth + 1, bake_res)
            return float(cv[0]), tx
        return float(arnold.AiNodeGetFlt(node, pname)), None

    res = ((0.0, 0.0, 0.0, 1.0), None)

    if ename in ("image", "MayaFile"):
        fname = arnold.AiNodeGetStr(node, "filename") or ""
        cs = arnold.AiNodeGetStr(node, "color_space") if _has("color_space") else ""
        arr, _ = _load_texture_array_for_proxy(fname, cs or "srgb", base_dir, max_res=bake_res)
        if arr is not None:
            mul_c, _ = _eval_param_rgba("multiply", (1.0, 1.0, 1.0, 1.0))
            off_c, _ = _eval_param_rgba("offset", (0.0, 0.0, 0.0, 0.0))
            if any(abs(mul_c[i] - 1.0) > 1e-4 for i in range(3)) or any(abs(off_c[i]) > 1e-4 for i in range(3)):
                arr = arr.copy()
                arr[..., 0] = arr[..., 0] * mul_c[0] + off_c[0]
                arr[..., 1] = arr[..., 1] * mul_c[1] + off_c[1]
                arr[..., 2] = arr[..., 2] * mul_c[2] + off_c[2]
            mean = arr.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), arr)
        else:
            mc, _ = _eval_param_rgba("missing_texture_color", (0.5, 0.5, 0.5, 1.0))
            res = (mc, None)

    elif ename == "uv_transform":
        cv, tx = _eval_param_rgba("passthrough", (0.0, 0.0, 0.0, 1.0))
        if tx is not None:
            ru, rv = 1.0, 1.0
            ou, ov = 0.0, 0.0
            rot = 0.0
            if _has("repeat"):
                v2 = arnold.AiNodeGetVec2(node, "repeat")
                ru, rv = float(v2.x), float(v2.y)
            if _has("offset"):
                v2 = arnold.AiNodeGetVec2(node, "offset")
                ou, ov = float(v2.x), float(v2.y)
            if _has("rotate_frame"):
                rot = float(arnold.AiNodeGetFlt(node, "rotate_frame"))
            if abs(ru - 1.0) > 1e-4 or abs(rv - 1.0) > 1e-4 or abs(ou) > 1e-4 or abs(ov) > 1e-4 or abs(rot) > 1e-4:
                tx = _resample_2d_uv(tx, ru, rv, ou, ov, rot, out_res=bake_res)
                mean = tx.mean(axis=(0, 1))
                cv = (float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3]))
        res = (cv, tx)

    elif ename == "rgb_to_float":
        cv, tx = _eval_param_rgba("input", (0.0, 0.0, 0.0, 1.0))
        mode = str(arnold.AiNodeGetStr(node, "mode") or "luminance").lower() if _has("mode") else "luminance"
        def _conv(r, g, b):
            if mode == "min":
                return np.minimum(np.minimum(r, g), b)
            if mode == "max":
                return np.maximum(np.maximum(r, g), b)
            if mode == "average":
                return (r + g + b) / 3.0
            if mode == "sum":
                return r + g + b
            return 0.2126 * r + 0.7152 * g + 0.0722 * b
        if tx is not None:
            v = _conv(tx[..., 0], tx[..., 1], tx[..., 2]).astype(np.float32)
            out = np.stack([v, v, v, v], axis=-1)
            m = float(v.mean())
            res = ((m, m, m, m), out)
        else:
            f = float(_conv(cv[0], cv[1], cv[2]))
            res = ((f, f, f, f), None)

    elif ename == "state_float":
        var = str(arnold.AiNodeGetStr(node, "variable") or "").lower() if _has("variable") else ""
        if var in ("u", "v"):
            g = np.linspace(0.0, 1.0, bake_res, endpoint=False, dtype=np.float32) + (0.5 / bake_res)
            grid = np.broadcast_to(g[None, :], (bake_res, bake_res)) if var == "u" else np.broadcast_to(g[:, None], (bake_res, bake_res))
            out = np.stack([grid, grid, grid, grid], axis=-1).astype(np.float32)
            res = ((0.5, 0.5, 0.5, 0.5), out)
        else:
            res = ((0.5, 0.5, 0.5, 0.5), None)

    elif ename == "compare":
        a_v, a_t = _eval_param_float("input1", 0.0)
        b_v, b_t = _eval_param_float("input2", 0.0)
        op = str(arnold.AiNodeGetStr(node, "test") or "==").strip() if _has("test") else "=="
        if a_t is not None or b_t is not None:
            sh = a_t.shape[:2] if a_t is not None else b_t.shape[:2]
            aa = _match_2d(a_t, sh)[..., 0] if a_t is not None else np.full(sh, a_v, dtype=np.float32)
            bb = _match_2d(b_t, sh)[..., 0] if b_t is not None else np.full(sh, b_v, dtype=np.float32)
            if op == "<": mask = aa < bb
            elif op == "<=": mask = aa <= bb
            elif op == ">": mask = aa > bb
            elif op == ">=": mask = aa >= bb
            elif op == "!=": mask = np.abs(aa - bb) > 1e-5
            else: mask = np.abs(aa - bb) <= 1e-5
            v = mask.astype(np.float32)
            out = np.stack([v, v, v, v], axis=-1)
            m = float(v.mean())
            res = ((m, m, m, m), out)
        else:
            if op == "<": ok = a_v < b_v
            elif op == "<=": ok = a_v <= b_v
            elif op == ">": ok = a_v > b_v
            elif op == ">=": ok = a_v >= b_v
            elif op == "!=": ok = abs(a_v - b_v) > 1e-5
            else: ok = abs(a_v - b_v) <= 1e-5
            f = 1.0 if ok else 0.0
            res = ((f, f, f, f), None)

    elif ename == "switch_rgba":
        idx_v, idx_t = _eval_param_float("index", 0.0)
        c0_v, c0_t = _eval_param_rgba("input0", (0.0, 0.0, 0.0, 1.0))
        c1_v, c1_t = _eval_param_rgba("input1", (1.0, 1.0, 1.0, 1.0))
        if idx_t is not None or c0_t is not None or c1_t is not None:
            ref = idx_t if idx_t is not None else (c0_t if c0_t is not None else c1_t)
            sh = ref.shape[:2]
            sel = (_match_2d(idx_t, sh)[..., 0] if idx_t is not None else np.full(sh, idx_v, dtype=np.float32)) >= 0.5
            g0 = _to_grid(c0_v, c0_t, sh)
            g1 = _to_grid(c1_v, c1_t, sh)
            out = np.where(sel[..., None], g1, g0)
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            res = (c1_v if idx_v >= 0.5 else c0_v, None)

    elif ename in ("multiply", "add", "subtract"):
        a_v, a_t = _eval_param_rgba("input1", (1.0, 1.0, 1.0, 1.0))
        b_v, b_t = _eval_param_rgba("input2", (1.0, 1.0, 1.0, 1.0))
        if a_t is not None or b_t is not None:
            sh = a_t.shape[:2] if a_t is not None else b_t.shape[:2]
            ga = _to_grid(a_v, a_t, sh)
            gb = _to_grid(b_v, b_t, sh)
            if ename == "multiply": out = ga * gb
            elif ename == "add": out = ga + gb
            else: out = np.maximum(ga - gb, 0.0)
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            if ename == "multiply":
                res = (tuple(a_v[i] * b_v[i] for i in range(4)), None)
            elif ename == "add":
                res = (tuple(a_v[i] + b_v[i] for i in range(4)), None)
            else:
                res = (tuple(max(a_v[i] - b_v[i], 0.0) for i in range(4)), None)

    elif ename == "color_correct":
        cv, tx = _eval_param_rgba("input", (0.5, 0.5, 0.5, 1.0))
        mul_c, _ = _eval_param_rgba("multiply", (1.0, 1.0, 1.0, 1.0))
        add_c, _ = _eval_param_rgba("add", (0.0, 0.0, 0.0, 0.0))
        gamma = float(arnold.AiNodeGetFlt(node, "gamma")) if _has("gamma") else 1.0
        exp = float(arnold.AiNodeGetFlt(node, "exposure")) if _has("exposure") else 0.0
        sat = float(arnold.AiNodeGetFlt(node, "saturation")) if _has("saturation") else 1.0
        gain = 2.0 ** exp
        def _cc(rgb):
            x = np.maximum(rgb, 0.0)
            if abs(gamma - 1.0) > 1e-4 and gamma > 1e-4:
                x = np.power(x, 1.0 / gamma)
            if abs(sat - 1.0) > 1e-4:
                lum = 0.2126 * x[..., 0:1] + 0.7152 * x[..., 1:2] + 0.0722 * x[..., 2:3]
                x = lum + (x - lum) * sat
            x = x * (np.array(mul_c[:3], dtype=np.float32) * gain) + np.array(add_c[:3], dtype=np.float32)
            return np.maximum(x, 0.0)
        if tx is not None:
            out = tx.copy()
            out[..., :3] = _cc(out[..., :3])
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            rgb = _cc(np.array(cv[:3], dtype=np.float32))
            res = ((float(rgb[0]), float(rgb[1]), float(rgb[2]), cv[3]), None)

    elif ename in ("ramp_rgb", "ramp_float"):
        iv, itx = _eval_param_float("input", 0.5)
        pos_arr = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(node, "position"), np.float32, 1) if _has("position") else None
        if ename == "ramp_rgb":
            val_arr = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(node, "color"), np.float32, 3) if _has("color") else None
        else:
            va = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(node, "value"), np.float32, 1) if _has("value") else None
            val_arr = np.stack([va, va, va], axis=-1) if va is not None else None
        if pos_arr is not None and val_arr is not None and len(pos_arr) > 0 and len(pos_arr) == len(val_arr):
            order = np.argsort(pos_arr)
            ps = pos_arr[order]
            vs = val_arr[order]
            if itx is not None:
                t = np.clip(itx[..., 0], 0.0, 1.0)
                r = np.interp(t, ps, vs[:, 0]).astype(np.float32)
                g = np.interp(t, ps, vs[:, 1]).astype(np.float32)
                b = np.interp(t, ps, vs[:, 2]).astype(np.float32)
                out = np.stack([r, g, b, np.ones_like(r)], axis=-1)
                mean = out.mean(axis=(0, 1))
                res = ((float(mean[0]), float(mean[1]), float(mean[2]), 1.0), out)
            else:
                t = max(0.0, min(1.0, iv))
                r = float(np.interp(t, ps, vs[:, 0]))
                g = float(np.interp(t, ps, vs[:, 1]))
                b = float(np.interp(t, ps, vs[:, 2]))
                res = ((r, g, b, 1.0), None)
        else:
            res = ((iv, iv, iv, 1.0), itx)

    elif ename == "layer_rgba":
        layers = []
        any_tex_shape = None
        for k in range(1, 9):
            en_p = f"enable{k}"
            if _has(en_p) and not arnold.AiNodeGetBool(node, en_p):
                continue
            in_v, in_t = _eval_param_rgba(f"input{k}", (0.0, 0.0, 0.0, 1.0))
            mx_v, mx_t = _eval_param_float(f"mix{k}", 1.0)
            op = str(arnold.AiNodeGetStr(node, f"operation{k}") or "over").lower() if _has(f"operation{k}") else "over"
            if in_t is not None and any_tex_shape is None:
                any_tex_shape = in_t.shape[:2]
            if mx_t is not None and any_tex_shape is None:
                any_tex_shape = mx_t.shape[:2]
            layers.append((k, in_v, in_t, mx_v, mx_t, op))

        if layers:
            if any_tex_shape is not None:
                acc = np.zeros((any_tex_shape[0], any_tex_shape[1], 4), dtype=np.float32)
                acc[..., 3] = 1.0
                for idx_l, (k, in_v, in_t, mx_v, mx_t, op) in enumerate(layers):
                    top = _to_grid(in_v, in_t, any_tex_shape)
                    a = np.clip(_match_2d(mx_t, any_tex_shape)[..., 0:1] if mx_t is not None else float(mx_v), 0.0, 1.0)
                    if idx_l == 0:
                        acc[..., :3] = top[..., :3] * a
                        acc[..., 3:4] = a
                    else:
                        if op == "multiply":
                            blended = acc[..., :3] * top[..., :3]
                        elif op in ("plus", "add"):
                            blended = acc[..., :3] + top[..., :3]
                        elif op in ("minus", "subtract"):
                            blended = np.maximum(acc[..., :3] - top[..., :3], 0.0)
                        elif op == "screen":
                            blended = 1.0 - (1.0 - acc[..., :3]) * (1.0 - top[..., :3])
                        elif op == "darken":
                            blended = np.minimum(acc[..., :3], top[..., :3])
                        elif op == "lighten":
                            blended = np.maximum(acc[..., :3], top[..., :3])
                        else:
                            # overwrite / over
                            blended = top[..., :3]
                        acc[..., :3] = acc[..., :3] * (1.0 - a) + blended * a
                        acc[..., 3:4] = np.clip(acc[..., 3:4] + a * (1.0 - acc[..., 3:4]), 0.0, 1.0)
                mean = acc.mean(axis=(0, 1))
                res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), acc)
            else:
                ar, ag, ab, aa = 0.0, 0.0, 0.0, 1.0
                for idx_l, (k, in_v, _, mx_v, _, op) in enumerate(layers):
                    a = max(0.0, min(1.0, float(mx_v)))
                    if idx_l == 0:
                        ar, ag, ab, aa = in_v[0] * a, in_v[1] * a, in_v[2] * a, a
                    else:
                        if op == "multiply":
                            br, bg, bb = ar * in_v[0], ag * in_v[1], ab * in_v[2]
                        elif op in ("plus", "add"):
                            br, bg, bb = ar + in_v[0], ag + in_v[1], ab + in_v[2]
                        elif op in ("minus", "subtract"):
                            br, bg, bb = max(ar - in_v[0], 0.0), max(ag - in_v[1], 0.0), max(ab - in_v[2], 0.0)
                        else:
                            br, bg, bb = in_v[0], in_v[1], in_v[2]
                        ar = ar * (1.0 - a) + br * a
                        ag = ag * (1.0 - a) + bg * a
                        ab = ab * (1.0 - a) + bb * a
                res = ((ar, ag, ab, aa), None)

    elif ename == "mix_rgba":
        a_v, a_t = _eval_param_rgba("input1", (0.0, 0.0, 0.0, 1.0))
        b_v, b_t = _eval_param_rgba("input2", (1.0, 1.0, 1.0, 1.0))
        m_v, m_t = _eval_param_float("mix", 0.5)
        if a_t is not None or b_t is not None or m_t is not None:
            ref = a_t if a_t is not None else (b_t if b_t is not None else m_t)
            sh = ref.shape[:2]
            ga = _to_grid(a_v, a_t, sh)
            gb = _to_grid(b_v, b_t, sh)
            gm = np.clip(_match_2d(m_t, sh)[..., 0:1] if m_t is not None else float(m_v), 0.0, 1.0)
            out = ga * (1.0 - gm) + gb * gm
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            t = max(0.0, min(1.0, m_v))
            res = (tuple(a_v[i] * (1.0 - t) + b_v[i] * t for i in range(4)), None)

    else:
        # Generic passthrough: try common input links or RGB params
        for inp in ("input", "color", "input1", "base_color", "default_color"):
            if _has(inp):
                res = _eval_param_rgba(inp, (0.5, 0.5, 0.5, 1.0))
                break

    eval_cache[nid] = res
    return res


def _arnold_find_image_file(arnold, node, param_name, depth=0):
    """Walk upstream from an Arnold shader parameter to locate a connected image/MayaFile texture."""
    if not node or depth > 6:
        return None, "srgb"
    linked = arnold.AiNodeGetLink(node, param_name)
    if not linked:
        return None, "srgb"
    entry = arnold.AiNodeGetNodeEntry(linked)
    ename = arnold.AiNodeEntryGetName(entry) if entry else ""
    if ename in ("image", "MayaFile"):
        fname = arnold.AiNodeGetStr(linked, "filename") or ""
        cs = ""
        if arnold.AiNodeEntryLookUpParameter(entry, "color_space"):
            cs = arnold.AiNodeGetStr(linked, "color_space") or ""
        return fname, (cs if cs else "srgb")
    # Pass-through color / utility nodes
    for inp in ("input", "color", "input1", "base_color", "default_color"):
        if entry and arnold.AiNodeEntryLookUpParameter(entry, inp):
            fn, cs = _arnold_find_image_file(arnold, linked, inp, depth + 1)
            if fn:
                return fn, cs
    return None, "srgb"


def _extract_arnold_material(arnold, shader_node, base_dir="", eval_cache=None, asset_sig=""):
    """Translate an Arnold AtNode shader inside a proxy .ass/.usd into RtxMaterialC."""
    from . import toon_viewport as tv

    m = _make_default_mat(arnold_owned=True)
    if not shader_node:
        return m
    if eval_cache is None:
        eval_cache = {}
    entry = arnold.AiNodeGetNodeEntry(shader_node)
    ename = arnold.AiNodeEntryGetName(entry) if entry else ""
    sh_name = arnold.AiNodeGetName(shader_node) or str(int(c.cast(shader_node, c.c_void_p).value or 0))

    # Unwrap mix_shader / layer_shader / passthrough
    if ename in ("layer_shader", "mix_shader"):
        for sub_p in ("input1", "shader1", "shader2", "input2"):
            if arnold.AiNodeEntryLookUpParameter(entry, sub_p):
                sub = arnold.AiNodeGetLink(shader_node, sub_p)
                if sub:
                    return _extract_arnold_material(arnold, sub, base_dir, eval_cache, asset_sig)

    def _upload_baked_tex(tx, param_tag):
        ck = ("proxy_baked", asset_sig, sh_name, param_tag)
        if ck in tv._tex_cache:
            return tv._tex_cache[ck][0]
        return tv._upload_texture_array(np.ascontiguousarray(tx, dtype=np.float32), ck)

    def _apply_color_param(pname, default_rgb):
        """Return (rgb_tuple, tex_id) evaluating linked Arnold shader graphs (layer_rgba/color_correct/image/uv_transform/ramp)."""
        if not _has(pname):
            return default_rgb, -1
        lk = arnold.AiNodeGetLink(shader_node, pname)
        if lk:
            cv, tx = _eval_arnold_node(arnold, lk, base_dir, eval_cache)
            if tx is not None:
                tid = _upload_baked_tex(tx, pname)
                if tid >= 0:
                    return (1.0, 1.0, 1.0), tid
            return (max(0.0, cv[0]), max(0.0, cv[1]), max(0.0, cv[2])), -1
        return _get_rgb(pname, default_rgb), -1

    def _has(p):
        return bool(entry and arnold.AiNodeEntryLookUpParameter(entry, p))

    def _get_rgb(p, default):
        if not _has(p):
            return default
        col = arnold.AiNodeGetRGB(shader_node, p)
        return (float(col.r), float(col.g), float(col.b))

    def _get_flt(p, default):
        if not _has(p):
            return default
        return float(arnold.AiNodeGetFlt(shader_node, p))

    if ename in ("standard_surface", "aiStandardSurface", "MayaStandardSurface"):
        bc = _get_rgb("base_color", (0.8, 0.8, 0.8))
        m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc
        m.baseWeight = _get_flt("base", 1.0)
        sc = _get_rgb("specular_color", (1.0, 1.0, 1.0))
        m.specColor[0], m.specColor[1], m.specColor[2] = sc
        m.specWeight = _get_flt("specular", 1.0)
        m.specRoughness = max(0.02, _get_flt("specular_roughness", 0.2))
        m.specIOR = max(1.01, _get_flt("specular_IOR", 1.5))
        m.metalness = max(0.0, min(1.0, _get_flt("metalness", 0.0)))
        m.diffRoughness = _get_flt("diffuse_roughness", 0.0)
        cc = _get_rgb("coat_color", (1.0, 1.0, 1.0))
        m.coatColor[0], m.coatColor[1], m.coatColor[2] = cc
        m.coatWeight = _get_flt("coat", 0.0)
        m.coatRoughness = max(0.01, _get_flt("coat_roughness", 0.1))
        m.coatIOR = max(1.01, _get_flt("coat_IOR", 1.5))
        m.sssWeight = _get_flt("subsurface", 0.0)
        m.transmission = _get_flt("transmission", 0.0)
        sc2 = _get_rgb("subsurface_color", (1.0, 1.0, 1.0))
        m.sssColor[0], m.sssColor[1], m.sssColor[2] = sc2
        sr = _get_rgb("subsurface_radius", (1.0, 1.0, 1.0))
        m.sssRadius[0], m.sssRadius[1], m.sssRadius[2] = sr
        m.sssScale = max(0.0, _get_flt("subsurface_scale", 1.0))
        m.sssAniso = max(-0.95, min(0.95, _get_flt("subsurface_anisotropy", 0.0)))
        tc = _get_rgb("transmission_color", (1.0, 1.0, 1.0))
        m.transColor[0], m.transColor[1], m.transColor[2] = tc
        m.transDepth = max(0.0, _get_flt("transmission_depth", 0.0))
        ts = _get_rgb("transmission_scatter", (0.0, 0.0, 0.0))
        m.transScatter[0], m.transScatter[1], m.transScatter[2] = ts
        m.transScatterAniso = max(-0.95, min(0.95, _get_flt("transmission_scatter_anisotropy", 0.0)))
        m.transExtraRough = max(0.0, min(1.0, _get_flt("transmission_extra_roughness", 0.0)))
        m.thinFilmThickness = max(0.0, _get_flt("thin_film_thickness", 0.0))
        m.thinFilmIOR = max(1.01, _get_flt("thin_film_IOR", 1.5))
        m.transDispersion = max(0.0, _get_flt("transmission_dispersion", 0.0))
        if _has("thin_walled") and arnold.AiNodeGetBool(shader_node, "thin_walled"):
            m.flags |= 64
        op = _get_rgb("opacity", (1.0, 1.0, 1.0))
        m.opacity = max(0.0, min(1.0, (op[0] + op[1] + op[2]) / 3.0))
        ec = _get_rgb("emission_color", (1.0, 1.0, 1.0))
        m.emissionColor[0], m.emissionColor[1], m.emissionColor[2] = ec
        m.emissionWeight = _get_flt("emission", 0.0)

        # Base color (supports full Arnold shader graphs: layer_rgba, color_correct, uv_transform, image, ramp_rgb, etc.)
        bc_rgb, bc_tid = _apply_color_param("base_color", (0.8, 0.8, 0.8))
        m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc_rgb
        if bc_tid >= 0:
            m.baseTexIdx = bc_tid

        # Opacity texture (alpha cutout / foliage!)
        of, _ = _arnold_find_image_file(arnold, shader_node, "opacity")
        if of:
            tid = _load_texture_file_for_proxy(of, "raw", base_dir)
            if tid >= 0:
                m.opacityTexIdx = tid
                m.opacity = 1.0
                m.flags |= 1  # alpha cutout

        # Emission color/texture
        if m.emissionWeight > 1e-4:
            ec_rgb, ec_tid = _apply_color_param("emission_color", (1.0, 1.0, 1.0))
            m.emissionColor[0], m.emissionColor[1], m.emissionColor[2] = ec_rgb
            if ec_tid >= 0:
                m.emissionTexIdx = ec_tid

        # Normal map
        if _has("normal"):
            nlink = arnold.AiNodeGetLink(shader_node, "normal")
            if nlink:
                nentry = arnold.AiNodeGetNodeEntry(nlink)
                nname = arnold.AiNodeEntryGetName(nentry) if nentry else ""
                if nname == "normal_map":
                    if arnold.AiNodeEntryLookUpParameter(nentry, "strength"):
                        m.normalStrength = float(arnold.AiNodeGetFlt(nlink, "strength"))
                    nf, _ = _arnold_find_image_file(arnold, nlink, "input")
                    if nf:
                        tid = _load_texture_file_for_proxy(nf, "raw", base_dir)
                        if tid >= 0:
                            m.normalTexIdx = tid
                            m.flags |= 4
    elif ename in ("toon", "aiToon"):
        bc = _get_rgb("base_color", (0.8, 0.8, 0.8))
        m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc
        m.baseWeight = _get_flt("base", 1.0)
        m.specWeight = _get_flt("specular", 0.3)
        m.specRoughness = max(0.05, _get_flt("specular_roughness", 0.3))
        bf, bcs = _arnold_find_image_file(arnold, shader_node, "base_color")
        if bf:
            tid = _load_texture_file_for_proxy(bf, bcs, base_dir)
            if tid >= 0:
                m.baseTexIdx = tid
                m.baseColor[0] = m.baseColor[1] = m.baseColor[2] = 1.0
    elif ename == "flat":
        bc = _get_rgb("color", (0.7, 0.7, 0.7))
        m.baseWeight = 0.0
        m.emissionWeight = 1.0
        m.emissionColor[0], m.emissionColor[1], m.emissionColor[2] = bc
        m.flags |= 8  # unlitEmission
    elif ename == "utility":
        # Arnold alembic_proc / usd_proc attaches a default 'utility' shader when no material exists -> keep neutral PBR diffuse
        bc = _get_rgb("color", (0.65, 0.65, 0.65))
        if bc[0] > 0.99 and bc[1] > 0.99 and bc[2] > 0.99:
            bc = (0.65, 0.65, 0.65)
        m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc
        m.baseWeight = 0.85
        m.specWeight = 0.35
        m.specRoughness = 0.35
    elif ename in ("lambert", "MayaLambert", "MayaBlinn", "MayaPhong"):
        bc = _get_rgb("Kd_color", _get_rgb("color", (0.7, 0.7, 0.7)))
        m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc
        m.baseWeight = _get_flt("Kd", _get_flt("diffuse", 0.8))
        m.specWeight = 0.15
        m.specRoughness = 0.45
        for cp in ("Kd_color", "color"):
            if _has(cp):
                bf, bcs = _arnold_find_image_file(arnold, shader_node, cp)
                if bf:
                    tid = _load_texture_file_for_proxy(bf, bcs, base_dir)
                    if tid >= 0:
                        m.baseTexIdx = tid
                        m.baseColor[0] = m.baseColor[1] = m.baseColor[2] = 1.0
                    break
    else:
        # Generic fallback: probe base_color / color
        for cp in ("base_color", "color", "diffuse_color"):
            if _has(cp):
                bc = _get_rgb(cp, (0.65, 0.65, 0.65))
                m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc
                bf, bcs = _arnold_find_image_file(arnold, shader_node, cp)
                if bf:
                    tid = _load_texture_file_for_proxy(bf, bcs, base_dir)
                    if tid >= 0:
                        m.baseTexIdx = tid
                        m.baseColor[0] = m.baseColor[1] = m.baseColor[2] = 1.0
                break
    return m


def _arnold_array_to_numpy(arnold, arr_ptr, dtype, elem_comps=1):
    """Zero-copy read of Arnold AtArray into a NumPy array."""
    if not arr_ptr:
        return None
    n = int(arnold.AiArrayGetNumElements(arr_ptr))
    if n <= 0:
        return None
    raw_ptr = arnold.AiArrayMap(arr_ptr)
    if not raw_ptr:
        return None
    try:
        total = n * elem_comps
        ctype = c.c_float if dtype == np.float32 else (c.c_uint32 if dtype == np.uint32 else c.c_uint8)
        buf = (ctype * total).from_address(int(raw_ptr))
        out = np.array(np.frombuffer(buf, dtype=dtype, count=total), copy=True)
        if elem_comps > 1:
            out = out.reshape((n, elem_comps))
        return out
    finally:
        arnold.AiArrayUnmap(arr_ptr)


def _arnold_node_matrix(arnold, node):
    """Return 4x4 float32 row-vector matrix (Maya/Arnold row-major convention: p' = p * M)."""
    m = arnold.AiNodeGetMatrix(node, "matrix")
    mat = np.eye(4, dtype=np.float32)
    try:
        for r in range(4):
            for col in range(4):
                mat[r, col] = float(m.data[r][col])
    except Exception:
        pass
    return mat


def _triangulate_polymesh(arnold, pm_node, world_mat, mat_list, mat_map, base_dir, eval_cache=None, asset_sig=""):
    """Fast NumPy vectorized extraction of one Arnold polymesh into (verts_10f, op_idx, op_mat, nonop_idx, nonop_mat)."""
    nsides_arr = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(pm_node, "nsides"), np.uint32, 1)
    vidxs = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(pm_node, "vidxs"), np.uint32, 1)
    vlist = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(pm_node, "vlist"), np.float32, 3)
    if nsides_arr is None or vidxs is None or vlist is None or len(nsides_arr) == 0 or len(vlist) == 0:
        return None

    # Optional normals & UVs
    nlist = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(pm_node, "nlist"), np.float32, 3)
    nidxs = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(pm_node, "nidxs"), np.uint32, 1)
    uvlist = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(pm_node, "uvlist"), np.float32, 2)
    uvidxs = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(pm_node, "uvidxs"), np.uint32, 1)

    # Resolve shaders assigned to this polymesh
    sh_arr = arnold.AiNodeGetArray(pm_node, "shader")
    shidxs = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(pm_node, "shidxs"), np.uint8, 1)
    local_mat_ids = []
    def _register_shader(sh_node):
        key = int(c.cast(sh_node, c.c_void_p).value or 0) if sh_node else 0
        if sh_node:
            ent = arnold.AiNodeGetNodeEntry(sh_node)
            ename = arnold.AiNodeEntryGetName(ent) if ent else ""
            if ename == "utility":
                # Treat Arnold's auto-attached default utility shader as non-authored so Maya shader overrides apply cleanly
                key = 0
        if key not in mat_map:
            mat_map[key] = len(mat_list)
            mat_list.append(_extract_arnold_material(arnold, sh_node if key != 0 else None, base_dir, eval_cache, asset_sig))
        return mat_map[key]

    if sh_arr and arnold.AiArrayGetNumElements(sh_arr) > 0:
        n_sh = int(arnold.AiArrayGetNumElements(sh_arr))
        for i in range(n_sh):
            local_mat_ids.append(_register_shader(arnold.AiArrayGetPtr(sh_arr, i)))
    else:
        local_mat_ids.append(_register_shader(arnold.AiNodeGetPtr(pm_node, "shader")))

    # Transform positions (row-vector convention: p' = p @ M[:3,:3] + M[3,:3])
    rot3 = world_mat[:3, :3]
    trans3 = world_mat[3, :3]
    pos_w = vlist @ rot3 + trans3

    # Inverse-transpose normal matrix
    has_norms = (nlist is not None and nidxs is not None and len(nidxs) == len(vidxs) and len(nlist) > 0)
    if has_norms:
        try:
            nmat = np.linalg.inv(rot3).T.astype(np.float32)
        except Exception:
            nmat = rot3
        norm_w = nlist @ nmat
        nlen = np.linalg.norm(norm_w, axis=1, keepdims=True)
        norm_w = np.where(nlen > 1e-8, norm_w / np.maximum(nlen, 1e-8), np.array([[0.0, 1.0, 0.0]], dtype=np.float32))

    has_uvs = (uvlist is not None and uvidxs is not None and len(uvidxs) == len(vidxs) and len(uvlist) > 0)

    # Vectorized fan triangulation of nsides -> corner index triples (c0, c1, c2) and face_of_tri
    n_faces = len(nsides_arr)
    offsets = np.empty(n_faces, dtype=np.uint32)
    offsets[0] = 0
    if n_faces > 1:
        np.cumsum(nsides_arr[:-1], out=offsets[1:])

    max_side = int(nsides_arr.max())
    if max_side < 3:
        return None

    tri_c0_parts, tri_c1_parts, tri_c2_parts, tri_face_parts = [], [], [], []
    # Fast vectorized path for triangles (3), quads (4), and higher k-gons
    mask3 = (nsides_arr == 3)
    if np.any(mask3):
        f3 = np.flatnonzero(mask3).astype(np.uint32)
        o3 = offsets[f3]
        tri_c0_parts.append(o3)
        tri_c1_parts.append(o3 + 1)
        tri_c2_parts.append(o3 + 2)
        tri_face_parts.append(f3)
    mask4 = (nsides_arr == 4)
    if np.any(mask4):
        f4 = np.flatnonzero(mask4).astype(np.uint32)
        o4 = offsets[f4]
        tri_c0_parts.extend([o4, o4])
        tri_c1_parts.extend([o4 + 1, o4 + 2])
        tri_c2_parts.extend([o4 + 2, o4 + 3])
        tri_face_parts.extend([f4, f4])
    if max_side > 4:
        ngons = np.flatnonzero(nsides_arr > 4)
        for fi in ngons:
            o = int(offsets[fi])
            s = int(nsides_arr[fi])
            ks = np.arange(1, s - 1, dtype=np.uint32)
            tri_c0_parts.append(np.full(s - 2, o, dtype=np.uint32))
            tri_c1_parts.append(o + ks)
            tri_c2_parts.append(o + ks + 1)
            tri_face_parts.append(np.full(s - 2, fi, dtype=np.uint32))

    if not tri_c0_parts:
        return None
    c0 = np.concatenate(tri_c0_parts)
    c1 = np.concatenate(tri_c1_parts)
    c2 = np.concatenate(tri_c2_parts)
    tri_faces = np.concatenate(tri_face_parts)
    n_tris = len(c0)
    if n_tris == 0:
        return None

    # Build per-corner vertex table (len(vidxs) vertices if normals/uvs are per-corner; compact & indexed!)
    n_corners = len(vidxs)
    v_clamped = np.minimum(vidxs, len(pos_w) - 1)
    verts = np.zeros((n_corners, 10), dtype=np.float32)
    verts[:, 0:3] = pos_w[v_clamped]

    if has_norms:
        n_clamped = np.minimum(nidxs, len(norm_w) - 1)
        verts[:, 3:6] = norm_w[n_clamped]
    else:
        # Compute flat geometric normals and scatter onto triangle corners
        p0 = verts[c0, 0:3]
        p1 = verts[c1, 0:3]
        p2 = verts[c2, 0:3]
        gn = np.cross(p1 - p0, p2 - p0)
        gl = np.linalg.norm(gn, axis=1, keepdims=True)
        gn = np.where(gl > 1e-8, gn / np.maximum(gl, 1e-8), np.array([[0.0, 1.0, 0.0]], dtype=np.float32))
        verts[c0, 3:6] = gn
        verts[c1, 3:6] = gn
        verts[c2, 3:6] = gn

    if has_uvs:
        u_clamped = np.minimum(uvidxs, len(uvlist) - 1)
        uv = uvlist[u_clamped]
        verts[:, 6:8] = uv
        verts[:, 8:10] = uv

    # Map triangle -> material index
    if shidxs is not None and len(shidxs) == n_faces and len(local_mat_ids) > 1:
        lut = np.asarray(local_mat_ids, dtype=np.uint32)
        sidx = np.minimum(shidxs[tri_faces].astype(np.uint32), len(lut) - 1)
        tri_mats = lut[sidx]
    else:
        tri_mats = np.full(n_tris, local_mat_ids[0], dtype=np.uint32)

    # Split opaque vs non-opaque triangles
    is_non_op_mat = np.array(
        [(mat_list[i].opacity < 0.995 or mat_list[i].opacityTexIdx >= 0 or mat_list[i].transmission > 0.01)
         for i in range(len(mat_list))],
        dtype=bool,
    )
    tri_non_op = is_non_op_mat[tri_mats]

    tri_idx = np.stack([c0, c1, c2], axis=1)  # (n_tris, 3) uint32
    op_mask = ~tri_non_op
    op_idx = tri_idx[op_mask].reshape(-1).astype(np.uint32) if np.any(op_mask) else np.zeros(0, dtype=np.uint32)
    op_mat = tri_mats[op_mask].astype(np.uint32) if np.any(op_mask) else np.zeros(0, dtype=np.uint32)
    no_idx = tri_idx[tri_non_op].reshape(-1).astype(np.uint32) if np.any(tri_non_op) else np.zeros(0, dtype=np.uint32)
    no_mat = tri_mats[tri_non_op].astype(np.uint32) if np.any(tri_non_op) else np.zeros(0, dtype=np.uint32)

    return verts, op_idx, op_mat, no_idx, no_mat


def load_proxy_asset(raw_path, node_type="aiStandIn", frame_num=None, use_frame_ext=False, geom_path=""):
    """Extract & cache a proxy file (.ass, .abc, .usd/.usda/.usdc) via an isolated Arnold AiUniverse()."""
    resolved = _resolve_proxy_path(raw_path, frame_num=frame_num, use_frame_ext=use_frame_ext)
    if not resolved or not os.path.exists(resolved):
        return None
    ext = os.path.splitext(resolved)[1].lower()
    if resolved.lower().endswith(".ass.gz"):
        ext = ".ass"
    try:
        mtime_ns = os.stat(resolved).st_mtime_ns
    except OSError:
        mtime_ns = 0

    frame_key = int(round(float(frame_num))) if (frame_num is not None and ext in (".abc", ".usd", ".usda", ".usdc")) else 0
    cache_key = (resolved, mtime_ns, frame_key, str(geom_path or ""))
    cached = _PROXY_ASSET_CACHE.get(cache_key)
    if cached is not None:
        return cached

    arnold = _ensure_arnold()
    if arnold is None:
        return None

    base_dir = os.path.dirname(resolved)
    universe = arnold.AiUniverse()
    if not universe:
        return None

    try:
        # Ensure Arnold procedural plugins (alembic_proc, usd_proc) are discoverable
        global _ARNOLD_PLUGINS_LOADED
        if not _ARNOLD_PLUGINS_LOADED:
            mtoa_root = os.environ.get("MTOA_PATH", r"C:\Program Files\Autodesk\Arnold\maya2025")
            plug_dir = os.path.join(mtoa_root, "plugins")
            if os.path.isdir(plug_dir):
                try:
                    arnold.AiLoadPlugins(plug_dir)
                except Exception:
                    pass
            _ARNOLD_PLUGINS_LOADED = True

        def _count_polymeshes():
            cnt = 0
            it_c = arnold.AiUniverseGetNodeIterator(universe, arnold.AI_NODE_SHAPE)
            while not arnold.AiNodeIteratorFinished(it_c):
                nd_c = arnold.AiNodeIteratorGetNext(it_c)
                if nd_c:
                    e_c = arnold.AiNodeGetNodeEntry(nd_c)
                    en = arnold.AiNodeEntryGetName(e_c) if e_c else ""
                    if en in ("polymesh", "ginstance"):
                        vis_c = int(arnold.AiNodeGetByte(nd_c, "visibility"))
                        if vis_c != 0:
                            if en == "polymesh":
                                vl = arnold.AiNodeGetArray(nd_c, "vlist")
                                if vl and arnold.AiArrayGetNumElements(vl) > 0:
                                    cnt += 1
                            else:
                                cnt += 1
            arnold.AiNodeIteratorDestroy(it_c)
            return cnt

        loaded_ok = False
        if ext == ".ass":
            loaded_ok = bool(arnold.AiSceneLoad(universe, resolved, None))
        elif ext == ".abc":
            def _expand_abc(target_frame, tag):
                abc_node = arnold.AiNode(universe, "alembic", f"reatoon_abc_{tag}")
                if not abc_node:
                    return False
                arnold.AiNodeSetStr(abc_node, "filename", resolved)
                if target_frame is not None:
                    arnold.AiNodeSetFlt(abc_node, "frame", float(target_frame))
                if geom_path:
                    arnold.AiNodeSetStr(abc_node, "objectpath", str(geom_path))
                arnold.AiProceduralExpand(abc_node, None)
                if _count_polymeshes() > 0:
                    return True
                arnold.AiNodeDestroy(abc_node)
                return False

            loaded_ok = _expand_abc(frame_num, "cur")
            if not loaded_ok and frame_num is not None:
                # Static 1-frame gpuCache exported at frame 1 when timeline is elsewhere: retry in fresh universe
                arnold.AiUniverseDestroy(universe)
                universe = arnold.AiUniverse()
                loaded_ok = _expand_abc(1.0, "f1")
                if not loaded_ok:
                    arnold.AiUniverseDestroy(universe)
                    universe = arnold.AiUniverse()
                    loaded_ok = _expand_abc(None, "f0")
        elif ext in (".usd", ".usda", ".usdc"):
            # Try direct AiSceneLoad first, then usd procedural fallback
            loaded_ok = bool(arnold.AiSceneLoad(universe, resolved, None))
            if not loaded_ok or _count_polymeshes() == 0:
                usd_node = arnold.AiNode(universe, "usd", "reatoon_usd_proxy")
                if usd_node:
                    arnold.AiNodeSetStr(usd_node, "filename", resolved)
                    if frame_num is not None:
                        arnold.AiNodeSetFlt(usd_node, "frame", float(frame_num))
                    if geom_path:
                        arnold.AiNodeSetStr(usd_node, "object_path", str(geom_path))
                    arnold.AiProceduralExpand(usd_node, None)
                    loaded_ok = _count_polymeshes() > 0
        else:
            loaded_ok = bool(arnold.AiSceneLoad(universe, resolved, None))

        if not loaded_ok:
            return None

        # Expand any nested procedural / alembic / usd nodes inside the .ass!
        expanded_procs = set()
        for _pass in range(3):
            procs_to_expand = []
            it = arnold.AiUniverseGetNodeIterator(universe, arnold.AI_NODE_SHAPE)
            while not arnold.AiNodeIteratorFinished(it):
                nd = arnold.AiNodeIteratorGetNext(it)
                if nd and arnold.AiNodeIs(nd, "procedural"):
                    pid = int(c.cast(nd, c.c_void_p).value or 0)
                    if pid not in expanded_procs:
                        procs_to_expand.append((pid, nd))
            arnold.AiNodeIteratorDestroy(it)
            if not procs_to_expand:
                break
            for pid, pnode in procs_to_expand:
                expanded_procs.add(pid)
                try:
                    arnold.AiProceduralExpand(pnode, None)
                except Exception:
                    pass

        # Collect all polymeshes and ginstances
        polymeshes = []
        ginstances = []
        instanced_targets = set()

        it = arnold.AiUniverseGetNodeIterator(universe, arnold.AI_NODE_SHAPE)
        while not arnold.AiNodeIteratorFinished(it):
            nd = arnold.AiNodeIteratorGetNext(it)
            if not nd:
                continue
            ent = arnold.AiNodeGetNodeEntry(nd)
            ename = arnold.AiNodeEntryGetName(ent) if ent else ""
            if ename == "polymesh":
                polymeshes.append(nd)
            elif ename == "ginstance":
                ginstances.append(nd)
                tgt = arnold.AiNodeGetPtr(nd, "node")
                if tgt:
                    instanced_targets.add(int(c.cast(tgt, c.c_void_p).value or 0))
        arnold.AiNodeIteratorDestroy(it)

        mat_list = []
        mat_map = {}
        eval_cache = {}
        asset_sig = "|".join(str(x) for x in cache_key)
        verts_chunks = []
        op_idx_chunks = []
        op_mat_chunks = []
        no_idx_chunks = []
        no_mat_chunks = []
        v_offset = 0

        def _append_mesh(pm_node, xform_mat):
            nonlocal v_offset
            res = _triangulate_polymesh(arnold, pm_node, xform_mat, mat_list, mat_map, base_dir, eval_cache, asset_sig)
            if res is None:
                return
            v, oi, om_, ni, nm_ = res
            verts_chunks.append(v)
            if len(oi) > 0:
                op_idx_chunks.append(oi + v_offset)
                op_mat_chunks.append(om_)
            if len(ni) > 0:
                no_idx_chunks.append(ni + v_offset)
                no_mat_chunks.append(nm_)
            v_offset += len(v)

        for pm in polymeshes:
            vis = int(arnold.AiNodeGetByte(pm, "visibility"))
            if vis == 0:
                continue
            _append_mesh(pm, _arnold_node_matrix(arnold, pm))

        for gi in ginstances:
            vis = int(arnold.AiNodeGetByte(gi, "visibility"))
            if vis == 0:
                continue
            tgt = arnold.AiNodeGetPtr(gi, "node")
            if not tgt:
                continue
            ent = arnold.AiNodeGetNodeEntry(tgt)
            if not ent or arnold.AiNodeEntryGetName(ent) != "polymesh":
                continue
            gmat = _arnold_node_matrix(arnold, gi)
            inherit_xform = bool(arnold.AiNodeGetBool(gi, "inherit_xform"))
            if inherit_xform:
                tmat = _arnold_node_matrix(arnold, tgt) @ gmat
            else:
                tmat = gmat
            _append_mesh(tgt, tmat)

        if not verts_chunks:
            return None

        all_verts = np.ascontiguousarray(np.concatenate(verts_chunks, axis=0), dtype=np.float32)
        all_op_idx = np.ascontiguousarray(np.concatenate(op_idx_chunks), dtype=np.uint32) if op_idx_chunks else np.zeros(0, dtype=np.uint32)
        all_op_mat = np.ascontiguousarray(np.concatenate(op_mat_chunks), dtype=np.uint32) if op_mat_chunks else np.zeros(0, dtype=np.uint32)
        all_no_idx = np.ascontiguousarray(np.concatenate(no_idx_chunks), dtype=np.uint32) if no_idx_chunks else np.zeros(0, dtype=np.uint32)
        all_no_mat = np.ascontiguousarray(np.concatenate(no_mat_chunks), dtype=np.uint32) if no_mat_chunks else np.zeros(0, dtype=np.uint32)
        if not mat_list:
            mat_list.append(_make_default_mat(arnold_owned=True))

        mat_array = (RtxMaterialC * len(mat_list))(*mat_list)
        asset = dict(
            key="|".join(str(x) for x in cache_key),
            verts=all_verts,
            op_idx=all_op_idx,
            op_mat=all_op_mat,
            no_idx=all_no_idx,
            no_mat=all_no_mat,
            mats=mat_array,
            num_mats=len(mat_list),
            has_internal_shaders=any(k != 0 for k in mat_map.keys()),
        )
        _PROXY_ASSET_CACHE[cache_key] = asset
        return asset
    finally:
        arnold.AiUniverseDestroy(universe)


def proxy_scene_signature():
    """Compact signature of all proxy & instancer nodes so toon_viewport.sync() never skips proxy updates."""
    proxy_types = ("aiStandIn", "gpuCache", "mayaUsdProxyShape", "instancer")
    existing_types = set(cmds.allNodeTypes() or [])
    active_types = [t for t in proxy_types if t in existing_types]
    if not active_types:
        return ()
    nodes = cmds.ls(type=active_types, long=True) or []
    if not nodes:
        return ()
    sig = []
    cur_time = cmds.currentTime(q=True)
    for node in nodes:
        ntype = cmds.nodeType(node)
        if ntype == "aiStandIn":
            raw = cmds.getAttr(f"{node}.dso") or ""
            try:
                use_fe = bool(cmds.getAttr(f"{node}.useFrameExtension"))
                fnum = int(round(float(cmds.getAttr(f"{node}.frameNumber")) + float(cmds.getAttr(f"{node}.frameOffset")))) if use_fe else 0
            except Exception:
                use_fe, fnum = False, 0
            try:
                ov = bool(cmds.getAttr(f"{node}.overrideShaders"))
            except Exception:
                ov = False
            sgs = tuple(cmds.listConnections(node, type="shadingEngine") or ())
            sig.append((node, ntype, raw, use_fe, fnum, ov, sgs))
        elif ntype == "gpuCache":
            raw = cmds.getAttr(f"{node}.cacheFileName") or ""
            gp = cmds.getAttr(f"{node}.cacheGeomPath") or ""
            sgs = tuple(cmds.listConnections(node, type="shadingEngine") or ())
            sig.append((node, ntype, raw, gp, int(round(cur_time)), sgs))
        elif ntype == "mayaUsdProxyShape":
            raw = cmds.getAttr(f"{node}.filePath") or ""
            pp = cmds.getAttr(f"{node}.primPath") or ""
            sig.append((node, ntype, raw, pp, int(round(cur_time))))
        else:
            ih = tuple(cmds.listConnections(f"{node}.inputHierarchy", s=True, d=False) or ())
            sig.append((node, ntype, ih))
    return tuple(sig)


def sync_proxies_to_cpp(lib):
    """Scan Maya scene for aiStandIn / gpuCache / mayaUsdProxyShape nodes, extract unique cached assets,
    and register them with C++ via rp_toon_rtx_proxy_* ABI. Returns number of active proxy nodes."""
    if lib is None or not hasattr(lib, "rp_toon_rtx_proxy_begin"):
        return 0

    proxy_types = ("aiStandIn", "gpuCache", "mayaUsdProxyShape")
    existing_types = set(cmds.allNodeTypes() or [])
    active_types = [t for t in proxy_types if t in existing_types]
    if not active_types:
        lib.rp_toon_rtx_proxy_begin()
        lib.rp_toon_rtx_proxy_end()
        return 0

    nodes = cmds.ls(type=active_types, long=True) or []
    lib.rp_toon_rtx_proxy_begin()
    if not nodes:
        lib.rp_toon_rtx_proxy_end()
        return 0

    cur_time = cmds.currentTime(q=True)
    uploaded_keys = set()
    registered_count = 0

    for node in nodes:
        ntype = cmds.nodeType(node)
        raw_path = ""
        use_fext = False
        fnum = cur_time
        gpath = ""
        override_sh = False

        if ntype == "aiStandIn":
            raw_path = cmds.getAttr(f"{node}.dso") or ""
            try:
                use_fext = bool(cmds.getAttr(f"{node}.useFrameExtension"))
                fnum = float(cmds.getAttr(f"{node}.frameNumber")) + float(cmds.getAttr(f"{node}.frameOffset"))
            except Exception:
                fnum = cur_time
            try:
                override_sh = bool(cmds.getAttr(f"{node}.overrideShaders"))
            except Exception:
                override_sh = False
        elif ntype == "gpuCache":
            raw_path = cmds.getAttr(f"{node}.cacheFileName") or ""
            try:
                gpath = (cmds.getAttr(f"{node}.cacheGeomPath") or "").strip()
                # Maya auto-fills cacheGeomPath to "|" after first VP2 draw; Arnold alembic uses "/" or "" for root!
                if gpath in ("|", "/"):
                    gpath = ""
                elif "|" in gpath:
                    gpath = gpath.replace("|", "/")
            except Exception:
                gpath = ""
        elif ntype == "mayaUsdProxyShape":
            raw_path = cmds.getAttr(f"{node}.filePath") or ""
            try:
                gpath = cmds.getAttr(f"{node}.primPath") or ""
            except Exception:
                gpath = ""

        if not raw_path:
            continue

        try:
            asset = load_proxy_asset(
                raw_path,
                node_type=ntype,
                frame_num=fnum,
                use_frame_ext=use_fext,
                geom_path=gpath,
            )
        except Exception:
            asset = None
        if asset is None:
            continue

        akey = asset["key"]
        if akey not in uploaded_keys:
            uploaded_keys.add(akey)
            v = asset["verts"]
            oi = asset["op_idx"]
            om_ = asset["op_mat"]
            ni = asset["no_idx"]
            nm_ = asset["no_mat"]
            lib.rp_toon_rtx_proxy_add_asset(
                akey.encode("utf-8"),
                int(v.shape[0]),
                v.ctypes.data,
                int(oi.shape[0]),
                oi.ctypes.data if oi.shape[0] > 0 else 0,
                om_.ctypes.data if om_.shape[0] > 0 else 0,
                int(ni.shape[0]),
                ni.ctypes.data if ni.shape[0] > 0 else 0,
                nm_.ctypes.data if nm_.shape[0] > 0 else 0,
                int(asset["num_mats"]),
                c.byref(asset["mats"]),
            )

        # Find optional Maya ShadingEngine connected to this proxy shape
        sg_name = ""
        try:
            sgs = cmds.listConnections(node, type="shadingEngine") or []
            if sgs:
                sg_name = sgs[0]
        except Exception:
            sg_name = ""

        force_maya_shader = 1 if (override_sh or (not asset["has_internal_shaders"] and bool(sg_name))) else 0
        lib.rp_toon_rtx_proxy_add_node(
            node.encode("utf-8"),
            akey.encode("utf-8"),
            sg_name.encode("utf-8"),
            force_maya_shader,
        )
        registered_count += 1

    lib.rp_toon_rtx_proxy_end()
    return registered_count
