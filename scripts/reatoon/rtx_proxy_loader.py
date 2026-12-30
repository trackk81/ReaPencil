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
        ("oslBindingIdx", c.c_int32),
    ]

    def __init__(self, *args, **kwargs):
        # Proxy materials have no scene OSL binding. Zero is a valid shader.
        if len(args) < len(self._fields_):
            kwargs.setdefault("oslBindingIdx", -1)
        super().__init__(*args, **kwargs)


assert c.sizeof(RtxMaterialC) == 256, f"RtxMaterialC size mismatch: {c.sizeof(RtxMaterialC)}"
assert RtxMaterialC.oslBindingIdx.offset == 252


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
    cs = (color_space or "srgb").strip().lower()
    if not cs or cs == "auto":
        ext_img = os.path.splitext(abs_p)[1].lower()
        cs = "linear" if ext_img in (".exr", ".hdr") else "srgb"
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
    cs = (color_space or "srgb").strip().lower()
    if not cs or cs == "auto":
        ext_img = os.path.splitext(abs_p)[1].lower()
        cs = "linear" if ext_img in (".exr", ".hdr") else "srgb"
    acescg = tv._is_acescg_workspace()
    try:
        mtime = os.path.getmtime(abs_p)
    except OSError:
        mtime = 0.0
    cache_key = ("proxy_tex", abs_p, cs, acescg, mtime)
    if cache_key in tv._tex_cache:
        return tv._tex_cache[cache_key][0]
    return tv._upload_texture_array(arr, cache_key)


def _scalar_uv_noise(ai, node):
    if (not node or ai.AiNodeEntryGetName(ai.AiNodeGetNodeEntry(node)) != "noise"
            or ai.AiNodeGetStr(node, "coord_space") != "uv"
            or ai.AiNodeGetStr(node, "mode") != "scalar"
            or any(ai.AiNodeIsLinked(node, k) for k in (
                "P", "scale", "offset", "distortion", "lacunarity", "amplitude",
                "time", "color1", "color2")) or ai.AiNodeGetFlt(node, "time") != 0):
        return None
    try:
        from arnold.arnold_common import ai as libai
        sig = c.CFUNCTYPE(c.c_float, ai.AtVector2, c.c_int, c.c_float, c.c_float)
        sample = sig(("AiNoise2", libai))
    except (AttributeError, ImportError, OSError, TypeError):
        return None
    return sample


def _uv_noise(ai, node, shape):
    """Sample the local SDK's UV noise with no render session."""
    sample = _scalar_uv_noise(ai, node)
    if sample is None:
        return None
    h, w = shape
    scale = ai.AiNodeGetVec(node, "scale")
    offset = ai.AiNodeGetVec(node, "offset")
    octaves = int(ai.AiNodeGetInt(node, "octaves"))
    distortion = float(ai.AiNodeGetFlt(node, "distortion"))
    lacunarity = float(ai.AiNodeGetFlt(node, "lacunarity"))
    amplitude = float(ai.AiNodeGetFlt(node, "amplitude"))
    lo, hi = (ai.AiNodeGetRGB(node, key) for key in ("color1", "color2"))
    if not 1 <= octaves <= 32 or h*w > 1024*1024:
        return None
    us = (np.arange(w, dtype=np.float32) + .5) * (scale.x / w) + offset.x
    vs = (np.arange(h, dtype=np.float32) + .5) * (scale.y / h) + offset.y
    field = np.fromiter((sample(ai.AtVector2(u, v), octaves, distortion, lacunarity)
                         for v in vs for u in us), np.float32, count=h*w).reshape(h, w)
    mix = (.5 + field*.5) * amplitude
    return tuple(getattr(lo, k) + mix * (getattr(hi, k)-getattr(lo, k)) for k in "rgb")


def _uv_offsets(ai, node, shape, cache, original):
    result = list(original)
    for i, key in enumerate(("offset.x", "offset.y")):
        channel = c.c_int(-1)
        child = ai.AiNodeGetLink(node, key, c.byref(channel))
        if not child:
            continue
        source = ("uv_noise", c.cast(child, c.c_void_p).value, shape)
        if source not in cache:
            cache[source] = _uv_noise(ai, child, shape)
        rgb = cache[source]
        if rgb is not None and 0 <= channel.value < 3:
            result[i] = rgb[channel.value]
    return result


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
    uu = np.mod(uu * float(repeat_u) + off_u, 1.0)
    vv = np.mod(vv * float(repeat_v) + off_v, 1.0)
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


