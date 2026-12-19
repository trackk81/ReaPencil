"""Real-time GPU HDR Post-Processing & Camera DOF Studio Panel for ReaPencil Preview.

- Per-shot scene persistence on a native Maya ``network`` node (``reaPencilPostProcess``):
  automatically loads on SceneOpened, resets on NewSceneOpened, and supports importing/exporting
  ``.json`` presets as well as importing saved settings directly from another ``.ma`` scene.
- DaVinci Resolve-inspired PySide6 dark UI with interactive Lift / Gamma / Gain Color Wheels,
  ribbed master luminance wheels, compact grading scrub bars, Bloom, Lens/Detail controls,
  and a live-synced Camera DOF section (directly reading/writing the active viewport camera's
  Arnold / Maya DOF attributes + 1-click "Focus on Selected").
"""

from __future__ import annotations

import ctypes
import json
import math
import re
from pathlib import Path

from . import post_animation as anim

WINDOW = 'reaPencilPostProcessWindow'
WORKSPACE_CONTROL = 'reaPencilPostProcessWorkspaceControl'
NODE_NAME = 'reaPencilPostProcess'
ATTR_NAME = 'rpPostProcessJson'
SCHEMA_VERSION = 1

_SQRT3 = math.sqrt(3.0)

TONE_MAP_MODES = (
    (0, 'Off (Maya OCIO)', '끄기 (Maya OCIO 유지)'),
    (1, 'ACES Filmic', 'ACES Filmic'),
    (2, 'AgX (Smooth Highlights)', 'AgX (부드러운 하이라이트)'),
    (3, 'Filmic (Uncharted 2)', 'Filmic (Uncharted 2)'),
)

_OUTLINE_SET_FIELD_MAP = (
    ('outline_scope', 'scope'),
    ('outline_width', 'width'),
    ('outline_offset', 'offset'),
    ('outline_opacity', 'opacity'),
    ('outline_spacing', 'spacing'),
    ('outline_wobble', 'wobble'),
    ('outline_breaks', 'breaks'),
    ('outline_passes', 'passes'),
    ('outline_seed', 'seed'),
    ('outline_boil', 'boil'),
    ('outline_color', 'color'),
    ('outline_distance_scale', 'distance_scale'),
    ('outline_ref_distance', 'ref_distance'),
    ('outline_targets', 'targets'),
)


def default_outline_set(name='Outline Set 1'):
    """Return a fresh Brush Outline Set configuration dict."""
    return {
        'name': str(name or 'Outline Set 1').strip() or 'Outline Set 1',
        'enabled': True,
        'scope': 0,       # 0 = selected target objects/sets only, 1 = all visible scene objects
        'width': 1.45,
        'offset': 2.0,
        'opacity': 0.92,
        'spacing': 2.8,
        'wobble': 1.2,
        'breaks': 0.28,
        'passes': 2,      # 1..5 strokes
        'seed': 17,       # 0..999
        'boil': 0,        # 0=Still, 1=On ones, 2=On twos, 3=On threes
        'color': [0.012, 0.009, 0.021],
        'distance_scale': False,  # True = shrink offset/width/spacing/wobble proportionally with camera distance
        'ref_distance': 10.0,     # Camera distance where 1.0x px size applies
        'targets': [],    # list of Maya DAG paths / objectSets / transforms
    }


DEFAULT_SETTINGS = {
    'version': SCHEMA_VERSION,
    'enabled': False,
    # Bloom / Glow
    'bloom_enabled': True,
    'bloom_threshold': 1.0,
    'bloom_soft_knee': 0.5,
    'bloom_intensity': 0.40,
    'bloom_radius': 1.10,
    'bloom_tint': [1.0, 1.0, 1.0],
    # Color Grading & Tone Mapping
    'color_enabled': True,
    'tone_map_mode': 0,
    'exposure': 0.0,
    'contrast': 1.0,
    'saturation': 1.0,
    'temperature': 0.0,
    'tint': 0.0,
    'lift': [0.0, 0.0, 0.0],
    'gamma': [1.0, 1.0, 1.0],
    'gain': [1.0, 1.0, 1.0],
    # Vignette
    'vignette_enabled': False,
    'vignette_intensity': 0.35,
    'vignette_smoothness': 0.50,
    'vignette_roundness': 1.0,
    'vignette_color': [0.0, 0.0, 0.0],
    # Lens & Detail
    'chromatic_aberration': 0.0,
    'sharpen': 0.0,
    'grain_intensity': 0.0,
    'grain_size': 1.0,
    # Atmospheric Depth & Height Fog (Viewport Post-Process — works on aiToon, RTX & Hybrid)
    'fog_enabled': False,
    'fog_density': 0.18,
    'fog_start': 10.0,
    'fog_max_opacity': 0.85,
    'fog_height': 0.0,
    'fog_height_falloff': 0.0,
    'fog_color': [0.62, 0.76, 0.94],
    'fog_affect_background': 0.0,
    # Brush Studio Outer Ink Outline (GPU JFA Screen-Space Silhouette Ink with Multi-Set Per-Object Targeting)
    'outline_enabled': False,
    'outline_scope': 0,       # mirrored from active outline set for legacy compat
    'outline_width': 1.45,
    'outline_offset': 2.0,
    'outline_opacity': 0.92,
    'outline_spacing': 2.8,
    'outline_wobble': 1.2,
    'outline_breaks': 0.28,
    'outline_passes': 2,      # 1..5 strokes
    'outline_seed': 17,       # 0..999
    'outline_boil': 0,        # 0=Still, 1=On ones, 2=On twos, 3=On threes
    'outline_color': [0.012, 0.009, 0.021],
    'outline_distance_scale': False,
    'outline_ref_distance': 10.0,
    'outline_targets': [],    # list of Maya DAG paths / objectSets / transforms
    'outline_sets': [default_outline_set('Outline Set 1')],
    'outline_active_set': 0,
}

OUTLINE_STYLE_PRESETS = {
    'Clean': {
        'outline_width': 1.65,
        'outline_offset': 1.5,
        'outline_opacity': 0.97,
        'outline_spacing': 2.8,
        'outline_wobble': 0.0,
        'outline_breaks': 0.0,
        'outline_passes': 1,
    },
    'Double': {
        'outline_width': 1.55,
        'outline_offset': 1.8,
        'outline_opacity': 0.92,
        'outline_spacing': 3.3,
        'outline_wobble': 1.65,
        'outline_breaks': 0.26,
        'outline_passes': 2,
    },
    'Sketch': {
        'outline_width': 1.42,
        'outline_offset': 1.5,
        'outline_opacity': 0.94,
        'outline_spacing': 2.5,
        'outline_wobble': 3.15,
        'outline_breaks': 0.52,
        'outline_passes': 4,
    },
}

OUTLINE_PASSES_LABELS = (
    (1, 'One', '한 번'),
    (2, 'Two', '두 번'),
    (3, 'Three', '세 번'),
    (4, 'Four', '네 번'),
    (5, 'Five', '다섯 번'),
)

OUTLINE_BOIL_LABELS = (
    (0, 'Still', '고정'),
    (1, 'On ones', '매 프레임'),
    (2, 'On twos', '2프레임마다'),
    (3, 'On threes', '3프레임마다'),
)

PRESETS = (
    (
        'neutral',
        'Neutral (Clean Base)',
        '기본 (중립)',
        {
            'enabled': True,
            'bloom_enabled': False,
            'bloom_intensity': 0.0,
            'color_enabled': True,
            'tone_map_mode': 0,
            'exposure': 0.0,
            'contrast': 1.0,
            'saturation': 1.0,
            'temperature': 0.0,
            'tint': 0.0,
            'lift': [0.0, 0.0, 0.0],
            'gamma': [1.0, 1.0, 1.0],
            'gain': [1.0, 1.0, 1.0],
            'vignette_enabled': False,
            'chromatic_aberration': 0.0,
            'sharpen': 0.0,
            'grain_intensity': 0.0,
        },
    ),
    (
        'anime_glow',
        'Anime Glow',
        '애니메이션 글로우',
        {
            'enabled': True,
            'bloom_enabled': True,
            'bloom_threshold': 0.85,
            'bloom_soft_knee': 0.60,
            'bloom_intensity': 0.70,
            'bloom_radius': 1.35,
            'bloom_tint': [1.0, 0.98, 0.96],
            'color_enabled': True,
            'tone_map_mode': 0,
            'exposure': 0.05,
            'contrast': 1.05,
            'saturation': 1.10,
            'temperature': 0.04,
            'tint': 0.0,
            'lift': [0.0, 0.0, 0.0],
            'gamma': [1.0, 1.0, 1.0],
            'gain': [1.0, 1.0, 1.0],
            'vignette_enabled': False,
            'chromatic_aberration': 0.05,
            'sharpen': 0.20,
            'grain_intensity': 0.0,
        },
    ),
    (
        'cinematic_cool',
        'Cinematic Cool',
        '시네마틱 쿨',
        {
            'enabled': True,
            'bloom_enabled': True,
            'bloom_threshold': 1.0,
            'bloom_soft_knee': 0.50,
            'bloom_intensity': 0.45,
            'bloom_radius': 1.15,
            'bloom_tint': [0.90, 0.96, 1.0],
            'color_enabled': True,
            'tone_map_mode': 1,
            'exposure': 0.15,
            'contrast': 1.12,
            'saturation': 0.95,
            'temperature': -0.18,
            'tint': 0.02,
            'lift': [0.0, 0.005, 0.015],
            'gamma': [0.98, 1.0, 1.02],
            'gain': [1.04, 1.0, 0.98],
            'vignette_enabled': True,
            'vignette_intensity': 0.38,
            'vignette_smoothness': 0.55,
            'vignette_roundness': 0.85,
            'vignette_color': [0.0, 0.01, 0.03],
            'chromatic_aberration': 0.12,
            'sharpen': 0.15,
            'grain_intensity': 0.07,
            'grain_size': 1.1,
        },
    ),
    (
        'warm_sunset',
        'Warm Sunset',
        '따뜻한 노을',
        {
            'enabled': True,
            'bloom_enabled': True,
            'bloom_threshold': 0.78,
            'bloom_soft_knee': 0.65,
            'bloom_intensity': 0.75,
            'bloom_radius': 1.50,
            'bloom_tint': [1.0, 0.84, 0.64],
            'color_enabled': True,
            'tone_map_mode': 2,
            'exposure': 0.10,
            'contrast': 1.06,
            'saturation': 1.12,
            'temperature': 0.28,
            'tint': 0.05,
            'lift': [0.015, 0.005, 0.0],
            'gamma': [1.02, 1.0, 0.96],
            'gain': [1.08, 1.0, 0.90],
            'vignette_enabled': True,
            'vignette_intensity': 0.30,
            'vignette_smoothness': 0.60,
            'vignette_roundness': 0.90,
            'vignette_color': [0.04, 0.01, 0.0],
            'chromatic_aberration': 0.06,
            'sharpen': 0.10,
            'grain_intensity': 0.05,
            'grain_size': 1.0,
        },
    ),
    (
        'dreamy_pastel',
        'Dreamy Pastel',
        '드림 파스텔',
        {
            'enabled': True,
            'bloom_enabled': True,
            'bloom_threshold': 0.60,
            'bloom_soft_knee': 0.80,
            'bloom_intensity': 0.85,
            'bloom_radius': 1.85,
            'bloom_tint': [1.0, 0.94, 0.98],
            'color_enabled': True,
            'tone_map_mode': 2,
            'exposure': 0.12,
            'contrast': 0.92,
            'saturation': 0.92,
            'temperature': 0.06,
            'tint': 0.06,
            'lift': [0.025, 0.02, 0.035],
            'gamma': [1.04, 1.02, 1.05],
            'gain': [1.0, 0.98, 1.0],
            'vignette_enabled': True,
            'vignette_intensity': 0.18,
            'vignette_smoothness': 0.75,
            'vignette_roundness': 1.0,
            'vignette_color': [0.06, 0.04, 0.08],
            'chromatic_aberration': 0.08,
            'sharpen': 0.0,
            'grain_intensity': 0.03,
            'grain_size': 1.0,
        },
    ),
    (
        'crisp_toon',
        'Crisp Toon',
        '선명한 툰',
        {
            'enabled': True,
            'bloom_enabled': True,
            'bloom_threshold': 1.15,
            'bloom_soft_knee': 0.40,
            'bloom_intensity': 0.30,
            'bloom_radius': 0.95,
            'bloom_tint': [1.0, 1.0, 1.0],
            'color_enabled': True,
            'tone_map_mode': 0,
            'exposure': 0.0,
            'contrast': 1.08,
            'saturation': 1.14,
            'temperature': 0.0,
            'tint': 0.0,
            'lift': [0.0, 0.0, 0.0],
            'gamma': [1.0, 1.0, 1.0],
            'gain': [1.0, 1.0, 1.0],
            'vignette_enabled': False,
            'chromatic_aberration': 0.0,
            'sharpen': 0.45,
            'grain_intensity': 0.0,
        },
    ),
    (
        'misty_atmosphere',
        'Misty Atmosphere',
        '안개 낀 대기 원근감',
        {
            'enabled': True,
            'bloom_enabled': True,
            'bloom_threshold': 0.90,
            'bloom_soft_knee': 0.60,
            'bloom_intensity': 0.50,
            'bloom_radius': 1.35,
            'bloom_tint': [0.92, 0.96, 1.0],
            'color_enabled': True,
            'tone_map_mode': 2,
            'exposure': 0.05,
            'contrast': 1.04,
            'saturation': 0.96,
            'temperature': -0.08,
            'tint': 0.0,
            'lift': [0.0, 0.004, 0.012],
            'gamma': [1.0, 1.0, 1.0],
            'gain': [1.0, 1.0, 1.0],
            'vignette_enabled': False,
            'chromatic_aberration': 0.04,
            'sharpen': 0.10,
            'grain_intensity': 0.0,
            'fog_enabled': True,
            'fog_density': 0.28,
            'fog_start': 8.0,
            'fog_max_opacity': 0.80,
            'fog_height': 0.0,
            'fog_height_falloff': 0.25,
            'fog_color': [0.64, 0.76, 0.92],
            'fog_affect_background': 0.0,
        },
    ),
)

_current_settings = dict(DEFAULT_SETTINGS)
_qt_window_ref = None


# ---------------------------------------------------------------------------
# Pure-Python Color Wheel & Settings Math (100% unit-testable outside Maya)
# ---------------------------------------------------------------------------

def _clamp(val, lo, hi, default):
    try:
        f = float(val)
        if not math.isfinite(f):
            return float(default)
        return max(lo, min(hi, f))
    except Exception:
        return float(default)


def _clamp_rgb(val, lo, hi, default):
    if isinstance(val, (list, tuple)) and len(val) >= 3:
        return [
            _clamp(val[0], lo, hi, default[0]),
            _clamp(val[1], lo, hi, default[1]),
            _clamp(val[2], lo, hi, default[2]),
        ]
    return list(default)


def wheel_to_rgb(wx, wy, master, chroma_scale, lo, hi):
    """Exact bijection: convert unit-disk color wheel (wx, wy) + master Y -> [R, G, B].

    Chromaticity vector has zero mean (dr + dg + db == 0) so dragging the wheel
    shifts hue/tint purely without drifting overall brightness!
    """
    r_len = math.hypot(wx, wy)
    if r_len > 1.0:
        wx /= r_len
        wy /= r_len
    sx = wx * chroma_scale
    sy = wy * chroma_scale
    dr = (2.0 / 3.0) * sx
    dg = -(1.0 / 3.0) * sx + (1.0 / _SQRT3) * sy
    db = -(1.0 / 3.0) * sx - (1.0 / _SQRT3) * sy
    return [
        max(lo, min(hi, master + dr)),
        max(lo, min(hi, master + dg)),
        max(lo, min(hi, master + db)),
    ]


def rgb_to_wheel(rgb, chroma_scale):
    """Exact inverse of ``wheel_to_rgb``: return ``(wx, wy, master)``."""
    r, g, b = float(rgb[0]), float(rgb[1]), float(rgb[2])
    master = (r + g + b) / 3.0
    dr, dg, db = r - master, g - master, b - master
    scale = max(float(chroma_scale), 1e-6)
    wx = (dr - 0.5 * dg - 0.5 * db) / scale
    wy = ((_SQRT3 * 0.5) * (dg - db)) / scale
    r_len = math.hypot(wx, wy)
    if r_len > 1.0:
        wx /= r_len
        wy /= r_len
    return wx, wy, master


def compute_focus_distance_along_camera(cam_pos, cam_fwd, target_pos, cam_world_scale=1.0):
    """Compute camera-local focus distance to ``target_pos`` along camera forward axis."""
    dx = float(target_pos[0]) - float(cam_pos[0])
    dy = float(target_pos[1]) - float(cam_pos[1])
    dz = float(target_pos[2]) - float(cam_pos[2])
    fl = math.sqrt(cam_fwd[0] ** 2 + cam_fwd[1] ** 2 + cam_fwd[2] ** 2)
    if fl <= 1e-8:
        dist_w = math.sqrt(dx * dx + dy * dy + dz * dz)
    else:
        fx, fy, fz = cam_fwd[0] / fl, cam_fwd[1] / fl, cam_fwd[2] / fl
        dist_w = dx * fx + dy * fy + dz * fz
        if dist_w <= 1e-4:
            dist_w = math.sqrt(dx * dx + dy * dy + dz * dz)
    ws = max(float(cam_world_scale), 1e-5)
    return max(dist_w / ws, 0.05)


def normalize_outline_set(raw=None, fallback_name='Outline Set 1'):
    """Return a validated, complete single Brush Outline Set dict."""
    src = raw if isinstance(raw, dict) else {}
    d = default_outline_set(fallback_name)
    name = str(src.get('name', d['name']) or '').strip() or d['name']
    raw_targets = src.get('targets') or []
    clean_targets = list(dict.fromkeys(str(x).strip() for x in raw_targets if str(x).strip()))
    return {
        'name': name,
        'enabled': bool(src.get('enabled', d['enabled'])),
        'scope': 1 if int(round(_clamp(src.get('scope', d['scope']), 0, 1, d['scope']))) else 0,
        'width': _clamp(src.get('width', d['width']), 0.0, 12.0, d['width']),
        'offset': _clamp(src.get('offset', d['offset']), 0.0, 32.0, d['offset']),
        'opacity': _clamp(src.get('opacity', d['opacity']), 0.0, 1.0, d['opacity']),
        'spacing': _clamp(src.get('spacing', d['spacing']), 0.0, 12.0, d['spacing']),
        'wobble': _clamp(src.get('wobble', d['wobble']), 0.0, 12.0, d['wobble']),
        'breaks': _clamp(src.get('breaks', d['breaks']), 0.0, 1.0, d['breaks']),
        'passes': int(round(_clamp(src.get('passes', d['passes']), 1, 5, d['passes']))),
        'seed': int(round(_clamp(src.get('seed', d['seed']), 0, 999, d['seed']))),
        'boil': int(round(_clamp(src.get('boil', d['boil']), 0, 3, d['boil']))),
        'color': _clamp_rgb(src.get('color', d['color']), 0.0, 4.0, d['color']),
        'distance_scale': bool(src.get('distance_scale', d['distance_scale'])),
        'ref_distance': _clamp(src.get('ref_distance', d['ref_distance']), 0.5, 10000.0, d['ref_distance']),
        'targets': clean_targets,
    }


def next_outline_set_name(sets, base='Outline Set'):
    """Generate the next unique Outline Set name (e.g. 'Outline Set 2')."""
    used = {str(s.get('name', '')).strip().lower() for s in (sets or [])}
    idx = 1
    while True:
        cand = f'{base} {idx}'
        if cand.lower() not in used:
            return cand
        idx += 1


def normalize_settings(raw=None):
    """Return a validated, complete Post-Processing config dict."""
    src = raw if isinstance(raw, dict) else {}
    d = DEFAULT_SETTINGS
    out = {
        'version': SCHEMA_VERSION,
        'enabled': bool(src.get('enabled', d['enabled'])),
        'bloom_enabled': bool(src.get('bloom_enabled', d['bloom_enabled'])),
        'bloom_threshold': _clamp(src.get('bloom_threshold', d['bloom_threshold']), 0.0, 20.0, d['bloom_threshold']),
        'bloom_soft_knee': _clamp(src.get('bloom_soft_knee', d['bloom_soft_knee']), 0.0, 1.0, d['bloom_soft_knee']),
        'bloom_intensity': _clamp(src.get('bloom_intensity', d['bloom_intensity']), 0.0, 8.0, d['bloom_intensity']),
        'bloom_radius': _clamp(src.get('bloom_radius', d['bloom_radius']), 0.1, 3.5, d['bloom_radius']),
        'bloom_tint': _clamp_rgb(src.get('bloom_tint', d['bloom_tint']), 0.0, 4.0, d['bloom_tint']),
        'color_enabled': bool(src.get('color_enabled', d['color_enabled'])),
        'tone_map_mode': int(_clamp(src.get('tone_map_mode', d['tone_map_mode']), 0, 3, d['tone_map_mode'])),
        'exposure': _clamp(src.get('exposure', d['exposure']), -6.0, 6.0, d['exposure']),
        'contrast': _clamp(src.get('contrast', d['contrast']), 0.1, 3.0, d['contrast']),
        'saturation': _clamp(src.get('saturation', d['saturation']), 0.0, 3.0, d['saturation']),
        'temperature': _clamp(src.get('temperature', d['temperature']), -1.0, 1.0, d['temperature']),
        'tint': _clamp(src.get('tint', d['tint']), -1.0, 1.0, d['tint']),
        'lift': _clamp_rgb(src.get('lift', d['lift']), -0.5, 0.5, d['lift']),
        'gamma': _clamp_rgb(src.get('gamma', d['gamma']), 0.1, 3.0, d['gamma']),
        'gain': _clamp_rgb(src.get('gain', d['gain']), 0.0, 4.0, d['gain']),
        'vignette_enabled': bool(src.get('vignette_enabled', d['vignette_enabled'])),
        'vignette_intensity': _clamp(src.get('vignette_intensity', d['vignette_intensity']), 0.0, 1.0, d['vignette_intensity']),
        'vignette_smoothness': _clamp(src.get('vignette_smoothness', d['vignette_smoothness']), 0.05, 1.0, d['vignette_smoothness']),
        'vignette_roundness': _clamp(src.get('vignette_roundness', d['vignette_roundness']), 0.1, 1.0, d['vignette_roundness']),
        'vignette_color': _clamp_rgb(src.get('vignette_color', d['vignette_color']), 0.0, 2.0, d['vignette_color']),
        'chromatic_aberration': _clamp(src.get('chromatic_aberration', d['chromatic_aberration']), 0.0, 2.0, d['chromatic_aberration']),
        'sharpen': _clamp(src.get('sharpen', d['sharpen']), 0.0, 2.0, d['sharpen']),
        'grain_intensity': _clamp(src.get('grain_intensity', d['grain_intensity']), 0.0, 1.0, d['grain_intensity']),
        'grain_size': _clamp(src.get('grain_size', d['grain_size']), 0.5, 4.0, d['grain_size']),
        'fog_enabled': bool(src.get('fog_enabled', d['fog_enabled'])),
        'fog_density': _clamp(src.get('fog_density', d['fog_density']), 0.0, 5.0, d['fog_density']),
        'fog_start': _clamp(src.get('fog_start', d['fog_start']), 0.0, 100000.0, d['fog_start']),
        'fog_max_opacity': _clamp(src.get('fog_max_opacity', d['fog_max_opacity']), 0.0, 1.0, d['fog_max_opacity']),
        'fog_height': _clamp(src.get('fog_height', d['fog_height']), -100000.0, 100000.0, d['fog_height']),
        'fog_height_falloff': _clamp(src.get('fog_height_falloff', d['fog_height_falloff']), 0.0, 5.0, d['fog_height_falloff']),
        'fog_color': _clamp_rgb(src.get('fog_color', d['fog_color']), 0.0, 4.0, d['fog_color']),
        'fog_affect_background': _clamp(src.get('fog_affect_background', d['fog_affect_background']), 0.0, 1.0, d['fog_affect_background']),
        'outline_enabled': bool(src.get('outline_enabled', d['outline_enabled'])),
        'outline_scope': 1 if int(round(_clamp(src.get('outline_scope', d['outline_scope']), 0, 1, d['outline_scope']))) else 0,
        'outline_width': _clamp(src.get('outline_width', d['outline_width']), 0.0, 12.0, d['outline_width']),
        'outline_offset': _clamp(src.get('outline_offset', d['outline_offset']), 0.0, 32.0, d['outline_offset']),
        'outline_opacity': _clamp(src.get('outline_opacity', d['outline_opacity']), 0.0, 1.0, d['outline_opacity']),
        'outline_spacing': _clamp(src.get('outline_spacing', d['outline_spacing']), 0.0, 12.0, d['outline_spacing']),
        'outline_wobble': _clamp(src.get('outline_wobble', d['outline_wobble']), 0.0, 12.0, d['outline_wobble']),
        'outline_breaks': _clamp(src.get('outline_breaks', d['outline_breaks']), 0.0, 1.0, d['outline_breaks']),
        'outline_passes': int(round(_clamp(src.get('outline_passes', d['outline_passes']), 1, 5, d['outline_passes']))),
        'outline_seed': int(round(_clamp(src.get('outline_seed', d['outline_seed']), 0, 999, d['outline_seed']))),
        'outline_boil': int(round(_clamp(src.get('outline_boil', d['outline_boil']), 0, 3, d['outline_boil']))),
        'outline_color': _clamp_rgb(src.get('outline_color', d['outline_color']), 0.0, 4.0, d['outline_color']),
        'outline_distance_scale': bool(src.get('outline_distance_scale', d['outline_distance_scale'])),
        'outline_ref_distance': _clamp(src.get('outline_ref_distance', d['outline_ref_distance']), 0.5, 10000.0, d['outline_ref_distance']),
        'outline_targets': list(dict.fromkeys(str(x).strip() for x in (src.get('outline_targets') or []) if str(x).strip())),
    }
    raw_sets = src.get('outline_sets')
    if isinstance(raw_sets, list):
        ol_sets = [normalize_outline_set(item, f'Outline Set {i + 1}') for i, item in enumerate(raw_sets[:64])]
    else:
        # Seamless auto-migration from legacy single-set flat outline_* fields
        legacy = {'name': 'Outline Set 1', 'enabled': True}
        for flat_k, set_k in _OUTLINE_SET_FIELD_MAP:
            v = out[flat_k]
            legacy[set_k] = list(v) if isinstance(v, list) else v
        ol_sets = [normalize_outline_set(legacy, 'Outline Set 1')]
    active_idx = int(round(_clamp(src.get('outline_active_set', 0), 0, max(0, len(ol_sets) - 1), 0))) if ol_sets else 0
    out['outline_sets'] = ol_sets
    out['outline_active_set'] = active_idx
    if ol_sets:
        act = ol_sets[active_idx]
        for flat_k, set_k in _OUTLINE_SET_FIELD_MAP:
            v = act[set_k]
            out[flat_k] = list(v) if isinstance(v, list) else v
    return out


