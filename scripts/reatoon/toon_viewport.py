"""Real-time Arnold aiToon surface shading bridge for ReaPencil Preview (reaPencilPreview).

Extracts direct aiToon and studio layered aiMatte/aiLayerRgba networks into GPU material
buckets driven by the C++ MRenderOverride (reaPencilToon.mll). Avoids MtoA drawdb conflicts
completely; ReaPencil retains exclusive responsibility for outlines.
"""
from __future__ import annotations

import ctypes as c
import hashlib
import math
import os
from pathlib import Path

import numpy as np
from maya import cmds, utils
from maya.api import OpenMaya as om
from maya.api import OpenMayaRender as omr

OPTION = 'reaPencilPreviewAiToon'
SHADOW_OPTION = 'reaPencilPreviewAiToonShadows'
SHADOW_RES_OPTION = 'reaPencilPreviewAiToonShadowRes'
NAME = 'reaPencilPreview'
RAMP_WIDTH = 512
DEFAULT_TEX_RES = 512

_library = None
_plugin = None
_dirty = True
_pending_helper = False
_callbacks = []
_node_callbacks = []
_watchers_stale = True
_tex_cache = {}       # signature -> (tex_id, revision)
_file_raw_cache = {}   # (path, cs, mtime) -> (H, W, 4) float32
_subgraph_cache = {}   # signature -> (const_rgb, rgba_2d_or_None)
_next_tex_id = 0
_tex_revision = 1
_last_summary = {}

_IGNORED_ATTRS = frozenset((
    'caching', 'frozen', 'nodeState', 'isHistoricallyInteresting', 'binMembership',
    'message', 'outColor', 'outColorR', 'outColorG', 'outColorB', 'outAlpha',
    'outTransparency', 'outValue', 'hardwareShader', 'swatch', 'hyperLayout',
))

_TOON_NODE_TYPES = (
    'aiToon', 'aiLayerRgba', 'aiLayerShader', 'aiMatte', 'aiRampRgb',
    'layeredTexture', 'remapHsv', 'remapColor', 'reverse', 'ramp', 'file',
    'place2dTexture', 'projection', 'place3dTexture', 'samplerInfo', 'shadingEngine',
)


def enabled():
    return bool(cmds.optionVar(q=OPTION)) if cmds.optionVar(exists=OPTION) else True


def shadows_enabled():
    return bool(cmds.optionVar(q=SHADOW_OPTION)) if cmds.optionVar(exists=SHADOW_OPTION) else True


def shadow_resolution():
    if cmds.optionVar(exists=SHADOW_RES_OPTION):
        v = int(cmds.optionVar(q=SHADOW_RES_OPTION))
        if v in (1024, 2048, 4096):
            return v
    return 2048


def set_enabled(value):
    cmds.optionVar(intValue=(OPTION, int(bool(value))))
    if _library is not None:
        _library.rp_toon_set_enabled(int(bool(value)))
    mark_dirty()


def set_shadows_enabled(value):
    cmds.optionVar(intValue=(SHADOW_OPTION, int(bool(value))))
    if _library is not None:
        _library.rp_toon_set_shadows_enabled(int(bool(value)))


def set_shadow_resolution(res):
    res = int(res)
    if res not in (1024, 2048, 4096):
        res = 4096
    cmds.optionVar(intValue=(SHADOW_RES_OPTION, res))
    if _library is not None:
        _library.rp_toon_set_shadow_res(res)


def mark_dirty(*_):
    global _dirty
    _dirty = True
    if _library is not None:
        _library.rp_toon_set_python_dirty(1)


def _invalidate_shadows(*_):
    if _library is not None:
        _library.rp_toon_invalidate_shadows()


def release_gpu(*_):
    """Release all GPU textures, shadow map, shaders, and CPU caches (e.g. renderer switch / scene change)."""
    global _dirty, _watchers_stale, _next_tex_id, _tex_revision
    _dirty = True
    _watchers_stale = True
    _tex_cache.clear()
    _file_raw_cache.clear()
    _subgraph_cache.clear()
    _next_tex_id = 0
    _tex_revision += 1
    if _library is not None and hasattr(_library, 'rp_toon_release_gpu'):
        _library.rp_toon_release_gpu()
    elif _library is not None:
        _library.rp_toon_set_python_dirty(1)
        _library.rp_toon_invalidate_shadows()


def _scene_reset(*_):
    release_gpu()


def _node_added_or_removed(node, *_):
    global _dirty, _watchers_stale
    try:
        t = om.MFnDependencyNode(node).typeName
    except RuntimeError:
        mark_dirty()
        _watchers_stale = True
        return
    if t in _TOON_NODE_TYPES or t == 'mesh':
        if t == 'mesh' and _is_internal_preview_geom(node):
            return
        mark_dirty()
        _watchers_stale = True


_sg_snapshots = {}
_pending_sg_handles = []
_sg_flush_scheduled = False


def _is_internal_preview_geom(obj):
    from . import viewport
    return viewport._is_internal_preview_geom(obj)


def _sg_real_members(sg_obj):
    from . import viewport
    return viewport._sg_real_members(sg_obj)


def _flush_sg_checks():
    global _sg_flush_scheduled
    _sg_flush_scheduled = False
    handles = _pending_sg_handles[:]
    _pending_sg_handles.clear()
    changed = False
    seen = set()
    for handle in handles:
        try:
            if not handle.isValid() or not handle.isAlive():
                changed = True
                continue
            key = handle.hashCode()
            if key in seen:
                continue
            seen.add(key)
            sg_obj = handle.object()
            if sg_obj.hasFn(om.MFn.kShadingEngine):
                prev = _sg_snapshots.get(key)
                cur = _sg_real_members(sg_obj)
                if prev is not None and cur is not None and cur == prev:
                    continue
                if cur is not None:
                    _sg_snapshots[key] = cur
            changed = True
        except RuntimeError:
            changed = True
    if changed:
        mark_dirty()
        try:
            cmds.refresh()
        except Exception:
            pass


def _on_sg_members_modified(sg_obj, *_):
    global _sg_flush_scheduled
    # Never call MFnSet.getMembers() synchronously inside addSetMembersModifiedCallback:
    # Maya fires this mid-`sets -e -fe`, and querying getMembers() here causes Maya to drop
    # per-face assignments on multi-shader meshes. Defer snapshot diffing until after `sets`.
    if cmds.about(batch=True):
        mark_dirty()
        return
    try:
        _pending_sg_handles.append(om.MObjectHandle(sg_obj))
    except RuntimeError:
        mark_dirty()
        return
    if not _sg_flush_scheduled:
        _sg_flush_scheduled = True
        utils.executeDeferred(_flush_sg_checks)


def _attr_changed(msg, plug, other_plug=None, *_):
    flags = (
        om.MNodeMessage.kAttributeSet
        | om.MNodeMessage.kConnectionMade
        | om.MNodeMessage.kConnectionBroken
        | om.MNodeMessage.kAttributeArrayAdded
        | om.MNodeMessage.kAttributeArrayRemoved
    )
    if not (msg & flags):
        return
    try:
        attr_name = plug.partialName(useLongNames=True).split('.')[0].split('[')[0]
        if attr_name in _IGNORED_ATTRS:
            return
        node_obj = plug.node()
        if node_obj.hasFn(om.MFn.kShadingEngine) and attr_name in ('dagSetMembers', 'dnSetMembers', 'groupNodes', 'memberWireframeColor'):
            # Never call MFnSet.getMembers() synchronously inside addAttributeChangedCallback:
            # Maya's `sets -e -fe` splits whole-mesh assignments into per-face groupParts mid-command,
            # and querying getMembers() here corrupts the active `sets` command with
            # "Error while parsing arguments". Membership edits are safely tracked by
            # MObjectSetMessage.addSetMembersModifiedCallback (_on_sg_members_modified).
            return
    except Exception:
        pass
    global _watchers_stale
    mark_dirty()
    if msg & (om.MNodeMessage.kConnectionMade | om.MNodeMessage.kConnectionBroken):
        _watchers_stale = True


def _remove_callbacks(cb_list):
    while cb_list:
        cid = cb_list.pop()
        try:
            om.MMessage.removeCallback(cid)
        except RuntimeError:
            pass


def _start_scene_callbacks():
    if _callbacks:
        return
    _callbacks.append(om.MDGMessage.addNodeAddedCallback(_node_added_or_removed, 'dependNode'))
    _callbacks.append(om.MDGMessage.addNodeRemovedCallback(_node_added_or_removed, 'dependNode'))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeOpen, release_gpu))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeNew, release_gpu))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kAfterOpen, _scene_reset))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kAfterNew, _scene_reset))
    _callbacks.append(om.MEventMessage.addEventCallback('Undo', _invalidate_shadows))
    _callbacks.append(om.MEventMessage.addEventCallback('Redo', _invalidate_shadows))
    _callbacks.append(om.MEventMessage.addEventCallback('timeChanged', _invalidate_shadows))
    _callbacks.append(om.MEventMessage.addEventCallback('DragRelease', _invalidate_shadows))


def _watch_toon_nodes():
    global _watchers_stale
    _remove_callbacks(_node_callbacks)
    _sg_snapshots.clear()
    seen = set()
    existing_types = set(cmds.allNodeTypes() or [])
    for ntype in _TOON_NODE_TYPES:
        if ntype not in existing_types:
            continue
        for name in cmds.ls(type=ntype) or []:
            try:
                sel = om.MSelectionList()
                sel.add(name)
                obj = sel.getDependNode(0)
                key = om.MObjectHandle(obj).hashCode()
                if key in seen:
                    continue
                seen.add(key)
                _node_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj, _attr_changed))
                if obj.hasFn(om.MFn.kSet):
                    if obj.hasFn(om.MFn.kShadingEngine):
                        snap = _sg_real_members(obj)
                        if snap is not None:
                            _sg_snapshots[key] = snap
                    _node_callbacks.append(om.MObjectSetMessage.addSetMembersModifiedCallback(obj, _on_sg_members_modified))
            except RuntimeError:
                continue
    _watchers_stale = False


def _bind_abi(lib):
    lib.rp_toon_set_shader.argtypes = [c.c_char_p]
    lib.rp_toon_set_shader.restype = None
    lib.rp_toon_set_enabled.argtypes = [c.c_int]
    lib.rp_toon_set_enabled.restype = None
    lib.rp_toon_get_enabled.argtypes = []
    lib.rp_toon_get_enabled.restype = c.c_int
    lib.rp_toon_set_shadows_enabled.argtypes = [c.c_int]
    lib.rp_toon_set_shadows_enabled.restype = None
    lib.rp_toon_get_shadows_enabled.argtypes = []
    lib.rp_toon_get_shadows_enabled.restype = c.c_int
    lib.rp_toon_set_shadow_res.argtypes = [c.c_uint]
    lib.rp_toon_set_shadow_res.restype = None
    lib.rp_toon_set_python_dirty.argtypes = [c.c_int]
    lib.rp_toon_set_python_dirty.restype = None
    lib.rp_toon_invalidate_shadows.argtypes = []
    lib.rp_toon_invalidate_shadows.restype = None
    lib.rp_toon_set_multipass.argtypes = [c.c_int]
    lib.rp_toon_set_multipass.restype = None
    lib.rp_toon_set_alpha_mode.argtypes = [c.c_int]
    lib.rp_toon_set_alpha_mode.restype = None
    lib.rp_toon_frames.argtypes = []
    lib.rp_toon_frames.restype = c.c_uint
    lib.rp_toon_shadow_renders.argtypes = []
    lib.rp_toon_shadow_renders.restype = c.c_uint
    lib.rp_toon_mixed_batches.argtypes = []
    lib.rp_toon_mixed_batches.restype = c.c_uint
    lib.rp_toon_bucket_count.argtypes = []
    lib.rp_toon_bucket_count.restype = c.c_uint
    lib.rp_toon_light_count.argtypes = []
    lib.rp_toon_light_count.restype = c.c_int
    lib.rp_toon_get_light.argtypes = [c.c_int, c.POINTER(c.c_float), c.POINTER(c.c_float)]
    lib.rp_toon_get_light.restype = c.c_int
    lib.rp_toon_last_error.argtypes = []
    lib.rp_toon_last_error.restype = c.c_char_p
    lib.rp_toon_set_texture.argtypes = [c.c_uint, c.c_void_p, c.c_uint, c.c_uint, c.c_uint]
    lib.rp_toon_set_texture.restype = None
    if hasattr(lib, 'rp_toon_set_texture_r8'):
        lib.rp_toon_set_texture_r8.argtypes = [c.c_uint, c.c_void_p, c.c_uint, c.c_uint, c.c_uint]
        lib.rp_toon_set_texture_r8.restype = None
    if hasattr(lib, 'rp_toon_release_gpu'):
        lib.rp_toon_release_gpu.argtypes = []
        lib.rp_toon_release_gpu.restype = None
    lib.rp_toon_begin.argtypes = []
    lib.rp_toon_begin.restype = None
    lib.rp_toon_set_non_toon.argtypes = [c.c_char_p]
    lib.rp_toon_set_non_toon.restype = None
    lib.rp_toon_add_bucket.argtypes = [
        c.c_char_p,
        c.c_int,
        c.c_float, c.POINTER(c.c_float), c.c_float,
        c.POINTER(c.c_float), c.c_float, c.c_int,
        c.c_float, c.POINTER(c.c_float), c.c_float, c.c_float,
        c.c_float, c.POINTER(c.c_float), c.c_float, c.c_float,
        c.c_float, c.POINTER(c.c_float), c.c_int,
        c.c_int, c.c_int, c.c_int, c.c_int,
        c.c_char_p,
    ]
    lib.rp_toon_add_bucket.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_last_bucket_extra'):
        lib.rp_toon_set_last_bucket_extra.argtypes = [c.c_int, c.c_int, c.c_int]
        lib.rp_toon_set_last_bucket_extra.restype = None
    if hasattr(lib, 'rp_toon_set_last_bucket_v2'):
        lib.rp_toon_set_last_bucket_v2.argtypes = [c.c_int, c.c_int, c.c_int, c.c_int, c.c_int, c.POINTER(c.c_double)]
        lib.rp_toon_set_last_bucket_v2.restype = None
    if hasattr(lib, 'rp_toon_set_last_bucket_spec_aniso'):
        lib.rp_toon_set_last_bucket_spec_aniso.argtypes = [c.c_float, c.c_float]
        lib.rp_toon_set_last_bucket_spec_aniso.restype = None
    lib.rp_toon_end.argtypes = []
    lib.rp_toon_end.restype = None
    lib.rp_toon_verify_shader.argtypes = [c.c_char_p]
    lib.rp_toon_verify_shader.restype = c.c_int