def _rgb_to_hsv_np(rgb):
    """Vectorized exact RGB -> HSV matching Arnold color_convert (H,S,V in [0,1])."""
    r = rgb[..., 0]
    g = rgb[..., 1]
    b = rgb[..., 2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    df = mx - mn
    h = np.zeros_like(mx, dtype=np.float32)
    nz = df > 1e-7
    if np.any(nz):
        df_s = np.where(nz, df, 1.0)
        mr = nz & (mx == r)
        mg = nz & (~mr) & (mx == g)
        mb = nz & (~mr) & (~mg)
        h = np.where(mr, np.mod((g - b) / df_s, 6.0) / 6.0, h)
        h = np.where(mg, ((b - r) / df_s + 2.0) / 6.0, h)
        h = np.where(mb, ((r - g) / df_s + 4.0) / 6.0, h)
        h = np.mod(h, 1.0)
    s = np.where(mx > 1e-7, df / np.where(mx > 1e-7, mx, 1.0), 0.0).astype(np.float32)
    v = mx.astype(np.float32)
    return np.stack([h.astype(np.float32), s, v], axis=-1)


def _hsv_to_rgb_np(hsv):
    """Vectorized exact HSV -> RGB matching Arnold color_convert (H wrapped to [0,1])."""
    h = np.mod(hsv[..., 0], 1.0)
    s = np.clip(hsv[..., 1], 0.0, 1.0)
    v = hsv[..., 2]
    h6 = h * 6.0
    hi = np.floor(h6).astype(np.int32) % 6
    f = h6 - np.floor(h6)
    p = v * (1.0 - s)
    q = v * (1.0 - f * s)
    t = v * (1.0 - (1.0 - f) * s)
    r = np.select([hi == 0, hi == 1, hi == 2, hi == 3, hi == 4], [v, q, p, p, t], default=v)
    g = np.select([hi == 0, hi == 1, hi == 2, hi == 3, hi == 4], [t, v, v, q, p], default=p)
    b = np.select([hi == 0, hi == 1, hi == 2, hi == 3, hi == 4], [p, p, t, v, v], default=q)
    return np.stack([r, g, b], axis=-1).astype(np.float32)


def _flat_projection_band(texture, bounds, matrix):
    """Find a constant row/column band covering the projected bounding box."""
    projected = 0.5 * (bounds @ matrix[:, :2] + 1.0)
    for axis in (0, 1):
        # Keep a half texel of margin for bilinear sampling. The other coordinate
        # may wrap, so the complete perpendicular strip must agree.
        pixels = texture if axis else texture.swapaxes(0, 1)
        n = len(pixels)
        lo = math.floor(float(projected[:, axis].min()) * n - 0.5)
        hi = math.ceil(float(projected[:, axis].max()) * n + 0.5)
        if lo < 0 or hi > n:
            continue
        color = pixels[lo, 0]
        flat = np.all(pixels == color, axis=(1, 2))
        if not flat[lo:hi].all():
            continue
        edges = np.flatnonzero(~flat)
        start = int(edges[edges < lo].max(initial=-1)) + 1
        end = int(edges[edges >= hi].min(initial=n))
        return tuple(float(c) for c in color), matrix[:, axis].copy(), (start + 0.5) / n, (end - 0.5) / n
    return None


def _projected_constant(arnold, node, texture, cache):
    """Fold only a solid region of a planar, unclamped projection."""
    if ("projection_mesh" not in cache or texture is None
            or arnold.AiNodeGetStr(node, "projection_type") != "planar"
            or arnold.AiNodeGetBool(node, "clamp") or arnold.AiNodeIsLinked(node, "P")):
        return None
    mesh, positions, transform = cache["projection_mesh"]
    space = arnold.AiNodeGetStr(node, "coord_space").lower()
    if space == "pref":
        # Arnold falls back to world P only when the named Pref is absent.
        if arnold.AiNodeLookUpUserParameter(mesh, arnold.AiNodeGetStr(node, "pref_name")):
            return None
        space = "world"
    if space not in ("object", "world"):
        return None
    if "projection_bounds" not in cache:
        lo, hi = positions.min(axis=0), positions.max(axis=0)
        cache["projection_bounds"] = np.array(
            [(x, y, z, 1.) for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])
    bounds = cache["projection_bounds"]
    if space == "world":
        bounds = bounds @ transform
    band = _flat_projection_band(texture, bounds, _arnold_node_matrix(arnold, node))
    if band is None:
        return None
    color, axis, low, high = band
    if space == "world":
        cache["projection_limits"].append((bounds, axis, low, high))
    return color


def _within_projection_limits(limits, transform):
    for bounds, axis, low, high in limits:
        values = 0.5 * (bounds @ transform @ axis + 1.0)
        if not (low <= values.min() and values.max() <= high):
            return False
    return True


def _eval_arnold_node(arnold, node, base_dir, eval_cache, depth=0, bake_res=512):
    """Evaluate an Arnold shader graph node inside a proxy .ass into (rgba_tuple, tex_2d_or_None)."""
    if not node or depth > 40:
        return (0.0, 0.0, 0.0, 1.0), None
    nid = int(c.cast(node, c.c_void_p).value or 0)
    if nid in eval_cache:
        return eval_cache[nid]

    entry = arnold.AiNodeGetNodeEntry(node)
    ename = arnold.AiNodeEntryGetName(entry) if entry else ""

    def _has(p):
        return bool(entry and arnold.AiNodeEntryLookUpParameter(entry, p))

    def _get_link_comp(pname):
        comp = c.c_int(-1)
        try:
            lk = arnold.AiNodeGetLink(node, pname, c.byref(comp))
            return lk, int(comp.value)
        except Exception:
            return arnold.AiNodeGetLink(node, pname), -1

    def _pick_channel(cv, tx, comp):
        if comp not in (0, 1, 2, 3):
            return cv, tx
        fv = float(cv[comp])
        if tx is not None:
            ch = tx[..., comp]
            out = np.stack([ch, ch, ch, ch], axis=-1).astype(np.float32)
            return (fv, fv, fv, fv), out
        return (fv, fv, fv, fv), None

    def _eval_param_rgba(pname, default=(0.0, 0.0, 0.0, 1.0)):
        if not _has(pname):
            return default, None
        lk, comp = _get_link_comp(pname)
        if lk:
            cv, tx = _eval_arnold_node(arnold, lk, base_dir, eval_cache, depth + 1, bake_res)
            return _pick_channel(cv, tx, comp)
        # Check component-level sublinks (e.g. range.input.r <- H_ramp, input.g <- S_ramp, input.b <- V_ramp!)
        if arnold.AiNodeIsLinked(node, pname):
            p = arnold.AiNodeEntryLookUpParameter(entry, pname)
            pt = arnold.AiParamGetType(p)
            base_v = list(default)
            if pt == arnold.AI_TYPE_RGBA:
                v = arnold.AiNodeGetRGBA(node, pname)
                base_v = [float(v.r), float(v.g), float(v.b), float(v.a)]
            elif pt == arnold.AI_TYPE_RGB:
                v = arnold.AiNodeGetRGB(node, pname)
                base_v = [float(v.r), float(v.g), float(v.b), 1.0]
            elif pt == arnold.AI_TYPE_VECTOR:
                v = arnold.AiNodeGetVec(node, pname)
                base_v = [float(v.x), float(v.y), float(v.z), 1.0]
            ch_vals = list(base_v)
            ch_texs = [None, None, None, None]
            ref_sh = None
            any_sub = False
            for ci, sfx in enumerate("xyz" if pt == arnold.AI_TYPE_VECTOR else "rgba"):
                slk, scomp = _get_link_comp(f"{pname}.{sfx}")
                if slk:
                    any_sub = True
                    scv, stx = _eval_arnold_node(arnold, slk, base_dir, eval_cache, depth + 1, bake_res)
                    cidx = scomp if scomp in (0, 1, 2, 3) else 0
                    ch_vals[ci] = float(scv[cidx])
                    if stx is not None:
                        ch_texs[ci] = stx[..., cidx]
                        if ref_sh is None or (stx.shape[0] * stx.shape[1] > ref_sh[0] * ref_sh[1]):
                            ref_sh = stx.shape[:2]
            if any_sub:
                if ref_sh is not None:
                    out = np.empty((ref_sh[0], ref_sh[1], 4), dtype=np.float32)
                    for ci in range(4):
                        if ch_texs[ci] is not None:
                            ct = ch_texs[ci]
                            if ct.shape[:2] != ref_sh:
                                ys = np.clip(np.round(np.linspace(0, ct.shape[0] - 1, ref_sh[0])).astype(np.int32), 0, ct.shape[0] - 1)
                                xs = np.clip(np.round(np.linspace(0, ct.shape[1] - 1, ref_sh[1])).astype(np.int32), 0, ct.shape[1] - 1)
                                ct = ct[ys[:, None], xs[None, :]]
                            out[..., ci] = ct
                        else:
                            out[..., ci] = ch_vals[ci]
                    mean = out.mean(axis=(0, 1))
                    return (float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out
                return (ch_vals[0], ch_vals[1], ch_vals[2], ch_vals[3]), None
        p = arnold.AiNodeEntryLookUpParameter(entry, pname)
        pt = arnold.AiParamGetType(p)
        if pt == arnold.AI_TYPE_RGBA:
            v = arnold.AiNodeGetRGBA(node, pname)
            return (float(v.r), float(v.g), float(v.b), float(v.a)), None
        if pt == arnold.AI_TYPE_RGB:
            v = arnold.AiNodeGetRGB(node, pname)
            return (float(v.r), float(v.g), float(v.b), 1.0), None
        if pt == arnold.AI_TYPE_VECTOR:
            v = arnold.AiNodeGetVec(node, pname)
            return (float(v.x), float(v.y), float(v.z), 1.0), None
        if pt == arnold.AI_TYPE_FLOAT:
            f = float(arnold.AiNodeGetFlt(node, pname))
            return (f, f, f, f), None
        return default, None

    def _eval_param_float(pname, default=0.0):
        if not _has(pname):
            return float(default), None
        lk, comp = _get_link_comp(pname)
        if lk:
            cv, tx = _eval_arnold_node(arnold, lk, base_dir, eval_cache, depth + 1, bake_res)
            cidx = comp if comp in (0, 1, 2, 3) else 0
            if tx is not None:
                ch = tx[..., cidx]
                out = np.stack([ch, ch, ch, ch], axis=-1).astype(np.float32)
                return float(cv[cidx]), out
            return float(cv[cidx]), None
        return float(arnold.AiNodeGetFlt(node, pname)), None

    res = ((0.0, 0.0, 0.0, 1.0), None)

    if ename in ("image", "MayaFile"):
        fname = arnold.AiNodeGetStr(node, "filename") or ""
        cs = arnold.AiNodeGetStr(node, "color_space") if _has("color_space") else ""
        arr, _ = _load_texture_array_for_proxy(fname, cs or "srgb", base_dir, max_res=bake_res)
        if arr is not None:
            if (fname.lower().endswith(".png") and cs.lower() in ("raw", "utility - raw")
                    and "projection_mesh" in eval_cache):
                eval_cache.setdefault("raw_png", {})[nid] = arr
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

    elif ename == "uv_projection":
        # A UV bake has no per-hit position for Arnold's projection matrix.
        # Preserve the projected network (including masks) in mesh UV space.
        # default_color is the out-of-bounds color, not the texture input.
        param = "projection_color" if _has("projection_color") else "default_color"
        res = _eval_param_rgba(param)
        color = _projected_constant(arnold, node, res[1], eval_cache)
        if color is not None:
            res = color, None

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
                rot += float(arnold.AiNodeGetFlt(node, "rotate_frame"))
            if _has("rotate"):
                rot += float(arnold.AiNodeGetFlt(node, "rotate"))
            if (_has("offset") and arnold.AiNodeIsLinked(node, "offset")
                    and eval_cache.get("projected_offset") != nid):
                grid = tuple(min(bake_res, max(n, 64)) for n in tx.shape[:2])
                ou, ov = _uv_offsets(arnold, node, grid, eval_cache, (ou, ov))
            if (np.ndim(ou) or np.ndim(ov) or abs(ru - 1.0) > 1e-4 or abs(rv - 1.0) > 1e-4
                    or abs(ou) > 1e-4 or abs(ov) > 1e-4 or abs(rot) > 1e-4):
                tx = _resample_2d_uv(tx, ru, rv, ou, ov, rot, out_res=min(bake_res, max(tx.shape[0], tx.shape[1], 256)))
                mean = tx.mean(axis=(0, 1))
                cv = (float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3]))
        res = (cv, tx)

    elif ename == "color_convert":
        cv, tx = _eval_param_rgba("input", (0.0, 0.0, 0.0, 1.0))
        src_sp = str(arnold.AiNodeGetStr(node, "from") or "RGB").upper() if _has("from") else "RGB"
        dst_sp = str(arnold.AiNodeGetStr(node, "to") or "RGB").upper() if _has("to") else "RGB"
        if src_sp == dst_sp:
            res = (cv, tx)
        else:
            def _conv_cc(rgb):
                x = rgb
                if src_sp == "HSV":
                    x = _hsv_to_rgb_np(x)
                if dst_sp == "HSV":
                    x = _rgb_to_hsv_np(x)
                return x
            if tx is not None:
                out = tx.copy()
                out[..., :3] = _conv_cc(out[..., :3])
                mean = out.mean(axis=(0, 1))
                res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
            else:
                rgb = _conv_cc(np.array(cv[:3], dtype=np.float32)[None, :])[0]
                res = ((float(rgb[0]), float(rgb[1]), float(rgb[2]), cv[3]), None)

    elif ename == "range":
        cv, tx = _eval_param_rgba("input", (0.0, 0.0, 0.0, 1.0))
        imin = float(arnold.AiNodeGetFlt(node, "input_min")) if _has("input_min") else 0.0
        imax = float(arnold.AiNodeGetFlt(node, "input_max")) if _has("input_max") else 1.0
        omin = float(arnold.AiNodeGetFlt(node, "output_min")) if _has("output_min") else 0.0
        omax = float(arnold.AiNodeGetFlt(node, "output_max")) if _has("output_max") else 1.0
        sstep = bool(arnold.AiNodeGetBool(node, "smoothstep")) if _has("smoothstep") else False
        contr = float(arnold.AiNodeGetFlt(node, "contrast")) if _has("contrast") else 1.0
        piv = float(arnold.AiNodeGetFlt(node, "contrast_pivot")) if _has("contrast_pivot") else 0.5
        bias = float(arnold.AiNodeGetFlt(node, "bias")) if _has("bias") else 0.5
        gain = float(arnold.AiNodeGetFlt(node, "gain")) if _has("gain") else 0.5
        is_identity = (
            abs(imin) < 1e-6 and abs(imax - 1.0) < 1e-6 and
            abs(omin) < 1e-6 and abs(omax - 1.0) < 1e-6 and
            (not sstep) and abs(contr - 1.0) < 1e-5 and
            abs(bias - 0.5) < 1e-5 and abs(gain - 0.5) < 1e-5
        )
        if is_identity:
            res = (cv, tx)
        else:
            span = imax - imin
            if abs(span) < 1e-7:
                span = 1e-7
            def _apply_rng(x):
                t = (x - imin) / span
                if sstep:
                    t = np.clip(t, 0.0, 1.0)
                    t = t * t * (3.0 - 2.0 * t)
                if abs(contr - 1.0) > 1e-5:
                    t = (t - piv) * contr + piv
                if abs(bias - 0.5) > 1e-5:
                    tc = np.clip(t, 1e-6, 1.0)
                    t = np.power(tc, math.log(max(min(bias, 0.9999), 1e-4)) / math.log(0.5))
                if abs(gain - 0.5) > 1e-5:
                    g_exp = math.log(max(min(1.0 - gain, 0.9999), 1e-4)) / math.log(0.5)
                    tc = np.clip(t, 0.0, 1.0)
                    t = np.where(tc < 0.5, 0.5 * np.power(np.maximum(2.0 * tc, 1e-6), g_exp),
                                 1.0 - 0.5 * np.power(np.maximum(2.0 * (1.0 - tc), 1e-6), g_exp))
                return (omin + t * (omax - omin)).astype(np.float32)
            if tx is not None:
                out = tx.copy()
                out[..., :3] = _apply_rng(out[..., :3])
                mean = out.mean(axis=(0, 1))
                res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
            else:
                rgb = _apply_rng(np.array(cv[:3], dtype=np.float32))
                res = ((float(rgb[0]), float(rgb[1]), float(rgb[2]), cv[3]), None)

    elif ename == "complement":
        cv, tx = _eval_param_rgba("input", (0.0, 0.0, 0.0, 1.0))
        if tx is not None:
            out = tx.copy()
            out[..., :3] = 1.0 - out[..., :3]
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            res = ((1.0 - cv[0], 1.0 - cv[1], 1.0 - cv[2], cv[3]), None)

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

    elif ename == "dot":
        a_v, a_t = _eval_param_rgba("input1")
        b_v, b_t = _eval_param_rgba("input2")
        if a_t is None and b_t is None:
            res = (float(np.dot(a_v[:3], b_v[:3])),) * 4, None
        else:
            sh = (a_t if a_t is not None else b_t).shape[:2]
            a = _match_2d(a_t, sh) if a_t is not None else np.asarray(a_v, np.float32)
            b = _match_2d(b_t, sh) if b_t is not None else np.asarray(b_v, np.float32)
            values = np.sum(a[..., :3] * b[..., :3], axis=-1, keepdims=True)
            res = (float(values.mean()),) * 4, np.broadcast_to(values, (*sh, 4))

    elif ename in ("multiply", "add", "subtract"):
        a_v, a_t = _eval_param_rgba("input1", (1.0, 1.0, 1.0, 1.0))
        b_v, b_t = _eval_param_rgba("input2", (1.0, 1.0, 1.0, 1.0))
        if a_t is not None or b_t is not None:
            sh = a_t.shape[:2] if a_t is not None else b_t.shape[:2]
            ga = _to_grid(a_v, a_t, sh)
            gb = _to_grid(b_v, b_t, sh)
            if ename == "multiply": out = ga * gb
            elif ename == "add": out = ga + gb
            else: out = ga - gb
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            if ename == "multiply":
                res = (tuple(a_v[i] * b_v[i] for i in range(4)), None)
            elif ename == "add":
                res = (tuple(a_v[i] + b_v[i] for i in range(4)), None)
            else:
                res = (tuple(a_v[i] - b_v[i] for i in range(4)), None)

    elif ename == "color_correct":
        cv, tx = _eval_param_rgba("input", (0.5, 0.5, 0.5, 1.0))
        mul_c, _ = _eval_param_rgba("multiply", (1.0, 1.0, 1.0, 1.0))
        add_c, _ = _eval_param_rgba("add", (0.0, 0.0, 0.0, 0.0))
        gamma = float(arnold.AiNodeGetFlt(node, "gamma")) if _has("gamma") else 1.0
        exp = float(arnold.AiNodeGetFlt(node, "exposure")) if _has("exposure") else 0.0
        sat = float(arnold.AiNodeGetFlt(node, "saturation")) if _has("saturation") else 1.0
        hue_shift = float(arnold.AiNodeGetFlt(node, "hue_shift")) if _has("hue_shift") else 0.0
        contr = float(arnold.AiNodeGetFlt(node, "contrast")) if _has("contrast") else 1.0
        piv = float(arnold.AiNodeGetFlt(node, "contrast_pivot")) if _has("contrast_pivot") else 0.18
        inv_c = bool(arnold.AiNodeGetBool(node, "invert")) if _has("invert") else False
        inv_a = bool(arnold.AiNodeGetBool(node, "invert_alpha")) if _has("invert_alpha") else False
        ail = bool(arnold.AiNodeGetBool(node, "alpha_is_luminance")) if _has("alpha_is_luminance") else False
        amul = float(arnold.AiNodeGetFlt(node, "alpha_multiply")) if _has("alpha_multiply") else 1.0
        aadd = float(arnold.AiNodeGetFlt(node, "alpha_add")) if _has("alpha_add") else 0.0
        mask_v = float(arnold.AiNodeGetFlt(node, "mask")) if _has("mask") else 1.0
        gain = 2.0 ** exp
        def _cc(rgb):
            x = np.maximum(rgb, 0.0)
            if inv_c:
                x = 1.0 - x
            if abs(gamma - 1.0) > 1e-4 and gamma > 1e-4:
                x = np.power(np.maximum(x, 0.0), 1.0 / gamma)
            if abs(hue_shift) > 1e-4:
                hsv = _rgb_to_hsv_np(x)
                hsv[..., 0] = np.mod(hsv[..., 0] + hue_shift, 1.0)
                x = _hsv_to_rgb_np(hsv)
            if abs(sat - 1.0) > 1e-4:
                lum = 0.2126 * x[..., 0:1] + 0.7152 * x[..., 1:2] + 0.0722 * x[..., 2:3]
                x = lum + (x - lum) * sat
            if abs(contr - 1.0) > 1e-4:
                x = (x - piv) * contr + piv
            x = x * (np.array(mul_c[:3], dtype=np.float32) * gain) + np.array(add_c[:3], dtype=np.float32)
            x = np.maximum(x, 0.0)
            if abs(mask_v - 1.0) > 1e-4:
                x = rgb * (1.0 - mask_v) + x * mask_v
            return x
        if tx is not None:
            out = tx.copy()
            out[..., :3] = _cc(out[..., :3])
            if ail:
                a = 0.2126 * out[..., 0] + 0.7152 * out[..., 1] + 0.0722 * out[..., 2]
            else:
                a = out[..., 3]
            if inv_a:
                a = 1.0 - a
            out[..., 3] = np.clip(a * amul + aadd, 0.0, 1.0)
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            rgb = _cc(np.array(cv[:3], dtype=np.float32)[None, :])[0]
            a = (0.2126 * float(rgb[0]) + 0.7152 * float(rgb[1]) + 0.0722 * float(rgb[2])) if ail else cv[3]
            if inv_a:
                a = 1.0 - a
            a = max(0.0, min(1.0, a * amul + aadd))
            res = ((float(rgb[0]), float(rgb[1]), float(rgb[2]), a), None)

    elif ename in ("ramp_rgb", "ramp_float"):
        rtype = str(arnold.AiNodeGetStr(node, "type") or "custom").lower() if _has("type") else "custom"
        wrap_mode = str(arnold.AiNodeGetStr(node, "wrap") or "clamp").lower() if _has("wrap") else "clamp"
        off_v = float(arnold.AiNodeGetFlt(node, "offset")) if _has("offset") else 0.0
        off_sc = float(arnold.AiNodeGetFlt(node, "offset_scale")) if _has("offset_scale") else 1.0
        iv, itx = 0.5, None
        if rtype == "custom":
            iv, itx = _eval_param_float("input", 0.5)
        else:
            r_res = min(bake_res, 256)
            u_g = np.linspace(0.0, 1.0, r_res, endpoint=False, dtype=np.float32) + (0.5 / r_res)
            v_g = np.linspace(0.0, 1.0, r_res, endpoint=False, dtype=np.float32) + (0.5 / r_res)
            if rtype == "u":
                coord = np.broadcast_to(u_g[None, :], (r_res, r_res))
            elif rtype == "v":
                coord = np.broadcast_to(v_g[:, None], (r_res, r_res))
            elif rtype == "diagonal":
                coord = 0.5 * (u_g[None, :] + v_g[:, None])
            elif rtype == "radial":
                coord = np.mod(np.arctan2(v_g[:, None] - 0.5, u_g[None, :] - 0.5) / (2.0 * math.pi), 1.0)
            elif rtype == "box":
                coord = np.clip(np.maximum(np.abs(u_g[None, :] - 0.5), np.abs(v_g[:, None] - 0.5)) * 2.0, 0.0, 1.0)
            else:
                coord = np.clip(np.hypot(u_g[None, :] - 0.5, v_g[:, None] - 0.5) * 2.0, 0.0, 1.0)
            coord = coord.astype(np.float32)
            itx = np.stack([coord, coord, coord, np.ones_like(coord)], axis=-1)
            iv = float(coord.mean())

        pos_arr = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(node, "position"), np.float32, 1) if _has("position") else None
        interp_arr = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(node, "interpolation"), np.uint32, 1) if _has("interpolation") else None
        if ename == "ramp_rgb":
            val_arr = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(node, "color"), np.float32, 3) if _has("color") else None
        else:
            va = _arnold_array_to_numpy(arnold, arnold.AiNodeGetArray(node, "value"), np.float32, 1) if _has("value") else None
            val_arr = np.stack([va, va, va], axis=-1) if va is not None else None
        if pos_arr is not None and val_arr is not None and len(pos_arr) > 0 and len(pos_arr) == len(val_arr):
            order = np.argsort(pos_arr)
            ps = pos_arr[order]
            vs = val_arr[order]
            interps = interp_arr[order] if (interp_arr is not None and len(interp_arr) == len(pos_arr)) else None
            # Fast identity check for ramp_float ([0,1]->[0,1])
            if ename == "ramp_float" and len(ps) == 2 and abs(ps[0]) < 1e-5 and abs(ps[1] - 1.0) < 1e-5 and abs(vs[0, 0]) < 1e-5 and abs(vs[1, 0] - 1.0) < 1e-5 and abs(off_v) < 1e-5:
                if itx is not None:
                    tc = np.clip(itx[..., 0], 0.0, 1.0).astype(np.float32)
                    out = np.stack([tc, tc, tc, np.ones_like(tc)], axis=-1)
                    m = float(tc.mean())
                    res = ((m, m, m, 1.0), out)
                else:
                    tc = max(0.0, min(1.0, iv))
                    res = ((tc, tc, tc, 1.0), None)
            else:
                def _eval_ramp(t_in):
                    t = t_in + off_v * off_sc
                    t = np.mod(t, 1.0) if wrap_mode == "periodic" else np.clip(t, 0.0, 1.0)
                    if interps is not None and np.all(interps == 0):
                        idx = np.clip(np.searchsorted(ps, t, side="right") - 1, 0, len(ps) - 1)
                        return vs[idx, 0].astype(np.float32), vs[idx, 1].astype(np.float32), vs[idx, 2].astype(np.float32)
                    r_o = np.interp(t, ps, vs[:, 0]).astype(np.float32)
                    g_o = np.interp(t, ps, vs[:, 1]).astype(np.float32)
                    b_o = np.interp(t, ps, vs[:, 2]).astype(np.float32)
                    return r_o, g_o, b_o
                if itx is not None:
                    r, g, b = _eval_ramp(itx[..., 0])
                    out = np.stack([r, g, b, np.ones_like(r)], axis=-1)
                    mean = out.mean(axis=(0, 1))
                    res = ((float(mean[0]), float(mean[1]), float(mean[2]), 1.0), out)
                else:
                    r, g, b = _eval_ramp(np.array([iv], dtype=np.float32))
                    res = ((float(r[0]), float(g[0]), float(b[0]), 1.0), None)
        else:
            res = ((iv, iv, iv, 1.0), itx)

    elif ename == "layer_rgba":
        layers = []
        any_tex_shape = None
        do_clamp = bool(arnold.AiNodeGetBool(node, "clamp")) if _has("clamp") else False
        for k in range(1, 9):
            en_p = f"enable{k}"
            if not _has(f"input{k}") or (_has(en_p) and not arnold.AiNodeGetBool(node, en_p)):
                continue
            in_v, in_t = _eval_param_rgba(f"input{k}", (0.0, 0.0, 0.0, 1.0))
            mx_v, mx_t = _eval_param_float(f"mix{k}", 1.0)
            op = str(arnold.AiNodeGetStr(node, f"operation{k}") or "over").lower() if _has(f"operation{k}") else "over"
            for cand in (in_t, mx_t):
                if cand is not None:
                    if any_tex_shape is None or (cand.shape[0] * cand.shape[1] > any_tex_shape[0] * any_tex_shape[1]):
                        any_tex_shape = cand.shape[:2]
            layers.append((k, in_v, in_t, mx_v, mx_t, op))

        def _blend_rgb_np(b, t, op):
            if op == "multiply":
                return b * t
            if op in ("plus", "add"):
                return b + t
            if op in ("minus", "subtract"):
                return np.maximum(b - t, 0.0)
            if op == "screen":
                return 1.0 - (1.0 - b) * (1.0 - t)
            if op == "darken":
                return np.minimum(b, t)
            if op == "lighten":
                return np.maximum(b, t)
            if op == "hard_light":
                # Matches Arnold layer_rgba hard_light (Maya layeredTexture Saturate -> mtoa hard_light)
                return np.where(b <= 0.5, 2.0 * b * t, 1.0 - 2.0 * (1.0 - b) * (1.0 - t))
            if op == "overlay":
                return np.where(b <= 0.5, 2.0 * b * t, 1.0 - 2.0 * (1.0 - b) * (1.0 - t))
            if op == "soft_light":
                return np.where(t <= 0.5, b - (1.0 - 2.0 * t) * b * (1.0 - b), b + (2.0 * t - 1.0) * (np.sqrt(np.maximum(b, 0.0)) - b))
            if op == "exclusion":
                return b + t - 2.0 * b * t
            if op == "difference":
                return np.abs(b - t)
            if op == "divide":
                return b / np.maximum(t, 1e-4)
            if op == "average":
                return 0.5 * (b + t)
            if op == "color_dodge":
                return np.where(t >= 0.9999, 1.0, np.minimum(1.0, b / np.maximum(1.0 - t, 1e-4)))
            if op == "color_burn":
                return np.where(t <= 1e-4, 0.0, 1.0 - np.minimum(1.0, (1.0 - b) / np.maximum(t, 1e-4)))
            return t

        if layers:
            if any_tex_shape is not None:
                acc = np.zeros((any_tex_shape[0], any_tex_shape[1], 4), dtype=np.float32)
                acc[..., 3] = 1.0
                for idx_l, (k, in_v, in_t, mx_v, mx_t, op) in enumerate(layers):
                    top = _to_grid(in_v, in_t, any_tex_shape)
                    a = np.clip(_match_2d(mx_t, any_tex_shape)[..., 0:1] if mx_t is not None else float(mx_v), 0.0, 1.0)
                    if op == "over":
                        eff_a = np.clip(a * top[..., 3:4], 0.0, 1.0)
                    else:
                        eff_a = a
                    if idx_l == 0:
                        acc[..., :3] = top[..., :3] * eff_a
                        acc[..., 3:4] = eff_a
                    else:
                        blended = _blend_rgb_np(acc[..., :3], top[..., :3], op)
                        acc[..., :3] = acc[..., :3] * (1.0 - eff_a) + blended * eff_a
                        acc[..., 3:4] = np.clip(acc[..., 3:4] + eff_a * (1.0 - acc[..., 3:4]), 0.0, 1.0)
                if do_clamp:
                    acc[..., :3] = np.clip(acc[..., :3], 0.0, 1.0)
                mean = acc.mean(axis=(0, 1))
                res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), acc)
            else:
                acc = np.array([0.0, 0.0, 0.0], dtype=np.float32)
                aa = 1.0
                for idx_l, (k, in_v, _, mx_v, _, op) in enumerate(layers):
                    top = np.array(in_v[:3], dtype=np.float32)
                    a = max(0.0, min(1.0, float(mx_v)))
                    eff_a = max(0.0, min(1.0, a * in_v[3])) if op == "over" else a
                    if idx_l == 0:
                        acc = top * eff_a
                        aa = eff_a
                    else:
                        blended = _blend_rgb_np(acc, top, op)
                        acc = acc * (1.0 - eff_a) + blended * eff_a
                        aa = min(1.0, aa + eff_a * (1.0 - aa))
                if do_clamp:
                    acc = np.clip(acc, 0.0, 1.0)
                res = ((float(acc[0]), float(acc[1]), float(acc[2]), float(aa)), None)

    elif ename in ("mix_rgba", "mix_rgb", "mix_float"):
        # An inactive branch can depend on unrelated UVs or vertex data.
        m_v, m_t = _eval_param_float("mix", 0.5)
        if m_t is None and m_v in (0.0, 1.0):
            res = _eval_param_rgba("input1" if m_v == 0 else "input2",
                                   (m_v, m_v, m_v, 1.0))
            eval_cache[nid] = res
            return res
        a_v, a_t = _eval_param_rgba("input1", (0.0, 0.0, 0.0, 1.0))
        b_v, b_t = _eval_param_rgba("input2", (1.0, 1.0, 1.0, 1.0))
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

    elif ename == "ambient_occlusion":
        # Open surfaces evaluate to 'white' (unoccluded) in Arnold AO; crevices get real GI shadows from DXR!
        # Falling through to (0,0,0) would invert via complement(AO) to 1.0 and multiply entire surfaces to black.
        res = _eval_param_rgba("white", (1.0, 1.0, 1.0, 1.0))

    elif ename == "curvature":
        res = ((0.0, 0.0, 0.0, 1.0), None)

    elif ename in ("facing_ratio", "fresnel"):
        res = ((0.5, 0.5, 0.5, 1.0), None)

    elif ename in ("noise", "cell_noise", "fractal"):
        if _has("color1") and _has("color2"):
            c1_v, _ = _eval_param_rgba("color1", (0.0, 0.0, 0.0, 1.0))
            c2_v, _ = _eval_param_rgba("color2", (1.0, 1.0, 1.0, 1.0))
            res = (tuple(0.5 * (c1_v[i] + c2_v[i]) for i in range(4)), None)
        else:
            res = ((0.5, 0.5, 0.5, 1.0), None)

    elif ename == "color_jitter":
        res = _eval_param_rgba("input", (0.5, 0.5, 0.5, 1.0))

    elif ename in ("divide", "min", "max", "pow"):
        a_v, a_t = _eval_param_rgba("input1" if _has("input1") else "base", (1.0, 1.0, 1.0, 1.0))
        b_v, b_t = _eval_param_rgba("input2" if _has("input2") else "exponent", (1.0, 1.0, 1.0, 1.0))
        if a_t is not None or b_t is not None:
            sh = a_t.shape[:2] if a_t is not None else b_t.shape[:2]
            ga = _to_grid(a_v, a_t, sh)
            gb = _to_grid(b_v, b_t, sh)
            if ename == "divide":
                out = ga / np.where(np.abs(gb) > 1e-5, gb, 1e-5)
            elif ename == "min":
                out = np.minimum(ga, gb)
            elif ename == "max":
                out = np.maximum(ga, gb)
            else:
                out = np.power(np.maximum(ga, 0.0), gb)
            out = out.astype(np.float32)
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            if ename == "divide":
                res = (tuple(a_v[i] / (b_v[i] if abs(b_v[i]) > 1e-5 else 1e-5) for i in range(4)), None)
            elif ename == "min":
                res = (tuple(min(a_v[i], b_v[i]) for i in range(4)), None)
            elif ename == "max":
                res = (tuple(max(a_v[i], b_v[i]) for i in range(4)), None)
            else:
                res = (tuple((max(a_v[i], 0.0) ** b_v[i]) for i in range(4)), None)

    elif ename == "clamp":
        cv, tx = _eval_param_rgba("input", (0.0, 0.0, 0.0, 1.0))
        lo = float(arnold.AiNodeGetFlt(node, "min")) if _has("min") else 0.0
        hi = float(arnold.AiNodeGetFlt(node, "max")) if _has("max") else 1.0
        if tx is not None:
            out = np.clip(tx, lo, hi).astype(np.float32)
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            res = (tuple(max(lo, min(hi, cv[i])) for i in range(4)), None)

    elif ename in ("float_to_rgb", "float_to_rgba"):
        rv, rt = _eval_param_float("r", 0.0)
        gv, gt = _eval_param_float("g", 0.0)
        bv, bt = _eval_param_float("b", 0.0)
        av, at = _eval_param_float("a", 1.0) if ename == "float_to_rgba" else (1.0, None)
        ref = next((t for t in (rt, gt, bt, at) if t is not None), None)
        if ref is not None:
            sh = ref.shape[:2]
            out = np.empty((sh[0], sh[1], 4), dtype=np.float32)
            for ci, (sv, st) in enumerate(((rv, rt), (gv, gt), (bv, bt), (av, at))):
                out[..., ci] = _match_2d(st, sh)[..., 0] if st is not None else sv
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            res = ((rv, gv, bv, av), None)

    elif ename == "rgb_to_rgba":
        cv, tx = _eval_param_rgba("input", (0.0, 0.0, 0.0, 1.0))
        av, at = _eval_param_float("a", 1.0)
        if tx is not None or at is not None:
            sh = tx.shape[:2] if tx is not None else at.shape[:2]
            out = _to_grid(cv, tx, sh).copy()
            out[..., 3] = _match_2d(at, sh)[..., 0] if at is not None else av
            mean = out.mean(axis=(0, 1))
            res = ((float(mean[0]), float(mean[1]), float(mean[2]), float(mean[3])), out)
        else:
            res = ((cv[0], cv[1], cv[2], av), None)

    elif ename == "rgba_to_float":
        cv, tx = _eval_param_rgba("input", (0.0, 0.0, 0.0, 1.0))
        mode = str(arnold.AiNodeGetStr(node, "mode") or "r").lower() if _has("mode") else "r"
        ch_map = {"r": 0, "g": 1, "b": 2, "a": 3}
        if mode in ch_map:
            res = _pick_channel(cv, tx, ch_map[mode])
        else:
            if tx is not None:
                if mode == "min":
                    v = np.minimum(np.minimum(tx[..., 0], tx[..., 1]), tx[..., 2])
                elif mode == "max":
                    v = np.maximum(np.maximum(tx[..., 0], tx[..., 1]), tx[..., 2])
                elif mode == "average":
                    v = (tx[..., 0] + tx[..., 1] + tx[..., 2]) / 3.0
                else:
                    v = 0.2126 * tx[..., 0] + 0.7152 * tx[..., 1] + 0.0722 * tx[..., 2]
                v = v.astype(np.float32)
                out = np.stack([v, v, v, v], axis=-1)
                m = float(v.mean())
                res = ((m, m, m, m), out)
            else:
                if mode == "min":
                    f = min(cv[0], cv[1], cv[2])
                elif mode == "max":
                    f = max(cv[0], cv[1], cv[2])
                elif mode == "average":
                    f = (cv[0] + cv[1] + cv[2]) / 3.0
                else:
                    f = 0.2126 * cv[0] + 0.7152 * cv[1] + 0.0722 * cv[2]
                res = ((f, f, f, f), None)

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
    # A projection's default color can itself be a texture. Never mistake it
    # for the projected image when walking opacity or normal-map inputs.
    inputs = ("input", "color", "input1", "base_color", "default_color")
    if ename == "uv_projection" and arnold.AiNodeEntryLookUpParameter(entry, "projection_color"):
        inputs = ("projection_color",)
    for inp in inputs:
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
        ck = (("proxy_uv_gradients", 1) if param_tag == "uv_gradients"
              else ("proxy_baked", asset_sig, sh_name, param_tag))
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

    def _eval_flt_param(p, default):
        """Evaluate float shader parameter, following linked Arnold nodes (returns (scalar, tex2d_or_None))."""
        if not _has(p):
            return float(default), None
        comp = c.c_int(-1)
        try:
            lk = arnold.AiNodeGetLink(shader_node, p, c.byref(comp))
            cidx = int(comp.value) if int(comp.value) in (0, 1, 2, 3) else 0
        except Exception:
            lk = arnold.AiNodeGetLink(shader_node, p)
            cidx = 0
        if lk:
            cv, tx = _eval_arnold_node(arnold, lk, base_dir, eval_cache)
            if tx is not None:
                ch = tx[..., cidx]
                out = np.stack([ch, ch, ch, ch], axis=-1).astype(np.float32)
                return float(cv[cidx]), out
            return float(cv[cidx]), None
        return float(arnold.AiNodeGetFlt(shader_node, p)), None

    def _norm_ior(raw_ior):
        """Map Arnold dielectric IOR to >= 1.0 while preserving exact Fresnel F0 for 0 < IOR < 1 (F0(1/n) == F0(n))."""
        if raw_ior <= 1e-4:
            return 1.0
        if raw_ior < 1.0:
            return 1.0 / max(raw_ior, 0.05)
        return raw_ior

    if ename in ("standard_surface", "aiStandardSurface", "MayaStandardSurface"):
        bc = _get_rgb("base_color", (0.8, 0.8, 0.8))
        m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc
        m.baseWeight = max(0.0, _eval_flt_param("base", 1.0)[0])
        sc = _get_rgb("specular_color", (1.0, 1.0, 1.0))
        m.specColor[0], m.specColor[1], m.specColor[2] = sc
        m.specWeight = max(0.0, _eval_flt_param("specular", 1.0)[0])
        m.specRoughness = max(0.02, _eval_flt_param("specular_roughness", 0.2)[0])
        m.specIOR = _norm_ior(_get_flt("specular_IOR", 1.5))
        m.metalness = max(0.0, min(1.0, _eval_flt_param("metalness", 0.0)[0]))
        m.diffRoughness = max(0.0, _eval_flt_param("diffuse_roughness", 0.0)[0])
        cc = _get_rgb("coat_color", (1.0, 1.0, 1.0))
        m.coatColor[0], m.coatColor[1], m.coatColor[2] = cc
        m.coatWeight = max(0.0, _eval_flt_param("coat", 0.0)[0])
        m.coatRoughness = max(0.01, _eval_flt_param("coat_roughness", 0.1)[0])
        m.coatIOR = _norm_ior(_get_flt("coat_IOR", 1.5))
        m.sssWeight = max(0.0, _eval_flt_param("subsurface", 0.0)[0])
        m.transmission = max(0.0, _eval_flt_param("transmission", 0.0)[0])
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
        m.thinFilmIOR = _norm_ior(_get_flt("thin_film_IOR", 1.5))
        m.transDispersion = max(0.0, _get_flt("transmission_dispersion", 0.0))
        if _has("thin_walled") and arnold.AiNodeGetBool(shader_node, "thin_walled"):
            m.flags |= 64
        op = _get_rgb("opacity", (1.0, 1.0, 1.0))
        m.opacity = max(0.0, min(1.0, (op[0] + op[1] + op[2]) / 3.0))
        ec = _get_rgb("emission_color", (1.0, 1.0, 1.0))
        m.emissionColor[0], m.emissionColor[1], m.emissionColor[2] = ec
        em_w_val, em_w_tx = _eval_flt_param("emission", 0.0)
        m.emissionWeight = max(0.0, em_w_val)

        # Base color (supports full Arnold shader graphs: layer_rgba, color_correct, uv_transform, image, ramp_rgb, etc.)
        bc_rgb, bc_tid = _apply_color_param("base_color", (0.8, 0.8, 0.8))
        m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc_rgb
        if bc_tid >= 0:
            m.baseTexIdx = bc_tid

        # Opacity texture (alpha cutout / foliage / procedural masks!)
        # The common scalar cutout can be connected independently to all three
        # RGB components. Following only the parent plug drops albedo.alpha.
        cutout = None
        eval_cache.pop("alpha_sources", None)
        if (_has("opacity") and arnold.AiNodeIsLinked(shader_node, "opacity")
                and not arnold.AiNodeGetLink(shader_node, "opacity")):
            links = []
            for channel in "rgb":
                component = c.c_int(-1)
                child = arnold.AiNodeGetLink(shader_node, "opacity." + channel, c.byref(component))
                if child:
                    links.append((int(c.cast(child, c.c_void_p).value), max(0, component.value)))
            if len(links) == 3 and len(set(links)) == 1 and links[0][1] < 4:
                cv, tx = _eval_arnold_node(arnold, child, base_dir, eval_cache)
                index = links[0][1]
                if tx is None:
                    cutout = max(0., min(1., cv[index]))
                elif np.min(tx[..., index]) >= 1.0:
                    cutout = 1.0
                else:
                    # Only the same raw PNG, sampled by this emission graph,
                    # may supply coverage for premultiplied mip filtering.
                    eval_cache["alpha_sources"] = {
                        key: rgba[..., 3:4] for key, rgba in eval_cache.get("raw_png", {}).items()
                        if rgba.shape == tx.shape and np.array_equal(rgba[..., 3], tx[..., index])
                    }
                    tid = _upload_baked_tex(np.repeat(tx[..., index:index+1], 4, axis=-1), "cutout")
                    if tid >= 0:
                        m.opacityTexIdx = tid
                        m.flags |= 1
                        cutout = 1.0
        of, _ = _arnold_find_image_file(arnold, shader_node, "opacity")
        if cutout is not None:
            m.opacity = cutout
        elif of:
            tid = _load_texture_file_for_proxy(of, "raw", base_dir)
            if tid >= 0:
                m.opacityTexIdx = tid
                m.opacity = 1.0
                m.flags |= 1  # alpha cutout
        elif _has("opacity") and arnold.AiNodeGetLink(shader_node, "opacity"):
            op_rgb, op_tid = _apply_color_param("opacity", (1.0, 1.0, 1.0))
            if op_tid >= 0:
                m.opacityTexIdx = op_tid
                m.opacity = 1.0
                m.flags |= 1
            else:
                m.opacity = max(0.0, min(1.0, (op_rgb[0] + op_rgb[1] + op_rgb[2]) / 3.0))

        # Subsurface color/texture
        if m.sssWeight > 1e-4:
            sc_rgb, sc_tid = _apply_color_param("subsurface_color", (1.0, 1.0, 1.0))
            m.sssColor[0], m.sssColor[1], m.sssColor[2] = sc_rgb
            if sc_tid >= 0:
                m.sssTexIdx = sc_tid

        # Emission weight texture and/or emission color texture (supports linked emission masks like luminance/layer_rgba!)
        spatial = False
        if (em_w_tx is None and m.emissionWeight > 1e-4 and "projection_mesh" in eval_cache
                and _has("emission_color")):
            source = arnold.AiNodeGetLink(shader_node, "emission_color")
            if source:
                from . import proxy_field
                spatial = proxy_field.apply(arnold, source, eval_cache, base_dir, _upload_baked_tex, m)
        if em_w_tx is not None:
            em_col_lk = arnold.AiNodeGetLink(shader_node, "emission_color") if _has("emission_color") else None
            if em_col_lk:
                ec_cv, ec_tx = _eval_arnold_node(arnold, em_col_lk, base_dir, eval_cache)
            else:
                ec_cv, ec_tx = (ec[0], ec[1], ec[2], 1.0), None
            sh_em = ec_tx.shape[:2] if (ec_tx is not None and ec_tx.shape[0] * ec_tx.shape[1] >= em_w_tx.shape[0] * em_w_tx.shape[1]) else em_w_tx.shape[:2]
            w_grid = np.maximum(_match_2d(em_w_tx, sh_em)[..., 0:1], 0.0)
            c_grid = np.maximum(_to_grid(ec_cv, ec_tx, sh_em), 0.0)
            em_comb = np.empty((sh_em[0], sh_em[1], 4), dtype=np.float32)
            em_comb[..., :3] = c_grid[..., :3] * w_grid
            em_comb[..., 3] = 1.0
            em_tid = _upload_baked_tex(em_comb, "emission_combined")
            if em_tid >= 0:
                m.emissionTexIdx = em_tid
                m.emissionColor[0], m.emissionColor[1], m.emissionColor[2] = 1.0, 1.0, 1.0
                m.emissionWeight = 1.0
            else:
                m.emissionColor[0], m.emissionColor[1], m.emissionColor[2] = max(0.0, ec_cv[0]), max(0.0, ec_cv[1]), max(0.0, ec_cv[2])
        elif m.emissionWeight > 1e-4 and not spatial:
            ec_rgb, ec_tid = _apply_color_param("emission_color", (1.0, 1.0, 1.0))
            m.emissionColor[0], m.emissionColor[1], m.emissionColor[2] = ec_rgb
            if ec_tid >= 0:
                m.emissionTexIdx = ec_tid

        # Match the path tracer's unlit test for emission-only surfaces.
        if (m.emissionWeight > 1e-4 and max(m.baseWeight, m.specWeight, m.metalness,
                m.coatWeight, m.transmission, m.sssWeight) <= 1e-4):
            m.flags |= 8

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
        m.baseWeight = _get_flt("base", 1.0)
        m.specWeight = _get_flt("specular", 0.3)
        m.specRoughness = max(0.05, _get_flt("specular_roughness", 0.3))
        bc_rgb, bc_tid = _apply_color_param("base_color", (0.8, 0.8, 0.8))
        m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc_rgb
        if bc_tid >= 0:
            m.baseTexIdx = bc_tid
    elif ename == "flat":
        bc_rgb, bc_tid = _apply_color_param("color", (0.7, 0.7, 0.7))
        m.baseWeight = 0.0
        m.emissionWeight = 1.0
        m.emissionColor[0], m.emissionColor[1], m.emissionColor[2] = bc_rgb
        if bc_tid >= 0:
            m.emissionTexIdx = bc_tid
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
        m.baseWeight = _get_flt("Kd", _get_flt("diffuse", 0.8))
        m.specWeight = 0.15
        m.specRoughness = 0.45
        cp_use = "Kd_color" if _has("Kd_color") else ("color" if _has("color") else None)
        if cp_use:
            bc_rgb, bc_tid = _apply_color_param(cp_use, (0.7, 0.7, 0.7))
            m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc_rgb
            if bc_tid >= 0:
                m.baseTexIdx = bc_tid
        if _has("opacity"):
            op = _get_rgb("opacity", (1.0, 1.0, 1.0))
            m.opacity = max(0.0, min(1.0, (op[0] + op[1] + op[2]) / 3.0))
            of, _ = _arnold_find_image_file(arnold, shader_node, "opacity")
            if of:
                tid = _load_texture_file_for_proxy(of, "raw", base_dir)
                if tid >= 0:
                    m.opacityTexIdx = tid
                    m.opacity = 1.0
                    m.flags |= 1
    else:
        # Generic fallback: probe base_color / color
        for cp in ("base_color", "color", "diffuse_color"):
            if _has(cp):
                bc_rgb, bc_tid = _apply_color_param(cp, (0.65, 0.65, 0.65))
                m.baseColor[0], m.baseColor[1], m.baseColor[2] = bc_rgb
                if bc_tid >= 0:
                    m.baseTexIdx = bc_tid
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