def resolve_outline_target_shapes(targets):
    """Expand Maya transforms, groups, objectSets, or mesh shapes into unique full mesh DAG paths."""
    if not targets:
        return []
    try:
        cmds = _maya_cmds()
    except Exception:
        return []
    expanded = []
    for entry in targets:
        if not entry or not cmds.objExists(entry):
            continue
        try:
            nt = cmds.nodeType(entry)
        except Exception:
            continue
        if nt == 'objectSet':
            members = cmds.sets(entry, query=True) or []
            if members:
                expanded.extend(cmds.ls(members, dag=True, long=True, noIntermediate=True, type='mesh') or [])
        else:
            expanded.extend(cmds.ls(entry, dag=True, long=True, noIntermediate=True, type='mesh') or [])
    return list(dict.fromkeys(expanded))


def pack_floats(cfg=None):
    """Pack normalized settings into the exact 60-float C ABI layout for rp_toon_set_post_process."""
    c = normalize_settings(cfg if cfg is not None else _current_settings)
    return [
        1.0 if c['enabled'] else 0.0,
        1.0 if c['bloom_enabled'] else 0.0,
        float(c['bloom_threshold']),
        float(c['bloom_soft_knee']),
        float(c['bloom_intensity']),
        float(c['bloom_radius']),
        float(c['bloom_tint'][0]),
        float(c['bloom_tint'][1]),
        float(c['bloom_tint'][2]),
        1.0 if c['color_enabled'] else 0.0,
        float(c['tone_map_mode']),
        float(c['exposure']),
        float(c['contrast']),
        float(c['saturation']),
        float(c['temperature']),
        float(c['tint']),
        float(c['lift'][0]),
        float(c['lift'][1]),
        float(c['lift'][2]),
        float(c['gamma'][0]),
        float(c['gamma'][1]),
        float(c['gamma'][2]),
        float(c['gain'][0]),
        float(c['gain'][1]),
        float(c['gain'][2]),
        1.0 if c['vignette_enabled'] else 0.0,
        float(c['vignette_intensity']),
        float(c['vignette_smoothness']),
        float(c['vignette_roundness']),
        float(c['vignette_color'][0]),
        float(c['vignette_color'][1]),
        float(c['vignette_color'][2]),
        float(c['chromatic_aberration']),
        float(c['sharpen']),
        float(c['grain_intensity']),
        float(c['grain_size']),
        1.0 if c['fog_enabled'] else 0.0,
        float(c['fog_density']),
        float(c['fog_start']),
        float(c['fog_max_opacity']),
        float(c['fog_height']),
        float(c['fog_height_falloff']),
        float(c['fog_color'][0]),
        float(c['fog_color'][1]),
        float(c['fog_color'][2]),
        float(c['fog_affect_background']),
        1.0 if c['outline_enabled'] else 0.0,
        1.0 if c['outline_scope'] else 0.0,
        float(c['outline_width']),
        float(c['outline_offset']),
        float(c['outline_opacity']),
        float(c['outline_spacing']),
        float(c['outline_wobble']),
        float(c['outline_breaks']),
        float(c['outline_passes']),
        float(c['outline_seed']),
        float(c['outline_boil']),
        float(c['outline_color'][0]),
        float(c['outline_color'][1]),
        float(c['outline_color'][2]),
    ]


def get_preset(key):
    for pkey, _, _, overrides in PRESETS:
        if pkey == key:
            merged = dict(DEFAULT_SETTINGS)
            merged.update(overrides)
            return normalize_settings(merged)
    return normalize_settings(DEFAULT_SETTINGS)


def get_settings():
    return normalize_settings(_current_settings)


def compute_outline_set_camera_distance(targets=None):
    """Measure the active viewport camera's linear distance to the given outline targets (or selection/COI)."""
    cam_xform, cam_shape = get_active_viewport_camera()
    if not cam_xform or not cam_shape:
        return None
    try:
        cmds = _maya_cmds()
        if cmds.getAttr(f'{cam_shape}.orthographic'):
            ow = float(cmds.getAttr(f'{cam_shape}.orthographicWidth'))
            return round(max(0.5, min(10000.0, ow)), 2)
        cam_pos = cmds.xform(cam_xform, query=True, worldSpace=True, translation=True)
        cam_mat = cmds.xform(cam_xform, query=True, worldSpace=True, matrix=True)
        cam_fwd = (-float(cam_mat[8]), -float(cam_mat[9]), -float(cam_mat[10]))
        shapes = resolve_outline_target_shapes(targets) if targets else []
        if shapes:
            bb = cmds.exactWorldBoundingBox(shapes)
            tgt = ((bb[0] + bb[3]) * 0.5, (bb[1] + bb[4]) * 0.5, (bb[2] + bb[5]) * 0.5)
        else:
            sel = cmds.ls(selection=True, long=True) or []
            if sel:
                bb = cmds.exactWorldBoundingBox(sel)
                tgt = ((bb[0] + bb[3]) * 0.5, (bb[1] + bb[4]) * 0.5, (bb[2] + bb[5]) * 0.5)
            else:
                tgt = cmds.camera(cam_shape, query=True, worldCenterOfInterest=True)
        dist = compute_focus_distance_along_camera(cam_pos, cam_fwd, tgt, 1.0)
        return round(max(0.5, min(10000.0, float(dist))), 2)
    except Exception:
        return None


def pack_outline_sets(cfg=None, resolve_shapes=True):
    """Pack all Brush Outline Sets into the 16-float-per-set C ABI + target group lists."""
    c = normalize_settings(cfg if cfg is not None else _current_settings)
    sets = c.get('outline_sets') or []
    floats = []
    groups = []
    for s in sets:
        floats.extend([
            1.0 if s['enabled'] else 0.0,
            1.0 if s['scope'] else 0.0,
            float(s['width']),
            float(s['offset']),
            float(s['opacity']),
            float(s['spacing']),
            float(s['wobble']),
            float(s['breaks']),
            float(s['passes']),
            float(s['seed']),
            float(s['boil']),
            float(s['color'][0]),
            float(s['color'][1]),
            float(s['color'][2]),
            1.0 if s.get('distance_scale') else 0.0,
            float(s.get('ref_distance', 10.0)),
        ])
        if resolve_shapes:
            groups.append(resolve_outline_target_shapes(s.get('targets', ())))
        else:
            groups.append(list(s.get('targets', ())))
    return len(sets), floats, groups


def push_to_gpu(cfg=None):
    """Push post-processing parameters and multi-set outer outline definitions to C++ OpenGL."""
    global _current_settings
    if cfg is not None:
        _current_settings = normalize_settings(cfg)
    vals = pack_floats(_current_settings)
    try:
        from . import toon_viewport
        lib = toon_viewport._library
        if lib is not None and hasattr(lib, 'rp_toon_set_post_process'):
            if hasattr(lib, 'rp_toon_set_outline_sets'):
                count, ol_floats, groups = pack_outline_sets(_current_settings, resolve_shapes=True)
                ol_arr = (ctypes.c_float * len(ol_floats))(*ol_floats) if ol_floats else None
                joined_groups = '\x1e'.join('\n'.join(g) for g in groups).encode('utf-8')
                lib.rp_toon_set_outline_sets(count, ol_arr, joined_groups)
            if hasattr(lib, 'rp_toon_set_outline_targets'):
                shapes = resolve_outline_target_shapes(_current_settings.get('outline_targets', ()))
                joined = '\n'.join(shapes).encode('utf-8')
                lib.rp_toon_set_outline_targets(joined)
            arr = (ctypes.c_float * len(vals))(*vals)
            lib.rp_toon_set_post_process(arr, len(vals))
            return True
    except Exception:
        pass
    return False


def gpu_status():
    try:
        from . import toon_viewport
        lib = toon_viewport._library
        if lib is not None and hasattr(lib, 'rp_toon_get_post_process_status'):
            raw = lib.rp_toon_get_post_process_status()
            if raw:
                return raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else str(raw)
    except Exception:
        pass
    return ''


# ---------------------------------------------------------------------------
# Per-Shot Maya Scene Persistence & External File Import/Export
# ---------------------------------------------------------------------------

def _maya_cmds():
    from maya import cmds
    return cmds


def find_scene_node():
    """Return the active Maya scene's reaPencilPostProcess network node name, or None."""
    try:
        cmds = _maya_cmds()
        if cmds.objExists(NODE_NAME) and cmds.attributeQuery(ATTR_NAME, node=NODE_NAME, exists=True):
            return NODE_NAME
        for node in cmds.ls(type='network') or []:
            if cmds.attributeQuery(ATTR_NAME, node=node, exists=True):
                return node
    except Exception:
        pass
    return None


def load_from_scene():
    """Load saved post-processing config from the current Maya scene.

    Returns ``(settings_dict, found_bool)``.
    """
    node = find_scene_node()
    if not node:
        return normalize_settings(DEFAULT_SETTINGS), False
    try:
        cmds = _maya_cmds()
        raw = cmds.getAttr(f'{node}.{ATTR_NAME}')
        if raw:
            parsed = json.loads(raw)
            return normalize_settings(parsed), True
    except Exception:
        pass
    return normalize_settings(DEFAULT_SETTINGS), False


def save_to_scene(cfg=None, keys=None):
    """Persist post-processing settings onto the current Maya scene's network node."""
    global _current_settings
    if cfg is not None:
        _current_settings = normalize_settings(cfg)
    cmds = _maya_cmds()
    node = find_scene_node()
    if not node:
        if cmds.objExists(NODE_NAME):
            node = NODE_NAME
        else:
            node = cmds.createNode('network', name=NODE_NAME, skipSelect=True)
    if not cmds.attributeQuery(ATTR_NAME, node=node, exists=True):
        cmds.addAttr(node, longName=ATTR_NAME, dataType='string')
    anim.store_values(_current_settings, keys)
    payload = json.dumps(_current_settings, sort_keys=True, separators=(',', ':'))
    cmds.setAttr(f'{node}.{ATTR_NAME}', payload, type='string')
    return node


def delete_from_scene():
    """Remove saved post-processing node from the current Maya scene and reset to default."""
    global _current_settings
    node = find_scene_node()
    anim.detach()
    if node:
        try:
            cmds = _maya_cmds()
            if cmds.objExists(node):
                cmds.delete(node)
        except Exception:
            pass
    _current_settings = normalize_settings(DEFAULT_SETTINGS)
    push_to_gpu(_current_settings)
    refresh_ui()
    _refresh_viewport()


def sync_from_scene(refresh_window=True):
    """Auto-load saved post-processing from the open scene (or reset to clean defaults)."""
    global _current_settings
    cfg, found = load_from_scene()
    _current_settings = cfg
    anim.install()
    anim.bind(find_scene_node() if found else None)
    push_to_gpu(_current_settings)
    anim.evaluate()
    if refresh_window:
        refresh_ui()
    return found


def export_json(path, cfg=None):
    """Save post-processing settings to a standalone ``.json`` preset file."""
    data = normalize_settings(cfg if cfg is not None else _current_settings)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return str(p)


_MA_POST_RE = re.compile(
    r'setAttr\s+(?:"\.' + ATTR_NAME + r'"|\.' + ATTR_NAME + r')\s+-type\s+"string"\s+"((?:[^"\\]|\\.)*)"'
)


def parse_from_ma_text(text):
    """Extract saved ReaPencil Post-Processing JSON from Maya ASCII (``.ma``) text."""
    m = _MA_POST_RE.search(text)
    if not m:
        return None
    raw_escaped = m.group(1)
    unescaped = raw_escaped.replace('\\"', '"').replace('\\\\', '\\')
    return normalize_settings(json.loads(unescaped))


def import_file(path):
    """Load post-processing settings from a ``.json`` preset file OR another ``.ma`` Maya scene."""
    p = Path(path)
    text = p.read_text(encoding='utf-8', errors='replace')
    if p.suffix.lower() == '.ma':
        cfg = parse_from_ma_text(text)
        if cfg is None:
            raise ValueError(f'No saved ReaPencil Post-Processing found in {p.name}')
        return cfg
    return normalize_settings(json.loads(text))


def apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True, keys=None):
    """Apply settings live to the viewport GPU, optionally saving to the scene node."""
    global _current_settings
    _current_settings = normalize_settings(cfg)
    push_to_gpu(_current_settings)
    if persist_to_scene:
        try:
            with anim.undo('Rea Post FX'):
                save_to_scene(_current_settings, keys)
        except (RuntimeError, ValueError) as exc:
            _maya_cmds().warning(str(exc))
            anim.evaluate()
    if do_refresh_ui:
        refresh_ui()
    _refresh_viewport()


_pp_refresh_pending = False


def _refresh_viewport(immediate=False):
    global _pp_refresh_pending
    def _do_refresh_now():
        try:
            from . import toon_viewport
            if toon_viewport._refresh_reapencil_viewports():
                return
        except Exception:
            pass
        cmds = _maya_cmds()
        cmds.refresh(currentView=True, force=True)

    try:
        cmds = _maya_cmds()
        if immediate or cmds.about(batch=True):
            _pp_refresh_pending = False
            _do_refresh_now()
            return
        if _pp_refresh_pending:
            return
        _pp_refresh_pending = True

        def _do_pp_refresh():
            global _pp_refresh_pending
            _pp_refresh_pending = False
            try:
                _do_refresh_now()
            except Exception:
                pass

        try:
            try:
                from PySide6 import QtCore
            except ImportError:
                from PySide2 import QtCore
            QtCore.QTimer.singleShot(0, _do_pp_refresh)
        except Exception:
            _do_pp_refresh()
    except Exception:
        _pp_refresh_pending = False


# ---------------------------------------------------------------------------
# Active Viewport Camera DOF Direct Sync Helpers (Zero Duplicate Data!)
# ---------------------------------------------------------------------------

def get_active_viewport_camera():
    """Return ``(camera_transform, camera_shape)`` of the active Maya modelPanel."""
    try:
        cmds = _maya_cmds()
        panel = cmds.getPanel(withFocus=True)
        if not panel or cmds.getPanel(typeOf=panel) != 'modelPanel':
            vis = [p for p in (cmds.getPanel(vis=True) or []) if cmds.getPanel(typeOf=p) == 'modelPanel']
            panel = vis[0] if vis else None
        if not panel:
            return None, None
        cam = cmds.modelEditor(panel, query=True, camera=True)
        if not cam or not cmds.objExists(cam):
            return None, None
        if cmds.nodeType(cam) == 'camera':
            parents = cmds.listRelatives(cam, parent=True, fullPath=True) or []
            return (parents[0] if parents else cam), cam
        shapes = cmds.listRelatives(cam, shapes=True, type='camera', fullPath=True) or []
        return cam, (shapes[0] if shapes else None)
    except Exception:
        return None, None


def read_camera_dof(cam_shape=None):
    """Read live Arnold / Maya DOF attributes directly from the camera shape."""
    if not cam_shape:
        _, cam_shape = get_active_viewport_camera()
    info = {
        'cam_shape': cam_shape or '',
        'short_name': (cam_shape.split('|')[-1] if cam_shape else ''),
        'has_arnold': False,
        'is_ortho': False,
        'mode': 'arnold',  # 'arnold' or 'maya'
        'enabled': False,
        'focus_distance': 5.0,
        'aperture_size': 0.35,
        'f_stop': 2.8,
        'blades': 0,
        'rotation': 0.0,
        'curvature': 0.0,
        'aspect_ratio': 1.0,
    }
    if not cam_shape:
        return info
    try:
        cmds = _maya_cmds()
        if not cmds.objExists(cam_shape):
            return info
        info['is_ortho'] = bool(cmds.getAttr(f'{cam_shape}.orthographic'))
        has_ai = cmds.attributeQuery('aiEnableDOF', node=cam_shape, exists=True)
        info['has_arnold'] = bool(has_ai)
        maya_en = bool(cmds.getAttr(f'{cam_shape}.depthOfField'))
        maya_fd = float(cmds.getAttr(f'{cam_shape}.focusDistance'))
        maya_fs = float(cmds.getAttr(f'{cam_shape}.fStop'))
        info['f_stop'] = maya_fs
        if has_ai:
            ai_en = bool(cmds.getAttr(f'{cam_shape}.aiEnableDOF'))
            ai_fd = float(cmds.getAttr(f'{cam_shape}.aiFocusDistance'))
            ai_ap = float(cmds.getAttr(f'{cam_shape}.aiApertureSize'))
            info['blades'] = int(cmds.getAttr(f'{cam_shape}.aiApertureBlades'))
            info['rotation'] = float(cmds.getAttr(f'{cam_shape}.aiApertureRotation'))
            info['curvature'] = float(cmds.getAttr(f'{cam_shape}.aiApertureBladeCurvature'))
            info['aspect_ratio'] = float(cmds.getAttr(f'{cam_shape}.aiApertureAspectRatio'))
            info['aperture_size'] = ai_ap
            if ai_en:
                info['mode'] = 'arnold'
                info['enabled'] = True
                info['focus_distance'] = ai_fd
            elif maya_en:
                info['mode'] = 'maya'
                info['enabled'] = True
                info['focus_distance'] = maya_fd
            else:
                info['mode'] = 'arnold'
                info['enabled'] = False
                info['focus_distance'] = ai_fd if ai_fd > 0.01 else maya_fd
        else:
            info['mode'] = 'maya'
            info['enabled'] = maya_en
            info['focus_distance'] = maya_fd
    except Exception:
        pass
    return info


def write_camera_dof(cam_shape, mode, enabled=None, focus_distance=None, aperture_size=None,
                     f_stop=None, blades=None, rotation=None, curvature=None, aspect_ratio=None):
    """Write DOF parameters directly to the active Maya camera (Arnold or Maya native)."""
    if not cam_shape:
        _, cam_shape = get_active_viewport_camera()
    if not cam_shape:
        return False
    cmds = _maya_cmds()
    if not cmds.objExists(cam_shape):
        return False
    has_ai = cmds.attributeQuery('aiEnableDOF', node=cam_shape, exists=True)
    use_ai = (mode == 'arnold') and has_ai

    def _safe_set(attr, val):
        plug = f'{cam_shape}.{attr}'
        if cmds.attributeQuery(attr, node=cam_shape, exists=True):
            try:
                if cmds.getAttr(plug) != val:
                    anim.write(plug, val)
            except (RuntimeError, ValueError) as exc:
                cmds.warning(str(exc))

    if enabled is not None:
        if use_ai:
            _safe_set('aiEnableDOF', bool(enabled))
            if enabled:
                _safe_set('depthOfField', False)
                cur_ap = float(cmds.getAttr(f'{cam_shape}.aiApertureSize'))
                if cur_ap <= 1e-4:
                    _safe_set('aiApertureSize', 0.35 if aperture_size is None else float(aperture_size))
        else:
            _safe_set('depthOfField', bool(enabled))
            if enabled and has_ai:
                _safe_set('aiEnableDOF', False)

    if focus_distance is not None:
        fd = max(float(focus_distance), 0.05)
        _safe_set('aiFocusDistance' if use_ai else 'focusDistance', fd)
    if aperture_size is not None and has_ai:
        _safe_set('aiApertureSize', max(float(aperture_size), 0.0))
    if f_stop is not None:
        _safe_set('fStop', max(float(f_stop), 0.05))
    if has_ai:
        if blades is not None:
            _safe_set('aiApertureBlades', int(max(0, min(40, int(blades)))))
        if rotation is not None:
            _safe_set('aiApertureRotation', float(rotation))
        if curvature is not None:
            _safe_set('aiApertureBladeCurvature', float(curvature))
        if aspect_ratio is not None:
            _safe_set('aiApertureAspectRatio', max(0.1, min(10.0, float(aspect_ratio))))

    _refresh_viewport()
    return True


def focus_camera_on_selection(cam_shape=None):
    """Measure exact distance from active camera to selected Maya object(s) & update camera focusDistance."""
    cmds = _maya_cmds()
    cam_t, active_shape = get_active_viewport_camera()
    if cam_shape and cmds.objExists(cam_shape):
        active_shape = cam_shape
        parents = cmds.listRelatives(cam_shape, parent=True, fullPath=True) or []
        if parents:
            cam_t = parents[0]
    if not cam_t or not active_shape:
        return None
    sel = cmds.ls(selection=True, long=True) or []
    # Filter out the camera itself if selected
    sel = [s for s in sel if s != cam_t and s != active_shape]
    if not sel:
        return None
    bb = cmds.exactWorldBoundingBox(sel)
    target_pos = ((bb[0] + bb[3]) * 0.5, (bb[1] + bb[4]) * 0.5, (bb[2] + bb[5]) * 0.5)
    m = cmds.xform(cam_t, query=True, worldSpace=True, matrix=True)
    # Row-major Maya matrix: row 2 = +Z (camera looks along -Z), row 3 = world position
    cam_pos = (m[12], m[13], m[14])
    cam_fwd = (-m[8], -m[9], -m[10])
    cam_scale = math.sqrt(m[8] * m[8] + m[9] * m[9] + m[10] * m[10]) or 1.0
    fd = compute_focus_distance_along_camera(cam_pos, cam_fwd, target_pos, cam_scale)
    info = read_camera_dof(active_shape)
    write_camera_dof(active_shape, info['mode'], focus_distance=fd)
    return fd


# ---------------------------------------------------------------------------
# Arnold Volumetric Fog / Atmosphere 2-Way Sync Helpers
# ---------------------------------------------------------------------------

def _ensure_arnold_render_options():
    """Return 'defaultArnoldRenderOptions' if Arnold (mtoa) is available, creating options if needed."""
    cmds = _maya_cmds()
    if cmds.objExists('defaultArnoldRenderOptions'):
        return 'defaultArnoldRenderOptions'
    try:
        if not cmds.pluginInfo('mtoa', query=True, loaded=True):
            cmds.loadPlugin('mtoa', quiet=True)
        try:
            import mtoa.core as mtoa_core
            mtoa_core.createOptions()
        except Exception:
            if not cmds.objExists('defaultArnoldRenderOptions'):
                cmds.createNode('aiOptions', name='defaultArnoldRenderOptions', shared=True, skipSelect=True)
    except Exception:
        pass
    return 'defaultArnoldRenderOptions' if cmds.objExists('defaultArnoldRenderOptions') else None