def register():
    """Load reaPencilToon.mll and register the C++ reaPencilPreview MRenderOverride.

    Returns True if native toon override is active, False to fall back to Python Preview.
    """
    global _library, _plugin, _dirty, _watchers_stale
    if _library is not None:
        return True
    try:
        api = omr.MRenderer.drawAPI()
        if api not in (omr.MRenderer.kNone, omr.MRenderer.kOpenGLCoreProfile):
            return False
    except Exception:
        pass
    root = Path(__file__).resolve().parents[2]
    mll = root / 'plug-ins' / str(cmds.about(version=True)) / 'reaPencilToon.mll'
    shader = Path(__file__).resolve().parent / 'shaders' / 'ai_toon_surface.ogsfx'
    if not mll.is_file() or not shader.is_file():
        return False
    try:
        loaded = cmds.loadPlugin(str(mll), quiet=True)
        _plugin = loaded[0] if loaded else mll.stem
        cmds.pluginInfo(_plugin, e=True, autoload=False)
        lib = c.CDLL(str(mll))
        _bind_abi(lib)
        lib.rp_toon_set_shader(str(shader).encode('utf-8'))
        lib.rp_toon_set_enabled(int(enabled()))
        lib.rp_toon_set_shadows_enabled(int(shadows_enabled()))
        lib.rp_toon_set_shadow_res(int(shadow_resolution()))
        _library = lib
        _dirty = True
        _watchers_stale = True
        _start_scene_callbacks()
        return True
    except Exception:
        if _plugin:
            try:
                cmds.unloadPlugin(_plugin)
            except Exception:
                pass
        _plugin = None
        _library = None
        return False


def unregister():
    global _library, _plugin, _dirty, _watchers_stale
    _remove_callbacks(_callbacks)
    _remove_callbacks(_node_callbacks)
    _tex_cache.clear()
    _file_raw_cache.clear()
    _subgraph_cache.clear()
    if _plugin:
        try:
            cmds.unloadPlugin(_plugin)
        except Exception:
            pass
    _plugin = None
    _library = None
    _dirty = True
    _watchers_stale = True


def active():
    return _library is not None


# --- Shader Graph Helpers ---

def _attr_exists(node, attr):
    if '[' in attr or '.' in attr:
        try:
            return bool(cmds.objExists(f'{node}.{attr}'))
        except Exception:
            return False
    try:
        return bool(cmds.attributeQuery(attr, node=node, exists=True))
    except Exception:
        return False


def _get_float(node, attr, default=0.0):
    if not _attr_exists(node, attr):
        return float(default)
    try:
        v = cmds.getAttr(f'{node}.{attr}')
        if isinstance(v, (list, tuple)):
            v = v[0]
            if isinstance(v, (list, tuple)):
                v = v[0]
        return float(v)
    except Exception:
        return float(default)


def _get_bool(node, attr, default=False):
    if not _attr_exists(node, attr):
        return bool(default)
    try:
        return bool(cmds.getAttr(f'{node}.{attr}'))
    except Exception:
        return bool(default)


def _get_rgb(node, attr, default=(0.0, 0.0, 0.0)):
    if not _attr_exists(node, attr):
        return tuple(float(x) for x in default)
    try:
        v = cmds.getAttr(f'{node}.{attr}')
        if isinstance(v, (list, tuple)) and len(v) == 1 and isinstance(v[0], (list, tuple)):
            v = v[0]
        if isinstance(v, (list, tuple)) and len(v) >= 3:
            return (float(v[0]), float(v[1]), float(v[2]))
    except Exception:
        pass
    return tuple(float(x) for x in default)


def _source_node(node, *attrs):
    for attr in attrs:
        if not _attr_exists(node, attr):
            continue
        conns = cmds.listConnections(f'{node}.{attr}', source=True, destination=False, plugs=True) or []
        if conns:
            src_node, src_plug = conns[0].split('.', 1)
            return src_node, src_plug
    return None, None


_SRGB_U8_LUT = np.where(
    np.arange(256, dtype=np.float32) / 255.0 <= 0.04045,
    (np.arange(256, dtype=np.float32) / 255.0) / 12.92,
    np.power((np.arange(256, dtype=np.float32) / 255.0 + 0.055) / 1.055, 2.4),
).astype(np.float32)

_LINEAR_U8_LUT = (np.arange(256, dtype=np.float32) / 255.0).astype(np.float32)


def _srgb_to_linear(arr):
    a = np.clip(arr, 0.0, 1.0).astype(np.float32)
    return np.where(a <= 0.04045, a / 12.92, np.power((a + 0.055) / 1.055, 2.4)).astype(np.float32)


_REC709_TO_ACESCG = np.array([
    [0.6130974024, 0.3395231462, 0.0473794514],
    [0.0701937225, 0.9163538791, 0.0134523985],
    [0.0206155929, 0.1095697729, 0.8698146342],
], dtype=np.float32)


def _is_acescg_workspace():
    try:
        if not cmds.colorManagementPrefs(q=True, cmEnabled=True):
            return False
        rs = (cmds.colorManagementPrefs(q=True, renderingSpaceName=True) or '').lower()
        return 'acescg' in rs
    except Exception:
        return False


def _upload_texture_array(rgba_f32, cache_key):
    """Upload an (H, W, 4) float32 RGBA array to C++ texture slot, deduplicated by key."""
    global _next_tex_id, _tex_revision
    if _library is None:
        return -1
    existing = _tex_cache.get(cache_key)
    if existing is not None:
        return existing[0]
    tex_id = _next_tex_id
    if tex_id >= 512:
        tex_id = 0
        _tex_cache.clear()
        _next_tex_id = 0
    _next_tex_id = tex_id + 1
    rev = _tex_revision
    _tex_revision += 1

    arr = np.ascontiguousarray(rgba_f32, dtype=np.float32)
    h, w = arr.shape[0], arr.shape[1]
    _library.rp_toon_set_texture(tex_id, arr.ctypes.data, w, h, rev)
    _tex_cache[cache_key] = (tex_id, rev)
    return tex_id


def _upload_mask_r8_array(mask_f32_2d, cache_key):
    """Upload a 2D [0,1] opacity mask as single-channel R8_UNORM (8x less VRAM than RGBA16F)."""
    global _next_tex_id, _tex_revision
    if _library is None:
        return -1
    existing = _tex_cache.get(cache_key)
    if existing is not None:
        return existing[0]
    if not hasattr(_library, 'rp_toon_set_texture_r8'):
        rgba = np.ones((mask_f32_2d.shape[0], mask_f32_2d.shape[1], 4), dtype=np.float32)
        rgba[..., :4] = np.clip(mask_f32_2d[..., None], 0.0, 1.0)
        return _upload_texture_array(rgba, cache_key)
    tex_id = _next_tex_id
    if tex_id >= 512:
        tex_id = 0
        _tex_cache.clear()
        _next_tex_id = 0
    _next_tex_id = tex_id + 1
    rev = _tex_revision
    _tex_revision += 1

    u8 = np.ascontiguousarray(np.round(np.clip(mask_f32_2d, 0.0, 1.0) * 255.0).astype(np.uint8))
    h, w = u8.shape[0], u8.shape[1]
    _library.rp_toon_set_texture_r8(tex_id, u8.ctypes.data, w, h, rev)
    _tex_cache[cache_key] = (tex_id, rev)
    return tex_id


def _eval_1d_ramp_entries(entries, n=RAMP_WIDTH):
    """Evaluate sorted [(pos, (r,g,b), interp)] stops into an (n, 3) float32 LUT.

    interp: 0=None/Constant, 1=Linear, 2=Smooth/ExpUp, 3=Spline/Smooth
    """
    if not entries:
        t = np.linspace(0.0, 1.0, n, dtype=np.float32)
        return np.stack([t, t, t], axis=-1)
    entries = sorted(entries, key=lambda e: e[0])
    t = np.linspace(0.0, 1.0, n, dtype=np.float32)
    out = np.zeros((n, 3), dtype=np.float32)

    p0, c0, _ = entries[0]
    out[t <= p0] = c0
    pn, cn, _ = entries[-1]
    out[t >= pn] = cn

    for i in range(len(entries) - 1):
        pa, ca, interp = entries[i]
        pb, cb, _ = entries[i + 1]
        mask = (t >= pa) & (t < pb)
        if not np.any(mask):
            continue
        if pb <= pa + 1e-7 or interp == 0:
            out[mask] = ca
        else:
            u = (t[mask] - pa) / (pb - pa)
            if interp >= 2:
                # Smoothstep / cubic Hermite approximation
                u = u * u * (3.0 - 2.0 * u)
            ca_arr = np.asarray(ca, dtype=np.float32)
            cb_arr = np.asarray(cb, dtype=np.float32)
            out[mask] = ca_arr[None, :] * (1.0 - u[:, None]) + cb_arr[None, :] * u[:, None]
    return out


def _extract_ramp_lut(node, remap_hsv_node=None):
    """Extract a 1D tonemap LUT from an aiRampRgb or Maya ramp node and upload it."""
    if not node or not cmds.objExists(node):
        return -1
    ntype = cmds.nodeType(node)
    entries = []

    if ntype == 'aiRampRgb':
        ramp_attr = 'ramp' if _attr_exists(node, 'ramp') else 'aiRamp'
        indices = cmds.getAttr(f'{node}.{ramp_attr}', multiIndices=True) or []
        for idx in indices:
            pos = _get_float(node, f'{ramp_attr}[{idx}].{ramp_attr}_Position',
                             _get_float(node, f'{ramp_attr}[{idx}].aiRampp', 0.0))
            col = _get_rgb(node, f'{ramp_attr}[{idx}].{ramp_attr}_Color',
                           _get_rgb(node, f'{ramp_attr}[{idx}].aiRampcv', (0.0, 0.0, 0.0)))
            interp = int(_get_float(node, f'{ramp_attr}[{idx}].{ramp_attr}_Interp',
                                    _get_float(node, f'{ramp_attr}[{idx}].aiRampi', 1.0)))
            entries.append((pos, col, interp))
    elif ntype == 'ramp':
        interp_mode = int(_get_float(node, 'interpolation', 1.0))
        # Maya ramp interpolation: 0=None, 1=Linear, 4=Smooth
        mapped = 0 if interp_mode == 0 else (1 if interp_mode == 1 else 2)
        indices = cmds.getAttr(f'{node}.colorEntryList', multiIndices=True) or []
        for idx in indices:
            pos = _get_float(node, f'colorEntryList[{idx}].position', 0.0)
            col = _get_rgb(node, f'colorEntryList[{idx}].color', (0.0, 0.0, 0.0))
            entries.append((pos, col, mapped))
    else:
        return -1

    if not entries:
        return -1

    remap_sig = _remap_hsv_sig(remap_hsv_node) if remap_hsv_node else None
    key = ('ramp', ntype, tuple((round(p, 5), tuple(round(v, 5) for v in col), it) for p, col, it in sorted(entries)), remap_sig)
    existing = _tex_cache.get(key)
    if existing is not None:
        return existing[0]

    lut_rgb = _eval_1d_ramp_entries(entries, RAMP_WIDTH)
    if remap_hsv_node and cmds.objExists(remap_hsv_node):
        lut_rgb = _apply_remap_hsv_rgb(remap_hsv_node, lut_rgb)
    rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
    rgba[0, :, :3] = lut_rgb
    return _upload_texture_array(rgba, key)


def _decode_u8_rgba_to_linear(u8_rgba, cs, acescg):
    """Fast LUT-based uint8 RGBA -> float32 linear (and optional ACEScg) conversion."""
    h, w, _ = u8_rgba.shape
    arr = np.empty((h, w, 4), dtype=np.float32)
    if 'srgb' in cs:
        r = _SRGB_U8_LUT[u8_rgba[..., 0]]
        g = _SRGB_U8_LUT[u8_rgba[..., 1]]
        b = _SRGB_U8_LUT[u8_rgba[..., 2]]
        if acescg and 'acescg' not in cs:
            m = _REC709_TO_ACESCG
            arr[..., 0] = m[0, 0] * r + m[0, 1] * g + m[0, 2] * b
            arr[..., 1] = m[1, 0] * r + m[1, 1] * g + m[1, 2] * b
            arr[..., 2] = m[2, 0] * r + m[2, 1] * g + m[2, 2] * b
        else:
            arr[..., 0] = r
            arr[..., 1] = g
            arr[..., 2] = b
        arr[..., 3] = _LINEAR_U8_LUT[u8_rgba[..., 3]]
    else:
        arr[..., 0] = _LINEAR_U8_LUT[u8_rgba[..., 0]]
        arr[..., 1] = _LINEAR_U8_LUT[u8_rgba[..., 1]]
        arr[..., 2] = _LINEAR_U8_LUT[u8_rgba[..., 2]]
        arr[..., 3] = _LINEAR_U8_LUT[u8_rgba[..., 3]]
    return arr