def _triangulate_ngon_earclip(pts_3d):
    """Triangulate a 3D simple (possibly concave / slit-hole) polygon of s >= 5 vertices.

    Returns None when the polygon is convex (caller uses O(n) fan), or a list of
    (i0, i1, i2) local corner index triples with consistent winding for concave polygons.
    """
    s = len(pts_3d)
    if s < 5:
        return None
    # Newell normal (exact even for concave polygons)
    nxt = np.roll(pts_3d, -1, axis=0)
    d = pts_3d - nxt
    sm = pts_3d + nxt
    nx = float(np.dot(d[:, 1], sm[:, 2]))
    ny = float(np.dot(d[:, 2], sm[:, 0]))
    nz = float(np.dot(d[:, 0], sm[:, 1]))
    ax, ay, az = abs(nx), abs(ny), abs(nz)
    if ax >= ay and ax >= az:
        px = pts_3d[:, 1].astype(np.float64)
        py = pts_3d[:, 2].astype(np.float64)
    elif ay >= az:
        px = pts_3d[:, 2].astype(np.float64)
        py = pts_3d[:, 0].astype(np.float64)
    else:
        px = pts_3d[:, 0].astype(np.float64)
        py = pts_3d[:, 1].astype(np.float64)

    # Orient 2D projection strictly CCW (positive shoelace signed area)
    px_nxt = np.roll(px, -1)
    py_nxt = np.roll(py, -1)
    area2 = float(np.dot(px, py_nxt) - np.dot(py, px_nxt))
    if abs(area2) < 1e-12:
        return None
    if area2 < 0.0:
        py = -py

    # Scale tolerance to polygon extent
    span = max(float(px.max() - px.min()), float(py.max() - py.min()), 1e-6)
    eps_area = 1e-9 * span * span
    eps_dup2 = 1e-12 * span * span

    # Fast convexity check: all corner cross products >= -eps_area -> convex -> fast fan
    px_prev = np.roll(px, 1)
    py_prev = np.roll(py, 1)
    px_next = np.roll(px, -1)
    py_next = np.roll(py, -1)
    crosses = (px - px_prev) * (py_next - py) - (py - py_prev) * (px_next - px)
    if float(crosses.min()) >= -eps_area:
        return None

    # Concave polygon: robust 2D ear-clipping (handles reflex corners & slit-connected holes)
    xs = px.tolist()
    ys = py.tolist()
    ring = list(range(s))
    tris = []

    def _pt_in_tri(vx, vy, ax_, ay_, bx_, by_, cx_, cy_):
        # Skip vertices coincident with triangle corners (critical for slit-connected holes)
        if ((vx - ax_) ** 2 + (vy - ay_) ** 2) <= eps_dup2:
            return False
        if ((vx - bx_) ** 2 + (vy - by_) ** 2) <= eps_dup2:
            return False
        if ((vx - cx_) ** 2 + (vy - cy_) ** 2) <= eps_dup2:
            return False
        c1 = (bx_ - ax_) * (vy - ay_) - (by_ - ay_) * (vx - ax_)
        if c1 < -eps_area:
            return False
        c2 = (cx_ - bx_) * (vy - by_) - (cy_ - by_) * (vx - bx_)
        if c2 < -eps_area:
            return False
        c3 = (ax_ - cx_) * (vy - cy_) - (ay_ - cy_) * (vx - cx_)
        return c3 >= -eps_area

    guard = s * s + 8
    while len(ring) > 3 and guard > 0:
        guard -= 1
        m = len(ring)
        ear_pos = -1
        best_area = -1.0
        for pass_idx in (0, 1):
            min_c = eps_area if pass_idx == 0 else -eps_area
            for ri in range(m):
                i0 = ring[(ri - 1) % m]
                i1 = ring[ri]
                i2 = ring[(ri + 1) % m]
                ax_, ay_ = xs[i0], ys[i0]
                bx_, by_ = xs[i1], ys[i1]
                cx_, cy_ = xs[i2], ys[i2]
                cr = (bx_ - ax_) * (cy_ - ay_) - (by_ - ay_) * (cx_ - ax_)
                if cr <= min_c:
                    continue
                blocked = False
                if pass_idx == 0:
                    for rj in range(m):
                        iv = ring[rj]
                        if iv == i0 or iv == i1 or iv == i2:
                            continue
                        if _pt_in_tri(xs[iv], ys[iv], ax_, ay_, bx_, by_, cx_, cy_):
                            blocked = True
                            break
                if not blocked:
                    ear_pos = ri
                    best_area = cr
                    break
            if ear_pos >= 0:
                break
        if ear_pos < 0:
            # Degenerate fallback: clip remaining ring from index 0
            for k in range(1, m - 1):
                tris.append((ring[0], ring[k], ring[k + 1]))
            return tris
        i0 = ring[(ear_pos - 1) % m]
        i1 = ring[ear_pos]
        i2 = ring[(ear_pos + 1) % m]
        if best_area > -eps_area:
            tris.append((i0, i1, i2))
        ring.pop(ear_pos)

    if len(ring) == 3:
        tris.append((ring[0], ring[1], ring[2]))
    return tris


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
    if (eval_cache is not None and "projection_limits" in eval_cache
            and sh_arr and arnold.AiArrayGetNumElements(sh_arr) == 1):
        eval_cache["projection_mesh"] = (pm_node, vlist, world_mat)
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
        n_pos = len(pos_w)
        for fi in ngons:
            o = int(offsets[fi])
            s = int(nsides_arr[fi])
            face_v = np.minimum(vidxs[o : o + s], n_pos - 1)
            ec_tris = _triangulate_ngon_earclip(pos_w[face_v])
            if ec_tris is not None:
                nt = len(ec_tris)
                if nt > 0:
                    ec_arr = np.asarray(ec_tris, dtype=np.uint32)
                    tri_c0_parts.append(o + ec_arr[:, 0])
                    tri_c1_parts.append(o + ec_arr[:, 1])
                    tri_c2_parts.append(o + ec_arr[:, 2])
                    tri_face_parts.append(np.full(nt, fi, dtype=np.uint32))
            else:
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

    # Build welded vertex table (deduplicating shared smooth (vidx, nidx, uvidx) corners cuts proxy RAM/VRAM by ~40%!)
    n_corners = len(vidxs)
    v_clamped = np.minimum(vidxs, len(pos_w) - 1)
    n_clamped = np.minimum(nidxs, len(norm_w) - 1) if has_norms else None
    u_clamped = np.minimum(uvidxs, len(uvlist) - 1) if has_uvs else None

    if has_norms and n_corners > len(pos_w):
        if has_uvs:
            if len(pos_w) < (1 << 21) and len(norm_w) < (1 << 21) and len(uvlist) < (1 << 21):
                wkey = (
                    (v_clamped.astype(np.uint64) << 42)
                    | (n_clamped.astype(np.uint64) << 21)
                    | u_clamped.astype(np.uint64)
                )
            else:
                wkey = np.ascontiguousarray(np.stack([v_clamped, n_clamped, u_clamped], axis=1), dtype=np.uint32).view(np.dtype((np.void, 12))).ravel()
        else:
            wkey = (v_clamped.astype(np.uint64) << 32) | n_clamped.astype(np.uint64)
        _, uniq_idx, inv_idx = np.unique(wkey, return_index=True, return_inverse=True)
        n_verts = len(uniq_idx)
        verts = np.zeros((n_verts, 10), dtype=np.float32)
        verts[:, 0:3] = pos_w[v_clamped[uniq_idx]]
        verts[:, 3:6] = norm_w[n_clamped[uniq_idx]]
        if has_uvs:
            uv = uvlist[u_clamped[uniq_idx]]
            verts[:, 6:8] = uv
            verts[:, 8:10] = uv
        source_vertices = v_clamped[uniq_idx]
        inv32 = inv_idx.astype(np.uint32, copy=False)
        c0 = inv32[c0]
        c1 = inv32[c1]
        c2 = inv32[c2]
    else:
        verts = np.zeros((n_corners, 10), dtype=np.float32)
        verts[:, 0:3] = pos_w[v_clamped]
        if has_norms:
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
            uv = uvlist[u_clamped]
            verts[:, 6:8] = uv
            verts[:, 8:10] = uv
        source_vertices = v_clamped

    if eval_cache is not None and "field_width" in eval_cache:
        width = eval_cache["field_width"]
        verts[:, 8] = source_vertices % width
        verts[:, 9] = 1 + source_vertices // width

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