def read_arnold_atmosphere():
    """Read live Arnold Atmosphere node (aiAtmosphereVolume or aiFog) and viewport preview toggle."""
    info = {
        'node': '',
        'node_type': '',  # '', 'aiAtmosphereVolume', 'aiFog', or other
        'preview_enabled': True,
        'rtx_enabled': False,
        'status_code': 0,
        # aiAtmosphereVolume attributes
        'density': 0.025,
        'eccentricity': 0.55,
        'attenuation': 0.005,
        'rgb_density': [1.0, 0.97, 0.92],
        'affect_camera': 1.0,
        'samples': 5,
        # aiFog attributes
        'distance': 0.02,
        'height': 8.0,
        'ground_y': 0.0,
        'ground_normal': [0.0, 1.0, 0.0],
        'color': [0.75, 0.85, 0.95],
    }
    try:
        from . import toon_viewport
        vcfg = toon_viewport.rtx_vol_fog_settings()
        info['preview_enabled'] = (int(vcfg.get('mode', 0)) != 2)
        info['rtx_enabled'] = bool(toon_viewport.rtx_enabled()) if hasattr(toon_viewport, 'rtx_enabled') else False
        info['status_code'] = int(toon_viewport.rtx_vol_fog_status())
    except Exception:
        pass

    try:
        cmds = _maya_cmds()
        if not cmds.objExists('defaultArnoldRenderOptions'):
            return info
        conns = cmds.listConnections('defaultArnoldRenderOptions.atmosphere', source=True, destination=False) or []
        if not conns:
            return info
        node = conns[0]
        if not cmds.objExists(node):
            return info
        ntype = cmds.nodeType(node)
        info['node'] = node
        info['node_type'] = ntype

        def _get_f(attr, default):
            try:
                if cmds.attributeQuery(attr, node=node, exists=True):
                    return float(cmds.getAttr(f'{node}.{attr}'))
            except Exception:
                pass
            return default

        def _get_rgb(attr, default):
            try:
                if cmds.attributeQuery(attr, node=node, exists=True):
                    val = cmds.getAttr(f'{node}.{attr}')
                    if isinstance(val, (list, tuple)) and val:
                        c = val[0] if isinstance(val[0], (list, tuple)) else val
                        if len(c) >= 3:
                            return [float(c[0]), float(c[1]), float(c[2])]
            except Exception:
                pass
            return list(default)

        if ntype == 'aiAtmosphereVolume':
            info['density'] = _get_f('density', 0.025)
            info['eccentricity'] = _get_f('eccentricity', 0.55)
            info['attenuation'] = _get_f('attenuation', 0.005)
            info['rgb_density'] = _get_rgb('rgbDensity', [1.0, 0.97, 0.92])
            info['affect_camera'] = _get_f('affectCamera', 1.0)
            info['samples'] = int(round(_get_f('samples', 5)))
        elif ntype == 'aiFog':
            info['distance'] = _get_f('distance', 0.02)
            info['height'] = _get_f('height', 8.0)
            info['ground_y'] = _get_f('groundPointY', 0.0)
            info['ground_normal'] = _get_rgb('groundNormal', [0.0, 1.0, 0.0])
            info['color'] = _get_rgb('color', [0.75, 0.85, 0.95])
    except Exception:
        pass
    return info


def create_arnold_atmosphere(node_type='aiAtmosphereVolume'):
    """Create (or reuse) an Arnold aiAtmosphereVolume / aiFog node and connect to Arnold Render Options."""
    if node_type not in ('aiAtmosphereVolume', 'aiFog'):
        raise ValueError(f'Unsupported Arnold atmosphere node type: {node_type}')
    opts = _ensure_arnold_render_options()
    if not opts:
        raise RuntimeError('Arnold (mtoa) defaultArnoldRenderOptions is not available in this Maya session.')
    cmds = _maya_cmds()
    existing = cmds.listConnections(f'{opts}.atmosphere', source=True, destination=False) or []
    if existing and cmds.objExists(existing[0]) and cmds.nodeType(existing[0]) == node_type:
        node = existing[0]
    else:
        node = cmds.shadingNode(node_type, asShader=True, name=f'{node_type}1')
        if node_type == 'aiAtmosphereVolume':
            try:
                cmds.setAttr(f'{node}.density', 0.025)
                cmds.setAttr(f'{node}.eccentricity', 0.55)
                cmds.setAttr(f'{node}.attenuation', 0.005)
                cmds.setAttr(f'{node}.rgbDensity', 1.0, 0.97, 0.92, type='double3')
                cmds.setAttr(f'{node}.affectCamera', 1.0)
                cmds.setAttr(f'{node}.samples', 5)
            except Exception:
                pass
        elif node_type == 'aiFog':
            try:
                up_axis = 'y'
                try:
                    up_axis = str(cmds.upAxis(q=True, axis=True) or 'y').lower()
                except Exception:
                    pass
                gn = (0.0, 0.0, 1.0) if up_axis == 'z' else (0.0, 1.0, 0.0)
                cmds.setAttr(f'{node}.distance', 0.02)
                cmds.setAttr(f'{node}.height', 30.0)
                cmds.setAttr(f'{node}.groundPoint', 0.0, 0.0, 0.0, type='double3')
                # Arnold aiFog defaults groundNormal to (0,0,1) which acts like Z-depth fog in Maya Y-up!
                cmds.setAttr(f'{node}.groundNormal', gn[0], gn[1], gn[2], type='double3')
                cmds.setAttr(f'{node}.color', 0.72, 0.83, 0.95, type='double3')
            except Exception:
                pass
        cmds.connectAttr(f'{node}.message', f'{opts}.atmosphere', force=True)

    try:
        from . import toon_viewport
        toon_viewport.set_rtx_vol_fog(mode=0)
    except Exception:
        pass
    _refresh_viewport()
    return node


def disconnect_arnold_atmosphere():
    """Disconnect any node from defaultArnoldRenderOptions.atmosphere without deleting the node."""
    cmds = _maya_cmds()
    if not cmds.objExists('defaultArnoldRenderOptions'):
        return False
    plug = 'defaultArnoldRenderOptions.atmosphere'
    conns = cmds.listConnections(plug, source=True, destination=False, plugs=True) or []
    changed = False
    for src in conns:
        try:
            cmds.disconnectAttr(src, plug)
            changed = True
        except Exception:
            pass
    if changed:
        _refresh_viewport()
    return changed


def write_arnold_atmosphere(node=None, **kwargs):
    """Write attributes directly to the connected Arnold aiAtmosphereVolume / aiFog node."""
    cmds = _maya_cmds()
    if not node:
        info = read_arnold_atmosphere()
        node = info['node']
    if not node or not cmds.objExists(node):
        return False
    ntype = cmds.nodeType(node)

    def _set_f(attr, val):
        plug = f'{node}.{attr}'
        if cmds.attributeQuery(attr, node=node, exists=True):
            try:
                if not cmds.getAttr(plug, lock=True):
                    cmds.setAttr(plug, val)
            except Exception:
                pass

    def _set_rgb(attr, rgb):
        plug = f'{node}.{attr}'
        if cmds.attributeQuery(attr, node=node, exists=True) and len(rgb) >= 3:
            try:
                if not cmds.getAttr(plug, lock=True):
                    cmds.setAttr(plug, float(rgb[0]), float(rgb[1]), float(rgb[2]), type='double3')
            except Exception:
                pass

    if ntype == 'aiAtmosphereVolume':
        if 'density' in kwargs:
            _set_f('density', max(0.0, float(kwargs['density'])))
        if 'eccentricity' in kwargs:
            _set_f('eccentricity', max(-0.95, min(0.95, float(kwargs['eccentricity']))))
        if 'attenuation' in kwargs:
            _set_f('attenuation', max(0.0, float(kwargs['attenuation'])))
        if 'affect_camera' in kwargs:
            _set_f('affectCamera', max(0.0, min(1.0, float(kwargs['affect_camera']))))
        if 'samples' in kwargs:
            _set_f('samples', int(max(1, min(12, int(round(kwargs['samples']))))))
        if 'rgb_density' in kwargs:
            _set_rgb('rgbDensity', kwargs['rgb_density'])
    elif ntype == 'aiFog':
        if 'distance' in kwargs:
            _set_f('distance', max(0.0, float(kwargs['distance'])))
        if 'height' in kwargs:
            _set_f('height', max(0.0, float(kwargs['height'])))
        if 'ground_y' in kwargs:
            _set_f('groundPointY', float(kwargs['ground_y']))
        if 'ground_normal' in kwargs:
            _set_rgb('groundNormal', kwargs['ground_normal'])
        if 'color' in kwargs:
            _set_rgb('color', kwargs['color'])

    _refresh_viewport()
    return True


def create_arnold_volume_box(name='rpVolumeFogBox', size=(60.0, 20.0, 60.0)):
    """Create a polygon volume box with Arnold aiStandardVolume + aiStepSize=5.0 (100% Arnold + RTX synced)."""
    _ensure_arnold_render_options()
    cmds = _maya_cmds()
    cube = cmds.polyCube(w=float(size[0]), h=float(size[1]), d=float(size[2]), sx=1, sy=1, sz=1, name=name)[0]
    # Sink bottom slightly below Y=0 so the volume box never Z-fights with a Y=0 floor plane!
    cmds.setAttr(f'{cube}.translateY', float(size[1]) * 0.5 - 0.5)
    shapes = cmds.listRelatives(cube, shapes=True, fullPath=True) or []
    shape = shapes[0] if shapes else cube
    if cmds.attributeQuery('aiStepSize', node=shape, exists=True):
        try:
            cmds.setAttr(f'{shape}.aiStepSize', 5.0)
        except Exception:
            pass

    shd = cmds.shadingNode('aiStandardVolume', asShader=True, name='aiStandardVolume1')
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f'{shd}SG')
    cmds.connectAttr(f'{shd}.outColor', f'{sg}.volumeShader', force=True)
    try:
        cmds.setAttr(f'{shd}.density', 0.025)
        cmds.setAttr(f'{shd}.scatter', 1.0)
        cmds.setAttr(f'{shd}.scatterColor', 0.80, 0.88, 1.0, type='double3')
        cmds.setAttr(f'{shd}.scatterAnisotropy', 0.35)
        cmds.setAttr(f'{shd}.transparent', 0.367879, 0.367879, 0.367879, type='double3')
        cmds.setAttr(f'{shd}.transparentDepth', 1.0)
    except Exception:
        pass
    cmds.sets(cube, edit=True, forceElement=sg)
    cmds.select(cube, replace=True)
    try:
        from . import toon_viewport
        toon_viewport.mark_dirty()
        toon_viewport.sync(force=True)
    except Exception:
        pass
    _refresh_viewport()
    return cube, shd


def find_selected_volume_box():
    """If the current Maya selection contains a volume mesh (aiStandardVolume) or aiStandardVolume node,
    return ``(mesh_transform, mesh_shape, vol_shader)``, else ``(None, None, None)``.
    """
    try:
        cmds = _maya_cmds()
        # O(1) fast-path: skip scanning thousands of selected meshes (e.g. after polySeparate)
        # when the scene contains no aiStandardVolume nodes at all!
        if not (cmds.ls(type='aiStandardVolume') or []):
            return None, None, None
        sel = cmds.ls(selection=True, long=True) or []
        if len(sel) > 64:
            # Always check the lead selection + first 63 items so huge multi-shell selections stay instant
            sel = sel[:63] + [sel[-1]]
        for obj in sel:
            if not cmds.objExists(obj):
                continue
            nt = cmds.nodeType(obj)
            if nt == 'aiStandardVolume':
                # Find any mesh assigned to this volume shader's SG
                sgs = cmds.listConnections(obj, source=False, destination=True, type='shadingEngine') or []
                for sg in sgs:
                    members = cmds.sets(sg, query=True) or []
                    seen_bases = set()
                    for m in members:
                        base = m.split('.', 1)[0]
                        if base in seen_bases:
                            continue
                        seen_bases.add(base)
                        m_long = (cmds.ls(base, long=True) or [base])[0]
                        if cmds.nodeType(m_long) == 'mesh':
                            pars = cmds.listRelatives(m_long, parent=True, fullPath=True) or []
                            return (pars[0] if pars else m_long), m_long, obj.split('|')[-1]
                        shps = cmds.listRelatives(m_long, shapes=True, type='mesh', fullPath=True) or []
                        if shps:
                            return m_long, shps[0], obj.split('|')[-1]
                return None, None, obj.split('|')[-1]

            mesh_t = None
            mesh_s = None
            if nt == 'mesh':
                mesh_s = obj
                pars = cmds.listRelatives(obj, parent=True, fullPath=True) or []
                mesh_t = pars[0] if pars else obj
            elif nt == 'transform':
                shps = cmds.listRelatives(obj, shapes=True, type='mesh', fullPath=True, noIntermediate=True) or []
                if shps:
                    mesh_t = obj
                    mesh_s = shps[0]
            if not mesh_s:
                continue

            sgs = cmds.listConnections(mesh_s, source=False, destination=True, type='shadingEngine') or []
            for sg in sgs:
                for plug in ('volumeShader', 'aiVolumeShader', 'aiSurfaceShader', 'surfaceShader'):
                    if not cmds.attributeQuery(plug, node=sg, exists=True):
                        continue
                    conns = cmds.listConnections(f'{sg}.{plug}', source=True, destination=False) or []
                    if conns and cmds.objExists(conns[0]) and cmds.nodeType(conns[0]) == 'aiStandardVolume':
                        return mesh_t, mesh_s, conns[0]
    except Exception:
        pass
    return None, None, None


def read_standard_volume(shader, mesh_shape=None):
    """Read live Arnold aiStandardVolume shader & optional mesh aiStepSize attributes."""
    info = {
        'shader': shader or '',
        'mesh_shape': mesh_shape or '',
        'density': 0.025,
        'density_connected': False,
        'scatter': 1.0,
        'scatter_color': [0.80, 0.88, 1.0],
        'anisotropy': 0.35,
        'transparent': [0.367879, 0.367879, 0.367879],
        'transparent_depth': 1.0,
        'emission_enabled': False,
        'emission': 0.0,
        'emission_color': [1.0, 1.0, 1.0],
        'step_size': 5.0,
        'has_step_size': False,
    }
    if not shader:
        return info
    try:
        cmds = _maya_cmds()
        if not cmds.objExists(shader):
            return info

        def _get_f(node, attr, default):
            try:
                if cmds.attributeQuery(attr, node=node, exists=True):
                    return float(cmds.getAttr(f'{node}.{attr}'))
            except Exception:
                pass
            return default

        def _get_rgb(node, attr, default):
            try:
                if cmds.attributeQuery(attr, node=node, exists=True):
                    val = cmds.getAttr(f'{node}.{attr}')
                    if isinstance(val, (list, tuple)) and val:
                        c = val[0] if isinstance(val[0], (list, tuple)) else val
                        if len(c) >= 3:
                            return [float(c[0]), float(c[1]), float(c[2])]
            except Exception:
                pass
            return list(default)

        info['density'] = _get_f(shader, 'density', 0.025)
        try:
            info['density_connected'] = bool(cmds.listConnections(f'{shader}.density', source=True, destination=False))
        except Exception:
            pass
        info['scatter'] = _get_f(shader, 'scatter', 1.0)
        info['scatter_color'] = _get_rgb(shader, 'scatterColor', [0.80, 0.88, 1.0])
        info['anisotropy'] = _get_f(shader, 'scatterAnisotropy', 0.0)
        info['transparent'] = _get_rgb(shader, 'transparent', [0.367879, 0.367879, 0.367879])
        info['transparent_depth'] = _get_f(shader, 'transparentDepth', 1.0)
        em_mode = int(round(_get_f(shader, 'emissionMode', 0.0)))
        info['emission_enabled'] = (em_mode == 2)
        info['emission'] = _get_f(shader, 'emission', 1.0)
        info['emission_color'] = _get_rgb(shader, 'emissionColor', [1.0, 1.0, 1.0])

        if mesh_shape and cmds.objExists(mesh_shape) and cmds.attributeQuery('aiStepSize', node=mesh_shape, exists=True):
            info['has_step_size'] = True
            info['step_size'] = _get_f(mesh_shape, 'aiStepSize', 5.0)
    except Exception:
        pass
    return info


def write_standard_volume(shader, mesh_shape=None, **kwargs):
    """Write live attributes directly to an Arnold aiStandardVolume node (+ optional mesh aiStepSize)."""
    if not shader:
        return False
    cmds = _maya_cmds()
    if not cmds.objExists(shader):
        return False

    def _set_f(node, attr, val):
        plug = f'{node}.{attr}'
        if cmds.attributeQuery(attr, node=node, exists=True):
            try:
                if not cmds.getAttr(plug, lock=True):
                    cmds.setAttr(plug, val)
            except Exception:
                pass

    def _set_rgb(node, attr, rgb):
        plug = f'{node}.{attr}'
        if cmds.attributeQuery(attr, node=node, exists=True) and len(rgb) >= 3:
            try:
                if not cmds.getAttr(plug, lock=True):
                    cmds.setAttr(plug, float(rgb[0]), float(rgb[1]), float(rgb[2]), type='double3')
            except Exception:
                pass

    if 'density' in kwargs:
        _set_f(shader, 'density', max(0.0, float(kwargs['density'])))
    if 'scatter' in kwargs:
        _set_f(shader, 'scatter', max(0.0, float(kwargs['scatter'])))
    if 'scatter_color' in kwargs:
        _set_rgb(shader, 'scatterColor', kwargs['scatter_color'])
    if 'anisotropy' in kwargs:
        _set_f(shader, 'scatterAnisotropy', max(-0.95, min(0.95, float(kwargs['anisotropy']))))
    if 'transparent' in kwargs:
        _set_rgb(shader, 'transparent', kwargs['transparent'])
    if 'transparent_depth' in kwargs:
        _set_f(shader, 'transparentDepth', max(1e-4, float(kwargs['transparent_depth'])))
    if 'emission_enabled' in kwargs:
        _set_f(shader, 'emissionMode', 2 if kwargs['emission_enabled'] else 0)
    if 'emission' in kwargs:
        _set_f(shader, 'emission', max(0.0, float(kwargs['emission'])))
    if 'emission_color' in kwargs:
        _set_rgb(shader, 'emissionColor', kwargs['emission_color'])
    if 'step_size' in kwargs and mesh_shape and cmds.objExists(mesh_shape):
        _set_f(mesh_shape, 'aiStepSize', max(0.0, float(kwargs['step_size'])))

    _refresh_viewport()
    return True


# ---------------------------------------------------------------------------
# DaVinci Resolve-Inspired PySide6 Studio UI
# ---------------------------------------------------------------------------

def _lbl(en, ko):
    try:
        from . import i18n
        return ko if i18n.language() == 'ko' else en
    except Exception:
        return en


def _import_qt():
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
        import shiboken6 as shiboken
        return QtCore, QtGui, QtWidgets, shiboken
    except ImportError:
        from PySide2 import QtCore, QtGui, QtWidgets
        import shiboken2 as shiboken
        return QtCore, QtGui, QtWidgets, shiboken


def _maya_main_window():
    try:
        from maya import OpenMayaUI as omui
        _, _, QtWidgets, shiboken = _import_qt()
        ptr = omui.MQtUtil.mainWindow()
        if ptr is not None:
            return shiboken.wrapInstance(int(ptr), QtWidgets.QWidget)
    except Exception:
        pass
    return None


def _is_qt_valid(obj):
    if obj is None:
        return False
    try:
        _, _, _, shiboken = _import_qt()
        return bool(shiboken.isValid(obj))
    except Exception:
        return True


def _workspace_control_widget(ctrl_name=WORKSPACE_CONTROL):
    """Return the Maya workspaceControl container as a QWidget, or None."""
    try:
        from maya import OpenMayaUI as omui
        _, _, QtWidgets, shiboken = _import_qt()
        ptr = omui.MQtUtil.findControl(ctrl_name)
        if ptr is not None:
            return shiboken.wrapInstance(int(ptr), QtWidgets.QWidget)
    except Exception:
        pass
    return None


def refresh_ui():
    """Sync the open PySide6 Post-Processing panel to ``_current_settings`` & active camera."""
    global _qt_window_ref
    if not _is_qt_valid(_qt_window_ref):
        _qt_window_ref = None
        return
    try:
        _qt_window_ref.sync_from_state()
    except Exception:
        _qt_window_ref = None