def _decode_image_worker(path_str, cs, acescg):
    """Thread-safe fast image decoder using Qt QImage (PNG/JPG/TGA/TIF/BMP); returns None to fall back to MImage."""
    ext = os.path.splitext(path_str)[1].lower()
    if ext not in ('.png', '.jpg', '.jpeg', '.bmp', '.tga', '.tif', '.tiff'):
        return None
    try:
        from PySide6.QtGui import QImage
        from PySide6.QtCore import Qt
        qimg = QImage(path_str)
        if qimg.isNull():
            return None
        w, h = qimg.width(), qimg.height()
        if w <= 0 or h <= 0:
            return None
        max_dim = 4096
        max_pixels = 2048 * 2048
        scale = 1.0
        if w > max_dim or h > max_dim:
            scale = min(scale, max_dim / float(max(w, h)))
        if (w * scale) * (h * scale) > max_pixels:
            scale = min(scale, math.sqrt(max_pixels / float(w * h)))
        if scale < 0.999:
            nw = max(1, int(round(w * scale)))
            nh = max(1, int(round(h * scale)))
            qimg = qimg.scaled(nw, nh, Qt.IgnoreAspectRatio, Qt.FastTransformation)
            w, h = nw, nh
        qimg = qimg.convertToFormat(QImage.Format_RGBA8888)
        bpl = qimg.bytesPerLine()
        raw = np.frombuffer(qimg.constBits(), dtype=np.uint8, count=h * bpl).reshape((h, bpl))
        # Flip vertically to bottom-up OpenGL row order (matching MImage)
        u8 = raw[::-1, :w * 4].reshape((h, w, 4))
        return _decode_u8_rgba_to_linear(u8, cs, acescg)
    except Exception:
        return None


def _predecode_scene_textures(used_sgs=None):
    """Decode uncached file textures referenced by active shadingEngines in parallel."""
    import stat as _stat
    from concurrent.futures import ThreadPoolExecutor
    acescg = _is_acescg_workspace()
    if used_sgs:
        try:
            hist = cmds.listHistory(list(used_sgs), pruneDagObjects=True) or []
            file_nodes = [n for n in dict.fromkeys(hist) if cmds.nodeType(n) == 'file']
        except Exception:
            file_nodes = cmds.ls(type='file') or []
    else:
        file_nodes = cmds.ls(type='file') or []
    jobs = {}
    for fnode in file_nodes:
        try:
            path = cmds.getAttr(f'{fnode}.fileTextureName') or ''
            if not path:
                continue
            st = os.stat(path)
            if not _stat.S_ISREG(st.st_mode):
                continue
            cs = (cmds.getAttr(f'{fnode}.colorSpace') or '').lower()
            p_str = str(Path(path))
            key = (p_str, cs, st.st_mtime, acescg)
            if key not in _file_raw_cache and key not in jobs:
                jobs[key] = (p_str, cs, acescg)
        except Exception:
            continue
    if len(jobs) < 2:
        return
    workers = min(8, os.cpu_count() or 4, len(jobs))
    items = list(jobs.items())
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda kv: _decode_image_worker(*kv[1]), items))
    for (key, _), arr in zip(items, results):
        if arr is not None:
            _file_raw_cache[key] = arr


def _read_file_texture_rgba(file_node):
    """Read a Maya file node into a cached (H, W, 4) float32 linear RGBA array (bottom-up for GL)."""
    import stat as _stat
    path = ''
    try:
        path = cmds.getAttr(f'{file_node}.fileTextureName') or ''
    except Exception:
        return None
    if not path:
        return None
    try:
        st = os.stat(path)
        if not _stat.S_ISREG(st.st_mode):
            return None
        mtime = st.st_mtime
    except OSError:
        return None
    p = Path(path)
    cs = ''
    try:
        cs = (cmds.getAttr(f'{file_node}.colorSpace') or '').lower()
    except Exception:
        pass
    acescg = _is_acescg_workspace()
    cache_key = (str(p), cs, mtime, acescg)
    cached = _file_raw_cache.get(cache_key)
    if cached is not None:
        return cached
    arr = _decode_image_worker(str(p), cs, acescg)
    if arr is not None:
        _file_raw_cache[cache_key] = arr
        return arr
    try:
        img = om.MImage()
        img.readFromFile(str(p))
        w, h = img.getSize()
        if w <= 0 or h <= 0:
            return None
        max_dim = 4096
        max_pixels = 2048 * 2048
        scale = 1.0
        if w > max_dim or h > max_dim:
            scale = min(scale, max_dim / float(max(w, h)))
        if (w * scale) * (h * scale) > max_pixels:
            scale = min(scale, math.sqrt(max_pixels / float(w * h)))
        if scale < 0.999:
            nw = max(1, int(round(w * scale)))
            nh = max(1, int(round(h * scale)))
            img.resize(nw, nh, False)
            w, h = nw, nh

        if img.isRGBA():
            ptr = img.pixels()
            buf = (c.c_ubyte * (w * h * 4)).from_address(int(ptr))
            u8 = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))
            arr = _decode_u8_rgba_to_linear(u8, cs, acescg)
        else:
            return None
        _file_raw_cache[cache_key] = arr
        return arr
    except Exception:
        return None


def _get_place2d_params(node):
    """Read connected place2dTexture transform parameters (repeatUV, offsetUV, rotateUV, wrapUV)."""
    p2d, _ = _source_node(node, 'uvCoord')
    if not p2d or not cmds.objExists(p2d) or cmds.nodeType(p2d) != 'place2dTexture':
        return (1.0, 1.0, 0.0, 0.0, 0.0, True, True)
    ru = _get_float(p2d, 'repeatU', 1.0)
    rv = _get_float(p2d, 'repeatV', 1.0)
    ou = _get_float(p2d, 'offsetU', 0.0)
    ov = _get_float(p2d, 'offsetV', 0.0)
    rot = _get_float(p2d, 'rotateUV', 0.0)
    wu = _get_bool(p2d, 'wrapU', True)
    wv = _get_bool(p2d, 'wrapV', True)
    return (ru, rv, ou, ov, rot, wu, wv)


def _apply_place2d_sample(arr, params, out_w=None, out_h=None):
    """Resample an (H, W, 4) bottom-up RGBA texture through Maya place2dTexture repeat/offset/rotate."""
    ru, rv, ou, ov, rot, wu, wv = params
    if (abs(ru - 1.0) < 1e-5 and abs(rv - 1.0) < 1e-5 and abs(ou) < 1e-5 and abs(ov) < 1e-5 and abs(rot) < 1e-5):
        if out_w is None or (arr.shape[1] == out_w and arr.shape[0] == out_h):
            return arr
    src_h, src_w = arr.shape[0], arr.shape[1]
    w = out_w or max(src_w, 1024 if max(abs(ru), abs(rv)) > 2.0 else src_w)
    h = out_h or max(src_h, 1024 if max(abs(ru), abs(rv)) > 2.0 else src_h)
    w = min(w, 1024)
    h = min(h, 1024)

    u = np.linspace(0.0, 1.0, w, endpoint=False, dtype=np.float32) + 0.5 / w
    v = np.linspace(0.0, 1.0, h, endpoint=False, dtype=np.float32) + 0.5 / h
    uu, vv = np.meshgrid(u, v)

    uu = uu * ru + ou
    vv = vv * rv + ov

    if abs(rot) > 1e-5:
        rad = -math.radians(rot)
        ca, sa = math.cos(rad), math.sin(rad)
        du, dv = uu - 0.5, vv - 0.5
        uu = du * ca - dv * sa + 0.5
        vv = du * sa + dv * ca + 0.5

    uu = np.mod(uu, 1.0) if wu else np.clip(uu, 0.0, 1.0 - 1e-6)
    vv = np.mod(vv, 1.0) if wv else np.clip(vv, 0.0, 1.0 - 1e-6)

    # Bilinear sample from src (bottom-up v=0..1)
    fx = uu * (src_w - 1)
    fy = vv * (src_h - 1)
    x0 = np.floor(fx).astype(np.int32)
    y0 = np.floor(fy).astype(np.int32)
    x1 = (x0 + 1) % src_w if wu else np.minimum(x0 + 1, src_w - 1)
    y1 = (y0 + 1) % src_h if wv else np.minimum(y0 + 1, src_h - 1)
    wx = (fx - x0)[..., None]
    wy = (fy - y0)[..., None]

    c00 = arr[y0, x0]
    c10 = arr[y0, x1]
    c01 = arr[y1, x0]
    c11 = arr[y1, x1]
    return ((c00 * (1.0 - wx) + c10 * wx) * (1.0 - wy) + (c01 * (1.0 - wx) + c11 * wx) * wy).astype(np.float32)


def _eval_2d_maya_ramp(ramp_node, w, h):
    """Evaluate a 2D Maya ramp node into (H, W, 4) float32 RGBA (bottom-up v=0..1)."""
    rtype = int(_get_float(ramp_node, 'type', 0.0))
    interp_mode = int(_get_float(ramp_node, 'interpolation', 1.0))
    indices = cmds.getAttr(f'{ramp_node}.colorEntryList', multiIndices=True) or []
    entries = []
    for idx in indices:
        pos = _get_float(ramp_node, f'colorEntryList[{idx}].position', 0.0)
        col = _get_rgb(ramp_node, f'colorEntryList[{idx}].color', (0.0, 0.0, 0.0))
        entries.append((pos, col))
    entries.sort(key=lambda e: e[0])

    # Evaluate Maya ramp interpolation accurately (0=None, 1=Linear, 2=ExpUp, 3=ExpDown, 4=Smooth)
    t = np.linspace(0.0, 1.0, 512, dtype=np.float32)
    lut = np.zeros((512, 3), dtype=np.float32)
    if entries:
        lut[t <= entries[0][0]] = entries[0][1]
        lut[t >= entries[-1][0]] = entries[-1][1]
        for i in range(len(entries) - 1):
            pa, ca = entries[i]
            pb, cb = entries[i + 1]
            mask = (t >= pa) & (t < pb)
            if not np.any(mask):
                continue
            if pb <= pa + 1e-7 or interp_mode == 0:
                lut[mask] = ca
            else:
                u = (t[mask] - pa) / (pb - pa)
                if interp_mode == 2:      # ExpUp
                    u = u * u
                elif interp_mode == 3:    # ExpDown
                    u = 1.0 - (1.0 - u) * (1.0 - u)
                elif interp_mode == 4:    # Smooth
                    u = 0.5 * (1.0 - np.cos(u * math.pi))
                ca_arr = np.asarray(ca, dtype=np.float32)
                cb_arr = np.asarray(cb, dtype=np.float32)
                lut[mask] = ca_arr[None, :] * (1.0 - u[:, None]) + cb_arr[None, :] * u[:, None]

    u_grid = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    v_grid = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    if rtype == 0:      # V Ramp
        coord = np.broadcast_to(v_grid, (h, w))
    elif rtype == 1:    # U Ramp
        coord = np.broadcast_to(u_grid, (h, w))
    elif rtype == 2:    # Diagonal
        coord = 0.5 * (u_grid + v_grid)
    elif rtype == 3:    # Radial
        coord = (np.arctan2(v_grid - 0.5, u_grid - 0.5) / (2.0 * math.pi)) % 1.0
    else:
        coord = np.clip(np.hypot(u_grid - 0.5, v_grid - 0.5) * 2.0, 0.0, 1.0)

    idx_f = np.clip(coord * 511.0, 0.0, 511.0).astype(np.int32)
    rgb = lut[idx_f]
    rgba = np.empty((h, w, 4), dtype=np.float32)
    rgba[..., :3] = rgb
    rgba[..., 3] = np.mean(rgb, axis=-1)
    p2d = _get_place2d_params(ramp_node)
    return _apply_place2d_sample(rgba, p2d, w, h)


def _rgb_to_hsv_np(rgb):
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    df = mx - mn
    h = np.zeros_like(mx)
    nz = df > 1e-7
    rm = nz & (mx == r)
    gm = nz & (mx == g) & ~rm
    bm = nz & ~rm & ~gm
    h[rm] = ((g[rm] - b[rm]) / df[rm]) % 6.0
    h[gm] = ((b[gm] - r[gm]) / df[gm]) + 2.0
    h[bm] = ((r[bm] - g[bm]) / df[bm]) + 4.0
    h = (h / 6.0) % 1.0
    s = np.where(mx > 1e-7, df / np.maximum(mx, 1e-7), 0.0)
    return h, s, mx


def _hsv_to_rgb_np(h, s, v):
    h6 = (h % 1.0) * 6.0
    i = np.floor(h6).astype(np.int32) % 6
    f = h6 - np.floor(h6)
    p = v * (1.0 - s)
    q = v * (1.0 - s * f)
    t = v * (1.0 - s * (1.0 - f))
    r = np.choose(i, [v, q, p, p, t, v])
    g = np.choose(i, [t, v, v, q, p, p])
    b = np.choose(i, [p, p, t, v, v, q])
    return np.stack([r, g, b], axis=-1).astype(np.float32)


def _remap_hsv_sig(node):
    if not node or not cmds.objExists(node):
        return None
    h_idx = cmds.getAttr(f'{node}.hue', multiIndices=True) or []
    s_idx = cmds.getAttr(f'{node}.saturation', multiIndices=True) or []
    v_idx = cmds.getAttr(f'{node}.value', multiIndices=True) or []
    return (
        _get_float(node, 'inputMin', 0.0), _get_float(node, 'inputMax', 1.0),
        _get_float(node, 'outputMin', 0.0), _get_float(node, 'outputMax', 1.0),
        tuple((_get_float(node, f'hue[{i}].hue_Position'), _get_float(node, f'hue[{i}].hue_FloatValue')) for i in h_idx),
        tuple((_get_float(node, f'saturation[{i}].saturation_Position'), _get_float(node, f'saturation[{i}].saturation_FloatValue')) for i in s_idx),
        tuple((_get_float(node, f'value[{i}].value_Position'), _get_float(node, f'value[{i}].value_FloatValue')) for i in v_idx),
    )