def load_proxy_asset(raw_path, node_type="aiStandIn", frame_num=None, use_frame_ext=False, geom_path="", _mesh_uv=False):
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
    if _mesh_uv:
        cache_key += ("mesh_uv",)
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
        # Never fold a shared shader from just one of several mesh bounds.
        if not _mesh_uv and len(polymeshes) == 1 and not ginstances:
            eval_cache["projection_limits"] = []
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
            projection_limits=eval_cache.get("projection_limits", ()),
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
    nodes = cmds.ls(type=active_types, long=True, allPaths=True) or []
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


def sync_proxies_to_cpp(lib, *, signature=None):
    """Scan Maya scene for aiStandIn / gpuCache / mayaUsdProxyShape nodes, extract unique cached assets,
    and register them with C++ via rp_toon_rtx_proxy_* ABI. Returns number of active proxy nodes."""
    if lib is None or not hasattr(lib, "rp_toon_rtx_proxy_begin"):
        return 0

    # A membership refresh has just enumerated every DAG instance. Reuse
    # that exact list, including multiple paths to the same shape.
    if signature is not None:
        nodes = [rec[0] for rec in signature if rec[1] != 'instancer']
    else:
        existing_types = set(cmds.allNodeTypes() or ())
        active_types = [t for t in ("aiStandIn", "gpuCache", "mayaUsdProxyShape") if t in existing_types]
        nodes = (cmds.ls(type=active_types, long=True, allPaths=True) or []) if active_types else []
    lib.rp_toon_rtx_proxy_begin()
    if not nodes:
        lib.rp_toon_rtx_proxy_end()
        return 0

    cur_time = cmds.currentTime(q=True)
    uploaded_keys = set()
    registered_count = 0
    # A town can contain hundreds of copies of one ASS file on a network
    # share. Resolve and stat each distinct source only once in this pass.
    # Start fresh next sync so re-exports are still detected.
    resolved_sources = {}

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

        # Fast O(1) zero-copy reuse if C++ already holds this proxy asset (avoids keeping GBs in Python RAM!)
        source = (raw_path, fnum, use_fext)
        resolved = resolved_sources.get(source)
        if resolved is None:
            resolved_fast = _resolve_proxy_path(raw_path, frame_num=fnum, use_frame_ext=use_fext)
            ext_fast = os.path.splitext(resolved_fast)[1].lower() if resolved_fast else ""
            try:
                mtime_fast = os.stat(resolved_fast).st_mtime_ns if resolved_fast else 0
            except OSError:
                mtime_fast = 0
            fkey_fast = int(round(float(fnum))) if (fnum is not None and ext_fast in (".abc", ".usd", ".usda", ".usdc")) else 0
            resolved = (resolved_fast, mtime_fast, fkey_fast)
            resolved_sources[source] = resolved
        resolved_fast, mtime_fast, fkey_fast = resolved
        ckey_fast = (resolved_fast, mtime_fast, fkey_fast, str(gpath or ""))
        meta_cached = _PROXY_ASSET_CACHE.get(ckey_fast)
        mesh_uv = False
        if meta_cached is None:
            try:
                meta_cached = load_proxy_asset(raw_path, ntype, fnum, use_fext, gpath)
            except Exception:
                continue
            if meta_cached is None:
                continue
        limits = meta_cached.get("projection_limits")
        if limits:
            # Reuse at most two variants. A translated/scaled stand-in can
            # leave the solid band even when the asset itself is inside it.
            try:
                selection = om.MSelectionList()
                selection.add(node)
                transform = np.asarray(selection.getDagPath(0).inclusiveMatrix()).reshape(4, 4)
                mesh_uv = not _within_projection_limits(limits, transform)
            except (RuntimeError, TypeError, ValueError):
                mesh_uv = True
            if mesh_uv:
                ckey_fast += ("mesh_uv",)
                meta_cached = _PROXY_ASSET_CACHE.get(ckey_fast)
        akey_fast = "|".join(str(x) for x in ckey_fast)
        reused_cpp = False
        if (
            meta_cached is not None
            and hasattr(lib, "rp_toon_rtx_proxy_reuse_asset")
            and lib.rp_toon_rtx_proxy_reuse_asset(akey_fast.encode("utf-8"))
        ):
            reused_cpp = True
            asset = meta_cached
            uploaded_keys.add(akey_fast)
        elif meta_cached is not None and meta_cached.get("verts") is not None:
            asset = meta_cached
        else:
            if meta_cached is not None and meta_cached.get("verts") is None:
                _PROXY_ASSET_CACHE.pop(ckey_fast, None)
            try:
                asset = load_proxy_asset(
                    raw_path,
                    node_type=ntype,
                    frame_num=fnum,
                    use_frame_ext=use_fext,
                    geom_path=gpath,
                    _mesh_uv=mesh_uv,
                )
            except Exception:
                asset = None
        if asset is None:
            continue

        akey = asset["key"]
        if not reused_cpp and akey not in uploaded_keys:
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
            # Release heavy Python NumPy buffers once C++ owns the packed 28B asset (saves GBs of RAM!)
            if hasattr(lib, "rp_toon_rtx_proxy_reuse_asset") and int(v.shape[0]) > 200000:
                _PROXY_ASSET_CACHE[ckey_fast] = dict(
                    key=akey,
                    verts=None,
                    num_mats=asset["num_mats"],
                    has_internal_shaders=asset["has_internal_shaders"],
                    projection_limits=asset["projection_limits"],
                )

        # Find optional Maya ShadingEngine connected to this proxy shape
        sg_name = ""
        try:
            sgs = cmds.listConnections(node, type="shadingEngine") or []
            if sgs:
                sg_name = sgs[0]
        except Exception:
            sg_name = ""

        force_maya_shader = 1 if ((override_sh or not asset["has_internal_shaders"]) and bool(sg_name)) else 0
        lib.rp_toon_rtx_proxy_add_node(
            node.encode("utf-8"),
            akey.encode("utf-8"),
            sg_name.encode("utf-8"),
            force_maya_shader,
        )
        registered_count += 1

    lib.rp_toon_rtx_proxy_end()
    return registered_count