def _build_post_process_widget(parent=None):
    """Build and return a fresh DaVinci-style PySide6 ReaPencil Post-Processing widget."""
    QtCore, QtGui, QtWidgets, _ = _import_qt()

    _STYLESHEET = """
    QWidget#reaPencilPostProcessWindow, QDialog#reaPencilPostProcessWindow {
        background-color: #1D1F23;
        color: #E2E5EA;
        font-family: "Malgun Gothic", "Segoe UI", sans-serif;
        font-size: 11px;
    }
    QScrollArea {
        background-color: #1D1F23;
        border: none;
    }
    QWidget#rpScrollContent {
        background-color: #1D1F23;
    }
    QFrame#rpCard {
        background-color: #25282E;
        border: 1px solid #343841;
        border-radius: 6px;
    }
    QFrame#rpInnerPanel {
        background-color: #1D1F24;
        border: 1px solid #30343D;
        border-radius: 5px;
    }
    QFrame#rpInnerPanel QLabel {
        border: none;
        background: transparent;
    }
    QPushButton#rpSectionHeader {
        background-color: #2D3139;
        color: #F0F3F8;
        border: none;
        border-top-left-radius: 5px;
        border-top-right-radius: 5px;
        padding: 6px 10px;
        text-align: left;
        font-weight: bold;
        font-size: 11.5px;
    }
    QPushButton#rpSectionHeader:hover {
        background-color: #363B45;
    }
    QPushButton {
        background-color: #323640;
        color: #E4E7EC;
        border: 1px solid #454A57;
        border-radius: 4px;
        padding: 4px 9px;
        min-height: 20px;
    }
    QPushButton:hover {
        background-color: #3E4350;
        border-color: #5C6475;
    }
    QPushButton:pressed {
        background-color: #282B33;
    }
    QPushButton#rpAccentBtn {
        background-color: #2B62B8;
        border-color: #3F7EE0;
        color: #FFFFFF;
        font-weight: bold;
    }
    QPushButton#rpAccentBtn:hover {
        background-color: #3572D1;
    }
    QPushButton#rpMiniReset {
        background-color: transparent;
        border: none;
        color: #8E95A3;
        padding: 0px 4px;
        min-height: 16px;
        font-size: 13px;
    }
    QPushButton#rpMiniReset:hover {
        color: #FFFFFF;
    }
    QComboBox {
        background-color: #1B1D21;
        color: #E6E9EF;
        border: 1px solid #3C414D;
        border-radius: 4px;
        padding: 3px 8px;
        min-height: 20px;
    }
    QComboBox::drop-down {
        border: none;
        width: 20px;
    }
    QComboBox::down-arrow {
        width: 0px;
        height: 0px;
        border-left: 4px solid transparent;
        border-right: 4px solid transparent;
        border-top: 5px solid #AEB5C2;
        margin-right: 6px;
    }
    QComboBox QAbstractItemView {
        background-color: #25282E;
        color: #E6E9EF;
        selection-background-color: #2B62B8;
        border: 1px solid #454A57;
    }
    QCheckBox {
        color: #E4E7EC;
        spacing: 6px;
    }
    QCheckBox::indicator {
        width: 15px;
        height: 15px;
        border-radius: 3px;
        border: 1px solid #525866;
        background-color: #1B1D21;
    }
    QCheckBox::indicator:checked {
        background-color: #3578E5;
        border: 2px solid #9EC5FF;
    }
    QDoubleSpinBox, QSpinBox {
        background-color: #17191D;
        color: #E8ECF2;
        border: 1px solid #383D47;
        border-radius: 3px;
        padding: 0px 4px;
        min-height: 24px;
        selection-background-color: #2B62B8;
    }
    QDoubleSpinBox QLineEdit, QSpinBox QLineEdit {
        padding: 0px;
        margin: 0px;
        border: none;
    }
    QSlider::groove:horizontal {
        height: 4px;
        background: #17191D;
        border: 1px solid #333741;
        border-radius: 2px;
    }
    QSlider::sub-page:horizontal {
        background: #3A7EE6;
        border-radius: 2px;
    }
    QSlider::handle:horizontal {
        background: #D7DCE5;
        border: 1px solid #1C1E23;
        width: 11px;
        height: 11px;
        margin: -4px 0;
        border-radius: 5px;
    }
    QSlider::handle:horizontal:hover {
        background: #FFFFFF;
    }
    QLabel#rpMuted {
        color: #969DAB;
        font-size: 10.5px;
    }
    QLabel#rpBadgeSaved {
        color: #6CE09C;
        font-size: 10.5px;
        font-weight: bold;
    }
    QLabel#rpBadgeUnsaved {
        color: #9BA3B2;
        font-size: 10.5px;
    }
    """

    class _ScrubPill(QtWidgets.QWidget):
        """DaVinci Resolve-style compact horizontal scrub pill with colored underline bar."""

        valueChanged = QtCore.Signal(float, bool)  # (value, commit_to_scene)

        def __init__(self, label_text, min_v, max_v, default_v, step=0.01, decimals=2,
                     gradient_colors=('#4A505E', '#D5DAE3'), parent=None):
            super().__init__(parent)
            self._min = float(min_v)
            self._max = float(max_v)
            self._default = float(default_v)
            self._step = float(step)
            self._decimals = int(decimals)
            self._val = float(default_v)
            self._grad = gradient_colors
            self._dragging = False
            self._drag_x = 0.0
            self._drag_start_val = self._val

            lay = QtWidgets.QVBoxLayout(self)
            lay.setContentsMargins(2, 1, 2, 1)
            lay.setSpacing(2)

            top = QtWidgets.QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            top.setSpacing(4)
            self._lbl = QtWidgets.QLabel(label_text)
            self._lbl.setStyleSheet('color: #AEB5C2; font-size: 10.5px;')
            self._lbl.setCursor(QtCore.Qt.SizeHorCursor)
            self._spin = QtWidgets.QDoubleSpinBox()
            self._spin.setMinimumHeight(max(26, self._spin.lineEdit().fontMetrics().height() + 10))
            self._spin.setRange(self._min, self._max)
            self._spin.setSingleStep(self._step)
            self._spin.setDecimals(self._decimals)
            self._spin.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
            self._spin.setFixedWidth(52)
            self._spin.setAlignment(QtCore.Qt.AlignCenter)
            self._spin.setValue(self._val)
            self._spin.valueChanged.connect(self._on_spin)
            top.addWidget(self._lbl)
            top.addWidget(self._spin)
            lay.addLayout(top)

            self._bar = QtWidgets.QWidget()
            self._bar.setFixedHeight(3)
            self._bar.setCursor(QtCore.Qt.SizeHorCursor)
            c0, c1 = self._grad[0], self._grad[-1]
            if len(self._grad) == 3:
                grad_css = f'stop:0 {self._grad[0]}, stop:0.5 {self._grad[1]}, stop:1 {self._grad[2]}'
            else:
                grad_css = f'stop:0 {c0}, stop:1 {c1}'
            self._bar.setStyleSheet(
                f'background: qlineargradient(x1:0, y1:0, x2:1, y2:0, {grad_css}); border-radius: 1px;'
            )
            lay.addWidget(self._bar)
            self.setCursor(QtCore.Qt.SizeHorCursor)
            self.setToolTip(_lbl('Drag horizontally to adjust · Double-click to reset', '좌우 드래그로 조절 · 더블클릭으로 초기화'))

        def _on_spin(self, v):
            self._val = float(v)
            self.valueChanged.emit(self._val, True)

        def set_value(self, v):
            self._val = max(self._min, min(self._max, float(v)))
            self._spin.blockSignals(True)
            self._spin.setValue(self._val)
            self._spin.blockSignals(False)

        def value(self):
            return self._val

        def mousePressEvent(self, ev):
            if ev.button() == QtCore.Qt.LeftButton:
                self._dragging = True
                self._drag_x = ev.globalPosition().x() if hasattr(ev, 'globalPosition') else ev.globalX()
                self._drag_start_val = self._val
                ev.accept()
                return
            super().mousePressEvent(ev)

        def mouseMoveEvent(self, ev):
            if self._dragging:
                gx = ev.globalPosition().x() if hasattr(ev, 'globalPosition') else ev.globalX()
                dx = gx - self._drag_x
                sens = (self._max - self._min) / 180.0
                if ev.modifiers() & QtCore.Qt.ShiftModifier:
                    sens *= 0.2
                nv = max(self._min, min(self._max, self._drag_start_val + dx * sens))
                self.set_value(nv)
                self.valueChanged.emit(nv, False)
                ev.accept()
                return
            super().mouseMoveEvent(ev)

        def mouseReleaseEvent(self, ev):
            if self._dragging:
                self._dragging = False
                self.valueChanged.emit(self._val, True)
                ev.accept()
                return
            super().mouseReleaseEvent(ev)

        def mouseDoubleClickEvent(self, ev):
            self.set_value(self._default)
            self.valueChanged.emit(self._default, True)
            ev.accept()

    class _JogWheelSlider(QtWidgets.QWidget):
        """DaVinci Resolve-style horizontal ribbed master luminance jog wheel."""

        valueChanged = QtCore.Signal(float, bool)

        def __init__(self, min_v, max_v, default_v, parent=None):
            super().__init__(parent)
            self._min = float(min_v)
            self._max = float(max_v)
            self._default = float(default_v)
            self._val = float(default_v)
            self._phase = 0.0
            self._dragging = False
            self._drag_x = 0.0
            self._drag_start_val = self._val
            self.setFixedHeight(16)
            self.setCursor(QtCore.Qt.SizeHorCursor)
            self.setToolTip(_lbl('Drag left/right for Master Luminance · Double-click to reset',
                                 '좌우 드래그로 마스터 밝기(Y) 조절 · 더블클릭 초기화'))

        def set_value(self, v):
            self._val = max(self._min, min(self._max, float(v)))
            self.update()

        def value(self):
            return self._val

        def paintEvent(self, _ev):
            p = QtGui.QPainter(self)
            p.setRenderHint(QtGui.QPainter.Antialiasing, True)
            rect = self.rect().adjusted(1, 2, -1, -2)
            # Recessed metallic cylinder gradient
            grad = QtGui.QLinearGradient(rect.left(), 0, rect.right(), 0)
            grad.setColorAt(0.0, QtGui.QColor('#111215'))
            grad.setColorAt(0.22, QtGui.QColor('#24272D'))
            grad.setColorAt(0.50, QtGui.QColor('#30343C'))
            grad.setColorAt(0.78, QtGui.QColor('#24272D'))
            grad.setColorAt(1.0, QtGui.QColor('#111215'))
            p.setBrush(grad)
            p.setPen(QtGui.QPen(QtGui.QColor('#3E434E'), 1))
            p.drawRoundedRect(rect, 6, 6)

            # Vertical jog ribs that scroll smoothly with drag!
            step = 5.0
            offset = (self._phase % step)
            x = rect.left() + 6 + offset
            while x < rect.right() - 6:
                norm_x = (x - rect.left()) / max(rect.width(), 1)
                edge_fade = math.sin(norm_x * math.pi)
                alpha = int(45 + 115 * edge_fade)
                p.setPen(QtGui.QPen(QtGui.QColor(15, 16, 19, alpha), 1.2))
                p.drawLine(int(x), rect.top() + 2, int(x), rect.bottom() - 2)
                p.setPen(QtGui.QPen(QtGui.QColor(125, 132, 146, int(alpha * 0.45)), 1.0))
                p.drawLine(int(x) + 1, rect.top() + 2, int(x) + 1, rect.bottom() - 2)
                x += step

            # Subtle indicator dot showing current offset from neutral
            t = (self._val - self._min) / max(self._max - self._min, 1e-6)
            ix = rect.left() + 8 + t * max(rect.width() - 16, 1)
            p.setPen(QtCore.Qt.NoPen)
            p.setBrush(QtGui.QColor('#E8ECF4') if abs(self._val - self._default) > 1e-3 else QtGui.QColor('#7F8796'))
            p.drawEllipse(QtCore.QPointF(ix, rect.center().y()), 2.3, 2.3)

        def mousePressEvent(self, ev):
            if ev.button() == QtCore.Qt.LeftButton:
                self._dragging = True
                self._drag_x = ev.globalPosition().x() if hasattr(ev, 'globalPosition') else ev.globalX()
                self._drag_start_val = self._val
                ev.accept()
                return
            super().mousePressEvent(ev)

        def mouseMoveEvent(self, ev):
            if self._dragging:
                gx = ev.globalPosition().x() if hasattr(ev, 'globalPosition') else ev.globalX()
                dx = gx - self._drag_x
                sens = (self._max - self._min) / 220.0
                if ev.modifiers() & QtCore.Qt.ShiftModifier:
                    sens *= 0.25
                nv = max(self._min, min(self._max, self._drag_start_val + dx * sens))
                self._phase = dx * 0.6
                self.set_value(nv)
                self.valueChanged.emit(nv, False)
                ev.accept()
                return
            super().mouseMoveEvent(ev)

        def mouseReleaseEvent(self, ev):
            if self._dragging:
                self._dragging = False
                self.valueChanged.emit(self._val, True)
                ev.accept()
                return
            super().mouseReleaseEvent(ev)

        def mouseDoubleClickEvent(self, ev):
            self.set_value(self._default)
            self.valueChanged.emit(self._default, True)
            ev.accept()

    class _ColorWheelDisk(QtWidgets.QWidget):
        """Interactive DaVinci Resolve-style circular color wheel."""

        wheelChanged = QtCore.Signal(float, float, bool)  # (wx, wy, commit)

        def __init__(self, diameter=116, parent=None):
            super().__init__(parent)
            self._diam = int(diameter)
            self._wx = 0.0
            self._wy = 0.0
            self._dragging = False
            self._ring_pixmap = None
            self.setFixedSize(self._diam, self._diam)
            self.setCursor(QtCore.Qt.CrossCursor)
            self.setToolTip(_lbl('Drag to tint color · Shift+drag for fine control · Double-click to reset',
                                 '드래그하여 색조 조절 · Shift+드래그 미세 조절 · 더블클릭 초기화'))

        def set_xy(self, wx, wy):
            r = math.hypot(wx, wy)
            if r > 1.0:
                wx, wy = wx / r, wy / r
            self._wx = float(wx)
            self._wy = float(wy)
            self.update()

        def xy(self):
            return self._wx, self._wy

        def _ensure_pixmap(self):
            if self._ring_pixmap is not None:
                return
            d = self._diam
            img = QtGui.QImage(d, d, QtGui.QImage.Format_ARGB32_Premultiplied)
            img.fill(QtCore.Qt.transparent)
            p = QtGui.QPainter(img)
            p.setRenderHint(QtGui.QPainter.Antialiasing, True)
            cx = d * 0.5
            cy = d * 0.5
            outer_r = d * 0.5 - 3.0
            inner_r = outer_r - 5.5

            # Outer recessed dark bevel ring
            p.setPen(QtCore.Qt.NoPen)
            p.setBrush(QtGui.QColor('#111215'))
            p.drawEllipse(QtCore.QPointF(cx, cy), outer_r + 2.0, outer_r + 2.0)

            # Conical rainbow ring matching exact wheel_to_rgb angles:
            # 0 deg (right)=Red, 120 deg (up-left)=Green, 240 deg (down-left)=Blue
            con = QtGui.QConicalGradient(cx, cy, 0.0)
            con.setColorAt(0.000, QtGui.QColor('#FF2A2A'))  # 0 deg: Red
            con.setColorAt(0.167, QtGui.QColor('#FFE62A'))  # 60 deg: Yellow
            con.setColorAt(0.333, QtGui.QColor('#24E848'))  # 120 deg: Green
            con.setColorAt(0.500, QtGui.QColor('#24E0FF'))  # 180 deg: Cyan
            con.setColorAt(0.667, QtGui.QColor('#365BFF'))  # 240 deg: Blue
            con.setColorAt(0.833, QtGui.QColor('#F02AFF'))  # 300 deg: Magenta
            con.setColorAt(1.000, QtGui.QColor('#FF2A2A'))
            p.setBrush(con)
            p.drawEllipse(QtCore.QPointF(cx, cy), outer_r, outer_r)

            # Inner dark matte well with soft color glow near rim
            well_grad = QtGui.QRadialGradient(cx, cy, inner_r)
            well_grad.setColorAt(0.0, QtGui.QColor('#26282E'))
            well_grad.setColorAt(0.75, QtGui.QColor('#1C1E23'))
            well_grad.setColorAt(1.0, QtGui.QColor('#15171B'))
            p.setBrush(well_grad)
            p.setPen(QtGui.QPen(QtGui.QColor('#121317'), 1.5))
            p.drawEllipse(QtCore.QPointF(cx, cy), inner_r, inner_r)

            # Subtle inner color tint ring overlay (soft DaVinci Resolve look)
            p.setOpacity(0.16)
            p.setPen(QtCore.Qt.NoPen)
            p.setBrush(con)
            p.drawEllipse(QtCore.QPointF(cx, cy), inner_r - 1.0, inner_r - 1.0)
            p.setOpacity(1.0)
            center_mask = QtGui.QRadialGradient(cx, cy, inner_r - 1.0)
            center_mask.setColorAt(0.0, QtGui.QColor(34, 36, 42, 235))
            center_mask.setColorAt(0.65, QtGui.QColor(26, 28, 33, 180))
            center_mask.setColorAt(1.0, QtGui.QColor(22, 24, 28, 25))
            p.setBrush(center_mask)
            p.drawEllipse(QtCore.QPointF(cx, cy), inner_r - 1.0, inner_r - 1.0)

            # Fine crosshairs
            p.setPen(QtGui.QPen(QtGui.QColor(150, 158, 172, 65), 1.0))
            p.drawLine(int(cx - inner_r + 4), int(cy), int(cx + inner_r - 4), int(cy))
            p.drawLine(int(cx), int(cy - inner_r + 4), int(cx), int(cy + inner_r - 4))
            p.end()
            self._ring_pixmap = QtGui.QPixmap.fromImage(img)

        def paintEvent(self, _ev):
            self._ensure_pixmap()
            p = QtGui.QPainter(self)
            p.setRenderHint(QtGui.QPainter.Antialiasing, True)
            p.drawPixmap(0, 0, self._ring_pixmap)

            cx = self._diam * 0.5
            cy = self._diam * 0.5
            move_r = self._diam * 0.5 - 11.0
            # Note: screen Y is down, math +Y (Green at 120 deg) is UP -> invert Y!
            px = cx + self._wx * move_r
            py = cy - self._wy * move_r

            # Subtle line from center to puck when offset
            if math.hypot(self._wx, self._wy) > 0.02:
                p.setPen(QtGui.QPen(QtGui.QColor(220, 228, 242, 130), 1.2))
                p.drawLine(QtCore.QPointF(cx, cy), QtCore.QPointF(px, py))

            # Glowing white puck
            p.setPen(QtGui.QPen(QtGui.QColor('#111317'), 1.5))
            p.setBrush(QtGui.QColor('#F4F7FC'))
            p.drawEllipse(QtCore.QPointF(px, py), 4.6, 4.6)

        def _update_from_pos(self, pos, commit):
            cx = self._diam * 0.5
            cy = self._diam * 0.5
            move_r = max(self._diam * 0.5 - 11.0, 1.0)
            wx = (pos.x() - cx) / move_r
            wy = -(pos.y() - cy) / move_r
            r = math.hypot(wx, wy)
            if r > 1.0:
                wx /= r
                wy /= r
            self._wx, self._wy = wx, wy
            self.update()
            self.wheelChanged.emit(self._wx, self._wy, commit)

        def mousePressEvent(self, ev):
            if ev.button() == QtCore.Qt.LeftButton:
                self._dragging = True
                pos = ev.position() if hasattr(ev, 'position') else ev.localPos()
                self._update_from_pos(pos, False)
                ev.accept()
                return
            super().mousePressEvent(ev)

        def mouseMoveEvent(self, ev):
            if self._dragging:
                pos = ev.position() if hasattr(ev, 'position') else ev.localPos()
                self._update_from_pos(pos, False)
                ev.accept()
                return
            super().mouseMoveEvent(ev)

        def mouseReleaseEvent(self, ev):
            if self._dragging:
                self._dragging = False
                self.wheelChanged.emit(self._wx, self._wy, True)
                ev.accept()
                return
            super().mouseReleaseEvent(ev)

        def mouseDoubleClickEvent(self, ev):
            self.set_xy(0.0, 0.0)
            self.wheelChanged.emit(0.0, 0.0, True)
            ev.accept()

    class _ColorWheelUnit(QtWidgets.QWidget):
        """Complete DaVinci Resolve wheel column: Title + Reset + Disk + Y/R/G/B readouts + Jog Wheel."""

        rgbChanged = QtCore.Signal(list, bool)  # ([r, g, b], commit)

        def __init__(self, title, default_y, min_y, max_y, chroma_scale, rgb_lo, rgb_hi, parent=None):
            super().__init__(parent)
            self._def_y = float(default_y)
            self._chroma_scale = float(chroma_scale)
            self._lo = float(rgb_lo)
            self._hi = float(rgb_hi)
            self._syncing = False

            lay = QtWidgets.QVBoxLayout(self)
            lay.setContentsMargins(4, 2, 4, 2)
            lay.setSpacing(4)

            # Header: Title + Reset icon
            hdr = QtWidgets.QHBoxLayout()
            hdr.setContentsMargins(2, 0, 2, 0)
            lbl = QtWidgets.QLabel(title)
            lbl.setStyleSheet('color: #D5DAE3; font-weight: bold; font-size: 11px;')
            lbl.setAlignment(QtCore.Qt.AlignCenter)
            rst = QtWidgets.QPushButton('↺')
            rst.setObjectName('rpMiniReset')
            rst.setFixedSize(18, 18)
            rst.setToolTip(_lbl(f'Reset {title}', f'{title} 초기화'))
            rst.clicked.connect(self._on_reset)
            hdr.addStretch(1)
            hdr.addWidget(lbl)
            hdr.addStretch(1)
            hdr.addWidget(rst)
            lay.addLayout(hdr)

            # Circular color wheel disk
            self._disk = _ColorWheelDisk(diameter=114)
            self._disk.wheelChanged.connect(self._on_disk)
            lay.addWidget(self._disk, 0, QtCore.Qt.AlignHCenter)

            # 4 compact Y / R / G / B readouts with DaVinci colored accent bars
            read_row = QtWidgets.QHBoxLayout()
            read_row.setContentsMargins(0, 0, 0, 0)
            read_row.setSpacing(2)
            self._boxes = []
            for accent in ('#DDE2EC', '#E34B4B', '#46D16A', '#4B89F0'):
                cell = QtWidgets.QVBoxLayout()
                cell.setContentsMargins(0, 0, 0, 0)
                cell.setSpacing(1)
                box = QtWidgets.QLabel('0.00')
                box.setAlignment(QtCore.Qt.AlignCenter)
                box.setFixedHeight(17)
                box.setStyleSheet(
                    'background-color: #16181C; color: #DCE1EA; border: 1px solid #30343D;'
                    'border-radius: 2px; font-size: 9.5px; padding: 0px 1px;'
                )
                line = QtWidgets.QWidget()
                line.setFixedHeight(3)
                line.setStyleSheet(f'background-color: {accent}; border-radius: 1px;')
                cell.addWidget(box)
                cell.addWidget(line)
                read_row.addLayout(cell)
                self._boxes.append(box)
            lay.addLayout(read_row)

            # Ribbed Master Luminance Jog Wheel
            self._jog = _JogWheelSlider(min_y, max_y, default_y)
            self._jog.valueChanged.connect(self._on_jog)
            lay.addWidget(self._jog)

            self.set_rgb([default_y, default_y, default_y])

        def _update_boxes(self, y_val, rgb):
            vals = (y_val, rgb[0], rgb[1], rgb[2])
            for box, v in zip(self._boxes, vals):
                box.setText(f'{v:.2f}')

        def set_rgb(self, rgb):
            self._syncing = True
            try:
                wx, wy, master = rgb_to_wheel(rgb, self._chroma_scale)
                self._disk.set_xy(wx, wy)
                self._jog.set_value(master)
                self._update_boxes(master, rgb)
            finally:
                self._syncing = False

        def _emit_current(self, commit):
            if self._syncing:
                return
            wx, wy = self._disk.xy()
            master = self._jog.value()
            rgb = wheel_to_rgb(wx, wy, master, self._chroma_scale, self._lo, self._hi)
            self._update_boxes(master, rgb)
            self.rgbChanged.emit(rgb, commit)

        def _on_disk(self, _wx, _wy, commit):
            self._emit_current(commit)

        def _on_jog(self, _val, commit):
            self._emit_current(commit)

        def _on_reset(self):
            rgb = [self._def_y, self._def_y, self._def_y]
            self.set_rgb(rgb)
            self.rgbChanged.emit(rgb, True)

    class _FloatSliderRow(QtWidgets.QWidget):
        """Clean dark-themed float slider + spinbox row with live drag & commit signals."""

        valueChanged = QtCore.Signal(float, bool)

        def __init__(self, label_text, min_v, max_v, val, field_min=None, field_max=None,
                     decimals=2, step=0.01, parent=None):
            super().__init__(parent)
            self._min = float(min_v)
            self._max = float(max_v)
            self._scale = 1000.0
            self._syncing = False

            lay = QtWidgets.QHBoxLayout(self)
            lay.setContentsMargins(0, 1, 0, 1)
            lay.setSpacing(8)
            lbl = QtWidgets.QLabel(label_text)
            lbl.setFixedWidth(142)
            lbl.setStyleSheet('color: #C7CDD8;')

            self._spin = QtWidgets.QDoubleSpinBox()
            self._spin.setMinimumHeight(max(26, self._spin.lineEdit().fontMetrics().height() + 10))
            self._spin.setDecimals(decimals)
            self._spin.setSingleStep(step)
            self._spin.setRange(
                self._min if field_min is None else float(field_min),
                self._max if field_max is None else float(field_max),
            )
            self._spin.setFixedWidth(90)
            self._spin.setKeyboardTracking(False)
            self._spin.valueChanged.connect(self._on_spin)

            self._slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
            self._slider.setRange(0, int(self._scale))
            self._slider.valueChanged.connect(self._on_slider_move)
            self._slider.sliderReleased.connect(self._on_slider_release)
            self._slider.sliderPressed.connect(self._begin_drag)
            self._drag_chunk = False

            lay.addWidget(lbl)
            lay.addWidget(self._spin)
            lay.addWidget(self._slider, 1)
            self.set_value(val)

        def set_value(self, v):
            self._syncing = True
            try:
                fv = float(v)
                self._spin.setValue(fv)
                t = (fv - self._min) / max(self._max - self._min, 1e-6)
                self._slider.setValue(int(round(max(0.0, min(1.0, t)) * self._scale)))
            finally:
                self._syncing = False

        def value(self):
            return float(self._spin.value())

        def _begin_drag(self):
            if not self._drag_chunk:
                _maya_cmds().undoInfo(openChunk=True, chunkName='Rea Slider')
                self._drag_chunk = True

        def _on_slider_move(self, iv):
            if self._syncing:
                return
            t = float(iv) / self._scale
            fv = self._min + t * (self._max - self._min)
            self._syncing = True
            self._spin.setValue(fv)
            self._syncing = False
            self.valueChanged.emit(fv, not self._slider.isSliderDown())

        def _on_slider_release(self):
            try:
                if not self._syncing:
                    self.valueChanged.emit(float(self._spin.value()), True)
            finally:
                if self._drag_chunk:
                    self._drag_chunk = False
                    _maya_cmds().undoInfo(closeChunk=True)

        def _on_spin(self, fv):
            if self._syncing:
                return
            t = (float(fv) - self._min) / max(self._max - self._min, 1e-6)
            self._syncing = True
            self._slider.setValue(int(round(max(0.0, min(1.0, t)) * self._scale)))
            self._syncing = False
            self.valueChanged.emit(float(fv), True)

    class _ColorSwatchRow(QtWidgets.QWidget):
        """Compact dark color picker swatch row."""

        colorChanged = QtCore.Signal(list, bool)

        def __init__(self, label_text, rgb, parent=None):
            super().__init__(parent)
            self._rgb = [float(rgb[0]), float(rgb[1]), float(rgb[2])]
            lay = QtWidgets.QHBoxLayout(self)
            lay.setContentsMargins(0, 1, 0, 1)
            lay.setSpacing(8)
            lbl = QtWidgets.QLabel(label_text)
            lbl.setFixedWidth(142)
            lbl.setStyleSheet('color: #C7CDD8;')
            self._btn = QtWidgets.QPushButton()
            self._btn.setFixedHeight(22)
            self._btn.clicked.connect(self._pick)
            lay.addWidget(lbl)
            lay.addWidget(self._btn, 1)
            self.set_rgb(self._rgb)

        def set_rgb(self, rgb):
            self._rgb = [float(rgb[0]), float(rgb[1]), float(rgb[2])]
            r = int(max(0, min(255, round(self._rgb[0] * 255))))
            g = int(max(0, min(255, round(self._rgb[1] * 255))))
            b = int(max(0, min(255, round(self._rgb[2] * 255))))
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            fg = '#111317' if lum > 150 else '#F0F3F8'
            self._btn.setText(f'RGB ({self._rgb[0]:.2f}, {self._rgb[1]:.2f}, {self._rgb[2]:.2f})')
            self._btn.setStyleSheet(
                f'background-color: rgb({r},{g},{b}); color: {fg}; border: 1px solid #4A505E; border-radius: 4px;'
            )

        def _pick(self):
            init = QtGui.QColor.fromRgbF(
                max(0.0, min(1.0, self._rgb[0])),
                max(0.0, min(1.0, self._rgb[1])),
                max(0.0, min(1.0, self._rgb[2])),
            )
            col = QtWidgets.QColorDialog.getColor(init, self, _lbl('Select Color', '색상 선택'))
            if col.isValid():
                rgb = [col.redF(), col.greenF(), col.blueF()]
                self.set_rgb(rgb)
                self.colorChanged.emit(rgb, True)

    class _CollapsibleCard(QtWidgets.QFrame):
        """Clean collapsible dark card with zero clipping."""

        def __init__(self, title, collapsed=False, parent=None):
            super().__init__(parent)
            self.setObjectName('rpCard')
            outer = QtWidgets.QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            outer.setSpacing(0)

            self._title = title
            self._collapsed = bool(collapsed)
            self._hdr = QtWidgets.QPushButton()
            self._hdr.setObjectName('rpSectionHeader')
            self._hdr.clicked.connect(self._toggle)
            outer.addWidget(self._hdr)

            self._body = QtWidgets.QWidget()
            self.body_layout = QtWidgets.QVBoxLayout(self._body)
            self.body_layout.setContentsMargins(10, 8, 10, 10)
            self.body_layout.setSpacing(6)
            outer.addWidget(self._body)
            self._apply_state()

        def _apply_state(self):
            arrow = '▸' if self._collapsed else '▾'
            self._hdr.setText(f'{arrow}  {self._title}')
            self._body.setVisible(not self._collapsed)

        def _toggle(self):
            self._collapsed = not self._collapsed
            self._apply_state()

    class _PostProcessWidget(QtWidgets.QWidget):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setObjectName(WINDOW)
            self.setWindowTitle(_lbl('ReaPencil Post-Processing · DOF · Fog', 'ReaPencil 포스트 프로세싱 · DOF · 볼륨 포그'))
            _pp_icon_file = Path(__file__).resolve().parent / 'icons' / 'post_processing.png'
            if _pp_icon_file.is_file():
                self.setWindowIcon(QtGui.QIcon(str(_pp_icon_file)))
            self.setAttribute(QtCore.Qt.WA_StyledBackground, True)
            self.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Expanding)
            self.setMinimumWidth(0)
            self.setStyleSheet(_STYLESHEET)

            self._syncing = False
            self._cam_shape = None
            self._atmo_node = None
            self._atmo_type = ''
            self._sel_vol_mesh = None
            self._sel_vol_shape = None
            self._sel_vol_shader = None
            self._sel_cb_id = None
            self._sel_sync_pending = False
            self._sliders = {}
            self._colors = {}
            self._pills = {}
            self._diamonds = {}
            self._last_ui = None

            root = QtWidgets.QVBoxLayout(self)
            root.setContentsMargins(8, 8, 8, 8)
            root.setSpacing(8)

            # --- Pinned Master Header Card (Always visible, zero clipping!) ---
            master_card = QtWidgets.QFrame()
            master_card.setObjectName('rpCard')
            mc_lay = QtWidgets.QVBoxLayout(master_card)
            mc_lay.setContentsMargins(10, 9, 10, 9)
            mc_lay.setSpacing(7)

            top_row = QtWidgets.QHBoxLayout()
            _pp_icon_file = Path(__file__).resolve().parent / 'icons' / 'post_processing.png'
            if _pp_icon_file.is_file():
                _ic_lbl = QtWidgets.QLabel()
                _ic_pm = QtGui.QPixmap(str(_pp_icon_file)).scaled(
                    20, 20, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation
                )
                _ic_lbl.setPixmap(_ic_pm)
                _ic_lbl.setFixedSize(22, 22)
                top_row.addWidget(_ic_lbl)
            self._chk_enabled = QtWidgets.QCheckBox(
                _lbl('Enable Real-Time Post-Processing (HDR)', '실시간 포스트 프로세싱 활성화 (뷰포트 HDR)')
            )
            self._chk_enabled.setStyleSheet('font-weight: bold; font-size: 12px;')
            self._chk_enabled.toggled.connect(lambda v: self._on_pp_change('enabled', bool(v), True))
            top_row.addWidget(self._chk_enabled, 1)
            self._diamond(top_row, 'enabled')
            mc_lay.addLayout(top_row)

            self._chk_lines_before_fx = QtWidgets.QCheckBox(
                _lbl('Composite Pencil lines before Fog / DOF / Post / Frame Gen',
                     '펜슬 라인을 안개 · DOF · 포스트 · 프레임 생성 전에 합성 (권장)')
            )
            self._chk_lines_before_fx.setStyleSheet('color: #C5CBD6; font-size: 10.5px;')
            self._chk_lines_before_fx.toggled.connect(self._on_lines_before_fx_toggled)
            mc_lay.addWidget(self._chk_lines_before_fx)

            self._badge = QtWidgets.QLabel()
            self._badge.setWordWrap(True)
            mc_lay.addWidget(self._badge)

            preset_row = QtWidgets.QHBoxLayout()
            preset_row.setSpacing(6)
            p_lbl = QtWidgets.QLabel(_lbl('Preset', '프리셋'))
            p_lbl.setStyleSheet('color: #AEB5C2;')
            self._preset_combo = QtWidgets.QComboBox()
            for _, en_n, ko_n, _ in PRESETS:
                self._preset_combo.addItem(_lbl(en_n, ko_n))
            btn_apply = QtWidgets.QPushButton(_lbl('Apply', '프리셋 적용'))
            btn_apply.setObjectName('rpAccentBtn')
            btn_apply.setFixedWidth(90)
            btn_apply.clicked.connect(self._on_apply_preset)
            preset_row.addWidget(p_lbl)
            preset_row.addWidget(self._preset_combo, 1)
            preset_row.addWidget(btn_apply)
            mc_lay.addLayout(preset_row)

            btn_row = QtWidgets.QHBoxLayout()
            btn_row.setSpacing(6)
            b_load = QtWidgets.QPushButton(_lbl('Load (.json/.ma)…', '불러오기 (.json/.ma)…'))
            b_save = QtWidgets.QPushButton(_lbl('Save Preset…', '프리셋 저장…'))
            b_reset = QtWidgets.QPushButton(_lbl('Reset', '초기화'))
            b_clear = QtWidgets.QPushButton(_lbl('Clear Scene', '씬에서 삭제'))
            b_load.clicked.connect(self._on_import)
            b_save.clicked.connect(self._on_export)
            b_reset.clicked.connect(self._on_reset_pp)
            b_clear.clicked.connect(lambda: delete_from_scene())
            for b in (b_load, b_save, b_reset, b_clear):
                b.setFixedHeight(27)
                btn_row.addWidget(b)
            mc_lay.addLayout(btn_row)
            root.addWidget(master_card)

            # --- Scrollable Sections ---
            self._scroll = QtWidgets.QScrollArea()
            self._scroll.setWidgetResizable(True)
            self._scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
            content = QtWidgets.QWidget()
            content.setObjectName('rpScrollContent')
            self._content_lay = QtWidgets.QVBoxLayout(content)
            self._content_lay.setContentsMargins(0, 0, 4, 4)
            self._content_lay.setSpacing(8)
            self._scroll.setWidget(content)
            root.addWidget(self._scroll, 1)

            self._build_color_wheels_section()
            self._build_camera_dof_section()
            self._build_fog_atmosphere_section()
            self._build_brush_outline_section()
            self._build_bloom_section()
            self._build_lens_section()
            self._content_lay.addStretch(1)
            for key, row in {**self._sliders, **self._colors}.items():
                self._diamond(row.layout(), key)
            for key, row in {**self._pills, 'lift': self._w_lift, 'gamma': self._w_gamma,
                             'gain': self._w_gain}.items():
                self._diamond(row.layout().itemAt(0).layout(), key)
            self._anim_timer = QtCore.QTimer(self)
            self._anim_timer.setInterval(100)
            self._anim_timer.timeout.connect(self._sync_animation)

            self._install_selection_job()
            self.sync_from_state()

        def _paths(self, key, create=False):
            if not key.startswith('dof_'):
                return anim.plugs(key, create)
            if not self._cam_shape:
                return []
            arnold = self._cur_dof_mode() == 'arnold'
            attr = {'enabled': 'aiEnableDOF' if arnold else 'depthOfField',
                    'focus': 'aiFocusDistance' if arnold else 'focusDistance',
                    'aper': 'aiApertureSize', 'fstop': 'fStop', 'blades': 'aiApertureBlades',
                    'rot': 'aiApertureRotation', 'curv': 'aiApertureBladeCurvature',
                    'aspect': 'aiApertureAspectRatio'}[key[4:]]
            path = self._cam_shape+'.'+attr
            return [path] if _maya_cmds().objExists(path) else []

        def _diamond(self, layout, key):
            button = QtWidgets.QToolButton()
            button.setFixedSize(19, 19)
            button.setText('◆')
            button.setToolTip(_lbl('Set key · Right-click for key options',
                                   '키 설정 · 우클릭으로 삭제 및 그래프 편집'))
            button.clicked.connect(lambda *_: self._key_action(key, 'set'))
            button.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
            button.customContextMenuRequested.connect(lambda pos: self._key_menu(key, button, pos))
            layout.addWidget(button)
            self._diamonds[key] = button

        def _key_menu(self, key, button, pos):
            menu = QtWidgets.QMenu(self)
            for action, label in [('set', _lbl('Set Key', '키 설정')),
                                  ('remove', _lbl('Delete Key at Current Time', '현재 프레임 키 삭제')),
                                  ('graph', _lbl('Graph Editor', '그래프 에디터'))]:
                menu.addAction(label).triggered.connect(lambda checked=False, a=action: self._key_action(key, a))
            menu.exec_(button.mapToGlobal(pos))

        def _key_action(self, key, action):
            cmds = _maya_cmds()
            try:
                with anim.undo('Rea Post Key'):
                    paths = self._paths(key, action == 'set')
                    if not paths:
                        cmds.warning(_lbl('No channel available', '키를 설정할 채널이 없습니다.'))
                        return
                    if action == 'graph':
                        import maya.mel as mel
                        cmds.select(paths[0].split('.')[0], replace=True)
                        mel.eval('GraphEditor;')
                        cmds.selectKey(paths, replace=True)
                    else:
                        anim.key_channels(paths, action == 'remove')
                anim.evaluate()
                self.sync_from_state(light=True)
                _refresh_viewport()
            except (RuntimeError, ValueError) as exc:
                cmds.warning(str(exc))

        def _paint_keys(self):
            cmds = _maya_cmds()
            t = cmds.currentTime(q=True)
            for key, button in self._diamonds.items():
                paths = self._paths(key)
                state = 0
                if paths and cmds.keyframe(paths, q=True, keyframeCount=True):
                    state = 2 if cmds.keyframe(paths, q=True, time=(t,t), keyframeCount=True) else 1
                if button.property('keyState') != state:
                    button.setProperty('keyState', state)
                    color = ('#8994A6', '#FF9BBA', '#FF484F')[state]
                    button.setStyleSheet('QToolButton {color:'+color+';border:none;background:transparent;}'
                                         'QToolButton:hover {background:#465265;}')

        def _sync_animation(self):
            if self._syncing or QtWidgets.QApplication.mouseButtons() != QtCore.Qt.NoButton:
                return
            try:
                cmds = _maya_cmds()
                if cmds.play(q=True, state=True):
                    return  # GPU values still follow the Maya time callback.
                info = read_camera_dof()
                stamp = (cmds.currentTime(q=True), info, get_settings())
                if stamp != self._last_ui:
                    self._last_ui = stamp
                    self.sync_from_state(light=True)
                elif not cmds.play(q=True, state=True):
                    self._paint_keys()
            except (RuntimeError, ValueError):
                self._last_ui = None

        def _toggle_follow(self):
            cmds = _maya_cmds()
            paths = self._paths('dof_focus')
            if not paths:
                return
            try:
                if anim.focus_driver(paths[0]):
                    anim.follow(paths[0])
                else:
                    targets = cmds.ls(sl=True, long=True, objectsOnly=True) or []
                    if len(targets) != 1:
                        cmds.warning(_lbl('Select one target', '추적할 오브젝트를 하나 선택하세요.'))
                        return
                    anim.follow(paths[0], targets[0])
                    self._write_dof_param(enabled=True)
                self.sync_camera_dof()
                _refresh_viewport()
            except (RuntimeError, ValueError) as exc:
                cmds.warning(str(exc))

        def _install_selection_job(self):
            if self._sel_cb_id is not None:
                return
            try:
                import maya.api.OpenMaya as om
                self._sel_cb_id = om.MEventMessage.addEventCallback(
                    'SelectionChanged',
                    self._on_maya_selection_event,
                )
            except Exception:
                self._sel_cb_id = None

        def _remove_selection_job(self):
            if self._sel_cb_id is not None:
                try:
                    import maya.api.OpenMaya as om
                    om.MMessage.removeCallback(self._sel_cb_id)
                except Exception:
                    pass
                self._sel_cb_id = None
            self._sel_sync_pending = False

        def showEvent(self, event):
            super().showEvent(event)
            self._anim_timer.start()
            self._install_selection_job()
            self.sync_selected_volume()

        def hideEvent(self, event):
            self._anim_timer.stop()
            super().hideEvent(event)

        def closeEvent(self, event):
            self._remove_selection_job()
            super().closeEvent(event)

        def _on_maya_selection_event(self, _client_data=None):
            try:
                if self._sel_sync_pending or not self.isVisible():
                    return
                self._sel_sync_pending = True
                QtCore.QTimer.singleShot(0, self._on_maya_selection_changed)
            except Exception:
                self._sel_sync_pending = False

        def _on_maya_selection_changed(self):
            self._sel_sync_pending = False
            try:
                if not self.isVisible():
                    return
                self.sync_selected_volume()
            except Exception:
                pass

        # --- Section 1: DaVinci Resolve Primaries Color Wheels ---
        def _build_color_wheels_section(self):
            card = _CollapsibleCard(_lbl('1. Color Grading — Primaries Color Wheels', '1. 컬러 그레이딩 — Primaries 컬러 휠'))
            bl = card.body_layout

            hdr_row = QtWidgets.QHBoxLayout()
            hdr_row.setSpacing(8)
            self._chk_color = QtWidgets.QCheckBox(_lbl('Enable', '활성화'))
            self._chk_color.toggled.connect(lambda v: self._on_pp_change('color_enabled', bool(v), True))
            tm_lbl = QtWidgets.QLabel(_lbl('Tone Map', '톤매핑'))
            tm_lbl.setStyleSheet('color: #AEB5C2;')
            self._tm_combo = QtWidgets.QComboBox()
            for _, en_tm, ko_tm in TONE_MAP_MODES:
                self._tm_combo.addItem(_lbl(en_tm, ko_tm))
            self._tm_combo.currentIndexChanged.connect(self._on_tm_changed)
            btn_rst_cg = QtWidgets.QPushButton('↺ ' + _lbl('Reset', '초기화'))
            btn_rst_cg.setFixedHeight(24)
            btn_rst_cg.clicked.connect(self._on_reset_grading)
            hdr_row.addWidget(self._chk_color)
            self._diamond(hdr_row, 'color_enabled')
            hdr_row.addStretch(1)
            hdr_row.addWidget(tm_lbl)
            hdr_row.addWidget(self._tm_combo)
            self._diamond(hdr_row, 'tone_map_mode')
            hdr_row.addWidget(btn_rst_cg)
            bl.addLayout(hdr_row)

            # Top Resolve-style Scrub Bar: Temp / Tint / Contrast / Exposure / Saturation
            scrub_frame = QtWidgets.QFrame()
            scrub_frame.setObjectName('rpInnerPanel')
            sg = QtWidgets.QGridLayout(scrub_frame)
            sg.setContentsMargins(6, 5, 6, 5)
            sg.setHorizontalSpacing(8)
            sg.setVerticalSpacing(4)
            pill_specs = (
                ('exposure', _lbl('Exposure', '노출'), -3.0, 3.0, 0.0, 0.05, 2, ('#22252C', '#F2F5FA'), 0, 0),
                ('temperature', _lbl('Temp', '색온도'), -1.0, 1.0, 0.0, 0.01, 2, ('#3A86FF', '#99A0AC', '#FF9F2E'), 0, 1),
                ('tint', _lbl('Tint', '틴트'), -1.0, 1.0, 0.0, 0.01, 2, ('#2ED47A', '#99A0AC', '#E845C7'), 0, 2),
                ('contrast', _lbl('Contrast', '대비'), 0.3, 2.0, 1.0, 0.01, 2, ('#15171B', '#E8ECF4'), 1, 0),
                ('saturation', _lbl('Sat', '채도'), 0.0, 2.0, 1.0, 0.01, 2, ('#6E7480', '#38D996', '#FF4D6D'), 1, 1),
            )
            for key, title, lo, hi, dv, stp, dec, grad, r, c in pill_specs:
                pill = _ScrubPill(title, lo, hi, dv, stp, dec, grad)
                pill.valueChanged.connect(lambda v, com, k=key: self._on_pp_change(k, float(v), com))
                sg.addWidget(pill, r, c)
                self._pills[key] = pill
            bl.addWidget(scrub_frame)

            # 3 Side-by-Side Color Wheels: Lift (Shadows) / Gamma (Midtones) / Gain (Highlights)
            wheels_frame = QtWidgets.QFrame()
            wheels_frame.setObjectName('rpInnerPanel')
            w_row = QtWidgets.QHBoxLayout(wheels_frame)
            w_row.setContentsMargins(4, 6, 4, 6)
            w_row.setSpacing(4)

            self._w_lift = _ColorWheelUnit('Lift', 0.0, -0.35, 0.35, 0.24, -0.5, 0.5)
            self._w_gamma = _ColorWheelUnit('Gamma', 1.0, 0.35, 2.0, 0.45, 0.1, 3.0)
            self._w_gain = _ColorWheelUnit('Gain', 1.0, 0.2, 2.4, 0.65, 0.0, 4.0)
            self._w_lift.rgbChanged.connect(lambda rgb, com: self._on_pp_change('lift', rgb, com))
            self._w_gamma.rgbChanged.connect(lambda rgb, com: self._on_pp_change('gamma', rgb, com))
            self._w_gain.rgbChanged.connect(lambda rgb, com: self._on_pp_change('gain', rgb, com))
            w_row.addWidget(self._w_lift)
            w_row.addWidget(self._w_gamma)
            w_row.addWidget(self._w_gain)
            bl.addWidget(wheels_frame)

            self._content_lay.addWidget(card)

        # --- Section 2: Active Camera DOF Remote (Direct 2-way Sync!) ---
        def _build_camera_dof_section(self):
            card = _CollapsibleCard(_lbl('2. Depth of Field (Active Camera Link)', '2. 카메라 심도 (DOF · 현재 카메라 직접 연동)'))
            bl = card.body_layout

            cam_row = QtWidgets.QHBoxLayout()
            cam_row.setSpacing(6)
            self._dof_cam_lbl = QtWidgets.QLabel()
            self._dof_cam_lbl.setStyleSheet('color: #82B8FF; font-weight: bold;')
            self._dof_cam_lbl.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
            btn_ref = QtWidgets.QPushButton('↻')
            btn_ref.setFixedSize(26, 24)
            btn_ref.setToolTip(_lbl('Refresh active viewport camera', '현재 뷰포트 카메라 다시 감지'))
            btn_ref.clicked.connect(self.sync_camera_dof)
            btn_sel_cam = QtWidgets.QPushButton(_lbl('Select Cam', '카메라 선택'))
            btn_sel_cam.setFixedHeight(24)
            btn_sel_cam.clicked.connect(self._on_select_camera)
            btn_focus = QtWidgets.QPushButton(_lbl('Focus on Selected', '선택 오브젝트 초점'))
            btn_focus.setObjectName('rpAccentBtn')
            btn_focus.setFixedHeight(24)
            btn_focus.clicked.connect(self._on_focus_selected)
            cam_row.addWidget(self._dof_cam_lbl, 1)
            cam_row.addWidget(btn_ref)
            cam_row.addWidget(btn_sel_cam)
            cam_row.addWidget(btn_focus)
            bl.addLayout(cam_row)

            top_dof = QtWidgets.QHBoxLayout()
            top_dof.setSpacing(8)
            self._chk_dof = QtWidgets.QCheckBox(_lbl('Enable Camera DOF', '카메라 DOF 켜기'))
            self._chk_dof.toggled.connect(self._on_dof_toggled)
            self._dof_mode_combo = QtWidgets.QComboBox()
            self._dof_mode_combo.addItem(_lbl('Arnold DOF (Aperture Size)', 'Arnold DOF (조리개 크기)'))
            self._dof_mode_combo.addItem(_lbl('Maya Camera DOF (F-Stop)', 'Maya 카메라 DOF (F-Stop)'))
            self._dof_mode_combo.currentIndexChanged.connect(self._on_dof_mode_changed)
            top_dof.addWidget(self._chk_dof)
            self._diamond(top_dof, 'dof_enabled')
            top_dof.addStretch(1)
            top_dof.addWidget(self._dof_mode_combo)
            bl.addLayout(top_dof)

            self._dof_focus = _FloatSliderRow(_lbl('Focus Distance', '초점 거리 (Focus)'), 0.1, 200.0, 5.0, 0.05, 100000.0, 2, 0.25)
            self._dof_aper = _FloatSliderRow(_lbl('Aperture Size', '조리개 크기'), 0.0, 3.0, 0.35, 0.0, 50.0, 3, 0.02)
            self._dof_fstop = _FloatSliderRow(_lbl('F-Stop', '조리개 값 (F-Stop)'), 0.7, 22.0, 2.8, 0.1, 64.0, 2, 0.1)
            self._dof_blades = _FloatSliderRow(_lbl('Aperture Blades', '보케 날 수 (0=원형)'), 0.0, 12.0, 0.0, 0.0, 40.0, 0, 1.0)
            self._dof_rot = _FloatSliderRow(_lbl('Blade Rotation', '보케 회전 (°)'), 0.0, 360.0, 0.0, 0.0, 360.0, 1, 1.0)
            self._dof_curv = _FloatSliderRow(_lbl('Blade Curvature', '날 곡률 (Curvature)'), -1.0, 1.0, 0.0, -5.0, 5.0, 2, 0.05)
            self._dof_aspect = _FloatSliderRow(_lbl('Aspect Ratio', '아나모픽 비율'), 0.5, 2.0, 1.0, 0.2, 5.0, 2, 0.05)

            self._dof_focus.valueChanged.connect(lambda v, _c: self._write_dof_param(focus_distance=v))
            self._dof_aper.valueChanged.connect(lambda v, _c: self._write_dof_param(aperture_size=v))
            self._dof_fstop.valueChanged.connect(lambda v, _c: self._write_dof_param(f_stop=v))
            self._dof_blades.valueChanged.connect(lambda v, _c: self._write_dof_param(blades=int(round(v))))
            self._dof_rot.valueChanged.connect(lambda v, _c: self._write_dof_param(rotation=v))
            self._dof_curv.valueChanged.connect(lambda v, _c: self._write_dof_param(curvature=v))
            self._dof_aspect.valueChanged.connect(lambda v, _c: self._write_dof_param(aspect_ratio=v))

            for w in (self._dof_focus, self._dof_aper, self._dof_fstop, self._dof_blades,
                      self._dof_rot, self._dof_curv, self._dof_aspect):
                bl.addWidget(w)
            for key in ('focus', 'aper', 'fstop', 'blades', 'rot', 'curv', 'aspect'):
                self._diamond(getattr(self, '_dof_'+key).layout(), 'dof_'+key)
            self._follow = QtWidgets.QPushButton()
            self._follow.clicked.connect(self._toggle_follow)
            bl.addWidget(self._follow)

            self._content_lay.addWidget(card)

        # --- Section 3: Volumetric Fog (Arnold Direct Link) + Viewport Depth/Height Fog ---
        def _build_fog_atmosphere_section(self):
            card = _CollapsibleCard(
                _lbl('3. Fog & Atmosphere (Arnold Volume + Depth Fog)', '3. 볼륨 포그 · 대기 안개 (Arnold + 뷰포트 Depth)'),
                collapsed=False,
            )
            bl = card.body_layout

            # Sub-panel A: Arnold Volumetric Fog (RTX God-Rays & Arnold Render 100% Sync)
            arn_panel = QtWidgets.QFrame()
            arn_panel.setObjectName('rpInnerPanel')
            al = QtWidgets.QVBoxLayout(arn_panel)
            al.setContentsMargins(8, 7, 8, 7)
            al.setSpacing(6)

            atmo_hdr = QtWidgets.QHBoxLayout()
            atmo_hdr.setSpacing(6)
            self._atmo_lbl = QtWidgets.QLabel()
            self._atmo_lbl.setStyleSheet('color: #82B8FF; font-weight: bold;')
            self._atmo_lbl.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
            btn_atmo_ref = QtWidgets.QPushButton('↻')
            btn_atmo_ref.setFixedSize(26, 24)
            btn_atmo_ref.setToolTip(_lbl('Refresh Arnold Atmosphere node', 'Arnold Atmosphere 노드 다시 감지'))
            btn_atmo_ref.clicked.connect(self.sync_arnold_atmosphere)
            self._btn_atmo_sel = QtWidgets.QPushButton(_lbl('Select', '선택'))
            self._btn_atmo_sel.setFixedHeight(24)
            self._btn_atmo_sel.clicked.connect(self._on_select_atmo)
            self._chk_vol_preview = QtWidgets.QCheckBox(_lbl('Preview', '표시'))
            self._chk_vol_preview.setToolTip(_lbl('Toggle real-time RTX Volumetric Fog preview (Auto / Off)',
                                                  '실시간 RTX 볼륨 포그 뷰포트 표시 켜기/끄기'))
            self._chk_vol_preview.toggled.connect(self._on_vol_preview_toggled)
            atmo_hdr.addWidget(self._atmo_lbl, 1)
            atmo_hdr.addWidget(self._chk_vol_preview)
            atmo_hdr.addWidget(btn_atmo_ref)
            atmo_hdr.addWidget(self._btn_atmo_sel)
            al.addLayout(atmo_hdr)

            atmo_btn_row = QtWidgets.QHBoxLayout()
            atmo_btn_row.setSpacing(6)
            b_mk_vol = QtWidgets.QPushButton(_lbl('+ Volume (God-Ray)', '+ 볼륨 라이트 (God-Ray)'))
            b_mk_vol.setFixedHeight(25)
            b_mk_vol.clicked.connect(lambda: self._on_create_atmo('aiAtmosphereVolume'))
            b_mk_fog = QtWidgets.QPushButton(_lbl('+ Arnold Fog (aiFog)', '+ 높이 안개 (aiFog)'))
            b_mk_fog.setFixedHeight(25)
            b_mk_fog.clicked.connect(lambda: self._on_create_atmo('aiFog'))
            self._btn_atmo_unlink = QtWidgets.QPushButton(_lbl('Unlink', '해제'))
            self._btn_atmo_unlink.setFixedSize(48, 25)
            self._btn_atmo_unlink.clicked.connect(self._on_unlink_atmo)
            atmo_btn_row.addWidget(b_mk_vol, 1)
            atmo_btn_row.addWidget(b_mk_fog, 1)
            atmo_btn_row.addWidget(self._btn_atmo_unlink)
            al.addLayout(atmo_btn_row)

            vol_box_row = QtWidgets.QHBoxLayout()
            vol_box_row.setSpacing(6)
            b_mk_vbox = QtWidgets.QPushButton(_lbl('+ Volume Box (aiStandardVolume)', '+ 볼륨 안개 박스 생성 (aiStandardVolume · RTX/Arnold)'))
            b_mk_vbox.setFixedHeight(25)
            b_mk_vbox.setToolTip(_lbl(
                'Create a real-time RTX & Arnold aiStandardVolume fog box (can be used together with God-Ray!)',
                '실시간 RTX·Arnold 공용 aiStandardVolume 바닥 안개 박스를 생성합니다 (볼륨 라이트와 동시 사용 가능!)',
            ))
            b_mk_vbox.clicked.connect(self._on_create_vol_box)
            vol_box_row.addWidget(b_mk_vbox, 1)
            al.addLayout(vol_box_row)

            self._atmo_hint = QtWidgets.QLabel(
                _lbl('RTX lights cast real volumetric light shafts & match Arnold final render 100%.',
                     'Arnold 렌더와 100% 일치 · RTX 엔진 ON 시 실시간 빛줄기(God-Ray) 표시')
            )
            self._atmo_hint.setStyleSheet('color: #8F97A6; font-size: 10.5px;')
            self._atmo_hint.setWordWrap(True)
            al.addWidget(self._atmo_hint)

            # aiAtmosphereVolume controls
            self._vol_box = QtWidgets.QWidget()
            vl = QtWidgets.QVBoxLayout(self._vol_box)
            vl.setContentsMargins(0, 2, 0, 0)
            vl.setSpacing(5)
            self._vol_density = _FloatSliderRow(_lbl('Density', '밀도 (Density)'), 0.0, 0.25, 0.025, 0.0, 10.0, 4, 0.002)
            self._vol_ecc = _FloatSliderRow(_lbl('Anisotropy (God-Ray)', '빛줄기 집중도 (Aniso)'), -0.95, 0.95, 0.55, -0.95, 0.95, 2, 0.02)
            self._vol_atten = _FloatSliderRow(_lbl('Attenuation', '감쇠 (Attenuation)'), 0.0, 0.15, 0.005, 0.0, 10.0, 4, 0.002)
            self._vol_cam = _FloatSliderRow(_lbl('Affect Camera', '카메라 영향'), 0.0, 1.0, 1.0, 0.0, 1.0, 2, 0.02)
            self._vol_samples = _FloatSliderRow(_lbl('Volume Samples', '샘플 수 (Samples)'), 1.0, 12.0, 5.0, 1.0, 12.0, 0, 1.0)
            self._vol_color = _ColorSwatchRow(_lbl('Volume Tint', '볼륨 색상'), [1.0, 0.97, 0.92])
            self._vol_density.valueChanged.connect(lambda v, _c: self._write_atmo_param(density=v))
            self._vol_ecc.valueChanged.connect(lambda v, _c: self._write_atmo_param(eccentricity=v))
            self._vol_atten.valueChanged.connect(lambda v, _c: self._write_atmo_param(attenuation=v))
            self._vol_cam.valueChanged.connect(lambda v, _c: self._write_atmo_param(affect_camera=v))
            self._vol_samples.valueChanged.connect(lambda v, _c: self._write_atmo_param(samples=int(round(v))))
            self._vol_color.colorChanged.connect(lambda rgb, _c: self._write_atmo_param(rgb_density=rgb))
            for w in (self._vol_density, self._vol_ecc, self._vol_atten, self._vol_cam, self._vol_samples, self._vol_color):
                vl.addWidget(w)
            al.addWidget(self._vol_box)

            # aiFog controls
            self._aifog_box = QtWidgets.QWidget()
            fl = QtWidgets.QVBoxLayout(self._aifog_box)
            fl.setContentsMargins(0, 2, 0, 0)
            fl.setSpacing(5)
            gn_row = QtWidgets.QHBoxLayout()
            gn_row.setSpacing(6)
            gn_lbl = QtWidgets.QLabel(_lbl('Ground Normal', '안개 기준 방향'))
            gn_lbl.setFixedWidth(142)
            gn_lbl.setStyleSheet('color: #C7CCD6;')
            self._aifog_axis_combo = QtWidgets.QComboBox()
            self._aifog_axis_combo.addItem(_lbl('Y-Up (Ground Height Fog)', 'Y-Up (바닥 높이 안개 · 권장)'))
            self._aifog_axis_combo.addItem(_lbl('Z-Axis (Arnold Default / Depth)', 'Z-축 (Arnold 기본값 · 깊이 방향)'))
            self._aifog_axis_combo.currentIndexChanged.connect(self._on_aifog_axis_changed)
            gn_row.addWidget(gn_lbl)
            gn_row.addWidget(self._aifog_axis_combo, 1)
            fl.addLayout(gn_row)

            self._aifog_dist = _FloatSliderRow(_lbl('Fog Density (Dist)', '안개 농도 (Distance)'), 0.0, 0.10, 0.02, 0.0, 10.0, 4, 0.001)
            self._aifog_height = _FloatSliderRow(_lbl('Fog Height', '안개 높이 (Height)'), 0.0, 300.0, 30.0, 0.0, 10000.0, 1, 1.0)
            self._aifog_ground = _FloatSliderRow(_lbl('Ground Y', '지면 높이 (Ground Y)'), -200.0, 200.0, 0.0, -10000.0, 10000.0, 1, 1.0)
            self._aifog_color = _ColorSwatchRow(_lbl('Arnold Fog Color', 'Arnold 안개 색상'), [0.75, 0.85, 0.95])
            self._aifog_dist.valueChanged.connect(lambda v, _c: self._write_atmo_param(distance=v))
            self._aifog_height.valueChanged.connect(lambda v, _c: self._write_atmo_param(height=v))
            self._aifog_ground.valueChanged.connect(lambda v, _c: self._write_atmo_param(ground_y=v))
            self._aifog_color.colorChanged.connect(lambda rgb, _c: self._write_atmo_param(color=rgb))
            for w in (self._aifog_dist, self._aifog_height, self._aifog_ground, self._aifog_color):
                fl.addWidget(w)
            al.addWidget(self._aifog_box)
            bl.addWidget(arn_panel)

            # Sub-panel A2: Selected aiStandardVolume Box Controls (Auto-appears when a Volume Box is selected!)
            self._stdvol_hint = QtWidgets.QLabel(
                _lbl('Tip: Select a Volume Box in the viewport to edit its Density & Color right here.',
                     '팁: 뷰포트에서 볼륨 박스를 선택하면 농도·색상 조절 옵션이 여기에 자동으로 나타납니다.')
            )
            self._stdvol_hint.setStyleSheet('color: #828B9B; font-size: 10.5px; padding: 1px 4px;')
            self._stdvol_hint.setWordWrap(True)
            bl.addWidget(self._stdvol_hint)

            self._stdvol_panel = QtWidgets.QFrame()
            self._stdvol_panel.setObjectName('rpInnerPanel')
            svl = QtWidgets.QVBoxLayout(self._stdvol_panel)
            svl.setContentsMargins(8, 7, 8, 7)
            svl.setSpacing(5)

            sv_hdr = QtWidgets.QHBoxLayout()
            sv_hdr.setSpacing(6)
            self._stdvol_lbl = QtWidgets.QLabel()
            self._stdvol_lbl.setStyleSheet('color: #7EE09B; font-weight: bold;')
            self._stdvol_lbl.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
            btn_sv_shd = QtWidgets.QPushButton(_lbl('Shader', '셰이더'))
            btn_sv_shd.setFixedHeight(23)
            btn_sv_shd.clicked.connect(self._on_select_stdvol_shader)
            sv_hdr.addWidget(self._stdvol_lbl, 1)
            sv_hdr.addWidget(btn_sv_shd)
            svl.addLayout(sv_hdr)

            self._sv_density = _FloatSliderRow(_lbl('Density', '안개 농도 (Density)'), 0.0, 0.20, 0.025, 0.0, 10.0, 4, 0.002)
            self._sv_scatter = _FloatSliderRow(_lbl('Scatter Weight', '산란 강도 (Scatter)'), 0.0, 1.0, 1.0, 0.0, 1.0, 2, 0.02)
            self._sv_aniso = _FloatSliderRow(_lbl('Anisotropy', '빛줄기 집중도 (Aniso)'), -0.95, 0.95, 0.35, -0.95, 0.95, 2, 0.02)
            self._sv_color = _ColorSwatchRow(_lbl('Fog Color (Scatter)', '안개 색상 (Scatter)'), [0.80, 0.88, 1.0])
            self._sv_trans = _ColorSwatchRow(_lbl('Transparency', '투명도 (어두울수록 연기)'), [0.368, 0.368, 0.368])
            self._sv_step = _FloatSliderRow(_lbl('Arnold Step Size', 'Arnold 스텝 크기'), 0.1, 25.0, 5.0, 0.0, 500.0, 1, 0.5)

            self._sv_emit_chk = QtWidgets.QCheckBox(_lbl('Self-Emission (Density Mode)', '자체 발광 켜기 (Density 발광)'))
            self._sv_emit_chk.toggled.connect(self._on_stdvol_emit_toggled)
            self._sv_emit_w = _FloatSliderRow(_lbl('Emission Weight', '발광 강도'), 0.0, 5.0, 0.5, 0.0, 50.0, 2, 0.05)
            self._sv_emit_col = _ColorSwatchRow(_lbl('Emission Color', '발광 색상'), [1.0, 0.9, 0.7])

            self._sv_density.valueChanged.connect(lambda v, _c: self._write_stdvol_param(density=v))
            self._sv_scatter.valueChanged.connect(lambda v, _c: self._write_stdvol_param(scatter=v))
            self._sv_aniso.valueChanged.connect(lambda v, _c: self._write_stdvol_param(anisotropy=v))
            self._sv_color.colorChanged.connect(lambda rgb, _c: self._write_stdvol_param(scatter_color=rgb))
            self._sv_trans.colorChanged.connect(lambda rgb, _c: self._write_stdvol_param(transparent=rgb))
            self._sv_step.valueChanged.connect(lambda v, _c: self._write_stdvol_param(step_size=v))
            self._sv_emit_w.valueChanged.connect(lambda v, _c: self._write_stdvol_param(emission=v))
            self._sv_emit_col.colorChanged.connect(lambda rgb, _c: self._write_stdvol_param(emission_color=rgb))

            for w in (self._sv_density, self._sv_scatter, self._sv_aniso, self._sv_color, self._sv_trans,
                      self._sv_step, self._sv_emit_chk, self._sv_emit_w, self._sv_emit_col):
                svl.addWidget(w)
            self._stdvol_panel.setVisible(False)
            bl.addWidget(self._stdvol_panel)

            # Sub-panel B: Viewport Post-Process Depth & Height Fog (works on aiToon, RTX OFF, RTX ON & Hybrid!)
            dfog_panel = QtWidgets.QFrame()
            dfog_panel.setObjectName('rpInnerPanel')
            dl = QtWidgets.QVBoxLayout(dfog_panel)
            dl.setContentsMargins(8, 7, 8, 7)
            dl.setSpacing(5)

            df_hdr = QtWidgets.QHBoxLayout()
            self._chk_depth_fog = QtWidgets.QCheckBox(
                _lbl('Enable Viewport Depth & Height Fog (aiToon / RTX)', '뷰포트 깊이 · 높이 안개 켜기 (순수 툰 / RTX 공용)')
            )
            self._chk_depth_fog.setStyleSheet('font-weight: bold;')
            self._chk_depth_fog.toggled.connect(lambda v: self._on_pp_change('fog_enabled', bool(v), True))
            df_hdr.addWidget(self._chk_depth_fog, 1)
            self._diamond(df_hdr, 'fog_enabled')
            dl.addLayout(df_hdr)

            for key, en, ko, lo, hi, flo, fhi, dec, stp in (
                ('fog_density', 'Fog Density', '안개 농도 (Density)', 0.0, 1.5, 0.0, 5.0, 3, 0.01),
                ('fog_start', 'Start Distance', '시작 거리 (Start Dist)', 0.0, 200.0, 0.0, 100000.0, 1, 0.5),
                ('fog_max_opacity', 'Max Opacity', '최대 불투명도', 0.0, 1.0, 0.0, 1.0, 2, 0.01),
                ('fog_height', 'Base Height (Y)', '기준 높이 (Height Y)', -50.0, 100.0, -100000.0, 100000.0, 1, 0.5),
                ('fog_height_falloff', 'Height Falloff', '높이 감쇠 (0=거리만)', 0.0, 2.0, 0.0, 5.0, 2, 0.02),
                ('fog_affect_background', 'Sky / BG Blend', '배경 · 하늘 영향', 0.0, 1.0, 0.0, 1.0, 2, 0.02),
            ):
                row = _FloatSliderRow(_lbl(en, ko), lo, hi, float(_current_settings[key]), flo, fhi, dec, stp)
                row.valueChanged.connect(lambda v, com, k=key: self._on_pp_change(k, float(v), com))
                dl.addWidget(row)
                self._sliders[key] = row

            fsw = _ColorSwatchRow(_lbl('Depth Fog Color', '깊이 안개 색상'), _current_settings['fog_color'])
            fsw.colorChanged.connect(lambda rgb, com: self._on_pp_change('fog_color', rgb, com))
            dl.addWidget(fsw)
            self._colors['fog_color'] = fsw
            bl.addWidget(dfog_panel)

            self._content_lay.addWidget(card)

        # --- Section 4: Brush Studio Outer Ink Outline (Real-Time GPU Post-Process + Per-Object Targeting) ---
        # --- Section 4: Brush Studio Outer Ink Outline (Multi-Set Per-Object Silhouette Ink) ---
        def _build_brush_outline_section(self):
            card = _CollapsibleCard(
                _lbl('4. Brush Outer Outline (Per-Set Silhouette Ink)', '4. 바깥 외곽선 — Brush Outline (세트별 오브젝트 분리)'),
                collapsed=False,
            )
            self._outline_card = card
            bl = card.body_layout

            top_ol = QtWidgets.QHBoxLayout()
            self._chk_outline = QtWidgets.QCheckBox(_lbl('Enable Outer Outline (Viewport Real-Time)', '바깥 외곽선 활성화 (뷰포트 실시간)'))
            self._chk_outline.setStyleSheet('font-weight: bold;')
            self._chk_outline.toggled.connect(lambda v: self._on_pp_change('outline_enabled', bool(v), True))
            top_ol.addWidget(self._chk_outline, 1)
            self._diamond(top_ol, 'outline_enabled')
            bl.addLayout(top_ol)

            # Outline Sets list (separate independent outer outline passes per set!)
            sets_hdr_row = QtWidgets.QHBoxLayout()
            sets_hdr_row.setSpacing(6)
            self._ol_sets_hdr = QtWidgets.QLabel(_lbl('Outline Sets (1)', '아웃라인 세트 (1)'))
            self._ol_sets_hdr.setStyleSheet('color: #D0D7E2; font-weight: bold;')
            sets_hint = QtWidgets.QLabel(_lbl('Double-click · Rename', '더블클릭 · 이름 변경'))
            sets_hint.setStyleSheet('color: #7D8798; font-size: 11px;')
            sets_hdr_row.addWidget(self._ol_sets_hdr)
            sets_hdr_row.addStretch(1)
            sets_hdr_row.addWidget(sets_hint)
            bl.addLayout(sets_hdr_row)

            self._ol_set_list = QtWidgets.QListWidget()
            self._ol_set_list.setObjectName('rpOutlineSetList')
            self._ol_set_list.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
            self._ol_set_list.setEditTriggers(
                QtWidgets.QAbstractItemView.DoubleClicked | QtWidgets.QAbstractItemView.EditKeyPressed
            )
            self._ol_set_list.setMinimumHeight(68)
            self._ol_set_list.setMaximumHeight(110)
            self._ol_set_list.setToolTip(_lbl(
                'Each Outline Set renders an independent outer outline pass.\n'
                'Put separate objects in separate sets so their outlines do not merge.',
                '각 아웃라인 세트는 독립된 외곽선 패스로 렌더링됩니다.\n'
                '서로 다른 오브젝트를 별도 세트로 나누면 외곽선이 합쳐지지 않고 각각 그려집니다.',
            ))
            self._ol_set_list.setStyleSheet(
                'QListWidget { background: #191C22; border: 1px solid #353B46; border-radius: 4px; padding: 2px; }'
                'QListWidget::item { padding: 3px 6px; border-radius: 2px; }'
                'QListWidget::item:selected { background: #2D5A88; color: #FFFFFF; }'
            )
            self._ol_set_list.currentRowChanged.connect(self._on_outline_set_selected)
            self._ol_set_list.itemChanged.connect(self._on_outline_set_item_changed)
            bl.addWidget(self._ol_set_list)

            sbtn_row = QtWidgets.QHBoxLayout()
            sbtn_row.setSpacing(4)
            b_add_set = QtWidgets.QPushButton(_lbl('+ Add Set', '+ 세트 추가'))
            b_add_set.setObjectName('rpAccentBtn')
            b_add_set.setToolTip(_lbl('Create a new independent Outline Set', '새 독립 아웃라인 세트 추가'))
            b_add_set.clicked.connect(self._on_outline_set_add)
            b_dup_set = QtWidgets.QPushButton(_lbl('Duplicate', '복제'))
            b_dup_set.setToolTip(_lbl('Duplicate selected set style into a new empty set', '선택 세트의 선 스타일을 복사해 새 세트 만들기'))
            b_dup_set.clicked.connect(self._on_outline_set_duplicate)
            b_up_set = QtWidgets.QPushButton('↑')
            b_up_set.setFixedWidth(28)
            b_up_set.setToolTip(_lbl('Move set up (higher draw priority)', '위로 이동 (그리기 우선순위 높임)'))
            b_up_set.clicked.connect(lambda: self._on_outline_set_move(-1))
            b_dn_set = QtWidgets.QPushButton('↓')
            b_dn_set.setFixedWidth(28)
            b_dn_set.setToolTip(_lbl('Move set down', '아래로 이동'))
            b_dn_set.clicked.connect(lambda: self._on_outline_set_move(1))
            b_del_set = QtWidgets.QPushButton('−')
            b_del_set.setFixedWidth(28)
            b_del_set.setToolTip(_lbl('Delete selected Outline Set', '선택한 아웃라인 세트 삭제'))
            b_del_set.clicked.connect(self._on_outline_set_delete)
            for w in (b_add_set, b_dup_set, b_up_set, b_dn_set, b_del_set):
                sbtn_row.addWidget(w)
            bl.addLayout(sbtn_row)

            # Active-set inspector container
            self._ol_set_editor = QtWidgets.QWidget()
            el = QtWidgets.QVBoxLayout(self._ol_set_editor)
            el.setContentsMargins(0, 4, 0, 0)
            el.setSpacing(4)

            self._ol_active_set_lbl = QtWidgets.QLabel(_lbl('Set Settings: Outline Set 1', '세트 설정: Outline Set 1'))
            self._ol_active_set_lbl.setStyleSheet('color: #8FC0FF; font-weight: bold; padding-top: 2px;')
            el.addWidget(self._ol_active_set_lbl)

            # Scope selector + Target object / Brush Studio set list
            scope_row = QtWidgets.QHBoxLayout()
            scope_row.setSpacing(6)
            sc_lbl = QtWidgets.QLabel(_lbl('Target Scope', '적용 대상'))
            sc_lbl.setStyleSheet('color: #AEB5C2;')
            self._ol_scope_combo = QtWidgets.QComboBox()
            self._ol_scope_combo.addItem(_lbl('Selected Objects / Sets Only', '지정한 오브젝트 / 셋만'))
            self._ol_scope_combo.addItem(_lbl('All Visible Objects', '씬 전체 오브젝트'))
            self._ol_scope_combo.currentIndexChanged.connect(self._on_outline_scope_changed)
            scope_row.addWidget(sc_lbl)
            scope_row.addWidget(self._ol_scope_combo, 1)
            el.addLayout(scope_row)

            self._ol_target_box = QtWidgets.QWidget()
            tl = QtWidgets.QVBoxLayout(self._ol_target_box)
            tl.setContentsMargins(0, 2, 0, 4)
            tl.setSpacing(4)
            self._ol_target_list = QtWidgets.QListWidget()
            self._ol_target_list.setObjectName('rpOutlineTargetList')
            self._ol_target_list.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
            self._ol_target_list.setMinimumHeight(64)
            self._ol_target_list.setMaximumHeight(104)
            self._ol_target_list.setStyleSheet(
                'QListWidget { background: #191C22; border: 1px solid #353B46; border-radius: 4px; padding: 2px; }'
                'QListWidget::item { padding: 2px 6px; border-radius: 2px; }'
                'QListWidget::item:selected { background: #2D5A88; color: #FFFFFF; }'
            )
            self._ol_target_list.itemDoubleClicked.connect(lambda *_: self._on_outline_select_targets())
            tl.addWidget(self._ol_target_list)

            tbtn_row = QtWidgets.QHBoxLayout()
            tbtn_row.setSpacing(4)
            b_add = QtWidgets.QPushButton(_lbl('+ Add Selected', '+ 선택 추가'))
            b_add.setObjectName('rpAccentBtn')
            b_add.clicked.connect(self._on_outline_add_selected)
            b_bs = QtWidgets.QPushButton(_lbl('+ Brush Studio Set', '+ 브러쉬 셋 추가'))
            b_bs.clicked.connect(self._on_outline_add_bs_set)
            b_sel = QtWidgets.QPushButton(_lbl('Select', '씬에서 선택'))
            b_sel.clicked.connect(self._on_outline_select_targets)
            b_rem = QtWidgets.QPushButton('−')
            b_rem.setFixedWidth(28)
            b_rem.setToolTip(_lbl('Remove selected targets', '선택한 대상 제외'))
            b_rem.clicked.connect(self._on_outline_remove_targets)
            b_clr = QtWidgets.QPushButton(_lbl('Clear', '비우기'))
            b_clr.setMinimumWidth(58)
            b_clr.clicked.connect(self._on_outline_clear_targets)
            for w in (b_add, b_bs, b_sel, b_rem, b_clr):
                tbtn_row.addWidget(w)
            tl.addLayout(tbtn_row)
            el.addWidget(self._ol_target_box)

            # Style presets (Clean / Double / Sketch — exact match to Brush Studio 1.8)
            pr_row = QtWidgets.QHBoxLayout()
            pr_row.setSpacing(6)
            for tag, en, ko in (
                ('Clean', 'Clean', '단선'),
                ('Double', 'Double', '겹선'),
                ('Sketch', 'Sketch', '러프 스케치'),
            ):
                pb = QtWidgets.QPushButton(_lbl(en, ko))
                pb.clicked.connect(lambda _c=False, k=tag: self._on_outline_preset(k))
                pr_row.addWidget(pb, 1)
            el.addLayout(pr_row)

            # Exact BSOutline parameters (bound to active Outline Set)
            for key, en, ko, lo, hi, flo, fhi, dec, stp in (
                ('outline_offset', 'Offset (px)', '오프셋 (px)', 0.0, 24.0, 0.0, 32.0, 2, 0.1),
                ('outline_width', 'Width (px)', '선 굵기 (px)', 0.0, 10.0, 0.0, 12.0, 2, 0.1),
                ('outline_opacity', 'Opacity', '불투명도', 0.0, 1.0, 0.0, 1.0, 2, 0.02),
                ('outline_spacing', 'Spacing (px)', '선 간격 (px)', 0.0, 10.0, 0.0, 12.0, 2, 0.1),
                ('outline_wobble', 'Wobble (px)', '손 떨림 (px)', 0.0, 10.0, 0.0, 12.0, 2, 0.1),
                ('outline_breaks', 'Breaks', '선 끊김', 0.0, 1.0, 0.0, 1.0, 2, 0.02),
                ('outline_seed', 'Random Seed', '랜덤 시드', 0.0, 200.0, 0.0, 999.0, 0, 1.0),
            ):
                row = _FloatSliderRow(_lbl(en, ko), lo, hi, float(_current_settings[key]), flo, fhi, dec, stp)
                row.valueChanged.connect(
                    lambda v, com, k=key: self._on_outline_field_change(k, int(round(v)) if k == 'outline_seed' else float(v), com)
                )
                el.addWidget(row)
                self._sliders[key] = row

            ol_sw = _ColorSwatchRow(_lbl('Outline Color', '바깥선 색'), _current_settings['outline_color'])
            ol_sw.colorChanged.connect(lambda rgb, com: self._on_outline_field_change('outline_color', rgb, com))
            el.addWidget(ol_sw)
            self._colors['outline_color'] = ol_sw

            # Passes & Boil combos
            combo_row = QtWidgets.QHBoxLayout()
            combo_row.setSpacing(6)
            p_lbl = QtWidgets.QLabel(_lbl('Strokes', '그리는 횟수'))
            p_lbl.setStyleSheet('color: #AEB5C2;')
            self._ol_passes_combo = QtWidgets.QComboBox()
            for _, en, ko in OUTLINE_PASSES_LABELS:
                self._ol_passes_combo.addItem(_lbl(en, ko))
            self._ol_passes_combo.currentIndexChanged.connect(self._on_outline_passes_changed)
            b_lbl = QtWidgets.QLabel(_lbl('Boil', '다시 그리기'))
            b_lbl.setStyleSheet('color: #AEB5C2;')
            self._ol_boil_combo = QtWidgets.QComboBox()
            for _, en, ko in OUTLINE_BOIL_LABELS:
                self._ol_boil_combo.addItem(_lbl(en, ko))
            self._ol_boil_combo.currentIndexChanged.connect(self._on_outline_boil_changed)
            combo_row.addWidget(p_lbl)
            combo_row.addWidget(self._ol_passes_combo, 1)
            combo_row.addWidget(b_lbl)
            combo_row.addWidget(self._ol_boil_combo, 1)
            el.addLayout(combo_row)

            # Per-set Camera Distance Scaling (auto-shrinks offset/width/spacing/wobble when zoomed far out!)
            self._ol_dist_scale_chk = QtWidgets.QCheckBox(_lbl(
                'Scale With Camera Distance (Shrink When Far)',
                '카메라 거리 비례 축소 (멀어지면 선·오프셋 자동 축소)',
            ))
            self._ol_dist_scale_chk.setToolTip(_lbl(
                'Automatically scales outline offset, width, spacing, and wobble inversely with camera distance\n'
                'so distant objects keep clean proportions without outlines bloating or overlapping neighbors.',
                '카메라가 멀어질수록 외곽선 오프셋·굵기·간격·떨림을 거리에 반비례해 자동 축소합니다.\n'
                '원거리에서 외곽선이 두꺼워져 옆 오브젝트와 겹치는 현상을 방지합니다.',
            ))
            self._ol_dist_scale_chk.toggled.connect(self._on_outline_dist_scale_toggled)
            el.addWidget(self._ol_dist_scale_chk)

            self._ol_ref_dist_box = QtWidgets.QWidget()
            rdl = QtWidgets.QHBoxLayout(self._ol_ref_dist_box)
            rdl.setContentsMargins(16, 0, 0, 2)
            rdl.setSpacing(6)
            self._ol_ref_dist = _FloatSliderRow(
                _lbl('Ref Distance', '기준 거리'),
                1.0, 100.0, float(_current_settings['outline_ref_distance']),
                0.5, 10000.0, 2, 0.5,
            )
            self._ol_ref_dist.valueChanged.connect(
                lambda v, com: self._on_outline_field_change('outline_ref_distance', float(v), com)
            )
            self._sliders['outline_ref_distance'] = self._ol_ref_dist
            b_cur_dist = QtWidgets.QPushButton(_lbl('Set Current', '현재 거리'))
            b_cur_dist.setToolTip(_lbl(
                'Set Reference Distance to the current camera distance to this set\'s objects (1.0x scale here).',
                '현재 카메라에서 이 세트 오브젝트까지의 거리를 기준 거리(1.0배)로 자동 설정합니다.',
            ))
            b_cur_dist.clicked.connect(self._on_outline_set_current_distance)
            rdl.addWidget(self._ol_ref_dist, 1)
            rdl.addWidget(b_cur_dist)
            el.addWidget(self._ol_ref_dist_box)

            bl.addWidget(self._ol_set_editor)
            self._content_lay.addWidget(card)

        # --- Section 5: Bloom / Glow ---
        def _build_bloom_section(self):
            card = _CollapsibleCard(_lbl('5. Bloom / Glow (Unreal Multi-Mip HDR)', '5. 블룸 · 글로우 (Unreal 다단계 HDR)'))
            bl = card.body_layout

            self._chk_bloom = QtWidgets.QCheckBox(_lbl('Enable Bloom', '블룸 활성화'))
            self._chk_bloom.toggled.connect(lambda v: self._on_pp_change('bloom_enabled', bool(v), True))
            toggle = QtWidgets.QHBoxLayout()
            toggle.addWidget(self._chk_bloom, 1)
            self._diamond(toggle, 'bloom_enabled')
            bl.addLayout(toggle)

            for key, en, ko, lo, hi, flo, fhi, stp in (
                ('bloom_threshold', 'Threshold', '임계값 (Threshold)', 0.0, 4.0, 0.0, 20.0, 0.02),
                ('bloom_soft_knee', 'Soft Knee', '부드러운 경계 (Knee)', 0.0, 1.0, 0.0, 1.0, 0.01),
                ('bloom_intensity', 'Intensity', '강도 (Intensity)', 0.0, 2.5, 0.0, 8.0, 0.02),
                ('bloom_radius', 'Radius', '번짐 반경 (Radius)', 0.25, 2.5, 0.1, 3.5, 0.02),
            ):
                row = _FloatSliderRow(_lbl(en, ko), lo, hi, float(_current_settings[key]), flo, fhi, 2, stp)
                row.valueChanged.connect(lambda v, com, k=key: self._on_pp_change(k, float(v), com))
                bl.addWidget(row)
                self._sliders[key] = row

            sw = _ColorSwatchRow(_lbl('Bloom Tint', '블룸 색조 (Tint)'), _current_settings['bloom_tint'])
            sw.colorChanged.connect(lambda rgb, com: self._on_pp_change('bloom_tint', rgb, com))
            bl.addWidget(sw)
            self._colors['bloom_tint'] = sw

            self._content_lay.addWidget(card)

        # --- Section 6: Lens & Detail ---
        def _build_lens_section(self):
            card = _CollapsibleCard(
                _lbl('6. Lens & Detail (Vignette / CA / Sharpen / Grain)', '6. 렌즈 · 디테일 (비네팅 · 색수차 · 샤픈 · 그레인)'),
                collapsed=False,
            )
            bl = card.body_layout

            self._chk_vig = QtWidgets.QCheckBox(_lbl('Enable Vignette', '비네팅 활성화'))
            self._chk_vig.toggled.connect(lambda v: self._on_pp_change('vignette_enabled', bool(v), True))
            toggle = QtWidgets.QHBoxLayout()
            toggle.addWidget(self._chk_vig, 1)
            self._diamond(toggle, 'vignette_enabled')
            bl.addLayout(toggle)

            for key, en, ko, lo, hi, flo, fhi, stp in (
                ('vignette_intensity', 'Vignette Intensity', '비네팅 강도', 0.0, 1.0, 0.0, 1.0, 0.01),
                ('vignette_smoothness', 'Vignette Smooth', '비네팅 부드러움', 0.05, 1.0, 0.05, 1.0, 0.01),
                ('vignette_roundness', 'Vignette Roundness', '비네팅 둥글기', 0.2, 1.0, 0.1, 1.0, 0.01),
            ):
                row = _FloatSliderRow(_lbl(en, ko), lo, hi, float(_current_settings[key]), flo, fhi, 2, stp)
                row.valueChanged.connect(lambda v, com, k=key: self._on_pp_change(k, float(v), com))
                bl.addWidget(row)
                self._sliders[key] = row

            sw = _ColorSwatchRow(_lbl('Vignette Color', '비네팅 색상'), _current_settings['vignette_color'])
            sw.colorChanged.connect(lambda rgb, com: self._on_pp_change('vignette_color', rgb, com))
            bl.addWidget(sw)
            self._colors['vignette_color'] = sw

            sep = QtWidgets.QFrame()
            sep.setFrameShape(QtWidgets.QFrame.HLine)
            sep.setStyleSheet('color: #343841;')
            bl.addWidget(sep)

            for key, en, ko, lo, hi, flo, fhi, stp in (
                ('chromatic_aberration', 'Chromatic Aberration', '색수차 (CA)', 0.0, 1.0, 0.0, 2.0, 0.01),
                ('sharpen', 'CAS Sharpen', '선명도 (CAS Sharpen)', 0.0, 1.0, 0.0, 2.0, 0.01),
                ('grain_intensity', 'Film Grain', '필름 그레인 강도', 0.0, 0.5, 0.0, 1.0, 0.01),
                ('grain_size', 'Grain Size', '그레인 크기', 0.5, 3.0, 0.5, 4.0, 0.05),
            ):
                row = _FloatSliderRow(_lbl(en, ko), lo, hi, float(_current_settings[key]), flo, fhi, 2, stp)
                row.valueChanged.connect(lambda v, com, k=key: self._on_pp_change(k, float(v), com))
                bl.addWidget(row)
                self._sliders[key] = row

            self._content_lay.addWidget(card)

        # --- Sync & Callbacks ---
        def _update_badge(self):
            node = find_scene_node()
            if node:
                self._badge.setObjectName('rpBadgeSaved')
                self._badge.setText(_lbl(
                    f'● Saved in scene ({node}) — auto-loads on Scene Open',
                    f'● 현재 씬에 저장됨 ({node}) — 씬을 열 때 자동 불러오기',
                ))
            else:
                self._badge.setObjectName('rpBadgeUnsaved')
                self._badge.setText(_lbl(
                    '○ Not yet saved in scene (editing auto-saves to this shot)',
                    '○ 아직 씬에 저장되지 않음 (조절 시 현재 씬에 자동 저장)',
                ))
            self._badge.style().unpolish(self._badge)
            self._badge.style().polish(self._badge)

        def sync_camera_dof(self):
            prev_sync = self._syncing
            self._syncing = True
            try:
                info = read_camera_dof()
                if (not info['enabled'] and self._cam_shape and self._cam_shape == info['cam_shape']
                        and self._cur_dof_mode() == 'maya'):
                    info['mode'] = 'maya'
                    info['focus_distance'] = _maya_cmds().getAttr(self._cam_shape+'.focusDistance')
                self._cam_shape = info['cam_shape'] or None
                cam_name = info['short_name'] or _lbl('(No active camera)', '(활성 카메라 없음)')
                if info['is_ortho']:
                    cam_name += _lbl(' [Ortho]', ' [직교]')
                self._dof_cam_lbl.setText(_lbl(f'Cam: {cam_name}', f'카메라: {cam_name}'))
                self._chk_dof.setChecked(bool(info['enabled']))
                is_maya_mode = (info['mode'] == 'maya') or (not info['has_arnold'])
                self._dof_mode_combo.setCurrentIndex(1 if is_maya_mode else 0)
                self._dof_mode_combo.setEnabled(bool(info['has_arnold']))
                self._dof_aper.setVisible(not is_maya_mode)
                self._dof_fstop.setVisible(is_maya_mode)
                # Keep long shots editable without pinning the slider to its end.
                if info['focus_distance'] > self._dof_focus._max:
                    self._dof_focus._max = min(100000., info['focus_distance'] * 1.5)
                self._dof_focus.set_value(info['focus_distance'])
                self._dof_aper.set_value(info['aperture_size'])
                self._dof_fstop.set_value(info['f_stop'])
                self._dof_blades.set_value(info['blades'])
                self._dof_rot.set_value(info['rotation'])
                self._dof_curv.set_value(info['curvature'])
                self._dof_aspect.set_value(info['aspect_ratio'])
                paths = self._paths('dof_focus')
                linked = bool(paths and anim.focus_driver(paths[0]))
                self._follow.setText(_lbl('Release focus target', '초점 추적 해제') if linked else
                                     _lbl('Track selected target', '선택 대상 초점 추적'))
                self._dof_focus.setEnabled(not linked)
            finally:
                self._syncing = prev_sync

        def _make_outline_swatch_icon(self, rgb):
            pix = QtGui.QPixmap(10, 10)
            pix.fill(QtCore.Qt.transparent)
            p = QtGui.QPainter(pix)
            p.setRenderHint(QtGui.QPainter.Antialiasing, True)
            r = int(max(0.0, min(1.0, float(rgb[0]))) * 255)
            g = int(max(0.0, min(1.0, float(rgb[1]))) * 255)
            b = int(max(0.0, min(1.0, float(rgb[2]))) * 255)
            p.setBrush(QtGui.QColor(r, g, b))
            p.setPen(QtGui.QPen(QtGui.QColor(150, 160, 178), 1))
            p.drawRoundedRect(1, 1, 8, 8, 2, 2)
            p.end()
            return QtGui.QIcon(pix)

        def _sync_outline_widgets(self, c):
            ol_sets = c.get('outline_sets') or []
            active_idx = int(c.get('outline_active_set', 0) or 0)
            if ol_sets:
                active_idx = max(0, min(active_idx, len(ol_sets) - 1))
            else:
                active_idx = -1
            self._ol_sets_hdr.setText(_lbl(f'Outline Sets ({len(ol_sets)})', f'아웃라인 세트 ({len(ol_sets)})'))
            self._ol_set_list.clear()
            for i, oset in enumerate(ol_sets):
                it = QtWidgets.QListWidgetItem(oset['name'])
                it.setFlags(
                    QtCore.Qt.ItemIsEnabled
                    | QtCore.Qt.ItemIsSelectable
                    | QtCore.Qt.ItemIsUserCheckable
                    | QtCore.Qt.ItemIsEditable
                )
                it.setCheckState(QtCore.Qt.Checked if oset['enabled'] else QtCore.Qt.Unchecked)
                it.setIcon(self._make_outline_swatch_icon(oset['color']))
                if oset['scope']:
                    tip = _lbl('All Visible Objects', '씬 전체 오브젝트')
                else:
                    tlist = oset.get('targets') or []
                    if tlist:
                        shorts = [t.rsplit('|', 1)[-1] for t in tlist[:5]]
                        more = f' (+{len(tlist) - 5})' if len(tlist) > 5 else ''
                        tip = _lbl(f'{len(tlist)} target(s): ', f'대상 {len(tlist)}개: ') + ', '.join(shorts) + more
                    else:
                        tip = _lbl('No targets assigned yet', '지정된 오브젝트 없음')
                it.setToolTip(tip)
                self._ol_set_list.addItem(it)
            if 0 <= active_idx < self._ol_set_list.count():
                self._ol_set_list.setCurrentRow(active_idx)

            has_active = 0 <= active_idx < len(ol_sets)
            self._ol_set_editor.setEnabled(has_active)
            if has_active:
                act = ol_sets[active_idx]
                self._ol_active_set_lbl.setText(_lbl(
                    f"Set Settings: {act['name']}",
                    f"세트 설정: {act['name']}",
                ))
                self._ol_scope_combo.setCurrentIndex(1 if act['scope'] else 0)
                self._ol_target_box.setVisible(not bool(act['scope']))
                p_idx = next((i for i, (val, _, _) in enumerate(OUTLINE_PASSES_LABELS) if val == act['passes']), 1)
                self._ol_passes_combo.setCurrentIndex(p_idx)
                b_idx = next((i for i, (val, _, _) in enumerate(OUTLINE_BOIL_LABELS) if val == act['boil']), 0)
                self._ol_boil_combo.setCurrentIndex(b_idx)
                dist_on = bool(act.get('distance_scale', False))
                self._ol_dist_scale_chk.setChecked(dist_on)
                self._ol_ref_dist_box.setVisible(dist_on)
                ref_d = float(act.get('ref_distance', 10.0))
                if ref_d > self._ol_ref_dist._max:
                    self._ol_ref_dist._max = min(10000.0, ref_d * 1.5)
                self._ol_target_list.clear()
                for tpath in act.get('targets', ()):
                    short = tpath.rsplit('|', 1)[-1]
                    it = QtWidgets.QListWidgetItem(short)
                    it.setData(QtCore.Qt.UserRole, tpath)
                    it.setToolTip(tpath)
                    self._ol_target_list.addItem(it)
            else:
                self._ol_active_set_lbl.setText(_lbl('No Outline Set (click + Add Set)', '아웃라인 세트 없음 (+ 세트 추가를 누르세요)'))
                self._ol_target_list.clear()

        def sync_from_state(self, light=False):
            self._syncing = True
            try:
                c = _current_settings
                self._chk_enabled.setChecked(bool(c['enabled']))
                try:
                    from . import toon_viewport
                    self._chk_lines_before_fx.setChecked(bool(toon_viewport.lines_before_effects()))
                except Exception:
                    self._chk_lines_before_fx.setChecked(True)
                self._chk_color.setChecked(bool(c['color_enabled']))
                self._chk_bloom.setChecked(bool(c['bloom_enabled']))
                self._chk_vig.setChecked(bool(c['vignette_enabled']))
                self._chk_depth_fog.setChecked(bool(c['fog_enabled']))
                self._chk_outline.setChecked(bool(c['outline_enabled']))
                self._sync_outline_widgets(c)
                tm_idx = next((i for i, (m, _, _) in enumerate(TONE_MAP_MODES) if m == c['tone_map_mode']), 0)
                self._tm_combo.setCurrentIndex(tm_idx)
                for key, pill in self._pills.items():
                    pill.set_value(c[key])
                self._w_lift.set_rgb(c['lift'])
                self._w_gamma.set_rgb(c['gamma'])
                self._w_gain.set_rgb(c['gain'])
                for key, row in self._sliders.items():
                    row.set_value(c[key])
                for key, sw in self._colors.items():
                    sw.set_rgb(c[key])
                self._update_badge()
            finally:
                self._syncing = False
            self.sync_camera_dof()
            self._paint_keys()
            if light:
                return
            self.sync_arnold_atmosphere()
            self.sync_selected_volume()

        def sync_selected_volume(self):
            prev_sync = self._syncing
            self._syncing = True
            try:
                mesh_t, mesh_s, shd = find_selected_volume_box()
                self._sel_vol_mesh = mesh_t
                self._sel_vol_shape = mesh_s
                self._sel_vol_shader = shd
                has_vol = bool(shd)
                self._stdvol_panel.setVisible(has_vol)
                self._stdvol_hint.setVisible(not has_vol)
                if not has_vol:
                    return
                short_m = mesh_t.split('|')[-1] if mesh_t else shd
                self._stdvol_lbl.setText(_lbl(
                    f'Selected Volume: {short_m} ({shd})',
                    f'선택 볼륨: {short_m} ({shd})',
                ))
                self._stdvol_lbl.setToolTip(f'{short_m} -> {shd}')
                info = read_standard_volume(shd, mesh_s)
                self._sv_density.set_value(info['density'])
                self._sv_density.setEnabled(not info['density_connected'])
                self._sv_scatter.set_value(info['scatter'])
                self._sv_aniso.set_value(info['anisotropy'])
                self._sv_color.set_rgb(info['scatter_color'])
                self._sv_trans.set_rgb(info['transparent'])
                self._sv_step.setVisible(bool(info['has_step_size']))
                if info['has_step_size']:
                    self._sv_step.set_value(info['step_size'])
                self._sv_emit_chk.setChecked(bool(info['emission_enabled']))
                self._sv_emit_w.set_value(info['emission'])
                self._sv_emit_col.set_rgb(info['emission_color'])
                self._sv_emit_w.setVisible(bool(info['emission_enabled']))
                self._sv_emit_col.setVisible(bool(info['emission_enabled']))
            finally:
                self._syncing = prev_sync

        def _write_stdvol_param(self, **kwargs):
            if self._syncing or not self._sel_vol_shader:
                return
            write_standard_volume(self._sel_vol_shader, self._sel_vol_shape, **kwargs)

        def _on_stdvol_emit_toggled(self, checked):
            if self._syncing:
                return
            self._sv_emit_w.setVisible(bool(checked))
            self._sv_emit_col.setVisible(bool(checked))
            self._write_stdvol_param(emission_enabled=bool(checked))

        def _on_select_stdvol_shader(self):
            try:
                cmds = _maya_cmds()
                if self._sel_vol_shader and cmds.objExists(self._sel_vol_shader):
                    cmds.select(self._sel_vol_shader, replace=True)
            except Exception:
                pass

        def sync_arnold_atmosphere(self):
            prev_sync = self._syncing
            self._syncing = True
            try:
                info = read_arnold_atmosphere()
                self._atmo_node = info['node'] or None
                self._atmo_type = info['node_type'] or ''
                self._chk_vol_preview.setChecked(bool(info['preview_enabled']))
                if self._atmo_node:
                    tag = 'Vol' if self._atmo_type == 'aiAtmosphereVolume' else self._atmo_type
                    self._atmo_lbl.setText(f'Arnold: {self._atmo_node}')
                    self._atmo_lbl.setToolTip(f'{self._atmo_node} ({tag})')
                    self._atmo_lbl.setStyleSheet('color: #7EE09B; font-weight: bold;')
                else:
                    self._atmo_lbl.setText(_lbl('Arnold Atmosphere: Not linked', 'Arnold 볼륨 포그: 연결 안 됨'))
                    self._atmo_lbl.setStyleSheet('color: #AEB5C2; font-weight: bold;')
                has_node = bool(self._atmo_node)
                self._btn_atmo_sel.setEnabled(has_node)
                self._btn_atmo_unlink.setEnabled(has_node)
                self._vol_box.setVisible(self._atmo_type == 'aiAtmosphereVolume')
                self._aifog_box.setVisible(self._atmo_type == 'aiFog')
                if self._atmo_type == 'aiAtmosphereVolume':
                    self._vol_density.set_value(info['density'])
                    self._vol_ecc.set_value(info['eccentricity'])
                    self._vol_atten.set_value(info['attenuation'])
                    self._vol_cam.set_value(info['affect_camera'])
                    self._vol_samples.set_value(info['samples'])
                    self._vol_color.set_rgb(info['rgb_density'])
                elif self._atmo_type == 'aiFog':
                    gn = info.get('ground_normal', [0.0, 1.0, 0.0])
                    is_z_axis = (abs(float(gn[2])) > abs(float(gn[1])))
                    self._aifog_axis_combo.setCurrentIndex(1 if is_z_axis else 0)
                    self._aifog_dist.set_value(info['distance'])
                    self._aifog_height.set_value(info['height'])
                    self._aifog_ground.set_value(info['ground_y'])
                    self._aifog_color.set_rgb(info['color'])
            finally:
                self._syncing = prev_sync

        def _on_aifog_axis_changed(self, idx):
            if self._syncing:
                return
            gn = [0.0, 0.0, 1.0] if idx == 1 else [0.0, 1.0, 0.0]
            self._write_atmo_param(ground_normal=gn)

        def _on_vol_preview_toggled(self, checked):
            if self._syncing:
                return
            try:
                from . import toon_viewport
                toon_viewport.set_rtx_vol_fog(mode=0 if checked else 2)
                _refresh_viewport()
            except Exception:
                pass

        def _on_create_atmo(self, node_type):
            try:
                create_arnold_atmosphere(node_type)
                self.sync_arnold_atmosphere()
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, _lbl('Arnold Atmosphere', 'Arnold 볼륨 포그'), str(exc))

        def _on_create_vol_box(self):
            try:
                create_arnold_volume_box()
                self.sync_selected_volume()
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, _lbl('Arnold Volume Box', '볼륨 안개 박스'), str(exc))

        def _on_unlink_atmo(self):
            disconnect_arnold_atmosphere()
            self.sync_arnold_atmosphere()

        def _on_select_atmo(self):
            try:
                cmds = _maya_cmds()
                if self._atmo_node and cmds.objExists(self._atmo_node):
                    cmds.select(self._atmo_node, replace=True)
            except Exception:
                pass

        def _write_atmo_param(self, **kwargs):
            if self._syncing:
                return
            if not self._atmo_node:
                self.sync_arnold_atmosphere()
            if not self._atmo_node:
                return
            write_arnold_atmosphere(self._atmo_node, **kwargs)

        def _on_lines_before_fx_toggled(self, checked):
            if self._syncing:
                return
            try:
                from . import toon_viewport
                toon_viewport.set_lines_before_effects(bool(checked))
                _refresh_viewport()
            except Exception:
                pass

        def _on_pp_change(self, key, val, save_now):
            if self._syncing:
                return
            cfg = get_settings()
            cfg[key] = val
            changed_keys = {key}
            if key != 'enabled' and not key.startswith('outline_') and not cfg['enabled']:
                cfg['enabled'] = True
                changed_keys.add('enabled')
                self._syncing = True
                self._chk_enabled.setChecked(True)
                self._syncing = False
            apply_settings(cfg, persist_to_scene=save_now, do_refresh_ui=False, keys=changed_keys)
            if save_now:
                self._update_badge()

        def _ensure_active_outline_set(self, cfg):
            sets = list(cfg.get('outline_sets') or [])
            if not sets:
                sets = [default_outline_set('Outline Set 1')]
                cfg['outline_sets'] = sets
                cfg['outline_active_set'] = 0
                return sets, 0
            idx = max(0, min(int(cfg.get('outline_active_set', 0) or 0), len(sets) - 1))
            cfg['outline_sets'] = sets
            cfg['outline_active_set'] = idx
            return sets, idx

        def _on_outline_field_change(self, flat_key, val, save_now):
            if self._syncing:
                return
            cfg = get_settings()
            sets, idx = self._ensure_active_outline_set(cfg)
            set_key = flat_key[len('outline_'):] if flat_key.startswith('outline_') else flat_key
            sets[idx][set_key] = list(val) if isinstance(val, list) else val
            cfg[flat_key] = list(val) if isinstance(val, list) else val
            apply_settings(cfg, persist_to_scene=save_now, do_refresh_ui=False, keys={flat_key})
            if set_key == 'color' and 0 <= idx < self._ol_set_list.count():
                self._syncing = True
                try:
                    self._ol_set_list.item(idx).setIcon(self._make_outline_swatch_icon(val))
                finally:
                    self._syncing = False
            if save_now:
                self._update_badge()

        def _on_outline_set_selected(self, row):
            if self._syncing or row < 0:
                return
            cfg = get_settings()
            sets = cfg.get('outline_sets') or []
            if not (0 <= row < len(sets)):
                return
            if cfg.get('outline_active_set') == row:
                return
            cfg['outline_active_set'] = row
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_set_item_changed(self, item):
            if self._syncing or item is None:
                return
            row = self._ol_set_list.row(item)
            cfg = get_settings()
            sets = cfg.get('outline_sets') or []
            if not (0 <= row < len(sets)):
                return
            new_enabled = (item.checkState() == QtCore.Qt.Checked)
            new_name = str(item.text() or '').strip() or sets[row]['name']
            if sets[row]['enabled'] == new_enabled and sets[row]['name'] == new_name:
                return
            sets[row]['enabled'] = new_enabled
            sets[row]['name'] = new_name
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_set_add(self):
            cfg = get_settings()
            sets = list(cfg.get('outline_sets') or [])
            new_set = default_outline_set(next_outline_set_name(sets))
            sets.append(new_set)
            cfg['outline_sets'] = sets
            cfg['outline_active_set'] = len(sets) - 1
            cfg['outline_enabled'] = True
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_set_duplicate(self):
            cfg = get_settings()
            sets = list(cfg.get('outline_sets') or [])
            if not sets:
                self._on_outline_set_add()
                return
            idx = max(0, min(int(cfg.get('outline_active_set', 0) or 0), len(sets) - 1))
            src = sets[idx]
            dup = normalize_outline_set(src, next_outline_set_name(sets))
            dup['name'] = next_outline_set_name(sets)
            dup['targets'] = []  # fresh target list so artist can pick the second object cleanly
            dup['enabled'] = True
            sets.insert(idx + 1, dup)
            cfg['outline_sets'] = sets
            cfg['outline_active_set'] = idx + 1
            cfg['outline_enabled'] = True
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_set_move(self, delta):
            cfg = get_settings()
            sets = list(cfg.get('outline_sets') or [])
            if len(sets) < 2:
                return
            idx = max(0, min(int(cfg.get('outline_active_set', 0) or 0), len(sets) - 1))
            nxt = idx + int(delta)
            if not (0 <= nxt < len(sets)):
                return
            sets[idx], sets[nxt] = sets[nxt], sets[idx]
            cfg['outline_sets'] = sets
            cfg['outline_active_set'] = nxt
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_set_delete(self):
            cfg = get_settings()
            sets = list(cfg.get('outline_sets') or [])
            if not sets:
                return
            idx = max(0, min(int(cfg.get('outline_active_set', 0) or 0), len(sets) - 1))
            sets.pop(idx)
            cfg['outline_sets'] = sets
            cfg['outline_active_set'] = max(0, min(idx, len(sets) - 1)) if sets else 0
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_scope_changed(self, idx):
            if self._syncing:
                return
            self._ol_target_box.setVisible(idx == 0)
            self._on_outline_field_change('outline_scope', 1 if idx == 1 else 0, True)

        def _on_outline_passes_changed(self, idx):
            if self._syncing:
                return
            val = OUTLINE_PASSES_LABELS[idx][0] if 0 <= idx < len(OUTLINE_PASSES_LABELS) else 2
            self._on_outline_field_change('outline_passes', val, True)

        def _on_outline_boil_changed(self, idx):
            if self._syncing:
                return
            val = OUTLINE_BOIL_LABELS[idx][0] if 0 <= idx < len(OUTLINE_BOIL_LABELS) else 0
            self._on_outline_field_change('outline_boil', val, True)

        def _on_outline_dist_scale_toggled(self, checked):
            if self._syncing:
                return
            cfg = get_settings()
            sets, idx = self._ensure_active_outline_set(cfg)
            sets[idx]['distance_scale'] = bool(checked)
            # On first enable (when ref_distance is still default 10.0), auto-snap to live camera distance
            # so enabling Distance Scale causes zero sudden visual jump!
            if checked and abs(float(sets[idx].get('ref_distance', 10.0)) - 10.0) < 1e-4:
                d = compute_outline_set_camera_distance(sets[idx].get('targets'))
                if d is not None:
                    sets[idx]['ref_distance'] = d
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_set_current_distance(self):
            cfg = get_settings()
            sets, idx = self._ensure_active_outline_set(cfg)
            d = compute_outline_set_camera_distance(sets[idx].get('targets'))
            if d is None:
                return
            sets[idx]['ref_distance'] = d
            sets[idx]['distance_scale'] = True
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_preset(self, tag):
            preset = OUTLINE_STYLE_PRESETS.get(tag)
            if not preset:
                return
            cfg = get_settings()
            sets, idx = self._ensure_active_outline_set(cfg)
            for flat_k, val in preset.items():
                set_k = flat_k[len('outline_'):]
                sets[idx][set_k] = list(val) if isinstance(val, list) else val
            sets[idx]['enabled'] = True
            cfg['outline_enabled'] = True
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_add_selected(self):
            try:
                cmds = _maya_cmds()
                sel = cmds.ls(selection=True, long=True) or []
                if not sel:
                    QtWidgets.QMessageBox.information(
                        self,
                        _lbl('Brush Outer Outline', '바깥 외곽선'),
                        _lbl('Select one or more meshes or groups in Maya first.',
                             '먼저 Maya에서 바깥 외곽선을 적용할 메시 또는 그룹을 선택하세요.'),
                    )
                    return
                # Store transform parents of selected meshes (or selected transforms/sets) cleanly
                added = []
                for s in sel:
                    nt = cmds.nodeType(s)
                    if nt == 'mesh':
                        par = (cmds.listRelatives(s, parent=True, fullPath=True) or [s])[0]
                        added.append(par)
                    elif nt in ('transform', 'objectSet'):
                        added.append(s)
                if not added:
                    return
                self._add_outline_target_entries(added)
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, _lbl('Brush Outer Outline', '바깥 외곽선'), str(exc))

        def _on_outline_add_bs_set(self):
            try:
                from . import brush_studio
                m = brush_studio._load_panel().m
                all_sets = m.sets()
                if not all_sets:
                    QtWidgets.QMessageBox.information(
                        self,
                        _lbl('Brush Studio Set', '브러쉬 셋 추가'),
                        _lbl('No Brush Studio sets found in this scene.',
                             '현재 씬에 Brush Studio 셋이 없습니다.'),
                    )
                    return
                menu = QtWidgets.QMenu(self)
                for s in all_sets:
                    st = m.studio_of(s)
                    prefix = (m.studio_title(st) + ' / ') if st is not None else ''
                    act = menu.addAction(prefix + m.title(s))
                    act.triggered.connect(lambda _c=False, sn=s: self._add_outline_target_entries([sn]))
                menu.exec_(QtGui.QCursor.pos())
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, _lbl('Brush Studio Set', '브러쉬 셋 추가'), str(exc))

        def _add_outline_target_entries(self, entries):
            cfg = get_settings()
            sets, idx = self._ensure_active_outline_set(cfg)
            cur = list(sets[idx].get('targets', ()))
            for e in entries:
                if e and e not in cur:
                    cur.append(e)
            sets[idx]['targets'] = cur
            sets[idx]['scope'] = 0
            sets[idx]['enabled'] = True
            cfg['outline_enabled'] = True
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_select_targets(self):
            try:
                cmds = _maya_cmds()
                picked = [it.data(QtCore.Qt.UserRole) for it in self._ol_target_list.selectedItems()]
                if not picked:
                    picked = [self._ol_target_list.item(i).data(QtCore.Qt.UserRole) for i in range(self._ol_target_list.count())]
                valid = [p for p in picked if p and cmds.objExists(p)]
                if valid:
                    cmds.select(valid, replace=True)
            except Exception:
                pass

        def _on_outline_remove_targets(self):
            picked = {it.data(QtCore.Qt.UserRole) for it in self._ol_target_list.selectedItems()}
            if not picked:
                return
            cfg = get_settings()
            sets = cfg.get('outline_sets') or []
            if not sets:
                return
            idx = max(0, min(int(cfg.get('outline_active_set', 0) or 0), len(sets) - 1))
            sets[idx]['targets'] = [x for x in sets[idx].get('targets', ()) if x not in picked]
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_outline_clear_targets(self):
            cfg = get_settings()
            sets = cfg.get('outline_sets') or []
            if not sets:
                return
            idx = max(0, min(int(cfg.get('outline_active_set', 0) or 0), len(sets) - 1))
            if not sets[idx].get('targets'):
                return
            sets[idx]['targets'] = []
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def scroll_to_outline(self):
            if hasattr(self, '_outline_card') and self._outline_card is not None:
                if getattr(self._outline_card, '_collapsed', False):
                    self._outline_card._toggle()
                if hasattr(self, '_scroll') and self._scroll is not None:
                    self._scroll.ensureWidgetVisible(self._outline_card, 0, 24)

        def _on_tm_changed(self, idx):
            if self._syncing:
                return
            mode = TONE_MAP_MODES[idx][0] if 0 <= idx < len(TONE_MAP_MODES) else 0
            self._on_pp_change('tone_map_mode', mode, True)

        def _on_reset_grading(self):
            cfg = get_settings()
            for k in ('tone_map_mode', 'exposure', 'contrast', 'saturation', 'temperature', 'tint', 'lift', 'gamma', 'gain'):
                v = DEFAULT_SETTINGS[k]
                cfg[k] = list(v) if isinstance(v, list) else v
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_apply_preset(self):
            idx = self._preset_combo.currentIndex()
            if 0 <= idx < len(PRESETS):
                cur = get_settings()
                nxt = get_preset(PRESETS[idx][0])
                # Preserve the user's configured Brush Outline sets when switching color/bloom presets
                nxt['outline_enabled'] = cur['outline_enabled']
                nxt['outline_sets'] = cur['outline_sets']
                nxt['outline_active_set'] = cur['outline_active_set']
                apply_settings(nxt, persist_to_scene=True, do_refresh_ui=True)

        def _on_reset_pp(self):
            cfg = normalize_settings(DEFAULT_SETTINGS)
            cfg['enabled'] = bool(_current_settings['enabled'])
            apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)

        def _on_import(self):
            path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self,
                _lbl('Load Post-Processing (.json or .ma scene)', '포스트 프로세싱 불러오기 (.json 또는 .ma 씬)'),
                '',
                'Post-Processing / Maya ASCII (*.json *.ma);;JSON Preset (*.json);;Maya ASCII Scene (*.ma)',
            )
            if not path:
                return
            try:
                cfg = import_file(path)
                apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, _lbl('Load Failed', '불러오기 실패'), str(exc))

        def _on_export(self):
            path, _ = QtWidgets.QFileDialog.getSaveFileName(
                self,
                _lbl('Save Post-Processing Preset (.json)', '포스트 프로세싱 프리셋 저장 (.json)'),
                'post_process_preset.json',
                'JSON Preset (*.json)',
            )
            if not path:
                return
            if not path.lower().endswith('.json'):
                path += '.json'
            try:
                export_json(path, _current_settings)
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, _lbl('Save Failed', '저장 실패'), str(exc))

        # --- Camera DOF Handlers ---
        def _cur_dof_mode(self):
            return 'maya' if self._dof_mode_combo.currentIndex() == 1 else 'arnold'

        def _write_dof_param(self, **kwargs):
            if self._syncing:
                return
            if not self._cam_shape:
                self.sync_camera_dof()
            if not self._cam_shape:
                return
            # Ensure global preview DOF toggle is ON when user adjusts DOF here
            try:
                from . import toon_viewport
                if not toon_viewport.dof_enabled():
                    toon_viewport.set_dof_enabled(True)
            except Exception:
                pass
            write_camera_dof(self._cam_shape, self._cur_dof_mode(), **kwargs)

        def _on_dof_toggled(self, checked):
            if self._syncing:
                return
            self._write_dof_param(enabled=bool(checked))
            self.sync_camera_dof()

        def _on_dof_mode_changed(self, _idx):
            if self._syncing:
                return
            mode = self._cur_dof_mode()
            self._dof_aper.setVisible(mode == 'arnold')
            self._dof_fstop.setVisible(mode == 'maya')
            if self._chk_dof.isChecked():
                self._write_dof_param(enabled=True)
            self.sync_camera_dof()
            self._paint_keys()

        def _on_focus_selected(self):
            fd = focus_camera_on_selection(self._cam_shape)
            if fd is None:
                QtWidgets.QMessageBox.information(
                    self,
                    _lbl('Focus on Selected', '선택 오브젝트 초점'),
                    _lbl('Select an object or component in the viewport first.',
                         '먼저 뷰포트에서 초점을 맞출 오브젝트나 컴포넌트를 선택하세요.'),
                )
                return
            self.sync_camera_dof()

        def _on_select_camera(self):
            try:
                cmds = _maya_cmds()
                if self._cam_shape and cmds.objExists(self._cam_shape):
                    cmds.select(self._cam_shape, replace=True)
            except Exception:
                pass

    return _PostProcessWidget(parent=parent)