def _apply_remap_hsv_rgb(node, rgb):
    """Apply Maya remapHsv (inputMin/Max, hue/sat/value curves, outputMin/Max) to (..., 3) float32 RGB."""
    arr = np.asarray(rgb, dtype=np.float32)
    imin = _get_float(node, 'inputMin', 0.0)
    imax = _get_float(node, 'inputMax', 1.0)
    omin = _get_float(node, 'outputMin', 0.0)
    omax = _get_float(node, 'outputMax', 1.0)
    h, s, v = _rgb_to_hsv_np(arr)
    span = max(imax - imin, 1e-6)
    v_norm = np.clip((v - imin) / span, 0.0, 1.0)
    h = _eval_scalar_curve(node, 'hue', h)
    s = _eval_scalar_curve(node, 'saturation', s)
    v = omin + _eval_scalar_curve(node, 'value', v_norm) * (omax - omin)
    return _hsv_to_rgb_np(h, s, v)


def _extract_projection_2d(proj_node):
    """Extract a Maya planar projection node into (proj_node, mat16_tuple, rgba_2d, sig) or None.

    Folds planar [-1,1]->[0,1] mapping AND upstream place2dTexture (repeatUV, offsetUV, rotateUV)
    directly into the 4x4 row-vector projMatrix so non-integer repeats (e.g. repeatU=0.5) and
    rotations tile seamlessly in world space without wrap discontinuities.
    """
    if not proj_node or not cmds.objExists(proj_node) or cmds.nodeType(proj_node) != 'projection':
        return None
    p3d, _ = _source_node(proj_node, 'placementMatrix')
    if p3d and cmds.objExists(p3d):
        try:
            inv_m = np.asarray(cmds.getAttr(f'{p3d}.worldInverseMatrix[0]'), dtype=np.float64).reshape(4, 4)
        except Exception:
            inv_m = np.eye(4, dtype=np.float64)
    else:
        inv_m = np.eye(4, dtype=np.float64)

    # Row-vector planar projection: Q = P * inv_m -> u0 = 0.5*Qx + 0.5, v0 = 0.5*Qy + 0.5
    m_planar = np.array([
        [0.5, 0.0, 0.0, 0.0],
        [0.0, 0.5, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.5, 0.5, 0.0, 1.0],
    ], dtype=np.float64)

    m_p2d = np.eye(4, dtype=np.float64)
    img_src, _ = _source_node(proj_node, 'image')
    if img_src and cmds.objExists(img_src) and cmds.nodeType(img_src) == 'ramp':
        # Bake raw ramp WITHOUT place2dTexture, and fold place2dTexture into projMatrix
        ru, rv, ou, ov, rot, wu, wv = _get_place2d_params(img_src)
        # Step 1: scale & offset (row-vector)
        m_so = np.array([
            [ru,  0.0, 0.0, 0.0],
            [0.0, rv,  0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
            [ou,  ov,  0.0, 1.0],
        ], dtype=np.float64)
        # Step 2: rotateUV around (0.5, 0.5):
        # u' = (u - 0.5)*cos(r) - (v - 0.5)*sin(r) + 0.5
        # v' = (u - 0.5)*sin(r) + (v - 0.5)*cos(r) + 0.5
        if abs(rot) > 1e-5:
            rad = math.radians(rot)
            ca, sa = math.cos(rad), math.sin(rad)
            t_neg = np.array([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [-0.5, -0.5, 0, 1]], dtype=np.float64)
            r_mat = np.array([[ca, sa, 0, 0], [-sa, ca, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]], dtype=np.float64)
            t_pos = np.array([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0.5, 0.5, 0, 1]], dtype=np.float64)
            m_p2d = m_so @ t_neg @ r_mat @ t_pos
        else:
            m_p2d = m_so

        # Evaluate raw un-transformed 2D ramp
        rtype = int(_get_float(img_src, 'type', 0.0))
        interp_mode = int(_get_float(img_src, 'interpolation', 1.0))
        indices = cmds.getAttr(f'{img_src}.colorEntryList', multiIndices=True) or []
        entries = []
        for idx in indices:
            pos = _get_float(img_src, f'colorEntryList[{idx}].position', 0.0)
            col = _get_rgb(img_src, f'colorEntryList[{idx}].color', (0.0, 0.0, 0.0))
            entries.append((pos, col))
        entries.sort(key=lambda e: e[0])
        t = np.linspace(0.0, 1.0, 1024, dtype=np.float32)
        lut = np.zeros((1024, 3), dtype=np.float32)
        if entries:
            lut[t <= entries[0][0]] = entries[0][1]
            lut[t >= entries[-1][0]] = entries[-1][1]
            for i in range(len(entries) - 1):
                pa, ca_c = entries[i]
                pb, cb_c = entries[i + 1]
                mask = (t >= pa) & (t < pb)
                if not np.any(mask):
                    continue
                if pb <= pa + 1e-7 or interp_mode == 0:
                    lut[mask] = ca_c
                else:
                    u = (t[mask] - pa) / (pb - pa)
                    if interp_mode == 2: u = u * u
                    elif interp_mode == 3: u = 1.0 - (1.0 - u) * (1.0 - u)
                    elif interp_mode == 4: u = 0.5 * (1.0 - np.cos(u * math.pi))
                    ca_arr = np.asarray(ca_c, dtype=np.float32)
                    cb_arr = np.asarray(cb_c, dtype=np.float32)
                    lut[mask] = ca_arr[None, :] * (1.0 - u[:, None]) + cb_arr[None, :] * u[:, None]
        if rtype == 1:      # U Ramp -> 1024 x 1
            arr_2d = np.ones((1, 1024, 4), dtype=np.float32)
            arr_2d[0, :, :3] = lut
        elif rtype == 0:    # V Ramp -> 1 x 1024
            arr_2d = np.ones((1024, 1, 4), dtype=np.float32)
            arr_2d[:, 0, :3] = lut
        else:
            w = h = DEFAULT_TEX_RES
            u_g = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
            v_g = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
            if rtype == 2: coord = 0.5 * (u_g + v_g)
            elif rtype == 3: coord = (np.arctan2(v_g - 0.5, u_g - 0.5) / (2.0 * math.pi)) % 1.0
            else: coord = np.clip(np.hypot(u_g - 0.5, v_g - 0.5) * 2.0, 0.0, 1.0)
            rgb = lut[np.clip(coord * 1023.0, 0.0, 1023.0).astype(np.int32)]
            arr_2d = np.ones((h, w, 4), dtype=np.float32)
            arr_2d[..., :3] = rgb
        img_sig = ('raw_ramp', img_src, rtype, interp_mode, tuple((round(p, 5), tuple(round(x, 4) for x in c)) for p, c in entries))
    elif img_src:
        c_rgb, arr_2d, img_sig = _evaluate_color_source(img_src)
        if arr_2d is None:
            arr_2d = np.ones((4, 4, 4), dtype=np.float32)
            arr_2d[..., :3] = np.asarray(c_rgb, dtype=np.float32)
        else:
            arr_2d = arr_2d.copy()
    else:
        c_rgb = _get_rgb(proj_node, 'image', (0.5, 0.5, 0.5))
        arr_2d = np.ones((4, 4, 4), dtype=np.float32)
        arr_2d[..., :3] = np.asarray(c_rgb, dtype=np.float32)
        img_sig = ('const', tuple(round(x, 4) for x in c_rgb))

    total_m = inv_m @ m_planar @ m_p2d
    mat = tuple(float(x) for x in total_m.reshape(-1))
    sig = ('proj', proj_node, img_sig)
    return (proj_node, mat, arr_2d, sig)


def _extract_opacity_source(matte_node):
    """Inspect aiMatte.opacity and return ('uv', rgba_2d, sig) or ('proj', proj_node, mat16, alpha_2d, sig) or None."""
    if not matte_node or not cmds.objExists(matte_node):
        return None
    op_src, op_plug = _source_node(matte_node, 'opacity')
    if not op_src or not cmds.objExists(op_src):
        return None
    nt = cmds.nodeType(op_src)

    if nt == 'remapColor':
        # Check colorR / color input (common pattern: file.outAlpha -> remapColor.colorR/G/B)
        c_src, c_plug = _source_node(op_src, 'colorR', 'color')
        if not c_src:
            return None
        if cmds.nodeType(c_src) == 'file':
            p2d = _get_place2d_params(c_src)
            use_transp = 'Transparency' in (c_plug or '')
            use_alpha = ('Alpha' in (c_plug or '')) or use_transp
            imin = _get_float(op_src, 'inputMin', 0.0)
            imax = _get_float(op_src, 'inputMax', 1.0)
            omin = _get_float(op_src, 'outputMin', 0.0)
            omax = _get_float(op_src, 'outputMax', 1.0)
            r_idx = cmds.getAttr(f'{op_src}.red', multiIndices=True) or []
            path = cmds.getAttr(f'{c_src}.fileTextureName') or ''
            r_sig = tuple((_get_float(op_src, f'red[{i}].red_Position'), _get_float(op_src, f'red[{i}].red_FloatValue')) for i in r_idx)
            op_sig = ('opacity_uv_r8', path, p2d, use_alpha, use_transp, imin, imax, omin, omax, r_sig)
            if op_sig in _tex_cache:
                return ('uv', None, op_sig)
            raw = _read_file_texture_rgba(c_src)
            if raw is None:
                return None
            arr = _apply_place2d_sample(raw, p2d)
            ch = (1.0 - arr[..., 3]) if use_transp else (arr[..., 3] if use_alpha else arr[..., 0])
            ch_norm = np.clip((ch - imin) / max(imax - imin, 1e-6), 0.0, 1.0)
            if r_idx:
                ch_out = omin + _eval_scalar_curve(op_src, 'red', ch_norm) * (omax - omin)
            else:
                ch_out = omin + ch_norm * (omax - omin)
            return ('uv', np.clip(ch_out, 0.0, 1.0).astype(np.float32), op_sig)
        return None

    if nt == 'file':
        p2d = _get_place2d_params(op_src)
        use_transp = 'Transparency' in (op_plug or '')
        use_alpha = ('Alpha' in (op_plug or '')) or use_transp
        path = cmds.getAttr(f'{op_src}.fileTextureName') or ''
        op_sig = ('opacity_file_r8', path, p2d, use_alpha, use_transp)
        if op_sig in _tex_cache:
            return ('uv', None, op_sig)
        raw = _read_file_texture_rgba(op_src)
        if raw is None:
            return None
        arr = _apply_place2d_sample(raw, p2d)
        ch = (1.0 - arr[..., 3]) if use_transp else (arr[..., 3] if use_alpha else arr[..., 0])
        return ('uv', np.clip(ch, 0.0, 1.0).astype(np.float32), op_sig)

    if nt == 'remapHsv':
        c_src, _ = _source_node(op_src, 'color')
        if c_src and cmds.nodeType(c_src) == 'projection':
            proj = _extract_projection_2d(c_src)
            if proj is not None:
                pnode, mat, arr, psig = proj
                remapped = _apply_remap_hsv_rgb(op_src, arr[..., :3])
                alpha_2d = np.clip(remapped[..., 0], 0.0, 1.0).astype(np.float32)
                return ('proj', pnode, mat, alpha_2d, ('opacity_proj', psig, _remap_hsv_sig(op_src)))
        return None

    if nt == 'projection':
        proj = _extract_projection_2d(op_src)
        if proj is not None:
            pnode, mat, arr, psig = proj
            alpha_2d = np.clip(arr[..., 0], 0.0, 1.0).astype(np.float32)
            return ('proj', pnode, mat, alpha_2d, ('opacity_proj', psig))

    return None


def _eval_scalar_curve(node, attr, values):
    indices = cmds.getAttr(f'{node}.{attr}', multiIndices=True) or []
    entries = []
    for idx in indices:
        pos = _get_float(node, f'{attr}[{idx}].{attr}_Position', 0.0)
        val = _get_float(node, f'{attr}[{idx}].{attr}_FloatValue', 0.0)
        interp = int(_get_float(node, f'{attr}[{idx}].{attr}_Interp', 1.0))
        entries.append((pos, (val, val, val), interp))
    if not entries:
        return values
    lut = _eval_1d_ramp_entries(entries, 512)[:, 0]
    idx_f = np.clip(values * 511.0, 0.0, 511.0).astype(np.int32)
    return lut[idx_f]