def _attach_to_workspace_control(ctrl_name=WORKSPACE_CONTROL):
    """Idempotently attach the Post-Processing widget into Maya's native dockable workspaceControl."""
    global _qt_window_ref
    QtCore, _, QtWidgets, _ = _import_qt()
    host = _workspace_control_widget(ctrl_name)
    if host is None:
        return None

    # Reuse live widget if already attached to this workspaceControl
    if _is_qt_valid(_qt_window_ref) and _qt_window_ref.parent() is host:
        _qt_window_ref._install_selection_job()
        _qt_window_ref.sync_from_state()
        return _qt_window_ref

    layout = host.layout()
    if layout is None:
        layout = QtWidgets.QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)

    # Clear any stale child widgets inside the workspaceControl
    while layout.count():
        item = layout.takeAt(0)
        child = item.widget()
        if child is not None:
            try:
                if hasattr(child, '_remove_selection_job'):
                    child._remove_selection_job()
                child.setParent(None)
                child.deleteLater()
            except Exception:
                pass

    widget = _build_post_process_widget(parent=host)
    layout.addWidget(widget)
    _qt_window_ref = widget

    def _on_destroyed(_obj=None, w=widget):
        global _qt_window_ref
        try:
            w._remove_selection_job()
        except Exception:
            pass
        if _qt_window_ref is w:
            _qt_window_ref = None

    widget.destroyed.connect(_on_destroyed)
    return widget


def _restore_workspace_control():
    """Maya workspaceControl uiScript callback: restore docked panel across Maya restarts."""
    try:
        sync_from_scene(refresh_window=False)
        _attach_to_workspace_control(WORKSPACE_CONTROL)
    except Exception:
        pass


_repaint_timer_fast = None
_repaint_timer_slow = None


def _schedule_viewport_repaint():
    """Force Maya's active viewport to repaint after a docked panel collapses, expands, or closes."""
    global _repaint_timer_fast, _repaint_timer_slow
    try:
        QtCore, _, _, _ = _import_qt()

        def _do_refresh():
            try:
                cmds = _maya_cmds()
                try:
                    if cmds.waitCursor(q=True, state=True):
                        return
                except Exception:
                    pass
                cmds.refresh(currentView=True, force=True)
            except Exception:
                pass

        if _repaint_timer_fast is None:
            _repaint_timer_fast = QtCore.QTimer()
            _repaint_timer_fast.setSingleShot(True)
            _repaint_timer_fast.timeout.connect(_do_refresh)
        if _repaint_timer_slow is None:
            _repaint_timer_slow = QtCore.QTimer()
            _repaint_timer_slow.setSingleShot(True)
            _repaint_timer_slow.timeout.connect(_do_refresh)
        _repaint_timer_fast.start(35)
        _repaint_timer_slow.start(170)
    except Exception:
        pass