def _blend_layered_2d(active_layers, target_h, target_w):
    """Pure-NumPy (GIL-releasing) float32 in-place layeredTexture compositor."""
    out = np.empty((target_h, target_w, 4), dtype=np.float32)
    out[..., 3] = np.float32(1.0)
    accum = out[..., :3]
    zero32 = np.float32(0.0)
    one32 = np.float32(1.0)
    first_layer = True
    for idx, bm, c_const, c_arr, _, a_const, a_arr, _ in active_layers:
        if c_arr is not None:
            top = c_arr[..., :3]
            if top.shape[0] != target_h or top.shape[1] != target_w:
                yi = np.linspace(0, top.shape[0] - 1, target_h).astype(np.int32)
                xi = np.linspace(0, top.shape[1] - 1, target_w).astype(np.int32)
                top = top[np.ix_(yi, xi)]
        else:
            top = np.asarray(c_const, dtype=np.float32)

        if a_arr is not None:
            alpha = a_arr[..., 3:4]
            if alpha.shape[0] != target_h or alpha.shape[1] != target_w:
                yi = np.linspace(0, alpha.shape[0] - 1, target_h).astype(np.int32)
                xi = np.linspace(0, alpha.shape[1] - 1, target_w).astype(np.int32)
                alpha = alpha[np.ix_(yi, xi)]
            scalar_alpha = None
        else:
            scalar_alpha = float(a_const)
            alpha = np.float32(scalar_alpha)

        if bm != 0 and scalar_alpha == 0.0:
            continue

        if bm == 0:  # None (replace)
            accum[...] = top
        elif first_layer:
            if bm in (5, 6):  # Subtract / Multiply against 0 -> 0
                accum.fill(zero32)
            elif bm == 9:  # Darken against 0 -> min(0, top) * alpha
                np.minimum(zero32, top, out=accum)
                if scalar_alpha != 1.0:
                    accum *= alpha
            else:
                if scalar_alpha == 1.0:
                    accum[...] = top
                else:
                    np.multiply(top, alpha, out=accum)
        elif bm == 6:  # Multiply
            if scalar_alpha == 1.0:
                accum *= top
            elif c_arr is None and a_arr is None:
                accum *= (top * alpha + np.float32(1.0 - scalar_alpha))
            else:
                factor = np.empty((target_h, target_w, 3), dtype=np.float32)
                np.multiply(top, alpha, out=factor)
                factor += (one32 - alpha) if a_arr is not None else np.float32(1.0 - scalar_alpha)
                accum *= factor
        elif bm == 4:  # Add
            if scalar_alpha == 1.0:
                accum += top
            elif c_arr is None and a_arr is None:
                accum += (top * alpha)
            else:
                accum += top * alpha
        elif bm == 5:  # Subtract
            if scalar_alpha == 1.0:
                accum -= top
            elif c_arr is None and a_arr is None:
                accum -= (top * alpha)
            else:
                accum -= top * alpha
            np.maximum(accum, zero32, out=accum)
        elif bm == 7:  # Difference
            tmp = accum - top
            np.abs(tmp, out=tmp)
            if scalar_alpha == 1.0:
                accum[...] = tmp
            else:
                inv = (one32 - alpha) if a_arr is not None else np.float32(1.0 - scalar_alpha)
                accum *= inv
                tmp *= alpha
                accum += tmp
        elif bm == 8:  # Lighten
            if scalar_alpha == 1.0:
                np.maximum(accum, top, out=accum)
            else:
                tmp = np.maximum(accum, top)
                inv = (one32 - alpha) if a_arr is not None else np.float32(1.0 - scalar_alpha)
                accum *= inv
                tmp *= alpha
                accum += tmp
        elif bm == 9:  # Darken
            if scalar_alpha == 1.0:
                np.minimum(accum, top, out=accum)
            else:
                tmp = np.minimum(accum, top)
                inv = (one32 - alpha) if a_arr is not None else np.float32(1.0 - scalar_alpha)
                accum *= inv
                tmp *= alpha
                accum += tmp
        else:  # Over (mode 1 and fallback)
            if scalar_alpha == 1.0:
                accum[...] = top
            else:
                inv = (one32 - alpha) if a_arr is not None else np.float32(1.0 - scalar_alpha)
                accum *= inv
                if c_arr is None and a_arr is None:
                    accum += (top * alpha)
                else:
                    accum += top * alpha
        first_layer = False
    if first_layer:
        accum.fill(zero32)
    return out


def _collect_layered_texture(node, depth=0):
    """Read Maya attributes of a layeredTexture on the main thread."""
    indices = cmds.getAttr(f'{node}.inputs', multiIndices=True) or []
    active_layers = []
    any_2d = False
    target_h = DEFAULT_TEX_RES
    target_w = DEFAULT_TEX_RES

    for idx in sorted(indices, reverse=True):
        if not _get_bool(node, f'inputs[{idx}].isVisible', True):
            continue
        bm = int(_get_float(node, f'inputs[{idx}].blendMode', 1.0))

        c_src, _ = _source_node(node, f'inputs[{idx}].color')
        if c_src:
            c_const, c_arr, c_sig = _evaluate_color_source(c_src, depth + 1)
        else:
            c_const = _get_rgb(node, f'inputs[{idx}].color', (0.0, 0.0, 0.0))
            c_arr, c_sig = None, ('c', tuple(round(x, 5) for x in c_const))

        a_src, a_plug = _source_node(node, f'inputs[{idx}].alpha')
        if a_src:
            a_const_rgb, a_arr, a_sig = _evaluate_color_source(a_src, depth + 1)
            a_const = a_const_rgb[0]
        else:
            a_const = _get_float(node, f'inputs[{idx}].alpha', 1.0)
            a_arr, a_sig = None, ('a', round(a_const, 5))

        if c_arr is not None:
            any_2d = True
            target_h, target_w = c_arr.shape[0], c_arr.shape[1]
        if a_arr is not None:
            any_2d = True
        active_layers.append((idx, bm, c_const, c_arr, c_sig, a_const, a_arr, a_sig))
    return active_layers, any_2d, target_h, target_w


def _preblend_layered_textures(used_sgs):
    """Evaluate all uncached 2D layeredTextures referenced by active shadingEngines in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    if not used_sgs:
        return
    try:
        hist = cmds.listHistory(list(used_sgs), pruneDagObjects=True) or []
    except Exception:
        hist = cmds.ls(type='layeredTexture') or []
    lt_nodes = [n for n in dict.fromkeys(hist) if cmds.nodeType(n) == 'layeredTexture']
    if len(lt_nodes) < 2:
        return
    jobs = {}
    for node in lt_nodes:
        try:
            active_layers, any_2d, th, tw = _collect_layered_texture(node, depth=0)
            if not active_layers or not any_2d:
                continue
            sig = ('layeredTexture', tuple((i, bm, cs, asig) for i, bm, _, _, cs, _, _, asig in active_layers))
            if sig not in _subgraph_cache and sig not in jobs:
                jobs[sig] = (active_layers, th, tw)
        except Exception:
            continue
    if len(jobs) < 2:
        return
    items = list(jobs.items())
    workers = min(8, os.cpu_count() or 4, len(items))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda kv: _blend_layered_2d(*kv[1]), items))
    for (sig, _), out in zip(items, results):
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out)


def _evaluate_color_source(node, depth=0):
    """Resolve a color/texture subgraph into (const_rgb, rgba_2d_or_None, signature).

    Returns:
      - const_rgb: (r, g, b) tuple (equals (1,1,1) when rgba_2d is returned)
      - rgba_2d: (H, W, 4) float32 linear RGBA array or None if constant color
      - sig: hashable cache key
    """
    if not node or not cmds.objExists(node) or depth > 6:
        return (1.0, 1.0, 1.0), None, ('default',)

    ntype = cmds.nodeType(node)

    if ntype == 'file':
        path = cmds.getAttr(f'{node}.fileTextureName') or ''
        cs = cmds.getAttr(f'{node}.colorSpace') or ''
        p2d = _get_place2d_params(node)
        sig = ('file', path, cs, p2d)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        arr = _read_file_texture_rgba(node)
        if arr is not None:
            arr = _apply_place2d_sample(arr, p2d)
            _subgraph_cache[sig] = ((1.0, 1.0, 1.0), arr)
            return (1.0, 1.0, 1.0), arr, sig
        c_def = _get_rgb(node, 'defaultColor', (0.5, 0.5, 0.5))
        return c_def, None, ('file_missing', c_def)

    if ntype == 'ramp':
        arr = _eval_2d_maya_ramp(node, DEFAULT_TEX_RES, DEFAULT_TEX_RES)
        indices = cmds.getAttr(f'{node}.colorEntryList', multiIndices=True) or []
        sig = ('ramp2d', node, int(_get_float(node, 'type', 0)), tuple(
            (_get_float(node, f'colorEntryList[{i}].position'), _get_rgb(node, f'colorEntryList[{i}].color'))
            for i in indices
        ))
        return (1.0, 1.0, 1.0), arr, sig

    if ntype == 'remapHsv':
        src_n, _ = _source_node(node, 'color')
        if src_n:
            c_in, arr_in, sig_in = _evaluate_color_source(src_n, depth + 1)
        else:
            c_in, arr_in, sig_in = _get_rgb(node, 'color', (0.5, 0.5, 0.5)), None, ('const',)

        h_idx = cmds.getAttr(f'{node}.hue', multiIndices=True) or []
        s_idx = cmds.getAttr(f'{node}.saturation', multiIndices=True) or []
        v_idx = cmds.getAttr(f'{node}.value', multiIndices=True) or []
        curve_sig = (
            tuple((_get_float(node, f'hue[{i}].hue_Position'), _get_float(node, f'hue[{i}].hue_FloatValue')) for i in h_idx),
            tuple((_get_float(node, f'saturation[{i}].saturation_Position'), _get_float(node, f'saturation[{i}].saturation_FloatValue')) for i in s_idx),
            tuple((_get_float(node, f'value[{i}].value_Position'), _get_float(node, f'value[{i}].value_FloatValue')) for i in v_idx),
        )
        sig = ('remapHsv', sig_in, curve_sig)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig

        if arr_in is None:
            rgb = np.array([[list(c_in)]], dtype=np.float32)
            h, s, v = _rgb_to_hsv_np(rgb)
            h = _eval_scalar_curve(node, 'hue', h)
            s = _eval_scalar_curve(node, 'saturation', s)
            v = _eval_scalar_curve(node, 'value', v)
            out_rgb = _hsv_to_rgb_np(h, s, v)[0, 0]
            res = (float(out_rgb[0]), float(out_rgb[1]), float(out_rgb[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig

        out_arr = arr_in.copy()
        h, s, v = _rgb_to_hsv_np(out_arr[..., :3])
        h = _eval_scalar_curve(node, 'hue', h)
        s = _eval_scalar_curve(node, 'saturation', s)
        v = _eval_scalar_curve(node, 'value', v)
        out_arr[..., :3] = _hsv_to_rgb_np(h, s, v)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'layeredTexture':
        active_layers, any_2d, target_h, target_w = _collect_layered_texture(node, depth)
        if not active_layers:
            return (0.0, 0.0, 0.0), None, ('lt_empty',)

        sig = ('layeredTexture', tuple((i, bm, cs, asig) for i, bm, _, _, cs, _, _, asig in active_layers))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig

        def _blend_scalar(base, top, alpha, mode):
            if mode == 0:    # None (replace)
                return top
            if mode == 1:    # Over
                return top * alpha + base * (1.0 - alpha)
            if mode == 4:    # Add
                return base + top * alpha
            if mode == 5:    # Subtract
                return np.maximum(base - top * alpha, 0.0)
            if mode == 6:    # Multiply
                return (base * top) * alpha + base * (1.0 - alpha)
            if mode == 7:    # Difference
                return np.abs(base - top) * alpha + base * (1.0 - alpha)
            if mode == 8:    # Lighten
                return np.maximum(base, top) * alpha + base * (1.0 - alpha)
            if mode == 9:    # Darken
                return np.minimum(base, top) * alpha + base * (1.0 - alpha)
            return top * alpha + base * (1.0 - alpha)

        if not any_2d:
            accum = np.zeros(3, dtype=np.float32)
            for idx, bm, c_const, _, _, a_const, _, _ in active_layers:
                top = np.asarray(c_const, dtype=np.float32)
                accum = _blend_scalar(accum, top, float(a_const), bm)
            return (float(accum[0]), float(accum[1]), float(accum[2])), None, sig

        out = _blend_layered_2d(active_layers, target_h, target_w)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out)
        return (1.0, 1.0, 1.0), out, sig

    return (1.0, 1.0, 1.0), None, ('unknown', ntype)


def _resolve_color_and_tex(node, attr, default=(0.8, 0.8, 0.8)):
    src, _ = _source_node(node, attr)
    if not src:
        return _get_rgb(node, attr, default), -1
    const_rgb, arr_2d, sig = _evaluate_color_source(src)
    if arr_2d is not None:
        tex_id = _upload_texture_array(arr_2d, ('tex2d', sig))
        return (1.0, 1.0, 1.0), tex_id
    return const_rgb, -1


# --- Material Spec Extraction ---

def _extract_direct_aitoon(toon_node):
    base_col, base_tex = _resolve_color_and_tex(toon_node, 'baseColor', (0.8, 0.8, 0.8))
    base_ramp_node, _ = _source_node(toon_node, 'baseTonemap')
    base_ramp_id = _extract_ramp_lut(base_ramp_node) if base_ramp_node else -1

    spec_col = _get_rgb(toon_node, 'specularColor', (1.0, 1.0, 1.0))
    spec_ramp_node, _ = _source_node(toon_node, 'specularTonemap')
    spec_ramp_id = _extract_ramp_lut(spec_ramp_node) if spec_ramp_node else -1

    rim_col = _get_rgb(toon_node, 'rimLightColor', (1.0, 1.0, 1.0))
    emis_col = _get_rgb(toon_node, 'emissionColor', (1.0, 1.0, 1.0))

    return dict(
        toon_mode=0,
        base_weight=_get_float(toon_node, 'base', 1.0),
        base_color=base_col,
        indirect_diffuse=_get_float(toon_node, 'indirectDiffuse', 0.0),
        shadow_color=(0.0, 0.0, 0.0),
        shadow_mix=0.0,
        shadow_invert=0,
        spec_weight=_get_float(toon_node, 'specular', 1.0),
        spec_color=spec_col,
        spec_roughness=_get_float(toon_node, 'specularRoughness', 0.2),
        spec_anisotropy=_get_float(toon_node, 'specularAnisotropy', 0.0),
        spec_rotation=_get_float(toon_node, 'specularRotation', 0.0),
        highlight_mix=0.0,
        rim_weight=_get_float(toon_node, 'rimLight', 0.0),
        rim_color=rim_col,
        rim_width=_get_float(toon_node, 'rimLightWidth', 0.2),
        rim_tint=_get_float(toon_node, 'rimLightTint', 0.0),
        emission_weight=_get_float(toon_node, 'emission', 0.0),
        emission_color=emis_col,
        clamp_output=0,
        base_tex_id=base_tex,
        shadow_tex_id=-1,
        base_ramp_id=base_ramp_id,
        spec_ramp_id=spec_ramp_id,
        source_kind='direct_aiToon',
        source_node=toon_node,
    )


def _is_facing_ratio_ramp(node):
    """True if Maya ramp or Arnold aiRampRgb's active coordinate is driven by samplerInfo.facingRatio."""
    if not node or not cmds.objExists(node):
        return False
    nt = cmds.nodeType(node)
    if nt == 'aiRampRgb':
        src, src_plug = _source_node(node, 'input')
        return bool(src and cmds.nodeType(src) == 'samplerInfo' and 'facingRatio' in (src_plug or ''))
    if nt != 'ramp':
        return False
    rtype = int(_get_float(node, 'type', 0.0))
    coord_attr = 'uCoord' if rtype == 1 else 'vCoord'
    src, src_plug = _source_node(node, coord_attr)
    if src and cmds.nodeType(src) == 'samplerInfo' and 'facingRatio' in (src_plug or ''):
        return True
    # Also check the other coordinate just in case
    other_attr = 'vCoord' if coord_attr == 'uCoord' else 'uCoord'
    src2, src_plug2 = _source_node(node, other_attr)
    return bool(src2 and cmds.nodeType(src2) == 'samplerInfo' and 'facingRatio' in (src_plug2 or ''))


def _extract_facing_ramp_lut(ramp_node):
    """Bake a Maya ramp driven by samplerInfo.facingRatio into a 512x1 RGBA float LUT."""
    if not ramp_node or not cmds.objExists(ramp_node) or cmds.nodeType(ramp_node) != 'ramp':
        return -1
    indices = cmds.getAttr(f'{ramp_node}.colorEntryList', multiIndices=True) or []
    interp_mode = int(_get_float(ramp_node, 'interpolation', 1.0))
    entries = []
    for idx in indices:
        pos = _get_float(ramp_node, f'colorEntryList[{idx}].position', 0.0)
        col = _get_rgb(ramp_node, f'colorEntryList[{idx}].color', (1.0, 1.0, 1.0))
        entries.append((pos, col))
    if not entries:
        return -1
    entries.sort(key=lambda e: e[0])
    t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
    lut = np.zeros((RAMP_WIDTH, 3), dtype=np.float32)
    if len(entries) == 1:
        lut[:] = entries[0][1]
    else:
        lut[t <= entries[0][0]] = entries[0][1]
        lut[t >= entries[-1][0]] = entries[-1][1]
        for i in range(len(entries) - 1):
            pa, ca = entries[i]
            pb, cb = entries[i + 1]
            mask = (t >= pa) & (t < pb)
            if not np.any(mask):
                continue
            if pb <= pa + 1e-7 or interp_mode == 0:
                lut[mask] = ca
            else:
                u = (t[mask] - pa) / (pb - pa)
                if interp_mode == 2:
                    u = u * u
                elif interp_mode == 3:
                    u = 1.0 - (1.0 - u) * (1.0 - u)
                elif interp_mode == 4:
                    u = 0.5 * (1.0 - np.cos(u * math.pi))
                ca_arr = np.asarray(ca, dtype=np.float32)
                cb_arr = np.asarray(cb, dtype=np.float32)
                lut[mask] = ca_arr[None, :] * (1.0 - u[:, None]) + cb_arr[None, :] * u[:, None]
    rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
    rgba[0, :, :3] = lut
    sig = ('facing_ramp', ramp_node, interp_mode, tuple((round(p, 5), tuple(round(x, 4) for x in c)) for p, c in entries))
    return _upload_texture_array(rgba, sig)


def _trace_toon_mask(mix_src, depth=0):
    """Detect aiToon, reverse->aiToon, facingRatio ramp, 3D projection, remapHsv, or layeredTexture(Multiply) mask.

    Returns (toon_node, inverted_bool, facing_ramp_node, proj_info, remap_hsv_node).
    """
    if not mix_src or not cmds.objExists(mix_src) or depth > 5:
        return None, False, None, None, None
    nt = cmds.nodeType(mix_src)
    if nt == 'aiToon':
        return mix_src, False, None, None, None
    if nt == 'reverse':
        for attr in ('input', 'inputX', 'inputY', 'inputZ'):
            upstream, _ = _source_node(mix_src, attr)
            if upstream and cmds.nodeType(upstream) == 'aiToon':
                return upstream, True, None, None, None
    if nt == 'ramp' and _is_facing_ratio_ramp(mix_src):
        return None, False, mix_src, None, None
    if nt == 'projection':
        proj = _extract_projection_2d(mix_src)
        if proj is not None:
            return None, False, None, proj, None
    if nt == 'remapHsv':
        c_src, _ = _source_node(mix_src, 'color')
        if c_src:
            tn, inv, fr, proj, _ = _trace_toon_mask(c_src, depth + 1)
            if proj is not None:
                pnode, mat, arr, psig = proj
                out_arr = arr.copy()
                out_arr[..., :3] = _apply_remap_hsv_rgb(mix_src, arr[..., :3])
                return None, False, None, (pnode, mat, out_arr, ('remap_proj', psig, _remap_hsv_sig(mix_src))), None
            if tn is not None or fr is not None:
                return tn, inv, fr, None, mix_src
    if nt == 'layeredTexture':
        indices = cmds.getAttr(f'{mix_src}.inputs', multiIndices=True) or []
        toon_node = None
        inverted = False
        facing_ramp = None
        proj_info = None
        remap_node = None
        for idx in sorted(indices):
            if not _get_bool(mix_src, f'inputs[{idx}].isVisible', True):
                continue
            c_src, _ = _source_node(mix_src, f'inputs[{idx}].color')
            if not c_src:
                continue
            tn, inv, fr, pj, rm = _trace_toon_mask(c_src, depth + 1)
            if tn and toon_node is None:
                toon_node, inverted, remap_node = tn, inv, rm
            if fr and facing_ramp is None:
                facing_ramp = fr
            if pj and proj_info is None:
                proj_info = pj
        if toon_node is not None or facing_ramp is not None or proj_info is not None:
            return toon_node, inverted, facing_ramp, proj_info, remap_node
    return None, False, None, None, None


def _extract_spec_roughness_proj(toon_node):
    """If aiToon.specularRoughness is driven by a 3D projection (directly or via layeredTexture), extract it."""
    r_src, _ = _source_node(toon_node, 'specularRoughness')
    if not r_src or not cmds.objExists(r_src):
        return None
    nt = cmds.nodeType(r_src)
    if nt == 'projection':
        return _extract_projection_2d(r_src)
    if nt == 'layeredTexture':
        indices = cmds.getAttr(f'{r_src}.inputs', multiIndices=True) or []
        for idx in sorted(indices):
            if not _get_bool(r_src, f'inputs[{idx}].isVisible', True):
                continue
            c_src, _ = _source_node(r_src, f'inputs[{idx}].color')
            if c_src and cmds.nodeType(c_src) == 'projection':
                return _extract_projection_2d(c_src)
    return None


def _primary_file_node(node):
    """Return the underlying Maya file node if node is a file or a single-visible-layer layeredTexture(file)."""
    if not node or not cmds.objExists(node):
        return None
    nt = cmds.nodeType(node)
    if nt == 'file':
        return node
    if nt == 'layeredTexture':
        indices = cmds.getAttr(f'{node}.inputs', multiIndices=True) or []
        vis = [i for i in indices if _get_bool(node, f'inputs[{i}].isVisible', True)]
        if len(vis) == 1:
            idx = vis[0]
            c_src, _ = _source_node(node, f'inputs[{idx}].color')
            a_src, _ = _source_node(node, f'inputs[{idx}].alpha')
            if c_src and not a_src and cmds.nodeType(c_src) == 'file' and abs(_get_float(node, f'inputs[{idx}].alpha', 1.0) - 1.0) < 1e-4:
                return c_src
    return None


def _is_identity_curve(pts):
    if len(pts) != 2:
        return False
    pts = sorted(pts)
    return abs(pts[0][0]) < 1e-4 and abs(pts[0][1]) < 1e-4 and abs(pts[1][0] - 1.0) < 1e-4 and abs(pts[1][1] - 1.0) < 1e-4


def _try_resolve_tinted_same_tex(layer_node, attr, base_file_node, base_tex_id):
    """If layer_node.attr is a pure multiplicative tint of base_file_node, reuse base_tex_id (0 extra VRAM)."""
    if not base_file_node or base_tex_id < 0:
        return None
    src, _ = _source_node(layer_node, attr)
    if not src or not cmds.objExists(src):
        return None
    nt = cmds.nodeType(src)
    if nt == 'file' and src == base_file_node:
        return (1.0, 1.0, 1.0), base_tex_id
    if nt == 'remapHsv':
        c_src, _ = _source_node(src, 'color')
        if c_src != base_file_node:
            return None
        h_idx = cmds.getAttr(f'{src}.hue', multiIndices=True) or []
        s_idx = cmds.getAttr(f'{src}.saturation', multiIndices=True) or []
        v_idx = cmds.getAttr(f'{src}.value', multiIndices=True) or []
        h_pts = [(_get_float(src, f'hue[{i}].hue_Position'), _get_float(src, f'hue[{i}].hue_FloatValue')) for i in h_idx]
        s_pts = [(_get_float(src, f'saturation[{i}].saturation_Position'), _get_float(src, f'saturation[{i}].saturation_FloatValue')) for i in s_idx]
        v_pts = sorted([(_get_float(src, f'value[{i}].value_Position'), _get_float(src, f'value[{i}].value_FloatValue')) for i in v_idx])
        if _is_identity_curve(h_pts) and _is_identity_curve(s_pts) and len(v_pts) == 2 and abs(v_pts[0][0]) < 1e-4 and abs(v_pts[0][1]) < 1e-4 and abs(v_pts[1][0] - 1.0) < 1e-4:
            k = float(v_pts[1][1])
            return (k, k, k), base_tex_id
        return None
    if nt == 'layeredTexture':
        indices = sorted((cmds.getAttr(f'{src}.inputs', multiIndices=True) or []), reverse=True)
        vis = [i for i in indices if _get_bool(src, f'inputs[{i}].isVisible', True)]
        if not vis:
            return None
        # Bottom layer must be base_file_node (mode 0 or 1, alpha 1.0); all upper layers must be constant Multiply (mode 6)
        b_idx = vis[0]
        b_src, _ = _source_node(src, f'inputs[{b_idx}].color')
        b_asrc, _ = _source_node(src, f'inputs[{b_idx}].alpha')
        b_bm = int(_get_float(src, f'inputs[{b_idx}].blendMode', 1.0))
        if b_src != base_file_node or b_asrc or b_bm not in (0, 1) or abs(_get_float(src, f'inputs[{b_idx}].alpha', 1.0) - 1.0) > 1e-4:
            return None
        tint = [1.0, 1.0, 1.0]
        for idx in vis[1:]:
            c_src, _ = _source_node(src, f'inputs[{idx}].color')
            a_src, _ = _source_node(src, f'inputs[{idx}].alpha')
            bm = int(_get_float(src, f'inputs[{idx}].blendMode', 1.0))
            if c_src or a_src or bm != 6:
                return None
            col = _get_rgb(src, f'inputs[{idx}].color', (1.0, 1.0, 1.0))
            alpha = _get_float(src, f'inputs[{idx}].alpha', 1.0)
            for k in range(3):
                tint[k] = tint[k] * (col[k] * alpha + (1.0 - alpha))
        return (tint[0], tint[1], tint[2]), base_tex_id
    return None


def _eval_facing_ramp_1d(ramp_spec):
    """Evaluate a Maya ramp or Arnold aiRampRgb driven by samplerInfo.facingRatio into (512,) float32 + sig.

    ramp_spec may be a node name or (node_name, invert_bool).
    """
    if not ramp_spec:
        return None, None
    if isinstance(ramp_spec, tuple):
        ramp_node, invert = ramp_spec[0], bool(ramp_spec[1])
    else:
        ramp_node, invert = ramp_spec, False
    if not ramp_node or not cmds.objExists(ramp_node):
        return None, None
    nt = cmds.nodeType(ramp_node)
    if nt == 'aiRampRgb':
        ramp_attr = 'ramp' if _attr_exists(ramp_node, 'ramp') else 'aiRamp'
        indices = cmds.getAttr(f'{ramp_node}.{ramp_attr}', multiIndices=True) or []
        entries = []
        for idx in indices:
            pos = _get_float(ramp_node, f'{ramp_attr}[{idx}].{ramp_attr}_Position',
                             _get_float(ramp_node, f'{ramp_attr}[{idx}].aiRampp', 0.0))
            col = _get_rgb(ramp_node, f'{ramp_attr}[{idx}].{ramp_attr}_Color',
                           _get_rgb(ramp_node, f'{ramp_attr}[{idx}].aiRampcv', (0.0, 0.0, 0.0)))
            interp = int(_get_float(ramp_node, f'{ramp_attr}[{idx}].{ramp_attr}_Interp',
                                    _get_float(ramp_node, f'{ramp_attr}[{idx}].aiRampi', 1.0)))
            entries.append((pos, col, interp))
        if not entries:
            return None, None
        curve = _eval_1d_ramp_entries(entries, RAMP_WIDTH)[:, 0]
        if invert:
            curve = 1.0 - curve
        sig = ('facing_airamp', ramp_node, invert, tuple((round(p, 5), tuple(round(x, 4) for x in c), it) for p, c, it in sorted(entries)))
        return np.clip(curve, 0.0, 1.0).astype(np.float32), sig
    if nt != 'ramp':
        return None, None
    indices = cmds.getAttr(f'{ramp_node}.colorEntryList', multiIndices=True) or []
    interp_mode = int(_get_float(ramp_node, 'interpolation', 1.0))
    entries = []
    for idx in indices:
        pos = _get_float(ramp_node, f'colorEntryList[{idx}].position', 0.0)
        col = _get_rgb(ramp_node, f'colorEntryList[{idx}].color', (1.0, 1.0, 1.0))
        entries.append((pos, col))
    if not entries:
        return None, None
    entries.sort(key=lambda e: e[0])
    t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
    lut = np.zeros((RAMP_WIDTH, 3), dtype=np.float32)
    if len(entries) == 1:
        lut[:] = entries[0][1]
    else:
        lut[t <= entries[0][0]] = entries[0][1]
        lut[t >= entries[-1][0]] = entries[-1][1]
        for i in range(len(entries) - 1):
            pa, ca = entries[i]
            pb, cb = entries[i + 1]
            mask = (t >= pa) & (t < pb)
            if not np.any(mask):
                continue
            if pb <= pa + 1e-7 or interp_mode == 0:
                lut[mask] = ca
            else:
                u = (t[mask] - pa) / (pb - pa)
                if interp_mode == 2:
                    u = u * u
                elif interp_mode == 3:
                    u = 1.0 - (1.0 - u) * (1.0 - u)
                elif interp_mode == 4:
                    u = 0.5 * (1.0 - np.cos(u * math.pi))
                ca_arr = np.asarray(ca, dtype=np.float32)
                cb_arr = np.asarray(cb, dtype=np.float32)
                lut[mask] = ca_arr[None, :] * (1.0 - u[:, None]) + cb_arr[None, :] * u[:, None]
    curve = (1.0 - lut[:, 0]) if invert else lut[:, 0]
    sig = ('facing_ramp', ramp_node, invert, interp_mode, tuple((round(p, 5), tuple(round(x, 4) for x in c)) for p, c in entries))
    return np.clip(curve, 0.0, 1.0).astype(np.float32), sig