def _on_workspace_control_visibility_changed():
    """Maya workspaceControl visibleChangeCommand: repaint exposed viewport area after collapse/expand."""
    _schedule_viewport_repaint()


def _on_workspace_control_closed():
    """Maya workspaceControl closeCommand callback: release selection listener while hidden."""
    if _is_qt_valid(_qt_window_ref):
        try:
            _qt_window_ref._remove_selection_job()
        except Exception:
            pass
    _schedule_viewport_repaint()


def show():
    """Open (or raise) the dockable ReaPencil Post-Processing & Camera DOF Studio workspace panel."""
    global _qt_window_ref
    QtCore, _, _, _ = _import_qt()
    sync_from_scene(refresh_window=False)

    # Primary path: native Maya dockable workspaceControl (drags & docks anywhere like Attribute Editor / Outliner)
    try:
        cmds = _maya_cmds()
        title = _lbl('ReaPencil Post-Processing', 'ReaPencil 포스트 프로세싱')
        ui_script = 'import reatoon.post_process as _rpp; _rpp._restore_workspace_control()'
        close_cmd = 'import reatoon.post_process as _rpp; _rpp._on_workspace_control_closed()'
        vis_cmd = 'import reatoon.post_process as _rpp; _rpp._on_workspace_control_visibility_changed()'
        if cmds.workspaceControl(WORKSPACE_CONTROL, query=True, exists=True):
            prev_parent = None
            try:
                prev_parent = cmds.setParent(query=True)
            except Exception:
                prev_parent = None
            try:
                widget = _attach_to_workspace_control(WORKSPACE_CONTROL)
                cmds.workspaceControl(
                    WORKSPACE_CONTROL,
                    edit=True,
                    label=title,
                    minimumWidth=260,
                    widthProperty='preferred',
                    heightProperty='free',
                    uiScript=ui_script,
                    closeCommand=close_cmd,
                    visibleChangeCommand=vis_cmd,
                    visible=True,
                    restore=True,
                )
            finally:
                if prev_parent:
                    try:
                        cmds.setParent(prev_parent)
                    except Exception:
                        pass
            if widget is not None:
                widget._install_selection_job()
                widget.sync_from_state()
                return widget
        else:
            prev_parent = None
            try:
                prev_parent = cmds.setParent(query=True)
            except Exception:
                prev_parent = None
            try:
                cmds.workspaceControl(
                    WORKSPACE_CONTROL,
                    label=title,
                    retain=True,
                    floating=True,
                    initialWidth=508,
                    initialHeight=840,
                    minimumWidth=260,
                    widthProperty='preferred',
                    heightProperty='free',
                    uiScript=ui_script,
                    closeCommand=close_cmd,
                    visibleChangeCommand=vis_cmd,
                )
                widget = _attach_to_workspace_control(WORKSPACE_CONTROL)
            finally:
                if prev_parent:
                    try:
                        cmds.setParent(prev_parent)
                    except Exception:
                        pass
            if widget is not None:
                return widget
    except Exception:
        pass

    # Fallback: standalone top-level window if workspaceControl is unavailable
    if _is_qt_valid(_qt_window_ref):
        try:
            _qt_window_ref.close()
            _qt_window_ref.deleteLater()
        except Exception:
            pass
        _qt_window_ref = None

    widget = _build_post_process_widget(parent=_maya_main_window())
    widget.setWindowFlags(widget.windowFlags() | QtCore.Qt.Window)
    widget.resize(508, 840)
    _qt_window_ref = widget
    widget.show()
    widget.raise_()
    widget.activateWindow()
    return widget