def _extract_dual_facing_lut(shadow_ramp, rim_ramp):
    """Pack shadowFacing (.r, default 1.0) and rimFacing (.g, default 0.0) into one 512x1 RGBA LUT."""
    shd_c, shd_sig = _eval_facing_ramp_1d(shadow_ramp) if shadow_ramp else (None, None)
    rim_c, rim_sig = _eval_facing_ramp_1d(rim_ramp) if rim_ramp else (None, None)
    if shd_c is None and rim_c is None:
        return -1
    rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
    rgba[0, :, 0] = shd_c if shd_c is not None else 1.0
    rgba[0, :, 1] = rim_c if rim_c is not None else 0.0
    rgba[0, :, 2] = 0.0
    return _upload_texture_array(rgba, ('dual_facing', shd_sig, rim_sig))


def _extract_layered_toon(layer_node, allow_flat=True, matte_node=None):
    """Extract studio aiMatte -> aiLayerRgba (nomal_key + shadow + rim + hight_light) network."""
    # Layer 1: base / key color (enabled by default on aiLayerRgba)
    key_src, _ = _source_node(layer_node, 'input1')
    base_file_node = _primary_file_node(key_src) if key_src else None
    key_col, key_tex = _resolve_color_and_tex(layer_node, 'input1', (0.8, 0.8, 0.8))

    found_toon = False
    base_weight = 1.0
    base_ramp_id = -1
    shadow_col = key_col
    shadow_tex = -1
    shadow_mix = 0.0
    shadow_invert = 1
    shadow_facing_ramp = None

    spec_weight = 0.0
    spec_col = (1.0, 1.0, 1.0)
    highlight_tex = -1
    spec_rough = 0.2
    spec_aniso = 0.0
    spec_rot = 0.0
    spec_ramp_id = -1
    highlight_mix = 0.0
    highlight_source = 0
    highlight_facing_id = -1

    proj_data = None   # (proj_node, mat16, rgba_2d, sig)
    proj_target = 0    # 0=none, 1=highlightMask, 2=specRoughness

    rim_weight = 0.0
    rim_col = (1.0, 1.0, 1.0)
    rim_width = 0.2
    rim_tint = 0.0
    rim_facing_ramp = None

    def _resolve_layer_col(attr_name, default_col):
        dedup = _try_resolve_tinted_same_tex(layer_node, attr_name, base_file_node, key_tex)
        if dedup is not None:
            return dedup
        return _resolve_color_and_tex(layer_node, attr_name, default_col)

    for idx in range(2, 9):
        if not _get_bool(layer_node, f'enable{idx}', False):
            continue
        mix_src, _ = _source_node(layer_node, f'mix{idx}')
        toon_node, inverted, facing_ramp, proj_info, remap_node = _trace_toon_mask(mix_src)
        if not toon_node and not facing_ramp and not proj_info:
            continue
        found_toon = True
        layer_name = (cmds.getAttr(f'{layer_node}.name{idx}') or '').lower() if _attr_exists(layer_node, f'name{idx}') else ''
        is_hl_layer = ('light' in layer_name or 'spec' in layer_name or 'hi' in layer_name)
        is_rim_layer = ('rim' in layer_name)

        if toon_node is None and proj_info is not None:
            # Pure 3D planar projection mask (e.g. anime window reflection stripes)
            spec_col, highlight_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            highlight_source = 3
            highlight_facing_id = -1
            highlight_mix = 1.0
            proj_data = proj_info
            proj_target = 1
            continue

        if toon_node is None and facing_ramp is not None:
            # Pure samplerInfo.facingRatio ramp: dedicated L4(rim) Over-layer vs L5(hight_light)
            if is_rim_layer:
                rim_col, _ = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
                rim_facing_ramp = facing_ramp
                rim_weight = 1.0
                rim_width = -1.0  # Marks Over-blend L4(rim) using shadowFacingSampler.g
            elif is_hl_layer or shadow_mix > 0.0:
                spec_col, highlight_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
                highlight_source = 2
                highlight_facing_id = _extract_facing_ramp_lut(facing_ramp)
                highlight_mix = 1.0
            else:
                shadow_col, shadow_tex = _resolve_layer_col(f'input{idx}', (0.3, 0.3, 0.3))
                shadow_facing_ramp = facing_ramp
                shadow_mix = 1.0
                shadow_invert = 0
            continue

        t_base = _get_float(toon_node, 'base', 1.0)
        t_spec = _get_float(toon_node, 'specular', 1.0)
        t_spec_col = _get_rgb(toon_node, 'specularColor', (1.0, 1.0, 1.0))
        t_rim = _get_float(toon_node, 'rimLight', 0.0)

        # Classify whether this aiToon drives a diffuse shadow mask or specular/highlight mask
        is_spec_switch = (t_base <= 1e-4 and t_spec > 0.0)
        is_rim_switch = (t_base <= 1e-4 and t_rim > 0.0 and not is_spec_switch)

        if is_spec_switch:
            spec_col, highlight_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            spec_weight = t_spec
            spec_rough = _get_float(toon_node, 'specularRoughness', 0.2)
            spec_aniso = _get_float(toon_node, 'specularAnisotropy', 0.0)
            spec_rot = _get_float(toon_node, 'specularRotation', 0.0)
            sr_node, _ = _source_node(toon_node, 'specularTonemap')
            spec_ramp_id = _extract_ramp_lut(sr_node, remap_hsv_node=remap_node) if sr_node else -1
            highlight_source = 0
            highlight_facing_id = _extract_facing_ramp_lut(facing_ramp) if facing_ramp is not None else -1
            rough_proj = _extract_spec_roughness_proj(toon_node)
            if rough_proj is not None and proj_data is None:
                proj_data = rough_proj
                proj_target = 2
            highlight_mix = 1.0
        elif is_rim_switch:
            rim_col, _ = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            rim_weight = t_rim
            rim_width = _get_float(toon_node, 'rimLightWidth', 0.2)
            rim_tint = _get_float(toon_node, 'rimLightTint', 0.0)
        elif (is_hl_layer or shadow_mix > 0.0) and facing_ramp is not None and not inverted:
            # Highlight masked by diffuse litMask * facingRatio ramp (e.g. AAA.mb shdsg4)
            spec_col, highlight_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            highlight_source = 1
            highlight_facing_id = _extract_facing_ramp_lut(facing_ramp)
            highlight_mix = 1.0
            if base_ramp_id < 0:
                base_weight = t_base
                br_node, _ = _source_node(toon_node, 'baseTonemap')
                base_ramp_id = _extract_ramp_lut(br_node) if br_node else -1
        else:
            shadow_col, shadow_tex = _resolve_layer_col(f'input{idx}', (0.3, 0.3, 0.3))
            br_node, _ = _source_node(toon_node, 'baseTonemap')
            if br_node and _is_facing_ratio_ramp(br_node):
                # aiRampRgb.input <- samplerInfo.facingRatio overrides N.L with N.V (e.g. ccc.mb glass dome)
                base_weight = 0.0
                base_ramp_id = -1
                shadow_mix = 1.0
                shadow_invert = 1
                shadow_facing_ramp = (br_node, inverted)
            else:
                base_weight = t_base
                base_ramp_id = _extract_ramp_lut(br_node, remap_hsv_node=remap_node) if br_node else -1
                shadow_mix = 1.0
                shadow_invert = 1 if inverted else 0
                if facing_ramp is not None:
                    shadow_facing_ramp = facing_ramp
            # Also honor specular if enabled on the same toon switch
            if t_spec > 0.0 and any(v > 1e-4 for v in t_spec_col) and highlight_mix == 0.0:
                sr_node, _ = _source_node(toon_node, 'specularTonemap')
                if sr_node:
                    spec_ramp_id = _extract_ramp_lut(sr_node)
                    spec_weight = t_spec
                    spec_rough = _get_float(toon_node, 'specularRoughness', 0.2)
                    spec_aniso = _get_float(toon_node, 'specularAnisotropy', 0.0)
                    spec_rot = _get_float(toon_node, 'specularRotation', 0.0)

    if not found_toon and not allow_flat:
        return None

    shadow_facing_id = _extract_dual_facing_lut(shadow_facing_ramp, rim_facing_ramp)

    # Resolve aiMatte.opacity (UV alpha cutout as compact R8_UNORM or 3D projection glass opacity)
    opacity_tex_id = -1
    opacity_source = 0
    op_info = _extract_opacity_source(matte_node) if matte_node else None
    if op_info is not None:
        if op_info[0] == 'uv':
            _, op_mask, op_sig = op_info
            if op_mask is None and op_sig in _tex_cache:
                opacity_tex_id = _tex_cache[op_sig][0]
            else:
                opacity_tex_id = _upload_mask_r8_array(op_mask, op_sig)
            opacity_source = 1
        elif op_info[0] == 'proj':
            _, op_pnode, op_mat, op_alpha_2d, op_sig = op_info
            opacity_source = 2
            if proj_data is not None:
                pnode, mat, p_rgba, psig = proj_data
                h, w = p_rgba.shape[0], p_rgba.shape[1]
                a2d = op_alpha_2d
                if a2d.shape[0] != h or a2d.shape[1] != w:
                    yi = np.linspace(0, a2d.shape[0] - 1, h).astype(np.int32)
                    xi = np.linspace(0, a2d.shape[1] - 1, w).astype(np.int32)
                    a2d = a2d[np.ix_(yi, xi)]
                merged = p_rgba.copy()
                merged[..., 3] = a2d
                proj_data = (pnode, mat, merged, ('proj_with_op', psig, op_sig))
            else:
                h, w = op_alpha_2d.shape[0], op_alpha_2d.shape[1]
                p_rgba = np.ones((h, w, 4), dtype=np.float32)
                p_rgba[..., 3] = op_alpha_2d
                proj_data = (op_pnode, op_mat, p_rgba, op_sig)

    proj_tex_id = -1
    proj_matrix = None
    if proj_data is not None:
        _, proj_matrix, p_rgba, psig = proj_data
        proj_tex_id = _upload_texture_array(p_rgba, ('proj2d', psig))

    return dict(
        toon_mode=1,
        base_weight=base_weight,
        base_color=key_col,
        indirect_diffuse=0.0,
        shadow_color=shadow_col,
        shadow_mix=shadow_mix,
        shadow_invert=shadow_invert,
        spec_weight=spec_weight,
        spec_color=spec_col,
        spec_roughness=spec_rough,
        spec_anisotropy=spec_aniso,
        spec_rotation=spec_rot,
        highlight_mix=highlight_mix,
        highlight_source=highlight_source,
        rim_weight=rim_weight,
        rim_color=rim_col,
        rim_width=rim_width,
        rim_tint=rim_tint,
        emission_weight=0.0,
        emission_color=(0.0, 0.0, 0.0),
        clamp_output=1 if _get_bool(layer_node, 'clamp', True) else 0,
        base_tex_id=key_tex,
        shadow_tex_id=shadow_tex,
        base_ramp_id=base_ramp_id,
        spec_ramp_id=spec_ramp_id,
        shadow_facing_id=shadow_facing_id,
        highlight_facing_id=highlight_facing_id,
        highlight_tex_id=highlight_tex,
        opacity_tex_id=opacity_tex_id,
        opacity_source=opacity_source,
        proj_tex_id=proj_tex_id,
        proj_target=proj_target,
        proj_matrix=proj_matrix,
        source_kind='layered_aiLayerRgba',
        source_node=layer_node,
    )


def _eval_layer_color_2d(layer_node, attr, default=(0.8, 0.8, 0.8)):
    src, _ = _source_node(layer_node, attr)
    if not src:
        return _get_rgb(layer_node, attr, default), None, ('c', default)
    return _evaluate_color_source(src)