def refresh_language():
    """Rebuild an open Post-Processing panel in place when the ReaPencil UI language changes."""
    global _qt_window_ref
    try:
        cmds = _maya_cmds()
        title = _lbl('ReaPencil Post-Processing', 'ReaPencil 포스트 프로세싱')
        if cmds.workspaceControl(WORKSPACE_CONTROL, query=True, exists=True):
            cmds.workspaceControl(WORKSPACE_CONTROL, edit=True, label=title)
            if _is_qt_valid(_qt_window_ref):
                old = _qt_window_ref
                _qt_window_ref = None
                try:
                    old._remove_selection_job()
                except Exception:
                    pass
                _attach_to_workspace_control(WORKSPACE_CONTROL)
                return
    except Exception:
        pass
    if _is_qt_valid(_qt_window_ref) and _qt_window_ref.isVisible():
        show()


def open_outline_section(add_targets=None, enable=False, set_name=None):
    """Open Post-Processing focused on the Brush Outer Outline card, optionally adding targets to a set."""
    if add_targets or enable or set_name:
        cfg = get_settings()
        sets = list(cfg.get('outline_sets') or [])
        idx = max(0, min(int(cfg.get('outline_active_set', 0) or 0), len(sets) - 1)) if sets else -1
        clean_name = str(set_name or '').strip()
        if clean_name:
            found = next((i for i, s in enumerate(sets) if s['name'].lower() == clean_name.lower()), -1)
            if found >= 0:
                idx = found
            elif len(sets) == 1 and not sets[0].get('targets'):
                sets[0]['name'] = clean_name
                idx = 0
            else:
                base = sets[idx] if 0 <= idx < len(sets) else default_outline_set(clean_name)
                new_set = normalize_outline_set(base, clean_name)
                new_set['name'] = clean_name
                new_set['targets'] = []
                new_set['enabled'] = True
                sets.append(new_set)
                idx = len(sets) - 1
        elif idx < 0:
            sets = [default_outline_set('Outline Set 1')]
            idx = 0
        if add_targets and 0 <= idx < len(sets):
            cur = list(sets[idx].get('targets', ()))
            for entry in add_targets:
                if entry and entry not in cur:
                    cur.append(entry)
            sets[idx]['targets'] = cur
            sets[idx]['scope'] = 0
            sets[idx]['enabled'] = True
        cfg['outline_sets'] = sets
        cfg['outline_active_set'] = max(0, idx)
        if enable:
            cfg['outline_enabled'] = True
        apply_settings(cfg, persist_to_scene=True, do_refresh_ui=True)
    widget = show()
    try:
        QtCore, _, _, _ = _import_qt()
        if _is_qt_valid(widget) and hasattr(widget, 'scroll_to_outline'):
            QtCore.QTimer.singleShot(40, widget.scroll_to_outline)
    except Exception:
        pass
    return widget