def _extract_layer_shader(layer_shader_node):
    """Extract aiLayerShader blending multiple aiMatte->aiLayerRgba toon shaders."""
    layers = []
    for idx in range(1, 9):
        if idx > 1 and not _get_bool(layer_shader_node, f'enable{idx}', False):
            continue
        in_node, _ = _source_node(layer_shader_node, f'input{idx}')
        if not in_node or not cmds.objExists(in_node):
            continue
        nt = cmds.nodeType(in_node)
        rgba_node = None
        if nt == 'aiMatte':
            c_src, _ = _source_node(in_node, 'color')
            if c_src and cmds.nodeType(c_src) == 'aiLayerRgba':
                rgba_node = c_src
        elif nt == 'aiLayerRgba':
            rgba_node = in_node
        if not rgba_node:
            continue
        spec = _extract_layered_toon(rgba_node, allow_flat=True)
        if spec is None:
            continue
        mix_src, mix_plug = _source_node(layer_shader_node, f'mix{idx}')
        if mix_src:
            m_const_rgb, m_arr, m_sig = _evaluate_color_source(mix_src)
            use_alpha = 'Alpha' in (mix_plug or '')
            if m_arr is not None:
                m_mask = m_arr[..., 3:4] if use_alpha else m_arr[..., 0:1]
            else:
                m_mask = float(m_const_rgb[0])
        else:
            m_mask = _get_float(layer_shader_node, f'mix{idx}', 1.0)
            m_sig = ('m', round(m_mask, 5))
        layers.append((idx, rgba_node, spec, m_mask, m_sig))

    if not layers:
        return None
    if len(layers) == 1:
        return layers[0][2]

    # Blend 2D base and shadow colors across layers (preserving shared toon switch from L1)
    base_spec = dict(layers[0][2])
    h = w = DEFAULT_TEX_RES

    def _to_2d(rgb, arr):
        if arr is not None:
            out = arr[..., :3]
            if out.shape[0] != h or out.shape[1] != w:
                yi = np.linspace(0, out.shape[0] - 1, h).astype(np.int32)
                xi = np.linspace(0, out.shape[1] - 1, w).astype(np.int32)
                out = out[np.ix_(yi, xi)]
            return out.astype(np.float32)
        return np.broadcast_to(np.asarray(rgb, dtype=np.float32), (h, w, 3)).copy()

    def _mask_2d(m):
        if isinstance(m, np.ndarray):
            if m.shape[0] != h or m.shape[1] != w:
                yi = np.linspace(0, m.shape[0] - 1, h).astype(np.int32)
                xi = np.linspace(0, m.shape[1] - 1, w).astype(np.int32)
                m = m[np.ix_(yi, xi)]
            return np.clip(m, 0.0, 1.0).astype(np.float32)
        return float(max(0.0, min(1.0, m)))

    key_acc = None
    shd_acc = None
    sigs = []
    for pos_i, (idx, rgba_node, sp, m_mask, m_sig) in enumerate(layers):
        kc, ka, ks = _eval_layer_color_2d(rgba_node, 'input1', (0.8, 0.8, 0.8))
        sc, sa, ss = _eval_layer_color_2d(rgba_node, 'input3', kc)
        k2 = _to_2d(kc, ka)
        s2 = _to_2d(sc, sa)
        sigs.append((idx, ks, ss, m_sig))
        if pos_i == 0:
            key_acc = k2
            shd_acc = s2
        else:
            alpha = _mask_2d(m_mask)
            key_acc = key_acc * (1.0 - alpha) + k2 * alpha
            shd_acc = shd_acc * (1.0 - alpha) + s2 * alpha

    key_rgba = np.ones((h, w, 4), dtype=np.float32)
    key_rgba[..., :3] = key_acc
    shd_rgba = np.ones((h, w, 4), dtype=np.float32)
    shd_rgba[..., :3] = shd_acc

    base_spec['base_color'] = (1.0, 1.0, 1.0)
    base_spec['base_tex_id'] = _upload_texture_array(key_rgba, ('layerShader_key', layer_shader_node, tuple(sigs)))
    base_spec['shadow_color'] = (1.0, 1.0, 1.0)
    base_spec['shadow_tex_id'] = _upload_texture_array(shd_rgba, ('layerShader_shd', layer_shader_node, tuple(sigs)))
    base_spec['source_kind'] = 'layered_aiLayerShader'
    base_spec['source_node'] = layer_shader_node
    return base_spec


def extract_shading_engine(sg):
    """Inspect a shadingEngine and return a toon material spec dict, or None if non-toon."""
    shader, _ = _source_node(sg, 'aiSurfaceShader', 'ai_surface_shader')
    if not shader:
        cand, _ = _source_node(sg, 'surfaceShader')
        if cand and cmds.nodeType(cand) in ('aiToon', 'aiMatte', 'aiLayerRgba', 'aiLayerShader'):
            shader = cand
    if not shader or not cmds.objExists(shader):
        return None

    ntype = cmds.nodeType(shader)
    if ntype == 'aiToon':
        return _extract_direct_aitoon(shader)
    if ntype == 'aiMatte':
        col_src, _ = _source_node(shader, 'color')
        if col_src and cmds.nodeType(col_src) == 'aiLayerRgba':
            return _extract_layered_toon(col_src, allow_flat=True, matte_node=shader)
        if col_src and cmds.nodeType(col_src) == 'aiToon':
            return _extract_direct_aitoon(col_src)
    if ntype == 'aiLayerRgba':
        return _extract_layered_toon(shader, allow_flat=True)
    if ntype == 'aiLayerShader':
        return _extract_layer_shader(shader)
    return None


def _face_ranges(mesh_path, face_indices):
    if len(face_indices) == 0:
        return []
    indices = np.sort(np.asarray(face_indices, dtype=np.int32))
    starts = np.r_[0, np.flatnonzero(np.diff(indices) > 1) + 1]
    ends = np.r_[starts[1:] - 1, len(indices) - 1]
    return [f'{mesh_path}.f[{indices[a]}:{indices[b]}]' for a, b in zip(starts, ends)]


def sync(force=False):
    """Scan scene shadingEngines and meshes, and upload aiToon buckets to reaPencilToon.mll."""
    global _dirty, _last_summary
    if _watchers_stale:
        _watch_toon_nodes()
    if not force and not _dirty:
        return _last_summary

    # Scan scene meshes first via MItDag so we only decode/extract shadingEngines actually assigned to geometry.
    mesh_records = []
    used_sgs = set()
    it = om.MItDag(om.MItDag.kDepthFirst, om.MFn.kMesh)
    while not it.isDone():
        try:
            path = it.getPath()
            if not om.MFnDagNode(path).isIntermediateObject:
                fn = om.MFnMesh(path)
                n_poly = fn.numPolygons
                if n_poly > 0:
                    engines, face_sg_ids = fn.getConnectedShaders(path.instanceNumber())
                    sg_names = [om.MFnDependencyNode(e).name() for e in engines]
                    used_sgs.update(sg_names)
                    mesh_records.append((path.fullPathName(), n_poly, sg_names, face_sg_ids))
        except Exception:
            pass
        it.next()

    _predecode_scene_textures(used_sgs)
    _preblend_layered_textures(used_sgs)

    sg_specs = {}
    for sg in used_sgs:
        spec = extract_shading_engine(sg)
        if spec is not None:
            sg_specs[sg] = spec

    bucket_targets = {sg: [] for sg in sg_specs}
    non_toon_meshes = []
    toon_mesh_count = 0
    mixed_mesh_count = 0

    for mesh_name, n_poly, sg_names, face_sg_ids in mesh_records:
        toon_slot_indices = [i for i, name in enumerate(sg_names) if name in sg_specs]

        if not toon_slot_indices:
            non_toon_meshes.append(mesh_name)
            continue

        toon_mesh_count += 1

        # Single toon shader covers the entire mesh -> fast full-mesh assignment
        if len(sg_names) == 1 and len(toon_slot_indices) == 1:
            bucket_targets[sg_names[0]].append(mesh_name)
            continue

        face_arr = np.asarray(face_sg_ids, dtype=np.int32)

        # Multi-shader mesh: assign per-face ranges to each toon SG, and route non-toon faces to Pass 0
        has_non_toon_face = False
        assigned_mask = np.zeros(n_poly, dtype=bool)
        for slot_idx in toon_slot_indices:
            sg_name = sg_names[slot_idx]
            faces = np.flatnonzero(face_arr == slot_idx)
            if len(faces) == n_poly:
                bucket_targets[sg_name].append(mesh_name)
                assigned_mask[:] = True
            elif len(faces) > 0:
                mixed_mesh_count += 1
                bucket_targets[sg_name].extend(_face_ranges(mesh_name, faces))
                assigned_mask[faces] = True

        if not np.all(assigned_mask):
            has_non_toon_face = True
        if has_non_toon_face:
            non_toon_meshes.append(mesh_name)

    active_buckets = []
    if _library is not None:
        _library.rp_toon_begin()
        _library.rp_toon_set_non_toon('\n'.join(non_toon_meshes).encode('utf-8'))

    f3 = c.c_float * 3
    for sg, spec in sorted(sg_specs.items()):
        targets = bucket_targets.get(sg) or []
        if not targets:
            continue
        if _library is not None:
            ok = _library.rp_toon_add_bucket(
                sg.encode('utf-8'),
                int(spec['toon_mode']),
                float(spec['base_weight']), f3(*spec['base_color']), float(spec['indirect_diffuse']),
                f3(*spec['shadow_color']), float(spec['shadow_mix']), int(spec['shadow_invert']),
                float(spec['spec_weight']), f3(*spec['spec_color']), float(spec['spec_roughness']), float(spec['highlight_mix']),
                float(spec['rim_weight']), f3(*spec['rim_color']), float(spec['rim_width']), float(spec['rim_tint']),
                float(spec['emission_weight']), f3(*spec['emission_color']), int(spec['clamp_output']),
                int(spec['base_tex_id']), int(spec['shadow_tex_id']),
                int(spec['base_ramp_id']), int(spec['spec_ramp_id']),
                '\n'.join(targets).encode('utf-8'),
            )
            if not ok:
                continue
            if hasattr(_library, 'rp_toon_set_last_bucket_extra'):
                _library.rp_toon_set_last_bucket_extra(
                    int(spec.get('shadow_facing_id', -1)),
                    int(spec.get('highlight_facing_id', -1)),
                    int(spec.get('highlight_source', 0)),
                )
            if hasattr(_library, 'rp_toon_set_last_bucket_v2'):
                pm = spec.get('proj_matrix')
                pm_ptr = (c.c_double * 16)(*pm) if pm is not None else None
                _library.rp_toon_set_last_bucket_v2(
                    int(spec.get('highlight_tex_id', -1)),
                    int(spec.get('opacity_tex_id', -1)),
                    int(spec.get('opacity_source', 0)),
                    int(spec.get('proj_tex_id', -1)),
                    int(spec.get('proj_target', 0)),
                    pm_ptr,
                )
            if hasattr(_library, 'rp_toon_set_last_bucket_spec_aniso'):
                _library.rp_toon_set_last_bucket_spec_aniso(
                    float(spec.get('spec_anisotropy', 0.0)),
                    float(spec.get('spec_rotation', 0.0)),
                )
        active_buckets.append(dict(
            shading_engine=sg,
            kind=spec['source_kind'],
            source=spec['source_node'],
            targets=len(targets),
            has_base_tex=spec['base_tex_id'] >= 0,
            has_shadow_tex=spec['shadow_tex_id'] >= 0,
            has_highlight_tex=spec.get('highlight_tex_id', -1) >= 0,
            has_base_ramp=spec['base_ramp_id'] >= 0,
            has_spec_ramp=spec['spec_ramp_id'] >= 0,
            has_shadow_facing=spec.get('shadow_facing_id', -1) >= 0,
            has_highlight_facing=spec.get('highlight_facing_id', -1) >= 0,
            has_proj=spec.get('proj_tex_id', -1) >= 0,
            opacity_source=spec.get('opacity_source', 0),
            has_highlight=spec['highlight_mix'] > 0.0 and (spec['spec_weight'] > 0.0 or spec.get('highlight_source', 0) > 0),
        ))

    if _library is not None:
        _library.rp_toon_end()

    _dirty = False
    _last_summary = dict(
        enabled=enabled(),
        native_loaded=_library is not None,
        toon_buckets=len(active_buckets),
        toon_meshes=toon_mesh_count,
        mixed_face_meshes=mixed_mesh_count,
        non_toon_meshes=len(non_toon_meshes),
        textures_cached=len(_tex_cache),
        buckets=active_buckets,
    )
    return _last_summary


def on_setup(destination):
    """Per-frame hook called from C++ PreviewToonOverride::setup()."""
    global _pending_helper
    from . import fast_targets, viewport, preview_renderers

    if fast_targets._watching:
        fast_targets._watching = False
        viewport._scene_changed()

    live = viewport._gpu_scene
    alpha_active = bool(live and any(m.get('_gpu_alpha', {}).get('groups') for m in live.scene['meshes']))
    if _library is not None:
        _library.rp_toon_set_alpha_mode(int(alpha_active))
        if _dirty:
            sync()

    helper_ready = viewport.helper_ready()
    if not _pending_helper and not helper_ready:
        _pending_helper = True

        def create():
            global _pending_helper
            try:
                if preview_renderers.allowed(destination):
                    viewport.enable(_from_renderer=True)
            finally:
                _pending_helper = False
                if _library is not None:
                    _library.rp_toon_set_python_dirty(1)

        utils.executeDeferred(create)
    elif _library is not None and not _dirty and not fast_targets._watching:
        # Clear C++ Python-dirty flag so subsequent interactive frames run 100% in C++ with zero Python overhead!
        _library.rp_toon_set_python_dirty(0)


def status():
    info = dict(_last_summary)
    if _library is not None:
        lcount = _library.rp_toon_light_count()
        lights = []
        df = (c.c_float * 4)()
        cl = (c.c_float * 4)()
        for i in range(lcount):
            if _library.rp_toon_get_light(i, df, cl):
                lights.append(dict(
                    direction=[float(df[0]), float(df[1]), float(df[2])],
                    flags=int(df[3]),
                    color=[float(cl[0]), float(cl[1]), float(cl[2])],
                    luminance=float(cl[3]),
                ))
        info.update(
            frames=int(_library.rp_toon_frames()),
            cpp_buckets=int(_library.rp_toon_bucket_count()),
            directional_lights=lights,
            last_error=_library.rp_toon_last_error().decode('utf-8', errors='replace'),
        )
    return info
