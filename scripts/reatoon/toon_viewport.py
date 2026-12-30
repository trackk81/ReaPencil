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
import re
import time
from pathlib import Path

import numpy as np
from maya import cmds, utils
from maya.api import OpenMaya as om
from maya.api import OpenMayaRender as omr

from .texture_budget import estimate_texture, weighted_map, work_budget_bytes
from .texture_cache import PixelCache
from .preview_members import Index as _PreviewIndex, consume_invalidated_set, invalidate_queued_sets

_preview_members = _PreviewIndex()
_members_waiting_for_panel = False

OPTION = 'reaPencilPreviewAiToon'
SHADOW_OPTION = 'reaPencilPreviewAiToonShadows'
SHADOW_RES_OPTION = 'reaPencilPreviewAiToonShadowRes'
NAME = 'reaPencilPreview'
RAMP_WIDTH = 512
DEFAULT_TEX_RES = 512
UDIM_TEX_ID_BASE = 2048
MAX_UDIM_SETS = 512

_library = None
_plugin = None
_dirty = True
_pending_helper = False
_callbacks = []
_node_callbacks = set()
_watchers_stale = True
_tex_cache = {}       # signature -> (tex_id, revision)
_udim_cache = {}      # signature -> virtual_tex_id (>= 2048)
_MIB = 1024 * 1024
_file_raw_cache = PixelCache(128 * _MIB)   # (path, cs, mtime, acescg) -> (H, W, 4) float32
_subgraph_cache = PixelCache(192 * _MIB, array_index=1)   # signature -> (const_rgb, rgba_2d_or_None)
_sky_ibl_cache = {}    # signature -> (sh_27_float32, env_atlas_rgba_float32)
_sg_spec_cache = {}    # (sg, include_maya_std, uv1_key) -> spec dict or None
_sync_eval_cache = PixelCache(128 * _MIB, array_index=1)  # ephemeral per-sync (node, plug, udim_tile) -> (const_rgb, rgba_2d, sig)
_in_sync_eval = False
_sync_preblend_nodes = set()  # source names only, for replay after pixel eviction
_collecting_layers = set()
_COLOR_EVAL_MAX_DEPTH = 32
_color_eval_path = {}  # active graph outputs -> safe to memoize for this sync
_sync_dep_cache = {}   # ephemeral per-sync node_name -> MFnDependencyNode for fast OpenMaya API 2.0 reads
_sync_stat_cache = {}  # ephemeral per-sync path_str -> mtime or None (avoids repeat Z:\ network os.stat!)
_sync_udim_cache = {}  # ephemeral per-sync node_name -> dict[(tu, tv), path_str]
_active_udim_tile = None  # None or (tu, tv) while evaluating a subgraph for a specific UDIM tile
_sync_acescg = None    # ephemeral per-sync cached result of _is_acescg_workspace()
_active_sgs = set()    # shadingEngine names currently assigned to at least one mesh in the scene
_geom_dirty = True     # True when mesh topology/membership/layers changed; False on pure shader-param edits
_sg_order = []         # stable bucket slot ordering (prevents new SGs from shifting existing bucket IDs!)
_sg_to_bucket_idx = {} # sg_name -> stable C++ bucket index
_last_sg_uv1_nodes = {}
_last_include_maya_std = False
_mesh_uv1_cache = {}   # (fp_name, uv_names_tuple) -> tuple of uv1 linked texture node names
_animated_sg_inputs = {}
_sg_upstream = {}  # Last complete shader traversal, separate from mesh displacement watchers.
_node_to_sgs = {}      # upstream node name -> set of dependent SG names
_sg_xform_drivers = {} # sg -> set of DAG transform names whose worldMatrix/TRS/visibility drive this SG
_xform_to_sgs = {}     # DAG transform name -> set of dependent SG names (lights, place3dTexture parents, aim targets)
_light_tex_nodes = set()  # upstream file/aiImage/color nodes feeding aiSkyDomeLight / light gobos
_sky_dirty = False        # True when SkyDome HDRI / light texture changed (ultra-fast sky-only sync!)
_dirty_sgs = set()     # SGs whose upstream attributes changed since last sync
_dirty_sgs_full = set()      # SGs requiring full texture/graph re-eval (not scalar-only)
_dirty_sgs_has_file = set()  # SGs whose upstream file node changed (requires _predecode_scene_textures)
_dirty_sgs_has_conn = set()  # SGs whose connections changed (requires _register_sg_upstream)
_all_sgs_dirty = True  # True on initial sync / scene reset / global structural edits

_SCALAR_PBR_ATTRS = frozenset((
    'base', 'baseColor', 'baseColorR', 'baseColorG', 'baseColorB',
    'diffuseRoughness', 'metalness',
    'specular', 'specularColor', 'specularColorR', 'specularColorG', 'specularColorB',
    'specularRoughness', 'specularIOR', 'specularAnisotropy', 'specularRotation',
    'transmission', 'transmissionColor', 'transmissionColorR', 'transmissionColorG', 'transmissionColorB',
    'transmissionDepth', 'transmissionScatter', 'transmissionScatterR', 'transmissionScatterG', 'transmissionScatterB',
    'transmissionScatterAnisotropy', 'transmissionExtraRoughness', 'thinWalled',
    'thinFilmThickness', 'thinFilmIOR', 'transmissionDispersion',
    'subsurface', 'subsurfaceColor', 'subsurfaceColorR', 'subsurfaceColorG', 'subsurfaceColorB',
    'subsurfaceRadius', 'subsurfaceRadiusR', 'subsurfaceRadiusG', 'subsurfaceRadiusB',
    'subsurfaceScale', 'subsurfaceAnisotropy', 'subsurfaceType',
    'coat', 'coatColor', 'coatColorR', 'coatColorG', 'coatColorB', 'coatRoughness', 'coatIOR',
    'sheen', 'sheenColor', 'sheenColorR', 'sheenColorG', 'sheenColorB', 'sheenRoughness',
    'emission', 'emissionColor', 'emissionColorR', 'emissionColorG', 'emissionColorB',
    'density', 'scatter', 'scatterColor', 'scatterColorR', 'scatterColorG', 'scatterColorB',
    'scatterAnisotropy', 'transparent', 'transparentR', 'transparentG', 'transparentB',
    'transparentDepth', 'emissionMode',
))
_watched_node_handles = {}  # hashCode -> [(weak Maya handle, callback IDs)]
_OSL_GI_FALLBACK_CACHE = {}  # (code_hash, param_vals) -> (base_color, rough, metal)
_IGNORED_OBJECTSET_ATTRS = frozenset((
    'dagSetMembers', 'dnSetMembers', 'groupNodes', 'partition', 'memberWireframeColor',
    'annotation', 'usedBy', 'edgesOnlySet', 'editPointsOnlySet', 'facetsOnlySet',
    'renderableOnlySet', 'verticesOnlySet', 'isHistoricallyInteresting', 'caching', 'nodeState',
))
_XFORM_DRIVER_ATTRS = frozenset((
    'translate', 'translateX', 'translateY', 'translateZ',
    'rotate', 'rotateX', 'rotateY', 'rotateZ', 'rotateOrder',
    'scale', 'scaleX', 'scaleY', 'scaleZ', 'shear', 'shearXY', 'shearXZ', 'shearYZ',
    'rotatePivot', 'rotatePivotTranslate', 'scalePivot', 'scalePivotTranslate',
    'rotateAxis', 'transMinusRotatePivot',
    'matrix', 'worldMatrix', 'inverseMatrix', 'worldInverseMatrix',
    'parentMatrix', 'parentInverseMatrix', 'xformMatrix', 'offsetParentMatrix',
    'visibility',
))
_UPSTREAM_IGNORED_DEST_ATTRS = frozenset((
    'message', 'members', 'dagSetMembers', 'dnSetMembers', 'groupNodes',
    'partition', 'hyperLayout', 'materialInfo', 'instObjGroups', 'compInstObjGroups',
    'renderLayerInfo', 'drawOverride', 'binMembership', 'swatch', 'hardwareShader',
    'usedBy', 'annotation', 'memberWireframeColor', 'lightList', 'lights',
))
_IGNORED_TRANSFORM_ATTRS = frozenset((
    'translate', 'translateX', 'translateY', 'translateZ',
    'rotate', 'rotateX', 'rotateY', 'rotateZ', 'rotateOrder',
    'scale', 'scaleX', 'scaleY', 'scaleZ', 'shear', 'shearXY', 'shearXZ', 'shearYZ',
    'rotatePivot', 'rotatePivotTranslate', 'scalePivot', 'scalePivotTranslate',
    'rotateAxis', 'transMinusRotatePivot', 'minTransLimit', 'maxTransLimit',
    'minRotLimit', 'maxRotLimit', 'minScaleLimit', 'maxScaleLimit',
    'matrix', 'worldMatrix', 'inverseMatrix', 'worldInverseMatrix',
    'parentMatrix', 'parentInverseMatrix', 'xformMatrix', 'offsetParentMatrix',
    'boundingBoxMin', 'boundingBoxMax', 'boundingBoxSize', 'center',
    'visibility', 'intermediateObject', 'template', 'ghosting', 'lodVisibility',
    'overrideEnabled', 'overrideDisplayType', 'overrideLevelOfDetail', 'overrideShading',
    'overrideTexturing', 'overridePlayback', 'overrideVisibility', 'overrideColor',
    'overrideRGBColors', 'overrideColorRGB', 'drawOverride', 'instObjGroups',
    'compInstObjGroups', 'caching', 'nodeState', 'isHistoricallyInteresting', 'message',
))
_osl_scene_has_bindings = False
_next_tex_id = 0
_next_udim_id = 0
_tex_revision = 1
_last_summary = {}

_IGNORED_ATTRS = frozenset((
    'caching', 'frozen', 'nodeState', 'isHistoricallyInteresting', 'binMembership',
    'message', 'outColor', 'outColorR', 'outColorG', 'outColorB', 'outAlpha',
    'outTransparency', 'outTransparencyR', 'outTransparencyG', 'outTransparencyB',
    'outValue', 'hardwareShader', 'swatch', 'hyperLayout', 'materialInfo',
    'raySampler', 'pointCamera', 'pointCameraX', 'pointCameraY', 'pointCameraZ',
    'normalCamera', 'normalCameraX', 'normalCameraY', 'normalCameraZ',
    'triangleNormalCamera', 'refPointCamera', 'rayDirection', 'rayOrigin',
    'rayDepth', 'lightData', 'lightDataArray', 'tangentUCamera', 'tangentVCamera',
    'objectId', 'pixelCenter', 'matrixEyeToWorld', 'matrixWorldToEye',
    'uvCoord', 'uvFilterSize',
))
_IGNORED_CONN_ATTRS = frozenset((
    'caching', 'frozen', 'nodeState', 'isHistoricallyInteresting', 'binMembership',
    'message', 'hardwareShader', 'swatch', 'hyperLayout', 'materialInfo',
))
_MESH_DISP_ATTRS = frozenset((
    'aiDispAutobump', 'aiDispHeight', 'aiDispZeroValue', 'aiSubdivType', 'aiSubdivIterations',
))

# Arnold names differ across shader generations. Resolve the real plug names
# before looking up connections, including file, tiled and live GPU inputs.
_ARNOLD_FIELDS = {
    'aiOpenPBRSurface': dict(base='baseWeight', metalness='baseMetalness',
        diffuseRoughness='baseDiffuseRoughness', specular='specularWeight',
        specularAnisotropy='specularRoughnessAnisotropy', transmission='transmissionWeight',
        subsurface='subsurfaceWeight', subsurfaceRadius='subsurfaceRadiusScale',
        subsurfaceScale='subsurfaceRadius', subsurfaceAnisotropy='subsurfaceScatterAnisotropy',
        coat='coatWeight', sheen='fuzzWeight', sheenColor='fuzzColor', sheenRoughness='fuzzRoughness',
        emission='emissionLuminance', opacity='geometryOpacity', thinWalled='geometryThinWalled'),
    'aiStandard': dict(base='Kd', baseColor='KdColor', specular='Ks', specularColor='KsColor',
        specularIOR='IOR', transmission='Kt', transmissionColor='KtColor',
        transmissionExtraRoughness='refractionRoughness', subsurface='Ksss',
        subsurfaceColor='KsssColor', subsurfaceRadius='sssRadius', normalCamera='normal'),
    'aiLambert': dict(base='Kd', baseColor='KdColor', normalCamera='normal'),
    'aiCarPaint': dict(diffuseRoughness='baseRoughness'),
    'aiStandardHair': dict(specularRoughness='roughness', specularIOR='ior', specularColor='specularTint'),
    'aiHair': dict(baseColor='rootcolor', specular='spec', specularColor='specColor'),
    'aiSkin': dict(baseColor='shallowScatterColor', specular='specularWeight',
        specularIOR='specularIor', subsurface='sssWeight', subsurfaceColor='midScatterColor',
        subsurfaceScale='globalSssRadiusMultiplier', sheen='sheenWeight',
        opacity='opacityColor', normalCamera='normal'),
    'aiUtility': dict(baseColor='color', specularRoughness='roughness', normalCamera='normal'),
}
_ARNOLD_EXTRA = tuple(_ARNOLD_FIELDS) + ('aiShadowMatte', 'aiWireframe', 'aiTwoSided',
    'aiPassthrough', 'aiRaySwitch', 'aiSwitch', 'aiAxfShader', 'aiMaterialXShader')


_TOON_NODE_TYPES = _ARNOLD_EXTRA + (
    'aiToon', 'aiStandardSurface', 'aiStandardVolume', 'aiLayerRgba', 'aiLayerShader', 'aiLayerFloat', 'aiMatte',
    'aiMixShader', 'aiFlat', 'aiRampRgb', 'aiRampFloat',
    'aiOslShader', 'aiBrushUnifiedShadow', 'aiWriteFloat', 'aiWriteColor', 'aiWriteInt', 'aiWriteVector', 'aiWriteRgba',
    'aiSkyDomeLight', 'aiAreaLight', 'aiMeshLight', 'aiPhotometricLight', 'spotLight', 'areaLight', 'aiGobo',
    'lambert', 'blinn', 'phong', 'phongE', 'standardSurface', 'surfaceShader',
    'aiStandIn', 'gpuCache', 'mayaUsdProxyShape', 'instancer', 'MASH_Waiter', 'MASH_Repro',
    'aiColorCorrect', 'aiRange', 'aiComposite', 'aiMixRgba', 'aiAdd', 'aiSubtract', 'aiMultiply', 'aiClamp',
    'aiDivide', 'aiPow', 'aiNegate', 'aiComplement', 'aiAbs', 'aiMin', 'aiMax', 'aiShuffle',
    'aiRgbToFloat', 'aiFloatToRgba', 'aiDot', 'aiCompare', 'aiUserDataColor', 'aiUserDataFloat',
    'aiAmbientOcclusion', 'aiCurvature', 'aiTriplanar', 'aiNoise', 'aiCellNoise', 'aiFacingRatio',
    'aiNormalMap', 'aiBump2d', 'aiBump3d', 'bump2d', 'displacementShader', 'aiDisplacementShader', 'aiVectorMap',
    'luminance', 'fractal', 'noise', 'cloth', 'simplexNoise',
    'blendColors', 'multiplyDivide', 'plusMinusAverage', 'gammaCorrect', 'condition', 'rgbToHsv', 'hsvToRgb',
    'colorCorrect', 'colorComposite', 'colorMath', 'colorCondition', 'colorConstant',
    'floatMath', 'floatComposite', 'floatCondition', 'checker', 'grid', 'bulge',
    'solidFractal', 'volumeNoise', 'marble', 'wood', 'stucco', 'granite', 'leather', 'rock',
    'brownian', 'crater', 'cloud', 'mountain', 'water',
    'layeredTexture', 'remapHsv', 'remapColor', 'remapValue', 'setRange', 'clamp', 'reverse', 'ramp', 'file', 'aiImage',
    'place2dTexture', 'projection', 'place3dTexture', 'samplerInfo', 'shadingEngine',
    'aiImagerColorCurves', 'aiImagerExposure', 'aiImagerColorCorrect',
)
_IMAGER_NODE_TYPES = frozenset(('aiImagerColorCurves', 'aiImagerExposure', 'aiImagerColorCorrect'))


RTX_OPTION = 'reaPencilPreviewRtxEnabled'
RTX_DENOISE_OPTION = 'reaPencilPreviewRtxDenoise'
RTX_DENOISE_MODE_OPTION = 'reaPencilPreviewRtxDenoiseMode'  # 0=Off, 1=GPU A-Trous, 2=Hybrid (GPU + AI OIDN)
RTX_UPSCALER_OPTION = 'reaPencilPreviewRtxUpscaler'
RTX_FSR_QUALITY_OPTION = 'reaPencilPreviewRtxFsrQuality'
RTX_XESS_QUALITY_OPTION = 'reaPencilPreviewRtxXessQuality'
RTX_FSR_FG_OPTION = 'reaPencilPreviewRtxFsrFrameGeneration'
RTX_DLSS_MODE_OPTION = 'reaPencilPreviewRtxDlssMode'        # 0=Off, 1=DLAA(100%), 2=Quality(67%), 3=Balanced(58%), 4=Performance(50%), 5=UltraPerf(33%)
RTX_DLSS_FG_MODE_OPTION = 'reaPencilPreviewRtxDlssFgMode'   # 0=Off, 1=Auto(Match Display Hz), 2=2x, 3=3x, 4=4x, 5=5x, 6=6x (Playback only)
PLAYBACK_MODE_OPTION = 'reaPencilPlaybackMode'
PLAYBACK_OVERLAP_OPTION = 'reaPencilPlaybackOverlap'
WAVE_OPTION = 'reaPencilWavePlayback'
RTX_ORBIT_BOOST_OPTION = 'reaPencilPreviewRtxOrbitBoost'    # 0=Off, 1=Fast Orbit (Auto DLSS Ultra Perf + Fast Rays), 2=Hybrid 120fps (+ Async 3D Reprojection)
RTX_LIGHTS_OFF_MODE_OPTION = 'reaPencilPreviewLightsOffMode'  # 0=Full VP2 Speed (switch to VP2 + free VRAM), 1=Instant Resume (switch to VP2 + keep VRAM)
LINES_BEFORE_EFFECTS_OPTION = 'reaPencilPreviewLinesBeforeEffects'  # True = composite ReaPencil outlines before Fog/DOF/Post-Process/DLSS FG (default)
RTX_DYNAMIC_RES_OPTION = 'reaPencilPreviewRtxDynamicRes'    # True = 50% res during camera drag / live deformation
RTX_SMOOTH_MESH_OPTION = 'reaPencilPreviewRtxSmoothMesh'    # True = reflect Maya viewport Smooth Mesh Preview (3 key / displaySmoothMesh) in RTX
RTX_SEL_HIGHLIGHT_OPTION = 'reaPencilPreviewRtxSelHighlight'  # True = high-contrast halo + neon selection wireframe in RTX viewport
DOF_ENABLED_OPTION = 'reaPencilPreviewDofEnabled'             # True = auto-sync Maya / Arnold camera Depth of Field (DOF)
RTX_SAMPLES_OPTION = 'reaPencilPreviewRtxSamples'
RTX_VOL_FOG_MODE_OPTION = 'reaPencilPreviewRtxVolFogMode'         # 0=Auto(Arnold), 1=On(Override), 2=Off
RTX_VOL_FOG_DENSITY_OPTION = 'reaPencilPreviewRtxVolFogDensity'
RTX_VOL_FOG_ANISO_OPTION = 'reaPencilPreviewRtxVolFogAniso'
RTX_VOL_FOG_ATTEN_OPTION = 'reaPencilPreviewRtxVolFogAtten'
RTX_VOL_FOG_COLOR_OPTION = 'reaPencilPreviewRtxVolFogColor'
RTX_VOL_FOG_MAXDIST_OPTION = 'reaPencilPreviewRtxVolFogMaxDist'
RTX_VOL_FOG_SAMPLES_OPTION = 'reaPencilPreviewRtxVolFogSamples'
_rtx_refine_pending = False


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


def rtx_enabled():
    return bool(cmds.optionVar(q=RTX_OPTION)) if cmds.optionVar(exists=RTX_OPTION) else True


def rtx_denoise_mode():
    """Return RTX denoise mode: 0=Off, 1=GPU A-Trous, 2=Hybrid (GPU + Intel OIDN AI), 3=NVIDIA DLSS Ray Reconstruction."""
    if cmds.optionVar(exists=RTX_DENOISE_MODE_OPTION):
        v = int(cmds.optionVar(q=RTX_DENOISE_MODE_OPTION))
        if v in (0, 1, 2, 3):
            return v
    if cmds.optionVar(exists=RTX_DENOISE_OPTION) and not bool(cmds.optionVar(q=RTX_DENOISE_OPTION)):
        return 0
    return 3


def rtx_denoise_enabled():
    return rtx_denoise_mode() != 0


def rtx_oidn_status():
    """Return OIDN status code: 3=CUDA GPU, 2/4=GPU, 1=CPU, -1=DLL found (pending init), 0=unavailable."""
    if _library is not None and hasattr(_library, 'rp_toon_rtx_oidn_status'):
        return int(_library.rp_toon_rtx_oidn_status())
    return 0


def rtx_oidn_info():
    if _library is not None and hasattr(_library, 'rp_toon_rtx_oidn_info'):
        raw = _library.rp_toon_rtx_oidn_info()
        if raw:
            return raw.decode('utf-8', errors='replace')
    return ''


def rtx_upscaler():
    value = int(cmds.optionVar(q=RTX_UPSCALER_OPTION)) if cmds.optionVar(exists=RTX_UPSCALER_OPTION) else 0
    return value if value in (0, 1, 2) else 0


def set_rtx_upscaler(provider):
    provider = int(provider)
    if provider not in (0, 1, 2):
        raise ValueError('Unknown RTX upscaler')
    cmds.optionVar(intValue=(RTX_UPSCALER_OPTION, provider))
    _apply_rtx_options()
    _stop_rtx_fg_timer()


def upscale_quality():
    provider = rtx_upscaler()
    if provider == 0:
        return rtx_dlss_mode()
    key = RTX_FSR_QUALITY_OPTION if provider == 1 else RTX_XESS_QUALITY_OPTION
    quality = int(cmds.optionVar(q=key)) if cmds.optionVar(exists=key) else 2
    return quality if quality in range(6) else 2


def set_upscale_quality(quality):
    provider = rtx_upscaler()
    if provider == 0:
        return set_rtx_dlss_mode(quality)
    key = RTX_FSR_QUALITY_OPTION if provider == 1 else RTX_XESS_QUALITY_OPTION
    cmds.optionVar(intValue=(key, max(0, min(5, int(quality)))))
    _apply_rtx_options()


def playback_fg_mode():
    """Frame Generation has been removed from Maya Viewport Preview (handled post-process in Live Viewer)."""
    return 0


def set_playback_fg_mode(_mode=0):
    cmds.optionVar(intValue=(RTX_DLSS_FG_MODE_OPTION, 0))
    cmds.optionVar(intValue=(RTX_FSR_FG_OPTION, 0))
    _stop_rtx_fg_timer()
    if _library is not None and hasattr(_library, 'rp_toon_set_rtx_dlss_fg_mode'):
        _library.rp_toon_set_rtx_dlss_fg_mode(0)
    return 0


def upscaler_status():
    if _library is not None and hasattr(_library, 'rp_toon_rtx_upscaler_status'):
        return int(_library.rp_toon_rtx_upscaler_status())
    return 0


def upscaler_info():
    if _library is not None and hasattr(_library, 'rp_toon_rtx_upscaler_info'):
        return (_library.rp_toon_rtx_upscaler_info() or b'').decode('utf-8', errors='replace')
    return ''


def rtx_dlss_mode():
    """Return DLSS 4.5+ mode: 0=Off, 1=DLAA(100%), 2=Quality(67%), 3=Balanced(58%), 4=Performance(50%), 5=UltraPerf(33%)."""
    if cmds.optionVar(exists=RTX_DLSS_MODE_OPTION):
        v = int(cmds.optionVar(q=RTX_DLSS_MODE_OPTION))
        if 0 <= v <= 5:
            return v
    return 4


def set_rtx_dlss_mode(mode):
    m = int(mode)
    if m < 0 or m > 5:
        m = 4
    cmds.optionVar(intValue=(RTX_DLSS_MODE_OPTION, m))
    if rtx_upscaler() != 0:
        return
    if _library is not None and hasattr(_library, 'rp_toon_set_rtx_dlss_mode'):
        _library.rp_toon_set_rtx_dlss_mode(m)
    else:
        _apply_rtx_options()


def rtx_dlss_status():
    """Return DLSS status code: 1=active & supported, -1=DLL found (pending init), 0=unavailable."""
    if _library is not None and hasattr(_library, 'rp_toon_rtx_dlss_status'):
        return int(_library.rp_toon_rtx_dlss_status())
    return 0


def rtx_dlss_info():
    if _library is not None and hasattr(_library, 'rp_toon_rtx_dlss_info'):
        raw = _library.rp_toon_rtx_dlss_info()
        if raw:
            return raw.decode('utf-8', errors='replace')
    return ''


def rtx_dlss_rr_status():
    """Return DLSS Ray Reconstruction status: 1=active & supported, -1=DLL found (pending init), 0=unavailable."""
    if _library is not None and hasattr(_library, 'rp_toon_rtx_dlss_rr_status'):
        return int(_library.rp_toon_rtx_dlss_rr_status())
    return 0


def rtx_gpu_name():
    """Return detected DXR / primary GPU adapter name."""
    if _library is not None and hasattr(_library, 'rp_toon_rtx_gpu_name'):
        raw = _library.rp_toon_rtx_gpu_name()
        if raw:
            return raw.decode('utf-8', errors='replace')
    return ''


def rtx_gpu_series():
    """Return detected NVIDIA RTX series number (0, 20, 30, 40, 50, ...)."""
    if _library is not None and hasattr(_library, 'rp_toon_rtx_gpu_series'):
        return int(_library.rp_toon_rtx_gpu_series())
    from . import dlss_fg
    return int(dlss_fg.classify_rtx_gpu(rtx_gpu_name())['rtx_series'])


def rtx_dlss_fg_status():
    """Return DLSS Frame Generation status: 1=ready, -1=DLL+RTX40/50 detected (pre-init), -2=RTX40/50 missing DLL, 0=unavailable."""
    if _library is not None and hasattr(_library, 'rp_toon_rtx_dlss_fg_status'):
        return int(_library.rp_toon_rtx_dlss_fg_status())
    return 0


def rtx_dlss_fg_max_mult():
    """Return max DLSS Frame Generation multiplier supported on this GPU/driver (1=unavail, 2=RTX40, 4/6=RTX50)."""
    if _library is not None and hasattr(_library, 'rp_toon_rtx_dlss_fg_max_mult'):
        return max(1, int(_library.rp_toon_rtx_dlss_fg_max_mult()))
    from . import dlss_fg
    return int(dlss_fg.classify_rtx_gpu(rtx_gpu_name())['max_mult'])


def rtx_dlss_fg_active_mult():
    """Return live DLSS Frame Generation multiplier currently running during playback (1 when inactive, 2..6 when active)."""
    if _library is not None and hasattr(_library, 'rp_toon_rtx_dlss_fg_active_mult'):
        return max(1, int(_library.rp_toon_rtx_dlss_fg_active_mult()))
    return 1


def rtx_dlss_fg_info():
    if _library is not None and hasattr(_library, 'rp_toon_rtx_dlss_fg_info'):
        raw = _library.rp_toon_rtx_dlss_fg_info()
        if raw:
            return raw.decode('utf-8', errors='replace')
    return ''


def rtx_dlss_fg_mode():
    """Frame Generation has been removed from Maya Viewport Preview; always returns 0."""
    return 0


def set_rtx_dlss_fg_mode(_mode=0):
    cmds.optionVar(intValue=(RTX_DLSS_FG_MODE_OPTION, 0))
    _stop_rtx_fg_timer()
    if _library is not None and hasattr(_library, 'rp_toon_set_rtx_dlss_fg_mode'):
        _library.rp_toon_set_rtx_dlss_fg_mode(0)
    return 0


def rtx_target_samples():
    if cmds.optionVar(exists=RTX_SAMPLES_OPTION):
        v = int(cmds.optionVar(q=RTX_SAMPLES_OPTION))
        if v in (64, 128, 256, 512):
            return v
    return 256


def rtx_dynamic_res_enabled():
    return bool(cmds.optionVar(q=RTX_DYNAMIC_RES_OPTION)) if cmds.optionVar(exists=RTX_DYNAMIC_RES_OPTION) else True


def set_rtx_dynamic_res_enabled(value):
    cmds.optionVar(intValue=(RTX_DYNAMIC_RES_OPTION, int(bool(value))))
    if _library is not None and hasattr(_library, 'rp_toon_set_rtx_dynamic_res'):
        _library.rp_toon_set_rtx_dynamic_res(int(bool(value)))


def rtx_smooth_mesh_enabled():
    return bool(cmds.optionVar(q=RTX_SMOOTH_MESH_OPTION)) if cmds.optionVar(exists=RTX_SMOOTH_MESH_OPTION) else True


def set_rtx_smooth_mesh_enabled(value):
    flag = bool(value)
    cmds.optionVar(intValue=(RTX_SMOOTH_MESH_OPTION, int(flag)))
    if _library is not None and hasattr(_library, 'rp_toon_set_rtx_smooth_mesh'):
        _library.rp_toon_set_rtx_smooth_mesh(int(flag))
    else:
        _apply_rtx_options()


def playback_overlap():
    return (not cmds.optionVar(exists=PLAYBACK_OVERLAP_OPTION)
            or bool(cmds.optionVar(q=PLAYBACK_OVERLAP_OPTION)))


def set_playback_overlap(enabled):
    cmds.optionVar(intValue=(PLAYBACK_OVERLAP_OPTION, int(bool(enabled))))
    if hasattr(_library, 'rp_toon_set_playback_overlap'):
        _library.rp_toon_set_playback_overlap(int(bool(enabled)))


def playback_mode():
    if cmds.optionVar(exists=PLAYBACK_MODE_OPTION):
        return max(0, min(2, int(cmds.optionVar(q=PLAYBACK_MODE_OPTION))))
    return 0


def wave_playback():
    if not cmds.optionVar(exists=WAVE_OPTION):
        return 0
    mode = int(cmds.optionVar(q=WAVE_OPTION))
    return mode if 0 <= mode <= 4 else 0


def set_wave_playback(mode):
    mode = int(mode)
    cmds.optionVar(intValue=(WAVE_OPTION, mode if 0 <= mode <= 4 else 0))
    if hasattr(_library, 'rp_toon_wave_mode'):
        _library.rp_toon_wave_mode(wave_playback())


def _apply_playback_mode():
    if hasattr(_library, 'rp_toon_wave_mode'):
        _library.rp_toon_wave_mode(wave_playback())
    mode = playback_mode()
    if hasattr(_library, 'rp_toon_set_playback_overlap'):
        _library.rp_toon_set_playback_overlap(int(playback_overlap()))
    if hasattr(_library, 'rp_toon_set_playback_mode'):
        _library.rp_toon_set_playback_mode(mode)
    elif hasattr(_library, 'rp_toon_set_playback_performance'):
        _library.rp_toon_set_playback_performance(int(mode == 2))


def set_playback_mode(mode):
    cmds.optionVar(intValue=(PLAYBACK_MODE_OPTION, max(0, min(2, int(mode)))))
    _apply_playback_mode()


def playback_performance():
    return playback_mode() == 2


def set_playback_performance(enabled):
    set_playback_mode(2 if enabled else 0)


def playback_cache_info():
    if hasattr(_library, 'rp_toon_playback_cache_info'):
        return (_library.rp_toon_playback_cache_info() or b'').decode('utf8', 'replace')
    return ''


def rtx_orbit_boost_mode():
    """Return Camera Orbit Boost mode: 0=Off, 1=Fast Orbit (default), 2=Hybrid 120fps."""
    if cmds.optionVar(exists=RTX_ORBIT_BOOST_OPTION):
        v = int(cmds.optionVar(q=RTX_ORBIT_BOOST_OPTION))
        if v in (0, 1, 2):
            return v
    return 1


def set_rtx_orbit_boost_mode(mode):
    m = int(mode)
    if m not in (0, 1, 2):
        m = 1
    cmds.optionVar(intValue=(RTX_ORBIT_BOOST_OPTION, m))
    if _library is not None and hasattr(_library, 'rp_toon_set_rtx_orbit_boost'):
        _library.rp_toon_set_rtx_orbit_boost(m)
    else:
        _apply_rtx_options()


def rtx_selection_highlight_enabled():
    return bool(cmds.optionVar(q=RTX_SEL_HIGHLIGHT_OPTION)) if cmds.optionVar(exists=RTX_SEL_HIGHLIGHT_OPTION) else True


def set_rtx_selection_highlight_enabled(value):
    cmds.optionVar(intValue=(RTX_SEL_HIGHLIGHT_OPTION, int(bool(value))))
    if _library is not None and hasattr(_library, 'rp_toon_set_rtx_selection_highlight'):
        _library.rp_toon_set_rtx_selection_highlight(int(bool(value)))


def dof_enabled():
    return bool(cmds.optionVar(q=DOF_ENABLED_OPTION)) if cmds.optionVar(exists=DOF_ENABLED_OPTION) else True


def set_dof_enabled(value):
    cmds.optionVar(intValue=(DOF_ENABLED_OPTION, int(bool(value))))
    if _library is not None and hasattr(_library, 'rp_toon_set_dof_enabled'):
        _library.rp_toon_set_dof_enabled(int(bool(value)))


def dof_status():
    if _library is not None and hasattr(_library, 'rp_toon_get_dof_status'):
        raw = _library.rp_toon_get_dof_status()
        if raw:
            return raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else str(raw)
    return ''


def rtx_vol_fog_settings():
    mode = int(cmds.optionVar(q=RTX_VOL_FOG_MODE_OPTION)) if cmds.optionVar(exists=RTX_VOL_FOG_MODE_OPTION) else 0
    if mode not in (0, 1, 2):
        mode = 0
    density = float(cmds.optionVar(q=RTX_VOL_FOG_DENSITY_OPTION)) if cmds.optionVar(exists=RTX_VOL_FOG_DENSITY_OPTION) else 0.025
    aniso = float(cmds.optionVar(q=RTX_VOL_FOG_ANISO_OPTION)) if cmds.optionVar(exists=RTX_VOL_FOG_ANISO_OPTION) else 0.60
    atten = float(cmds.optionVar(q=RTX_VOL_FOG_ATTEN_OPTION)) if cmds.optionVar(exists=RTX_VOL_FOG_ATTEN_OPTION) else 0.005
    max_dist = float(cmds.optionVar(q=RTX_VOL_FOG_MAXDIST_OPTION)) if cmds.optionVar(exists=RTX_VOL_FOG_MAXDIST_OPTION) else 2000.0
    samples = int(cmds.optionVar(q=RTX_VOL_FOG_SAMPLES_OPTION)) if cmds.optionVar(exists=RTX_VOL_FOG_SAMPLES_OPTION) else 4
    col = (1.0, 0.97, 0.92)
    if cmds.optionVar(exists=RTX_VOL_FOG_COLOR_OPTION):
        raw_col = cmds.optionVar(q=RTX_VOL_FOG_COLOR_OPTION)
        if isinstance(raw_col, (list, tuple)) and len(raw_col) >= 3:
            col = (float(raw_col[0]), float(raw_col[1]), float(raw_col[2]))
    return {
        'mode': mode,
        'density': max(0.0, density),
        'aniso': max(-0.95, min(0.95, aniso)),
        'atten': max(0.0, atten),
        'color': col,
        'max_dist': max(5.0, min(10000.0, max_dist)),
        'samples': max(1, min(12, samples)),
    }


def _push_rtx_vol_fog(cfg=None):
    if _library is None or not hasattr(_library, 'rp_toon_set_rtx_vol_fog'):
        return
    if cfg is None:
        cfg = rtx_vol_fog_settings()
    col = cfg['color']
    _library.rp_toon_set_rtx_vol_fog(
        int(cfg['mode']),
        float(cfg['density']),
        float(cfg['aniso']),
        float(cfg['atten']),
        float(col[0]), float(col[1]), float(col[2]),
        float(cfg['max_dist']),
        int(cfg['samples']),
    )


def set_rtx_vol_fog(mode=None, density=None, aniso=None, atten=None, color=None, max_dist=None, samples=None):
    cfg = rtx_vol_fog_settings()
    if mode is not None:
        cfg['mode'] = int(mode) if int(mode) in (0, 1, 2) else 0
        cmds.optionVar(intValue=(RTX_VOL_FOG_MODE_OPTION, cfg['mode']))
    if density is not None:
        cfg['density'] = max(0.0, float(density))
        cmds.optionVar(floatValue=(RTX_VOL_FOG_DENSITY_OPTION, cfg['density']))
    if aniso is not None:
        cfg['aniso'] = max(-0.95, min(0.95, float(aniso)))
        cmds.optionVar(floatValue=(RTX_VOL_FOG_ANISO_OPTION, cfg['aniso']))
    if atten is not None:
        cfg['atten'] = max(0.0, float(atten))
        cmds.optionVar(floatValue=(RTX_VOL_FOG_ATTEN_OPTION, cfg['atten']))
    if color is not None and len(color) >= 3:
        cfg['color'] = (max(0.0, float(color[0])), max(0.0, float(color[1])), max(0.0, float(color[2])))
        cmds.optionVar(clearArray=RTX_VOL_FOG_COLOR_OPTION)
        for ch in cfg['color']:
            cmds.optionVar(floatValueAppend=(RTX_VOL_FOG_COLOR_OPTION, ch))
    if max_dist is not None:
        cfg['max_dist'] = max(5.0, min(10000.0, float(max_dist)))
        cmds.optionVar(floatValue=(RTX_VOL_FOG_MAXDIST_OPTION, cfg['max_dist']))
    if samples is not None:
        cfg['samples'] = max(1, min(12, int(samples)))
        cmds.optionVar(intValue=(RTX_VOL_FOG_SAMPLES_OPTION, cfg['samples']))
    _push_rtx_vol_fog(cfg)
    return cfg


def rtx_vol_fog_status():
    """Return live volumetric fog status: 0=Off, 1=Arnold aiAtmosphereVolume, 2=Arnold aiFog, 3=ReaPencil Override."""
    if _library is not None and hasattr(_library, 'rp_toon_get_rtx_vol_fog_active'):
        return int(_library.rp_toon_get_rtx_vol_fog_active())
    return 0


def create_arnold_atmosphere_volume():
    """Create and connect an Arnold aiAtmosphereVolume node to defaultArnoldRenderOptions.atmosphere."""
    try:
        if not cmds.pluginInfo('mtoa', q=True, loaded=True):
            cmds.loadPlugin('mtoa', quiet=True)
    except Exception:
        pass
    if not cmds.objExists('defaultArnoldRenderOptions'):
        try:
            import mtoa.core as mtoa_core
            mtoa_core.createOptions()
        except Exception:
            try:
                cmds.createNode('aiOptions', name='defaultArnoldRenderOptions', skipSelect=True)
            except Exception:
                return None
    if not cmds.objExists('defaultArnoldRenderOptions'):
        return None
    conns = cmds.listConnections('defaultArnoldRenderOptions.atmosphere', s=True, d=False) or []
    if conns:
        node = conns[0]
    else:
        node = cmds.shadingNode('aiAtmosphereVolume', asShader=True, name='aiAtmosphereVolume1')
        cmds.setAttr(node + '.density', 0.025)
        cmds.setAttr(node + '.eccentricity', 0.6)
        cmds.setAttr(node + '.attenuation', 0.005)
        cmds.connectAttr(node + '.message', 'defaultArnoldRenderOptions.atmosphere', force=True)
    set_rtx_vol_fog(mode=0)
    try:
        cmds.select(node, replace=True)
    except Exception:
        pass
    cmds.refresh(force=True)
    return node


def is_panel_suspended(panel):
    """Return True when ``panel`` was auto-switched to native VP2 by Use All Lights (7) OFF."""
    if not panel or _library is None or not hasattr(_library, 'rp_toon_is_panel_suspended'):
        return False
    try:
        return bool(_library.rp_toon_is_panel_suspended(str(panel).encode('utf-8')))
    except Exception:
        return False


def rtx_lights_off_mode():
    """Return Use-All-Lights-OFF VP2 toggle mode: 1=Instant Resume (switch to VP2 + keep cache, default), 0=Free VRAM (switch to VP2 + release GPU)."""
    if cmds.optionVar(exists=RTX_LIGHTS_OFF_MODE_OPTION):
        v = int(cmds.optionVar(q=RTX_LIGHTS_OFF_MODE_OPTION))
        if v in (0, 1):
            return v
    return 1


def set_rtx_lights_off_mode(mode):
    m = 1 if int(mode) != 0 else 0
    cmds.optionVar(intValue=(RTX_LIGHTS_OFF_MODE_OPTION, m))
    if _library is not None and hasattr(_library, 'rp_toon_set_lights_off_mode'):
        _library.rp_toon_set_lights_off_mode(m)
    if m == 0:
        try:
            from . import preview_renderers
            if not preview_renderers.any_override_active():
                release_idle_gpu(keep_cpu_cache=True)
        except Exception:
            pass


def lines_before_effects():
    """Return True when ReaPencil outlines are composited before Fog / DOF / Post-Process / DLSS Frame Gen."""
    if cmds.optionVar(exists=LINES_BEFORE_EFFECTS_OPTION):
        return bool(cmds.optionVar(q=LINES_BEFORE_EFFECTS_OPTION))
    return True


def set_lines_before_effects(enabled):
    flag = bool(enabled)
    cmds.optionVar(intValue=(LINES_BEFORE_EFFECTS_OPTION, int(flag)))
    if _library is not None and hasattr(_library, 'rp_toon_set_lines_before_effects'):
        _library.rp_toon_set_lines_before_effects(int(flag))
    if cmds.checkBox('reaPencilPreviewLinesBeforeFxControl', exists=True):
        try:
            cmds.checkBox('reaPencilPreviewLinesBeforeFxControl', e=True, value=flag)
        except Exception:
            pass
    try:
        from . import post_process
        post_process.refresh_ui()
    except Exception:
        pass


def _apply_rtx_options():
    if _library is None:
        return
    _apply_playback_mode()
    if hasattr(_library, 'rp_toon_set_rtx_upscaler'):
        _library.rp_toon_set_rtx_upscaler(rtx_upscaler())
    if hasattr(_library, 'rp_toon_set_lights_off_mode'):
        _library.rp_toon_set_lights_off_mode(int(rtx_lights_off_mode()))
    if hasattr(_library, 'rp_toon_set_lines_before_effects'):
        _library.rp_toon_set_lines_before_effects(int(lines_before_effects()))
    if hasattr(_library, 'rp_toon_set_rtx_enabled'):
        _library.rp_toon_set_rtx_enabled(int(rtx_enabled()))
    mode = int(rtx_denoise_mode())
    if hasattr(_library, 'rp_toon_set_rtx_settings'):
        _library.rp_toon_set_rtx_settings(
            1, 8, int(rtx_target_samples()), 64, 5, int(mode != 0), 1
        )
    if hasattr(_library, 'rp_toon_set_rtx_denoise_mode'):
        _library.rp_toon_set_rtx_denoise_mode(mode)
    if hasattr(_library, 'rp_toon_set_rtx_dlss_mode'):
        _library.rp_toon_set_rtx_dlss_mode(int(upscale_quality()))
    if hasattr(_library, 'rp_toon_set_rtx_dlss_fg_mode'):
        _library.rp_toon_set_rtx_dlss_fg_mode(0)
    if hasattr(_library, 'rp_toon_set_rtx_dynamic_res'):
        _library.rp_toon_set_rtx_dynamic_res(int(rtx_dynamic_res_enabled()))
    if hasattr(_library, 'rp_toon_set_rtx_smooth_mesh'):
        _library.rp_toon_set_rtx_smooth_mesh(int(rtx_smooth_mesh_enabled()))
    if hasattr(_library, 'rp_toon_set_rtx_orbit_boost'):
        _library.rp_toon_set_rtx_orbit_boost(int(rtx_orbit_boost_mode()))
    if hasattr(_library, 'rp_toon_set_rtx_selection_highlight'):
        _library.rp_toon_set_rtx_selection_highlight(int(rtx_selection_highlight_enabled()))
    if hasattr(_library, 'rp_toon_set_dof_enabled'):
        _library.rp_toon_set_dof_enabled(int(dof_enabled()))
    try:
        from . import post_process
        post_process.sync_from_scene(refresh_window=True)
    except Exception:
        pass
    _push_rtx_vol_fog()


def set_rtx_enabled(value):
    global _all_sgs_dirty
    _all_sgs_dirty = True
    _sg_spec_cache.clear()
    cmds.optionVar(intValue=(RTX_OPTION, int(bool(value))))
    _apply_rtx_options()
    if value and _library is not None and hasattr(_library, 'rp_toon_preinit_rtx_async'):
        _library.rp_toon_preinit_rtx_async(None)
        _start_rtx_compile_monitor()
    mark_dirty()


def set_rtx_denoise_mode(mode):
    m = int(mode)
    if m not in (0, 1, 2, 3):
        m = 3
    cmds.optionVar(intValue=(RTX_DENOISE_MODE_OPTION, m))
    cmds.optionVar(intValue=(RTX_DENOISE_OPTION, int(m != 0)))
    if _library is not None and hasattr(_library, 'rp_toon_set_rtx_denoise_mode'):
        _library.rp_toon_set_rtx_denoise_mode(m)
    else:
        _apply_rtx_options()


def set_rtx_denoise_enabled(value):
    set_rtx_denoise_mode(3 if bool(value) else 0)


def set_rtx_target_samples(samples):
    s = int(samples)
    if s not in (64, 128, 256, 512):
        s = 256
    cmds.optionVar(intValue=(RTX_SAMPLES_OPTION, s))
    _apply_rtx_options()


_rtx_refine_pending = False
_rtx_refine_timer = None
_rtx_fg_timer = None
_rtx_fg_in_refresh = False
_rtx_fg_winmm_active = False


def _set_fg_winmm_1ms(enable):
    global _rtx_fg_winmm_active
    if enable == _rtx_fg_winmm_active:
        return
    try:
        import ctypes as _ct
        winmm = getattr(_ct, 'windll', None)
        if winmm is not None:
            if enable:
                winmm.winmm.timeBeginPeriod(1)
            else:
                winmm.winmm.timeEndPeriod(1)
            _rtx_fg_winmm_active = bool(enable)
    except Exception:
        pass


def _stop_rtx_fg_timer():
    global _rtx_fg_timer
    if _rtx_fg_timer is not None:
        try:
            _rtx_fg_timer.stop()
        except Exception:
            pass
    _set_fg_winmm_1ms(False)


def _maya_wait_cursor_active():
    """True while Maya is inside a blocking command (e.g. SeparatePolygon, Combine, Boolean, File Open)."""
    try:
        return bool(cmds.waitCursor(q=True, state=True))
    except Exception:
        return False


def _flush_cpp_panel_events():
    """Safe idle flush for deferred C++ panel/tool/lights-off callbacks (never runs mid-MEL command)."""
    if _library is not None and hasattr(_library, 'rp_toon_flush_panel_events'):
        try:
            _library.rp_toon_flush_panel_events()
        except Exception:
            pass


def _fg_pump_tick():
    global _rtx_fg_in_refresh
    if _library is None or _rtx_fg_in_refresh:
        return
    if _maya_wait_cursor_active():
        return
    try:
        playing = bool(cmds.play(q=True, state=True))
        if not playing:
            _stop_rtx_fg_timer()
            if hasattr(_library, 'rp_toon_rtx_fg_on_playback_stop'):
                _library.rp_toon_rtx_fg_on_playback_stop()
            return
        if hasattr(_library, 'rp_toon_rtx_fg_has_pending'):
            if not _library.rp_toon_rtx_fg_has_pending():
                return
        elif hasattr(_library, 'rp_toon_rtx_fg_due'):
            if not _library.rp_toon_rtx_fg_due():
                return
        else:
            return
        from . import preview_renderers
        if not preview_renderers.any_override_active():
            return
        # Maya's Real-Time playback idle loop sleeps on the main thread between frames without
        # dispatching additional Qt timer ticks until the next timeline frame (e.g. 41.67ms).
        # Pace all pending sub-frames (G2..GK + Real) inside that already-idle window so every
        # generated frame is visibly scanned out at exact sub-frame intervals with zero drops!
        _rtx_fg_in_refresh = True
        try:
            for _ in range(6):
                if not bool(cmds.play(q=True, state=True)):
                    break
                if hasattr(_library, 'rp_toon_rtx_fg_has_pending') and not _library.rp_toon_rtx_fg_has_pending():
                    break
                if hasattr(_library, 'rp_toon_rtx_fg_next_delay_ms'):
                    delay_ms = int(_library.rp_toon_rtx_fg_next_delay_ms())
                    if delay_ms > 0:
                        time.sleep(min(delay_ms, 35) / 1000.0)
                cmds.refresh(currentView=True, force=True)
        finally:
            _rtx_fg_in_refresh = False
    except Exception:
        _rtx_fg_in_refresh = False


def _start_rtx_fg_pump():
    """Run a lightweight 2ms Qt PreciseTimer pump during playback so DLSS-FG sub-frames
    are presented on time BEFORE Maya's playback idle advances the timeline."""
    global _rtx_fg_timer
    if _library is None:
        return
    try:
        if cmds.about(batch=True):
            return
    except Exception:
        pass
    try:
        try:
            from PySide6 import QtCore
        except ImportError:
            from PySide2 import QtCore
        if _rtx_fg_timer is None:
            _rtx_fg_timer = QtCore.QTimer()
            _rtx_fg_timer.setSingleShot(False)
            try:
                _rtx_fg_timer.setTimerType(QtCore.Qt.PreciseTimer)
            except Exception:
                pass
            _rtx_fg_timer.timeout.connect(_fg_pump_tick)
        if not _rtx_fg_timer.isActive():
            _set_fg_winmm_1ms(True)
            _rtx_fg_timer.start(2)
    except Exception:
        utils.executeDeferred(_fg_pump_tick)


def _schedule_rtx_fg_present(delay_ms=8):
    """Ensure the high-priority Qt PreciseTimer DLSS-FG sub-frame pump is active during playback."""
    if _library is None:
        return
    try:
        if cmds.about(batch=True):
            return
    except Exception:
        pass
    if hasattr(_library, 'rp_toon_rtx_fg_has_pending') and not _library.rp_toon_rtx_fg_has_pending():
        return
    _start_rtx_fg_pump()
    if int(delay_ms) <= 0:
        _fg_pump_tick()


_rtx_refine_pending = False
_rtx_refine_timer = None
_rtx_async_poll_timer = None
_rtx_last_refine_ms = 0.0
_rtx_edit_cooldown_until = 0.0
_rtx_compile_timer = None
_rtx_compile_banner = None
_rtx_compile_started_at = 0.0
_rtx_compile_was_shown = False


def _stop_rtx_compile_monitor():
    global _rtx_compile_timer, _rtx_compile_banner, _rtx_compile_was_shown
    if _rtx_compile_timer is not None:
        try:
            _rtx_compile_timer.stop()
        except Exception:
            pass
    if _rtx_compile_banner is not None:
        try:
            _rtx_compile_banner.hide()
            _rtx_compile_banner.deleteLater()
        except Exception:
            pass
        _rtx_compile_banner = None
    _rtx_compile_was_shown = False


def _ensure_rtx_compile_banner():
    global _rtx_compile_banner
    if _rtx_compile_banner is not None:
        return _rtx_compile_banner
    try:
        from PySide6 import QtCore, QtWidgets
    except ImportError:
        from PySide2 import QtCore, QtWidgets
    parent = None
    try:
        app = QtWidgets.QApplication.instance()
        if app is not None:
            for w in app.topLevelWidgets():
                if w.objectName() == 'MayaWindow':
                    parent = w
                    break
    except Exception:
        pass
    dlg = QtWidgets.QFrame(parent, QtCore.Qt.Tool | QtCore.Qt.FramelessWindowHint | QtCore.Qt.WindowStaysOnTopHint)
    dlg.setAttribute(QtCore.Qt.WA_ShowWithoutActivating, True)
    dlg.setObjectName('reaPencilRtxCompileBanner')
    dlg.setStyleSheet(
        'QFrame#reaPencilRtxCompileBanner { background-color: #1c1f26; border: 1px solid #38404e; border-radius: 6px; }'
        'QLabel { color: #eff3f8; background: transparent; font-family: "Malgun Gothic", "Segoe UI"; }'
        'QProgressBar { background-color: #303642; border: none; border-radius: 3px; height: 10px; text-align: center; }'
        'QProgressBar::chunk { background-color: #4de2b5; border-radius: 3px; }'
    )
    lay = QtWidgets.QVBoxLayout(dlg)
    lay.setContentsMargins(16, 12, 16, 12)
    lay.setSpacing(6)
    title_lbl = QtWidgets.QLabel('ReaPencil — DX12 셰이더 컴파일 중...')
    title_lbl.setStyleSheet('font-size: 13px; font-weight: 600; color: #eff3f8;')
    bar = QtWidgets.QProgressBar()
    bar.setTextVisible(False)
    bar.setRange(0, 0)
    bar.setFixedWidth(360)
    stat_lbl = QtWidgets.QLabel('파이프라인 준비 중...')
    stat_lbl.setStyleSheet('font-size: 11px; color: #4de2b5;')
    sub_lbl = QtWidgets.QLabel('최초 설치·업데이트 후 1회만 진행되며 완료 후 캐시로 즉시 실행됩니다.')
    sub_lbl.setStyleSheet('font-size: 10px; color: #9da8b6;')
    lay.addWidget(title_lbl)
    lay.addWidget(bar)
    lay.addWidget(stat_lbl)
    lay.addWidget(sub_lbl)
    dlg._rp_title = title_lbl
    dlg._rp_bar = bar
    dlg._rp_stat = stat_lbl
    dlg.adjustSize()
    if parent is not None:
        g = parent.frameGeometry()
        dlg.move(g.x() + max(20, (g.width() - dlg.width()) // 2), g.y() + 68)
    _rtx_compile_banner = dlg
    return dlg


def _rtx_compile_poll_tick():
    global _rtx_compile_was_shown
    if _library is None or not hasattr(_library, 'rp_toon_rtx_compile_status'):
        _stop_rtx_compile_monitor()
        return
    done = c.c_int(0)
    total = c.c_int(0)
    threads = c.c_int(0)
    active_now = int(_library.rp_toon_rtx_compile_status(c.byref(done), c.byref(total), c.byref(threads)))
    if not active_now:
        was_shown = _rtx_compile_was_shown
        _stop_rtx_compile_monitor()
        if was_shown:
            try:
                cmds.inViewMessage(amg='ReaPencil: <hl>DX12 셰이더 컴파일 완료</hl>', pos='topCenter', fade=True, fadeStayTime=1800)
            except Exception:
                pass
        # A large proxy scene can defer its first frame even if initialization
        # finishes before the progress banner becomes visible.
        try:
            if was_shown or (_last_proxy_sig and rtx_enabled()):
                cmds.refresh(force=True)
        except Exception:
            pass
        return
    elapsed = max(0.0, time.perf_counter() - _rtx_compile_started_at)
    if elapsed < 0.35 and not _rtx_compile_was_shown:
        return
    dlg = _ensure_rtx_compile_banner()
    if dlg is None:
        return
    d_val = int(done.value)
    t_val = int(total.value)
    th_val = int(threads.value)
    stage = ''
    if hasattr(_library, 'rp_toon_rtx_compile_stage'):
        raw = _library.rp_toon_rtx_compile_stage()
        if raw:
            stage = raw.decode('utf-8', errors='replace')
    dots = '.' * (int(elapsed * 2.5) % 3 + 1)
    dlg._rp_title.setText(f'ReaPencil — DX12 셰이더 컴파일 중{dots}')
    if t_val > 0:
        pct = min(100, int((d_val * 100) // t_val))
        if dlg._rp_bar.maximum() != t_val:
            dlg._rp_bar.setRange(0, t_val)
        dlg._rp_bar.setValue(min(d_val, t_val))
        parts = [f'{d_val} / {t_val} ({pct}%)']
        if th_val > 0:
            parts.append(f'멀티스레드 {th_val}개')
        if stage:
            parts.append(stage)
        parts.append(f'{int(elapsed)}초')
        dlg._rp_stat.setText('  •  '.join(parts))
    else:
        if dlg._rp_bar.maximum() != 0:
            dlg._rp_bar.setRange(0, 0)
        dlg._rp_stat.setText(f'DX12 디바이스 초기화 중  •  {int(elapsed)}초')
    if not dlg.isVisible():
        dlg.show()
    _rtx_compile_was_shown = True


def _start_rtx_compile_monitor():
    global _rtx_compile_timer, _rtx_compile_started_at
    if _library is None or not hasattr(_library, 'rp_toon_rtx_compile_status'):
        return
    try:
        if cmds.about(batch=True):
            return
    except Exception:
        return
    done = c.c_int(0)
    total = c.c_int(0)
    threads = c.c_int(0)
    if not int(_library.rp_toon_rtx_compile_status(c.byref(done), c.byref(total), c.byref(threads))):
        return
    try:
        try:
            from PySide6 import QtCore
        except ImportError:
            from PySide2 import QtCore
        if _rtx_compile_timer is None:
            _rtx_compile_timer = QtCore.QTimer()
            _rtx_compile_timer.setSingleShot(False)
            _rtx_compile_timer.timeout.connect(_rtx_compile_poll_tick)
        if not _rtx_compile_timer.isActive():
            _rtx_compile_started_at = time.perf_counter()
            _rtx_compile_timer.start(150)
    except Exception:
        pass


def _pause_rtx_refine(ms=160):
    """Briefly pause progressive accumulation during interactive edits (Hypershade, delete, undo)
    so Maya's Qt UI and evalDeferred callbacks never get starved by continuous full-res path-tracing."""
    global _rtx_refine_pending, _rtx_edit_cooldown_until
    import time as _time
    _rtx_edit_cooldown_until = max(_rtx_edit_cooldown_until, _time.perf_counter() + float(ms) * 0.001)
    for tmr in (_rtx_refine_timer, _rtx_async_poll_timer):
        if tmr is not None:
            try:
                if tmr.isActive():
                    tmr.stop()
            except Exception:
                pass
    _rtx_refine_pending = False


_NON_VP_EDITOR_TOKENS = (
    'hypershade', 'nodeeditor', 'materialviewer', 'shaderball',
    'renderview', 'arnoldrenderview', 'polytextureplacement', 'grapheditor',
)


def _is_non_viewport_editor_focused():
    """True when the user is actively focused inside Hypershade, Node Editor, Render View, etc.
    Used to yield background RTX progressive accumulation so shader graph editing never stutters."""
    try:
        try:
            from PySide6 import QtWidgets
        except ImportError:
            from PySide2 import QtWidgets
        app = QtWidgets.QApplication.instance()
        if app is not None:
            for start_w in (app.focusWidget(), app.activeWindow()):
                w = start_w
                for _ in range(14):
                    if w is None:
                        break
                    oname = (w.objectName() or '').lower()
                    if oname:
                        if 'modelpanel' in oname and 'shaderball' not in oname and 'materialviewer' not in oname:
                            return False
                        if any(tok in oname for tok in _NON_VP_EDITOR_TOKENS):
                            return True
                    wtitle = (w.windowTitle() or '').lower()
                    if wtitle and any(tok in wtitle for tok in ('hypershade', 'node editor', 'render view', 'uv editor', 'graph editor')):
                        return True
                    w = w.parentWidget()
    except Exception:
        pass
    try:
        foc = (cmds.getPanel(withFocus=True) or '').lower()
        if foc and any(tok in foc for tok in _NON_VP_EDITOR_TOKENS):
            return True
    except Exception:
        pass
    return False


def _refresh_reapencil_viewports():
    """Refresh active ReaPencil 3D modelPanel(s) even when Hypershade, Attribute Editor, or Post-Processing has focus."""
    try:
        vis_panels = cmds.getPanel(vis=True) or []
    except Exception:
        vis_panels = []
    rp_panels = []
    for panel in vis_panels:
        try:
            if (cmds.getPanel(typeOf=panel) == 'modelPanel'
                    and cmds.modelEditor(panel, q=True, rendererOverrideName=True) == NAME):
                rp_panels.append(panel)
        except Exception:
            continue
    if not rp_panels:
        return False
    if _drag_nodes:
        # Post to Maya's paint queue. A synchronous view.refresh can re-enter
        # the render override from a Qt timer while another draw is in flight.
        try:
            import maya.api.OpenMayaUI as ui
            for panel in rp_panels:
                ui.M3dView.getM3dViewFromModelPanel(panel).scheduleRefresh()
            return True
        except (RuntimeError, AttributeError):
            pass
    try:
        focused = cmds.getPanel(withFocus=True) or ''
    except Exception:
        focused = ''
    if focused in rp_panels:
        cmds.refresh(currentView=True, force=True)
        return True
    refreshed = False
    try:
        import maya.OpenMayaUI as omui1
        for panel in rp_panels:
            try:
                view = omui1.M3dView()
                omui1.M3dView.getM3dViewFromModelPanel(panel, view)
                view.refresh(False, True)
                refreshed = True
            except Exception:
                continue
    except Exception:
        refreshed = False
    if not refreshed:
        cmds.refresh(force=True)
        refreshed = True
    return refreshed


def _schedule_rtx_async_poll(delay_ms=16):
    """Zero-blocking Qt poll for decoupled background DX12 RTX worker.

    Checks atomic ``rp_toon_rtx_has_async_ready()`` (~0.5us) WITHOUT calling ``cmds.refresh()``
    while the background DX12 thread renders, keeping Maya's UI, Hypershade, and sliders 100% responsive.
    """
    global _rtx_async_poll_timer
    if _library is None or cmds.about(batch=True):
        return
    # While dragging, check the worker fence promptly but never block for it.
    delay = 24 if _drag_nodes and delay_ms <= 32 else max(int(delay_ms), 8)

    def _poll_tick():
        if _library is None:
            return
        try:
            if cmds.play(q=True, state=True):
                return
            if _maya_wait_cursor_active():
                _schedule_rtx_async_poll(90)
                return
            from . import preview_renderers
            if not preview_renderers.any_override_active():
                return
            ready = (
                hasattr(_library, 'rp_toon_rtx_has_async_ready')
                and bool(_library.rp_toon_rtx_has_async_ready())
            )
            busy = (
                hasattr(_library, 'rp_toon_rtx_is_async_busy')
                and bool(_library.rp_toon_rtx_is_async_busy())
            )
            if _vp_refresh_pending and _drag_nodes and _dirty:
                # A queued edit will also present a completed frame.
                _schedule_rtx_async_poll(8)
                return
            if ready:
                # Present completed background DX12 frame (~0.5-1.5ms GL composite) even while Hypershade has focus!
                _refresh_reapencil_viewports()
                if ((hasattr(_library, 'rp_toon_rtx_has_async_ready') and _library.rp_toon_rtx_has_async_ready())
                        or (hasattr(_library, 'rp_toon_rtx_is_async_busy') and _library.rp_toon_rtx_is_async_busy())):
                    _schedule_rtx_async_poll(32)
                return
            if busy:
                # Worker is still rendering on background thread: wait silently without touching Maya viewport!
                _schedule_rtx_async_poll(16)
                return
            # Worker went idle (e.g. deferred material upload or remaining refine samples): trigger one tick
            if hasattr(_library, 'rp_toon_rtx_needs_refine') and _library.rp_toon_rtx_needs_refine():
                has_pending_edit = (
                    hasattr(_library, 'rp_toon_rtx_has_pending_edit')
                    and bool(_library.rp_toon_rtx_has_pending_edit())
                )
                if _drag_nodes and not has_pending_edit:
                    # No reason to launch another accumulation pass during a drag.
                    # The next edit or release has its own redraw.
                    return
                if _is_non_viewport_editor_focused() and not has_pending_edit:
                    cur_spp = int(_library.rp_toon_rtx_samples()) if hasattr(_library, 'rp_toon_rtx_samples') else 0
                    if cur_spp >= 8:
                        _schedule_rtx_async_poll(350)
                        return
                _refresh_reapencil_viewports()
        except Exception:
            pass

    try:
        try:
            from PySide6 import QtCore
        except ImportError:
            from PySide2 import QtCore
        if _rtx_async_poll_timer is None:
            _rtx_async_poll_timer = QtCore.QTimer()
            _rtx_async_poll_timer.setSingleShot(True)
            _rtx_async_poll_timer.timeout.connect(_poll_tick)
        if not _rtx_async_poll_timer.isActive() or _rtx_async_poll_timer.remainingTime() > delay + 10:
            _rtx_async_poll_timer.start(delay)
    except Exception:
        utils.executeDeferred(_poll_tick)


def _schedule_rtx_refine(delay_ms=16):
    """Drive smooth interactive RTX progressive accumulation via debounced Qt QTimer + forced refresh."""
    global _rtx_refine_pending, _rtx_refine_timer
    if _library is None or not hasattr(_library, 'rp_toon_rtx_needs_refine'):
        return
    if not _library.rp_toon_rtx_needs_refine():
        return
    if _drag_nodes:
        if (getattr(_library, 'rp_toon_rtx_has_async_ready', lambda: False)()
                or getattr(_library, 'rp_toon_rtx_is_async_busy', lambda: False)()
                or getattr(_library, 'rp_toon_rtx_has_pending_edit', lambda: False)()):
            _schedule_rtx_async_poll(8)
        return
    # If background DX12 worker is currently busy and no frame is ready yet, delegate to zero-refresh async poll!
    if (hasattr(_library, 'rp_toon_rtx_is_async_busy') and _library.rp_toon_rtx_is_async_busy()
            and hasattr(_library, 'rp_toon_rtx_has_async_ready') and not _library.rp_toon_rtx_has_async_ready()):
        _schedule_rtx_async_poll(16)
        return
    import time as _time
    delay = max(int(delay_ms), 16)
    # Yield breathing room to Maya UI/Hypershade/evalDeferred when individual refine frames are heavy (>18ms)
    if _rtx_last_refine_ms > 18.0:
        delay = max(delay, min(int(_rtx_last_refine_ms * 1.15), 180))
    if _is_non_viewport_editor_focused():
        cur_spp_sched = int(_library.rp_toon_rtx_samples()) if hasattr(_library, 'rp_toon_rtx_samples') else 0
        delay = max(delay, 450 if cur_spp_sched >= 4 else 90)
    rem_cool = (_rtx_edit_cooldown_until - _time.perf_counter()) * 1000.0
    if rem_cool > delay:
        delay = int(rem_cool)

    def _tick():
        global _rtx_refine_pending, _rtx_last_refine_ms
        _rtx_refine_pending = False
        if _library is None or not hasattr(_library, 'rp_toon_rtx_needs_refine'):
            return
        try:
            rem = (_rtx_edit_cooldown_until - _time.perf_counter()) * 1000.0
            if rem > 10.0:
                _schedule_rtx_refine(int(rem))
                return
            if _maya_wait_cursor_active():
                _schedule_rtx_refine(120)
                return
            # If user is still holding a mouse button (e.g. paused mid-orbit/mid-drag), wait cleanly until release!
            try:
                try:
                    from PySide6 import QtCore, QtWidgets
                except ImportError:
                    from PySide2 import QtCore, QtWidgets
                async_ready = (
                    hasattr(_library, 'rp_toon_rtx_has_async_ready')
                    and bool(_library.rp_toon_rtx_has_async_ready())
                )
                if QtWidgets.QApplication.mouseButtons() != QtCore.Qt.NoButton and not async_ready and not _drag_nodes:
                    _schedule_rtx_refine(90)
                    return
            except Exception:
                pass
            from . import preview_renderers
            if not preview_renderers.any_override_active():
                return
            if not _library.rp_toon_rtx_needs_refine():
                return
            # When the user is actively working inside Hypershade / Node Editor / Render View,
            # render up to 4 quick preview samples (for live shader-edit feedback) and then pause
            # background progressive accumulation so Hypershade UI, Swatches & Material Viewer never freeze!
            if _is_non_viewport_editor_focused():
                has_pending_edit = (
                    hasattr(_library, 'rp_toon_rtx_has_pending_edit')
                    and bool(_library.rp_toon_rtx_has_pending_edit())
                )
                cur_spp = int(_library.rp_toon_rtx_samples()) if hasattr(_library, 'rp_toon_rtx_samples') else 0
                if cur_spp >= 4 and not has_pending_edit:
                    _schedule_rtx_refine(450)
                    return
                t0 = _time.perf_counter()
                _refresh_reapencil_viewports()
                _rtx_last_refine_ms = (_time.perf_counter() - t0) * 1000.0
                new_spp = int(_library.rp_toon_rtx_samples()) if hasattr(_library, 'rp_toon_rtx_samples') else cur_spp
                if _library.rp_toon_rtx_needs_refine():
                    if new_spp <= cur_spp or new_spp >= 4:
                        _schedule_rtx_refine(450)
                    else:
                        _schedule_rtx_refine(max(90, int(_rtx_last_refine_ms * 1.5)))
                return
            t0 = _time.perf_counter()
            _refresh_reapencil_viewports()
            _rtx_last_refine_ms = (_time.perf_counter() - t0) * 1000.0
        except Exception:
            pass

    try:
        try:
            from PySide6 import QtCore
        except ImportError:
            from PySide2 import QtCore
        if _rtx_refine_timer is None:
            _rtx_refine_timer = QtCore.QTimer()
            _rtx_refine_timer.setSingleShot(True)
            _rtx_refine_timer.timeout.connect(_tick)
        # Always restart timer if a shorter settle tick (e.g. 16ms) arrives while a slower 110ms debounce was pending,
        # or if a debounce timer (>= 50ms) is refreshing during continuous interaction.
        if delay >= 50 or not _rtx_refine_timer.isActive() or _rtx_refine_timer.remainingTime() > delay + 10:
            _rtx_refine_pending = True
            _rtx_refine_timer.start(delay)
    except Exception:
        if not _rtx_refine_pending:
            _rtx_refine_pending = True
            utils.executeDeferred(_tick)


_vp_refresh_pending = False


def _schedule_vp_refresh(delay_ms=25):
    """Trigger an immediate debounced VP2 redraw after shader-graph / remap / SkyDome HDRI edits,
    even when RTX has already converged or Maya VP2 skips redrawing Arnold-only subgraphs."""
    global _vp_refresh_pending
    if _vp_refresh_pending or cmds.about(batch=True):
        return
    _vp_refresh_pending = True
    live = bool(_drag_nodes) and delay_ms <= 25

    def _do_refresh():
        global _vp_refresh_pending
        _vp_refresh_pending = False
        # Maya may have already consumed this edit in its own paint event.
        if live and not _dirty and _drag_nodes:
            return
        try:
            if _maya_wait_cursor_active():
                _schedule_vp_refresh(120)
                return
            from . import preview_renderers
            if not preview_renderers.any_override_active():
                return
            _refresh_reapencil_viewports()
        except Exception:
            pass

    try:
        try:
            from PySide6 import QtCore
        except ImportError:
            from PySide2 import QtCore
        # Coalesce all DG notifications from a mouse move. Do not wait an
        # additional 16-25 ms after the graph widget has finished its edit.
        QtCore.QTimer.singleShot(4 if live else max(int(delay_ms), 16), _do_refresh)
    except Exception:
        utils.executeDeferred(_do_refresh)


_schedule_sky_refresh = _schedule_vp_refresh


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


_last_proxy_sync_time = None


def _invalidate_shadows_playback():
    """Reset sample counter & toon shadows during playback without wiping DLSS/DLSS-G temporal history."""
    if _library is not None:
        _library.rp_toon_invalidate_shadows()
        if hasattr(_library, 'rp_toon_rtx_reset_samples'):
            _library.rp_toon_rtx_reset_samples()
        elif hasattr(_library, 'rp_toon_rtx_reset'):
            _library.rp_toon_rtx_reset()


def _on_playback_mode_changed(state=None, *_):
    """Handle Maya timeline playback start/stop cleanly for DLSS Frame Generation."""
    global _rtx_refine_pending
    if isinstance(state, bool):
        is_playing = state
    else:
        try:
            is_playing = bool(cmds.play(q=True, state=True))
        except Exception:
            is_playing = False
    global _playback_only
    _playback_only = is_playing
    if is_playing:
        if _drag_filter and _drag_filter.timer.isActive():
            _drag_filter.stop()
        for tmr in (_rtx_refine_timer, _rtx_async_poll_timer):
            if tmr is not None:
                try:
                    tmr.stop()
                except Exception:
                    pass
        _rtx_refine_pending = False
        try:
            from . import preview_renderers
            if not preview_renderers.any_override_active():
                return
        except Exception:
            pass
        _stop_rtx_fg_timer()
    else:
        _stop_rtx_fg_timer()
        if _library is not None and hasattr(_library, 'rp_toon_rtx_fg_on_playback_stop'):
            _library.rp_toon_rtx_fg_on_playback_stop()
        try:
            from . import preview_renderers
            if not preview_renderers.any_override_active():
                return
        except Exception:
            pass
        _schedule_vp_refresh(16)


def _on_time_changed(*_):
    # Only re-sync proxy assets when the timeline frame actually changed AND animated proxies exist
    global _last_proxy_sync_time
    try:
        from . import preview_renderers
        if not preview_renderers.any_override_active():
            return
    except Exception:
        pass
    try:
        is_playing = bool(cmds.play(q=True, state=True))
    except Exception:
        is_playing = False
    try:
        # Maya does not send kAttributeSet for every evaluated animation key.
        # Reuse the graph traversal so static materials cost nothing per frame.
        if _animated_sg_inputs:
            for sg, inputs in _animated_sg_inputs.items():
                if sg in _active_sgs:
                    _edited_plugs.setdefault(sg, set()).update(inputs)
                    _channel_edits.setdefault(sg, set()).update(n for n, _ in inputs)
                    _dirty_sgs.add(sg)
                    _dirty_sgs_full.add(sg)
                    mark_dirty()
        # The signature also contains Maya instancers. Their transforms are
        # evaluated in the native pass and never need a file-proxy refresh.
        if _last_proxy_sig and any(item[1] in ('aiStandIn', 'gpuCache') for item in _last_proxy_sig):
            cur_t = cmds.currentTime(q=True)
            if _last_proxy_sync_time is not None and abs(float(cur_t) - float(_last_proxy_sync_time)) < 1e-4:
                if is_playing:
                    _invalidate_shadows_playback()
                else:
                    _invalidate_shadows()
                return
            has_anim_proxy = False
            for node, kind, *_rest in _last_proxy_sig:
                if kind == 'gpuCache':
                    has_anim_proxy = True
                    break
                if kind == 'aiStandIn':
                    try:
                        if cmds.getAttr(node + '.useFrameExtension'):
                            has_anim_proxy = True
                            break
                    except RuntimeError:
                        # Refresh the signature after a rename or removal.
                        has_anim_proxy = True
                        break
            if has_anim_proxy:
                _last_proxy_sync_time = cur_t
                mark_dirty()
    except Exception:
        pass
    if is_playing:
        _invalidate_shadows_playback()
    else:
        _invalidate_shadows()


def _invalidate_shadows(*_, transform_id=None):
    _pause_rtx_refine(160)
    if _library is not None:
        if transform_id is not None and hasattr(_library, 'rp_toon_invalidate_transform'):
            _library.rp_toon_invalidate_transform(transform_id)
        else:
            _library.rp_toon_invalidate_shadows()
        if hasattr(_library, 'rp_toon_rtx_reset'):
            _library.rp_toon_rtx_reset()
        _schedule_rtx_refine(80)


_drag_filter = None
_playback_only = False
_drag_nodes = set()
_drag_sgs = set()
_drag_light = False
_preview_cpu = False
_preview_slots = {}
_channel_edits = {}
_edited_plugs = {}  # destination plugs touched since the last successful bucket update
_curve_attrs = {'aiRampRgb': ('ramp',), 'aiRampFloat': ('ramp',),
                'remapHsv': ('hue', 'saturation', 'value'), 'remapColor': ('red', 'green', 'blue'),
                'remapValue': ('value', 'color'), 'ramp': ('colorEntryList',)}


# Maya's attrFieldSliderGrp may only send kAttributeSet at release.
# Poll local inputs during the gesture, without evaluating texture outputs.
_drag_inputs = {
    'aiClamp': ('min', 'max', 'mode'),
    'noise': ('amplitude', 'ratio', 'threshold', 'depthMax', 'frequency', 'frequencyRatio',
              'time', 'inflection', 'invert', 'colorGain', 'colorOffset', 'alphaGain', 'alphaOffset'),
    'fractal': ('amplitude', 'ratio', 'threshold', 'levelMin', 'levelMax', 'frequencyRatio',
                'time', 'animated', 'inflection', 'invert', 'colorGain', 'colorOffset', 'alphaGain', 'alphaOffset'),
    'aiNoise': ('scale', 'offset', 'octaves', 'lacunarity', 'distortion', 'amplitude', 'time', 'mode', 'color1', 'color2'),
    'aiCellNoise': ('scale', 'offset', 'octaves', 'lacunarity', 'randomness', 'amplitude', 'time', 'pattern', 'density', 'coordSpace', 'palette'),
    'simplexNoise': ('amplitude', 'scale', 'octaves', 'ratio', 'frequencyRatio'),
    'layeredTexture': ('color', 'alpha', 'blendMode', 'isVisible'),
}
_drag_types = set(_curve_attrs) | set(_drag_inputs)


def _xform_snapshot(node):
    """Fast OpenMaya snapshot of a shader-driving transform's worldMatrix + visibility."""
    vals = []
    try:
        mp = _om_find_plug(node, 'worldMatrix')
        if mp is not None and mp.isArray:
            m_plug = mp.elementByLogicalIndex(0)
            mat = om.MFnMatrixData(m_plug.asMObject()).matrix()
            vals.extend(round(float(mat[i]), 6) for i in range(16))
        vp = _om_find_plug(node, 'visibility')
        if vp is not None:
            vals.append(1 if vp.asBool() else 0)
    except Exception:
        pass
    return tuple(vals)


def _drag_snapshot(node, nt):
    if nt == 'transform' and node in _xform_to_sgs:
        return _xform_snapshot(node)
    if nt in _curve_attrs:
        return _curve_snapshot(node, _curve_attrs[nt])
    values = []
    prefixes = ('',)
    if nt == 'layeredTexture':
        indices = _om_find_plug(node, 'inputs').getExistingArrayAttributeIndices()
        values.extend(indices)
        prefixes = [f'inputs[{idx}].' for idx in indices]
    for prefix in prefixes:
        for attr in _drag_inputs[nt]:
            plug = _om_find_plug(node, prefix + attr)
            if plug is None or plug.isDestination:
                continue
            if plug.isCompound:
                values.extend(plug.child(k).asFloat() for k in range(plug.numChildren())
                              if not plug.child(k).isDestination)
            else:
                values.append(plug.asFloat())
    return tuple(values)


def _note_drag(node):
    global _drag_light, _sky_dirty
    affected = _node_to_sgs.get(node, set()) & _active_sgs
    light = node in _light_tex_nodes
    if not affected and not light:
        return
    for sg in affected:
        _channel_edits.setdefault(sg, set()).add(node)
    _drag_nodes.add(node)
    _drag_sgs.update(affected)
    _dirty_sgs.update(affected)
    _dirty_sgs_full.update(affected)
    if light:
        _drag_light = _sky_dirty = True
    mark_dirty()
    _schedule_vp_refresh(16)


def _finish_live_drag():
    global _drag_light, _sky_dirty
    if _drag_sgs or _drag_light:
        for node in _drag_nodes:
            for sg in _node_to_sgs.get(node, set()) & _drag_sgs:
                _channel_edits.setdefault(sg, set()).add(node)
        _dirty_sgs.update(_drag_sgs)
        _dirty_sgs_full.update(_drag_sgs)
        _sky_dirty |= _drag_light
        mark_dirty()
        _schedule_vp_refresh(16)
    _drag_light = False
    _drag_sgs.clear()
    _drag_nodes.clear()


def _drag_input_dirty(obj, *_):
    # The pinned Attribute Editor can edit nodes outside the current selection.
    if _drag_filter and _drag_filter.timer.isActive():
        _drag_filter.candidates.add(om.MFnDependencyNode(obj).name())


def _curve_snapshot(node, attrs):
    # Maya cannot getAttr a mixed float/enum multi-compound as one value.
    values = []
    for attr in attrs:
        array = _om_find_plug(node, attr)
        for i in array.getExistingArrayAttributeIndices():
            item = array.elementByLogicalIndex(i)
            for j in range(item.numChildren()):
                child = item.child(j)
                if child.isCompound:
                    values.extend(child.child(k).asFloat() for k in range(child.numChildren())
                                  if not child.isDestination and not child.child(k).isDestination)
                else:
                    if not child.isDestination:
                        values.append(child.asFloat() if j != 2 else child.asInt())
    return tuple(values)


def _install_live_drag():
    global _drag_filter
    if _drag_filter or cmds.about(batch=True):
        return
    try:
        from PySide6 import QtCore, QtWidgets
    except ImportError:
        from PySide2 import QtCore, QtWidgets
    app = QtWidgets.QApplication.instance()
    if not app:
        return

    class GraphDrag(QtCore.QObject):
        def __init__(self):
            super().__init__()
            self.clicks = None
            try:
                from .preview_picking import ViewportClick
                self.clicks = ViewportClick()
            except ImportError:
                pass
            self.timer = QtCore.QTimer(self)
            self.timer.setTimerType(QtCore.Qt.PreciseTimer)
            self.timer.setInterval(24)
            self.timer.timeout.connect(self.tick)
            self.snapshots = {}
            self.candidates = set()

        def eventFilter(self, obj, event):
            kind = event.type()
            if _playback_only:
                if self.clicks and (self.clicks.pending or self.clicks.keys):
                    self.clicks.reset()
                return False
            if self.clicks:
                try:
                    if self.clicks.handle(obj, event, _library, kind):
                        return True
                except (RuntimeError, TypeError, ValueError, AttributeError):
                    self.clicks.pending = None
            if kind == QtCore.QEvent.MouseButtonPress and not self.timer.isActive():
                if _library and (_active_sgs or _light_tex_nodes):
                    self.snapshots.clear()
                    # Capture the selected control before Maya processes mousePress.
                    # A selection click alone must not invalidate a material.
                    if rtx_enabled() and not isinstance(obj, QtWidgets.QGraphicsView) and not (
                            isinstance(obj, QtWidgets.QWidget) and isinstance(obj.parentWidget(), QtWidgets.QGraphicsView)):
                        for node in cmds.ls(selection=True, objectsOnly=True) or ():
                            if node not in _node_to_sgs and node not in _light_tex_nodes:
                                continue
                            try:
                                nt = cmds.nodeType(node)
                                if nt in _drag_types or (nt == 'transform' and node in _xform_to_sgs):
                                    self.snapshots[node] = _drag_snapshot(node, nt)
                            except RuntimeError:
                                pass
                    self.timer.start()
            elif kind in (QtCore.QEvent.MouseButtonRelease, QtCore.QEvent.ApplicationDeactivate) and self.timer.isActive():
                self.stop()
            return False

        def stop(self):
            self.timer.stop()
            self.candidates.clear()
            self.snapshots.clear()
            _finish_live_drag()

        def tick(self):
            if not _library or app.mouseButtons() == QtCore.Qt.NoButton:
                self.stop()
                return
            if not rtx_enabled():
                return
            if not (self.snapshots or self.candidates or _drag_nodes):
                return
            # Dirty callbacks include edits made in pinned editors without a selection change.
            for node in _drag_nodes.union(self.candidates, self.snapshots):
                if node not in _node_to_sgs and node not in _light_tex_nodes:
                    continue
                try:
                    nt = cmds.nodeType(node)
                    if nt not in _drag_types and not (nt == 'transform' and node in _xform_to_sgs):
                        continue
                    sig = _drag_snapshot(node, nt)
                    previous = self.snapshots.get(node)
                    self.snapshots[node] = sig
                    # Dirty propagation reaches downstream nodes too. When a drag is
                    # already identified, baseline newly observed consumers without re-uploading them.
                    # A dirty notification alone can be Maya evaluating an AE swatch.
                    # Real attribute writes are handled independently in _attr_changed.
                    if previous is not None and previous != sig:
                        _note_drag(node)
                except RuntimeError:
                    continue

    _drag_filter = GraphDrag()
    app.installEventFilter(_drag_filter)


def _on_drag_release_shadows(*_):
    """Reset shadows/RTX on 3D viewport drag release, but ignore drags inside Hypershade / Node Editor."""
    if _is_non_viewport_editor_focused():
        return
    _invalidate_shadows()


def _invalidate_lights_only(*_):
    """Non-blocking light-only invalidation (light add/delete/undo): refreshes C++ light scan & resets samples
    without blocking on waitIdle() or forcing full geometry/bucket rebuilds."""
    _pause_rtx_refine(160)
    if _library is not None:
        if hasattr(_library, 'rp_toon_invalidate_lights'):
            _library.rp_toon_invalidate_lights()
        else:
            _library.rp_toon_invalidate_shadows()
            if hasattr(_library, 'rp_toon_rtx_reset_samples'):
                _library.rp_toon_rtx_reset_samples()
        try:
            from . import post_process
            post_process.sync_from_scene(refresh_window=True)
        except Exception:
            pass
        _schedule_vp_refresh(25)


_last_proxy_sig = None
_proxy_members_dirty = False
_scene_extras_synced = False


# Live uses the same material slots and texture IDs as the preview even
# while all Maya panels are in ordinary VP2. Only defer panel cleanup.
_live_owner = None

def release_idle_gpu(*, keep_cpu_cache=False):
    if _live_owner is None:
        release_gpu(keep_cpu_cache=keep_cpu_cache)


def release_gpu(*_, keep_cpu_cache=False):
    """Release all GPU textures, shadow map, shaders, and caches (e.g. renderer switch / scene change)."""
    global _dirty, _watchers_stale, _next_tex_id, _next_udim_id, _tex_revision, _all_sgs_dirty, _geom_dirty, _last_include_maya_std, _sky_dirty
    global _last_proxy_sig, _scene_extras_synced, _active_udim_tile, _osl_scene_has_bindings
    _stop_rtx_fg_timer()
    _pause_rtx_refine(200)
    _osl_scene_has_bindings = False
    try:
        from . import osl_jit as _osl_jit
        _osl_jit.reset_active_jit()
        from . import osl_sources
        osl_sources.reset()
        _osl_uploaded.clear()
        _osl_messages.clear()
    except Exception:
        pass
    _dirty = True
    _watchers_stale = True
    _all_sgs_dirty = True
    _geom_dirty = True
    _sky_dirty = False
    _last_include_maya_std = False
    global _proxy_members_dirty
    _proxy_members_dirty = False
    _last_proxy_sig = None
    _scene_extras_synced = False
    _active_udim_tile = None
    _tex_cache.clear()
    _udim_cache.clear()
    _sync_udim_cache.clear()
    if not keep_cpu_cache:
        _file_raw_cache.clear()
        _axf_cache.clear()
    _subgraph_cache.clear()
    _sky_ibl_cache.clear()
    _sg_spec_cache.clear()
    _node_to_sgs.clear()
    _sg_upstream.clear()
    _xform_to_sgs.clear()
    _sg_xform_drivers.clear()
    _animated_sg_inputs.clear()
    _light_tex_nodes.clear()
    _live_hashes.clear()
    if _drag_filter:
        _drag_filter.stop()
        if _drag_filter.clicks:
            _drag_filter.clicks.reset()
    _channel_edits.clear()
    _edited_plugs.clear()
    _input_revisions.clear()
    _dirty_sgs.clear()
    _dirty_sgs_full.clear()
    _dirty_sgs_has_file.clear()
    _dirty_sgs_has_conn.clear()
    _active_sgs.clear()
    _sg_order.clear()
    _sg_to_bucket_idx.clear()
    _vertex_ramp_targets.clear()
    _last_sg_uv1_nodes.clear()
    _mesh_uv1_cache.clear()
    _clear_node_watches()
    _reset_cpp_sync_sig()
    _next_tex_id = 0
    _next_udim_id = 0
    _tex_revision += 1
    if _library is not None and hasattr(_library, 'rp_toon_release_gpu'):
        _library.rp_toon_release_gpu()
    elif _library is not None:
        _library.rp_toon_set_python_dirty(1)
        _library.rp_toon_invalidate_shadows()


def _scene_reset(*_):
    release_gpu()
    try:
        from . import post_process
        post_process.sync_from_scene(refresh_window=True)
    except Exception:
        pass


def _watch_single_obj(obj):
    """Incrementally attach attribute/set callbacks to one node if not already watched."""
    try:
        handle = om.MObjectHandle(obj)
        key = handle.hashCode()
        records = _watched_node_handles.get(key)
        if records:
            # A deleted node can remain alive on the Undo queue. It keeps
            # its callbacks, but a different node reusing its hash needs
            # its own. Never treat the hash alone as object identity.
            for prev, _ in records:
                if prev.isValid() and prev.object() == obj:
                    return
            _sg_snapshots.pop(key, None)
            for i in range(len(records) - 1, -1, -1):
                prev, ids = records[i]
                if not prev.isAlive():
                    _node_callbacks.difference_update(ids)
                    _remove_callbacks(ids)
                    del records[i]
        ids = [om.MNodeMessage.addAttributeChangedCallback(obj, _attr_changed)]
        _watched_node_handles.setdefault(key, []).append((handle, ids))
        try:
            if om.MFnDependencyNode(obj).typeName in _drag_types:
                ids.append(om.MNodeMessage.addNodeDirtyCallback(obj, _drag_input_dirty))
            if obj.hasFn(om.MFn.kShadingEngine):
                snap = _sg_real_members(obj)
                if snap is not None:
                    _sg_snapshots[key] = snap
                ids.append(om.MObjectSetMessage.addSetMembersModifiedCallback(obj, _on_sg_members_modified))
        finally:
            _node_callbacks.update(ids)
    except RuntimeError:
        pass


_LIGHT_NODE_TYPES = frozenset((
    'aiAreaLight', 'aiSkyDomeLight', 'aiMeshLight', 'aiPhotometricLight', 'spotLight', 'areaLight',
))
_MAYA_LIGHT_TYPES = frozenset((
    'pointLight', 'spotLight', 'directionalLight', 'areaLight',
))
_PROXY_INST_NODE_TYPES = frozenset((
    'aiStandIn', 'gpuCache', 'mayaUsdProxyShape', 'instancer', 'MASH_Waiter', 'MASH_Repro',
))


def _mark_proxy_change(node_type):
    global _proxy_members_dirty, _geom_dirty
    if node_type in ('aiStandIn', 'gpuCache', 'mayaUsdProxyShape'):
        _proxy_members_dirty = True
    else:
        _geom_dirty = True
    mark_dirty()


def _node_added(node, *_):
    global _watchers_stale, _all_sgs_dirty, _geom_dirty, _sky_dirty
    try:
        fn = om.MFnDependencyNode(node)
        t = fn.typeName
    except RuntimeError:
        _geom_dirty = True
        mark_dirty()
        _watchers_stale = True
        _all_sgs_dirty = True
        return
    if t == 'mesh':
        if _is_internal_preview_geom(node):
            return
        try:
            if om.MFnDagNode(node).isIntermediateObject:
                return
        except RuntimeError:
            pass
        # Adding a mesh does NOT invalidate cached ShadingEngine specs or shader watchers!
        _preview_members.observe(node)
        _pause_rtx_refine(350)
        _geom_dirty = True
        mark_dirty()
        return
    if t in _MAYA_LIGHT_TYPES:
        if _is_internal_preview_geom(node):
            return
        if t in _LIGHT_NODE_TYPES:
            _watch_single_obj(node)
        _invalidate_lights_only()
        return
    if t in _TOON_NODE_TYPES:
        if _is_internal_preview_geom(node):
            return
        _watch_single_obj(node)
        if t == 'aiSkyDomeLight':
            _sky_dirty = True
            mark_dirty()
            _invalidate_lights_only()
        elif t in _LIGHT_NODE_TYPES:
            # Adding an Arnold light does NOT change mesh geometry or shader buckets!
            _sky_dirty = True
            mark_dirty()
            _invalidate_lights_only()
        elif t in _PROXY_INST_NODE_TYPES:
            _preview_members.observe(node)
            _pause_rtx_refine(160)
            _mark_proxy_change(t)
        # Newly created shaders / shadingEngines / texture / utility nodes in Hypershade
        # are unassigned at creation time: just watch them and do NOT trigger sync/RTX rebuild
        # until they are actually assigned to a mesh or connected into an active shader!


def _node_removed(node, *_):
    global _branch_revision
    _branch_revision += 1
    global _watchers_stale, _all_sgs_dirty, _geom_dirty, _sky_dirty
    try:
        fn = om.MFnDependencyNode(node)
        t = fn.typeName
        nname = fn.name()
    except RuntimeError:
        _geom_dirty = True
        mark_dirty()
        _watchers_stale = True
        _all_sgs_dirty = True
        return
    if t == 'mesh':
        if _is_internal_preview_geom(node):
            return
        try:
            if om.MFnDagNode(node).isIntermediateObject:
                return
        except RuntimeError:
            pass
        _preview_members.observe(node)
        _pause_rtx_refine(160)
        _geom_dirty = True
        mark_dirty()
        return
    if t in _MAYA_LIGHT_TYPES:
        if _is_internal_preview_geom(node):
            return
        _invalidate_lights_only()
        return
    if t in _TOON_NODE_TYPES:
        if _is_internal_preview_geom(node):
            return
        if t == 'aiSkyDomeLight':
            _sky_dirty = True
            mark_dirty()
            _invalidate_lights_only()
        elif t in _LIGHT_NODE_TYPES:
            # Deleting an Arnold light does NOT touch mesh geometry or shader buckets: zero full sync!
            _sky_dirty = True
            mark_dirty()
            _invalidate_lights_only()
        elif t in _PROXY_INST_NODE_TYPES:
            _preview_members.observe(node)
            _pause_rtx_refine(160)
            _mark_proxy_change(t)
        elif nname in _light_tex_nodes:
            _light_tex_nodes.discard(nname)
            _sky_dirty = True
            mark_dirty()
            _schedule_sky_refresh()
        elif t == 'shadingEngine':
            if nname in _active_sgs:
                _dirty_sgs.add(nname)
                _dirty_sgs_full.add(nname)
                _dirty_sgs_has_file.add(nname)
                _dirty_sgs_has_conn.add(nname)
                _geom_dirty = True
                mark_dirty()
            else:
                _dirty_sgs.discard(nname)
                _dirty_sgs_full.discard(nname)
                _dirty_sgs_has_file.discard(nname)
                _dirty_sgs_has_conn.discard(nname)
        elif nname in _node_to_sgs:
            sgs = _node_to_sgs[nname]
            _dirty_sgs.update(sgs)
            _dirty_sgs_full.update(sgs)
            _dirty_sgs_has_file.update(sgs)
            _dirty_sgs_has_conn.update(sgs)
            if sgs & _active_sgs:
                mark_dirty()
        # Deleting unused shaders/textures in Hypershade causes zero viewport work!


_sg_snapshots = {}
_pending_sg_handles = []
_sg_flush_scheduled = False


def _is_internal_preview_geom(obj):
    from . import viewport
    return viewport._is_internal_preview_geom(obj)


def _sg_real_members(sg_obj):
    from . import viewport
    return viewport._sg_real_members(sg_obj)


def _sync_pending_sg_snapshots(consumed):
    """A scene scan already saw these assignments. Do not visit every face twice.

    Forget their old snapshots, so the next independent edit must be checked
    even if that edit is Undo. Notifications received during the scan stay queued.
    """
    for handle in _pending_sg_handles[:consumed]:
        try:
            _sg_snapshots.pop(handle.hashCode(), None)
        except RuntimeError:
            pass
    del _pending_sg_handles[:consumed]


def _invalidate_patched_sets(groups, *, live=False):
    if not groups:
        return
    from . import viewport
    viewport._invalidate_patched_targets(groups)
    if live:
        invalidate_queued_sets(groups, _pending_sg_handles, _sg_snapshots)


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
            if consume_invalidated_set(_sg_snapshots, key):
                changed = True
                continue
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
        global _geom_dirty
        _pause_rtx_refine(160)
        _geom_dirty = True
        mark_dirty()
        _schedule_vp_refresh(16)


def _on_sg_members_modified(sg_obj, *_):
    global _sg_flush_scheduled, _geom_dirty
    # Never call MFnSet.getMembers() synchronously inside addSetMembersModifiedCallback:
    # Maya fires this mid-`sets -e -fe`, and querying getMembers() here causes Maya to drop
    # per-face assignments on multi-shader meshes. Defer snapshot diffing until after `sets`.
    if cmds.about(batch=True):
        _geom_dirty = True
        mark_dirty()
        return
    try:
        _pending_sg_handles.append(om.MObjectHandle(sg_obj))
    except RuntimeError:
        _geom_dirty = True
        mark_dirty()
        return
    if not _sg_flush_scheduled:
        _sg_flush_scheduled = True
        utils.executeDeferred(_flush_sg_checks)


_SG_SHADER_PLUGS = frozenset((
    'surfaceShader', 'aiSurfaceShader', 'ai_surface_shader',
    'volumeShader', 'aiVolumeShader', 'displacementShader', 'aiDisplacementShader',
    'miMaterialShader', 'imageShader',
))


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
    is_conn = bool(msg & (om.MNodeMessage.kConnectionMade | om.MNodeMessage.kConnectionBroken))
    # Both ends receive made/broken callbacks. Only the consumer changes.
    # isDestination is already false after disconnect, so use the message bit.
    if is_conn and not (msg & om.MNodeMessage.kIncomingDirection):
        return
    attr_name = ''
    try:
        attr_name = plug.partialName(useLongNames=True).split('.')[0].split('[')[0]
        if is_conn:
            if attr_name == 'dagSetMembers' and _preview_members.om is not None:
                if other_plug is not None and not other_plug.isNull:
                    _preview_members.assignment(
                        other_plug.node(), om.MObjectHandle(plug.node()).hashCode(),
                        other_plug.partialName(useLongNames=True, useFullAttributePath=True),
                        bool(msg & om.MNodeMessage.kConnectionMade))
                else:
                    _preview_members.other_changes = True
            if attr_name in _IGNORED_CONN_ATTRS:
                return
        elif attr_name in _IGNORED_ATTRS:
            # Maya surfaceShader exposes editable color and transparency on its output plugs.
            if (not attr_name.startswith(('outColor', 'outTransparency'))
                    or om.MFnDependencyNode(plug.node()).typeName != 'surfaceShader'):
                return
        node_obj = plug.node()
        if om.MFnDependencyNode(node_obj).typeName == 'aiSkyDomeLight':
            # Intensity/exposure/rotation/castShadows are read live every frame in C++;
            # color/texture connection or visibility changes require instant Python IBL reload.
            if not is_conn and attr_name != 'visibility':
                return
        if node_obj.hasFn(om.MFn.kShadingEngine):
            # Ignore set membership (handled safely by _on_sg_members_modified) and non-shader
            # Hypershade UI/partition/materialInfo plugs on shadingEngines.
            if attr_name not in _SG_SHADER_PLUGS:
                return
        elif om.MFnDependencyNode(node_obj).typeName == 'objectSet':
            # Allow custom shader-driving controller attributes on objectSets (e.g. BrushStudio Sets),
            # while ignoring built-in set membership / UI attributes.
            if attr_name in _IGNORED_OBJECTSET_ATTRS:
                return
        elif om.MFnDependencyNode(node_obj).typeName == 'transform':
            # Allow custom shader-driving controller attributes on transform rigs (e.g. Post_CTRL),
            # and allow TRS/matrix/visibility edits on transforms whose worldMatrix/visibility
            # actually drives a shader (e.g. Brush Studio directional lights, place3dTexture parents).
            if not is_conn and attr_name in _IGNORED_TRANSFORM_ATTRS:
                tname = om.MFnDependencyNode(node_obj).name()
                if tname not in _xform_to_sgs or attr_name not in _XFORM_DRIVER_ATTRS:
                    return
    except Exception:
        pass
    global _watchers_stale, _geom_dirty, _sky_dirty
    try:
        node_obj = plug.node()
        fn_dep = om.MFnDependencyNode(node_obj)
        nname = fn_dep.name()
        ntype = fn_dep.typeName
        # Retain inactive bindings only across edits to material destinations.
        # A utility can still be edited while its output is disconnected.
        global _branch_revision
        if ntype == 'mesh' and attr_name in _MESH_DISP_ATTRS:
            _branch_revision += 1
        elif ntype != 'mesh':
            _input_revisions[nname] = _input_revisions.get(nname, 0) + 1
        if nname in _light_tex_nodes:
            _sky_dirty = True
            mark_dirty()
            _schedule_vp_refresh(16)
        if (not is_conn and _drag_filter and _drag_filter.timer.isActive()
                and ((ntype in _TOON_NODE_TYPES and ntype not in ('aiStandardSurface', 'standardSurface', 'aiStandardVolume'))
                     or (ntype in ('network', 'objectSet', 'transform', 'aiOslShader', 'aiBrushUnifiedShadow', 'aiMixShader', 'aiSwitch', 'aiAmbientOcclusion', 'aiCurvature')
                         and nname in _node_to_sgs)
                     or ((ntype in _MAYA_LIGHT_TYPES or ntype in _LIGHT_NODE_TYPES)
                         and nname in _node_to_sgs))):
            _note_drag(nname)
        if ntype == 'mesh':
            if attr_name not in _MESH_DISP_ATTRS:
                return
            sgs = _node_to_sgs.get(nname)
            if sgs:
                for sg in sgs:
                    _channel_edits.setdefault(sg, set()).add(nname)
                _dirty_sgs.update(sgs)
                _dirty_sgs_full.update(sgs)
                if sgs & _active_sgs:
                    mark_dirty()
                    _schedule_vp_refresh(16)
            return
        if node_obj.hasFn(om.MFn.kShadingEngine):
            _dirty_sgs.add(nname)
            _dirty_sgs_full.add(nname)
            _dirty_sgs_has_file.add(nname)
            _dirty_sgs_has_conn.add(nname)
            _edited_plugs.setdefault(nname, set()).add((nname, attr_name))
            if nname not in _active_sgs:
                # Unassigned shadingEngine (e.g. freshly created in Hypershade): skip viewport rebuild!
                return
            mark_dirty()
            if (ntype in ('network', 'objectSet', 'transform', 'aiOslShader', 'aiBrushUnifiedShadow', 'aiMixShader', 'aiSwitch')
                    or ntype in _MAYA_LIGHT_TYPES or ntype in _LIGHT_NODE_TYPES):
                _schedule_vp_refresh(16)
            else:
                _schedule_vp_refresh()
            return
        if nname in _node_to_sgs:
            sgs = _node_to_sgs[nname]
            _dirty_sgs.update(sgs)
            for sg in sgs:
                _channel_edits.setdefault(sg, set()).add(nname)
                _edited_plugs.setdefault(sg, set()).add((nname, attr_name))
            is_scalar_pbr_edit = (
                (not is_conn)
                and ntype in ('aiStandardSurface', 'aiStandardVolume')
                and attr_name in _SCALAR_PBR_ATTRS
                and (not plug.isDestination)
            )
            if not is_scalar_pbr_edit:
                _dirty_sgs_full.update(sgs)
                # A source replacement is not a scalar/colour edit. Do not patch a
                # previously compiled program onto a node with different bytecode.
                if (ntype in ('file', 'aiImage') or is_conn or
                        (ntype == 'aiOslShader' and (
                            attr_name.lower() in ('code', 'filename', 'shader', 'oslpath', 'file', 'shadername')
                            or plug.attribute().hasFn(om.MFn.kTypedAttribute)))):
                    _dirty_sgs_has_file.update(sgs)
                if is_conn:
                    _dirty_sgs_has_conn.update(sgs)
            affected = sgs & _active_sgs
            if not affected:
                # Node only feeds unassigned shadingEngines: skip viewport rebuild!
                return
            mark_dirty()
            if (ntype in ('network', 'objectSet', 'transform', 'aiOslShader', 'aiBrushUnifiedShadow', 'aiMixShader', 'aiSwitch')
                    or ntype in _MAYA_LIGHT_TYPES or ntype in _LIGHT_NODE_TYPES):
                _schedule_vp_refresh(16)
            else:
                _schedule_vp_refresh()
            return
        if ntype in _IMAGER_NODE_TYPES or (nname == 'defaultArnoldRenderOptions' and attr_name == 'imagers'):
            try:
                utils.executeDeferred(_sync_arnold_imagers)
                _schedule_vp_refresh(16)
            except Exception:
                pass
            return
        if ntype in _PROXY_INST_NODE_TYPES:
            if is_conn or attr_name in (
                'dso', 'useFrameExtension', 'frameNumber', 'frameOffset', 'overrideShaders',
                'cacheFileName', 'cacheGeomPath', 'filePath', 'primPath',
                'inputHierarchy', 'inputPoints', 'visibility', 'primaryVisibility', 'castsShadows',
            ):
                _preview_members.other_changes = True
                _mark_proxy_change(ntype)
                _schedule_vp_refresh(16)
            return
        if ntype in _LIGHT_NODE_TYPES:
            if is_conn and other_plug is not None and not other_plug.isNull:
                try:
                    o_obj = other_plug.node()
                    if not o_obj.hasFn(om.MFn.kMesh):
                        _watch_single_obj(o_obj)
                        _light_tex_nodes.add(om.MFnDependencyNode(o_obj).name())
                except Exception:
                    _watchers_stale = True
            if ntype == 'aiSkyDomeLight' or is_conn:
                _sky_dirty = True
                mark_dirty()
            _invalidate_lights_only()
            return
        if nname in _light_tex_nodes:
            if is_conn and other_plug is not None and not other_plug.isNull:
                try:
                    o_obj = other_plug.node()
                    _watch_single_obj(o_obj)
                    _light_tex_nodes.add(om.MFnDependencyNode(o_obj).name())
                except Exception:
                    _watchers_stale = True
            return
        if ntype in ('file', 'aiImage') and attr_name in ('fileTextureName', 'filename', 'colorSpace', 'uvTilingMode'):
            try:
                fut = cmds.listHistory(nname, future=True) or []
                for fn_d in fut:
                    if cmds.objExists(fn_d) and cmds.nodeType(fn_d) in ('aiSkyDomeLight', 'aiAreaLight', 'aiMeshLight', 'areaLight', 'spotLight', 'aiGobo'):
                        _light_tex_nodes.add(nname)
                        _sky_dirty = True
                        mark_dirty()
                        _schedule_vp_refresh()
                        return
            except Exception:
                pass
        # Brand-new / unassigned shader, texture, or utility node being created or wired in Hypershade:
        # ignore until it is connected into an active shader/SG (which fires on the active node too)
        # or assigned to a scene mesh!
        return
    except Exception:
        mark_dirty()
        if is_conn:
            _watchers_stale = True


def _remove_callbacks(cb_list):
    while cb_list:
        cid = cb_list.pop()
        try:
            om.MMessage.removeCallback(cid)
        except RuntimeError:
            pass


def _clear_node_watches():
    # Releasing a panel invalidates its graph. Removing just the handle
    # registry would stack another copy of each callback when reopened.
    _remove_callbacks(_node_callbacks)
    _watched_node_handles.clear()
    _sg_snapshots.clear()
    _pending_sg_handles.clear()


def _start_scene_callbacks():
    if _callbacks:
        return
    _install_live_drag()
    _callbacks.append(om.MDGMessage.addNodeAddedCallback(_node_added, 'dependNode'))
    _callbacks.append(om.MDGMessage.addNodeRemovedCallback(_node_removed, 'dependNode'))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeOpen, release_gpu))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeNew, release_gpu))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kAfterOpen, _scene_reset))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kAfterNew, _scene_reset))
    _callbacks.append(om.MEventMessage.addEventCallback('Undo', _invalidate_lights_only))
    _callbacks.append(om.MEventMessage.addEventCallback('Redo', _invalidate_lights_only))
    _callbacks.append(om.MEventMessage.addEventCallback('timeChanged', _on_time_changed))
    try:
        _callbacks.append(om.MConditionMessage.addConditionCallback('playingBack', _on_playback_mode_changed))
    except Exception:
        pass
    try:
        _callbacks.append(om.MEventMessage.addEventCallback('playbackModeChanged', _on_playback_mode_changed))
    except Exception:
        pass
    _callbacks.append(om.MEventMessage.addEventCallback('DragRelease', _on_drag_release_shadows))
    for ev in ('displayLayerVisibilityChanged', 'displayLayerChange', 'displayLayerManagerChange'):
        try:
            _callbacks.append(om.MEventMessage.addEventCallback(ev, _invalidate_shadows))
        except Exception:
            pass
    for ev in ('renderLayerChange', 'renderLayerManagerChange'):
        try:
            _callbacks.append(om.MEventMessage.addEventCallback(ev, mark_dirty))
        except Exception:
            pass


def _watch_toon_nodes():
    global _watchers_stale
    if not _node_callbacks:
        _sg_snapshots.clear()
        _watched_node_handles.clear()
    existing_types = set(cmds.allNodeTypes() or [])
    active_types = [t for t in _TOON_NODE_TYPES if t in existing_types]
    if active_types:
        names = cmds.ls(type=active_types) or []
        if names:
            sel = om.MSelectionList()
            for name in names:
                try:
                    sel.add(name)
                except RuntimeError:
                    continue
            for idx in range(sel.length()):
                try:
                    _watch_single_obj(sel.getDependNode(idx))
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
    if hasattr(lib, 'rp_toon_patch_members'):
        lib.rp_toon_patch_members.argtypes = [c.c_char_p, c.c_char_p]
        lib.rp_toon_patch_members.restype = c.c_int
    if hasattr(lib, 'rp_toon_patch_targets'):
        lib.rp_toon_patch_targets.argtypes = [c.c_int, c.c_char_p, c.c_char_p, c.c_char_p]
        lib.rp_toon_patch_targets.restype = c.c_int
    if hasattr(lib, 'rp_toon_pick_object'):
        lib.rp_toon_pick_object.argtypes = [c.c_char_p, c.c_void_p, c.c_int, c.c_int]
        lib.rp_toon_pick_object.restype = c.c_char_p
    lib.rp_toon_set_python_dirty.argtypes = [c.c_int]
    lib.rp_toon_set_python_dirty.restype = None
    lib.rp_toon_invalidate_shadows.argtypes = []
    lib.rp_toon_invalidate_shadows.restype = None
    if hasattr(lib, 'rp_toon_invalidate_transform'):
        lib.rp_toon_invalidate_transform.argtypes = [c.c_uint]
        lib.rp_toon_invalidate_transform.restype = None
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
    if hasattr(lib, 'rp_toon_clear_udim_sets'):
        lib.rp_toon_clear_udim_sets.argtypes = []
        lib.rp_toon_clear_udim_sets.restype = None
    if hasattr(lib, 'rp_toon_set_udim_set'):
        lib.rp_toon_set_udim_set.argtypes = [
            c.c_uint, c.c_int, c.c_int, c.c_int, c.c_int,
            c.POINTER(c.c_int), c.c_int, c.c_int,
        ]
        lib.rp_toon_set_udim_set.restype = c.c_int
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
    if hasattr(lib, 'rp_toon_set_last_bucket_pbr'):
        lib.rp_toon_set_last_bucket_pbr.argtypes = [
            c.c_float, c.c_float, c.c_float, c.c_float,
            c.c_float, c.c_float, c.c_float, c.POINTER(c.c_float),
            c.c_float, c.c_float, c.POINTER(c.c_float),
            c.c_float, c.c_int, c.c_int, c.c_float, c.c_int,
        ]
        lib.rp_toon_set_last_bucket_pbr.restype = None
    if hasattr(lib, 'rp_toon_set_last_bucket_rtx_detail'):
        lib.rp_toon_set_last_bucket_rtx_detail.argtypes = [c.c_int, c.c_int, c.c_int, c.c_int, c.c_float]
        lib.rp_toon_set_last_bucket_rtx_detail.restype = None
    if hasattr(lib, 'rp_toon_set_last_bucket_pbr_trans_sss'):
        lib.rp_toon_set_last_bucket_pbr_trans_sss.argtypes = [
            c.c_float, c.POINTER(c.c_float), c.c_float, c.POINTER(c.c_float),
            c.c_float, c.c_float, c.c_int,
            c.POINTER(c.c_float), c.c_float, c.c_float, c.c_int, c.c_int,
        ]
        lib.rp_toon_set_last_bucket_pbr_trans_sss.restype = None
    if hasattr(lib, 'rp_toon_set_last_bucket_pbr_optics'):
        lib.rp_toon_set_last_bucket_pbr_optics.argtypes = [c.c_float, c.c_float, c.c_float]
        lib.rp_toon_set_last_bucket_pbr_optics.restype = None
    if hasattr(lib, 'rp_toon_set_last_bucket_displacement'):
        lib.rp_toon_set_last_bucket_displacement.argtypes = [c.c_int, c.c_float, c.c_int]
        lib.rp_toon_set_last_bucket_displacement.restype = None
    if hasattr(lib, 'rp_toon_set_last_bucket_osl'):
        lib.rp_toon_set_last_bucket_osl.argtypes = [c.c_int]
        lib.rp_toon_set_last_bucket_osl.restype = None
    if hasattr(lib, 'rp_toon_set_osl_data'):
        lib.rp_toon_set_osl_data.argtypes = [
            c.c_void_p, c.c_int,
            c.POINTER(c.c_float), c.c_int,
            c.POINTER(c.c_float), c.c_int,
            c.c_void_p, c.c_int,
            c.c_void_p, c.c_int,
            c.c_void_p, c.c_int,
        ]
        lib.rp_toon_set_osl_data.restype = None
    if hasattr(lib, 'rp_toon_set_osl_jit_dxil'):
        lib.rp_toon_set_osl_jit_dxil.argtypes = [c.c_void_p, c.c_int, c.c_uint64]
        lib.rp_toon_set_osl_jit_dxil.restype = None
    if hasattr(lib, 'rp_toon_set_last_bucket_rtx_proj_extras'):
        lib.rp_toon_set_last_bucket_rtx_proj_extras.argtypes = [
            c.c_int, c.c_int, c.c_int,
            c.POINTER(c.c_float), c.POINTER(c.c_float), c.POINTER(c.c_float),
            c.POINTER(c.c_int), c.POINTER(c.c_int), c.POINTER(c.c_int),
            c.POINTER(c.c_uint), c.POINTER(c.c_float),
        ]
        lib.rp_toon_set_last_bucket_rtx_proj_extras.restype = None
    if hasattr(lib, 'rp_toon_set_sky_ibl'):
        lib.rp_toon_set_sky_ibl.argtypes = [c.c_int, c.c_int, c.c_float, c.POINTER(c.c_float)]
        lib.rp_toon_set_sky_ibl.restype = None
    if hasattr(lib, 'rp_toon_pbr_light_count'):
        lib.rp_toon_pbr_light_count.argtypes = []
        lib.rp_toon_pbr_light_count.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_rtx_enabled'):
        lib.rp_toon_set_rtx_enabled.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_enabled.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_enabled'):
        lib.rp_toon_get_rtx_enabled.argtypes = []
        lib.rp_toon_get_rtx_enabled.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_rtx_selection_highlight'):
        lib.rp_toon_set_rtx_selection_highlight.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_selection_highlight.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_selection_highlight'):
        lib.rp_toon_get_rtx_selection_highlight.argtypes = []
        lib.rp_toon_get_rtx_selection_highlight.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_dof_enabled'):
        lib.rp_toon_set_dof_enabled.argtypes = [c.c_int]
        lib.rp_toon_set_dof_enabled.restype = None
    if hasattr(lib, 'rp_toon_get_dof_enabled'):
        lib.rp_toon_get_dof_enabled.argtypes = []
        lib.rp_toon_get_dof_enabled.restype = c.c_int
    if hasattr(lib, 'rp_toon_get_dof_status'):
        lib.rp_toon_get_dof_status.argtypes = []
        lib.rp_toon_get_dof_status.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_set_post_process'):
        lib.rp_toon_set_post_process.argtypes = [c.POINTER(c.c_float), c.c_int]
        lib.rp_toon_set_post_process.restype = None
    if hasattr(lib, 'rp_toon_set_outline_targets'):
        lib.rp_toon_set_outline_targets.argtypes = [c.c_char_p]
        lib.rp_toon_set_outline_targets.restype = None
    if hasattr(lib, 'rp_toon_set_outline_sets'):
        lib.rp_toon_set_outline_sets.argtypes = [c.c_int, c.POINTER(c.c_float), c.c_char_p]
        lib.rp_toon_set_outline_sets.restype = None
    if hasattr(lib, 'rp_toon_get_post_process_status'):
        lib.rp_toon_get_post_process_status.argtypes = []
        lib.rp_toon_get_post_process_status.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_set_rtx_sky_env'):
        lib.rp_toon_set_rtx_sky_env.argtypes = [c.c_int, c.c_int, c.c_void_p]
        lib.rp_toon_set_rtx_sky_env.restype = None
    if hasattr(lib, 'rp_toon_set_rtx_settings'):
        lib.rp_toon_set_rtx_settings.argtypes = [c.c_int, c.c_int, c.c_int, c.c_int, c.c_int, c.c_int, c.c_int]
        lib.rp_toon_set_rtx_settings.restype = None
    if hasattr(lib, 'rp_toon_rtx_available'):
        lib.rp_toon_rtx_available.argtypes = []
        lib.rp_toon_rtx_available.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_rtx_denoise_mode'):
        lib.rp_toon_set_rtx_denoise_mode.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_denoise_mode.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_denoise_mode'):
        lib.rp_toon_get_rtx_denoise_mode.argtypes = []
        lib.rp_toon_get_rtx_denoise_mode.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_oidn_status'):
        lib.rp_toon_rtx_oidn_status.argtypes = []
        lib.rp_toon_rtx_oidn_status.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_oidn_info'):
        lib.rp_toon_rtx_oidn_info.argtypes = []
        lib.rp_toon_rtx_oidn_info.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_set_rtx_upscaler'):
        lib.rp_toon_set_rtx_upscaler.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_upscaler.restype = None
        lib.rp_toon_rtx_upscaler_status.argtypes = []
        lib.rp_toon_rtx_upscaler_status.restype = c.c_int
        lib.rp_toon_rtx_upscaler_info.argtypes = []
        lib.rp_toon_rtx_upscaler_info.restype = c.c_char_p
        lib.rp_toon_rtx_fsr_fg_presented.argtypes = []
        lib.rp_toon_rtx_fsr_fg_presented.restype = c.c_uint64
    if hasattr(lib, 'rp_toon_set_rtx_dlss_mode'):
        lib.rp_toon_set_rtx_dlss_mode.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_dlss_mode.restype = None
    if hasattr(lib, 'rp_toon_set_rtx_vol_fog'):
        lib.rp_toon_set_rtx_vol_fog.argtypes = [
            c.c_int, c.c_float, c.c_float, c.c_float,
            c.c_float, c.c_float, c.c_float, c.c_float, c.c_int,
        ]
        lib.rp_toon_set_rtx_vol_fog.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_vol_fog_active'):
        lib.rp_toon_get_rtx_vol_fog_active.argtypes = []
        lib.rp_toon_get_rtx_vol_fog_active.restype = c.c_int
    if hasattr(lib, 'rp_toon_clear_light_gobos'):
        lib.rp_toon_clear_light_gobos.argtypes = []
        lib.rp_toon_clear_light_gobos.restype = None
    if hasattr(lib, 'rp_toon_set_light_gobo'):
        lib.rp_toon_set_light_gobo.argtypes = [c.c_char_p, c.c_int, c.c_float]
        lib.rp_toon_set_light_gobo.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_dlss_mode'):
        lib.rp_toon_get_rtx_dlss_mode.argtypes = []
        lib.rp_toon_get_rtx_dlss_mode.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_dlss_status'):
        lib.rp_toon_rtx_dlss_status.argtypes = []
        lib.rp_toon_rtx_dlss_status.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_dlss_info'):
        lib.rp_toon_rtx_dlss_info.argtypes = []
        lib.rp_toon_rtx_dlss_info.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_rtx_dlss_rr_status'):
        lib.rp_toon_rtx_dlss_rr_status.argtypes = []
        lib.rp_toon_rtx_dlss_rr_status.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_rtx_dlss_fg_mode'):
        lib.rp_toon_set_rtx_dlss_fg_mode.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_dlss_fg_mode.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_dlss_fg_mode'):
        lib.rp_toon_get_rtx_dlss_fg_mode.argtypes = []
        lib.rp_toon_get_rtx_dlss_fg_mode.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_dlss_fg_status'):
        lib.rp_toon_rtx_dlss_fg_status.argtypes = []
        lib.rp_toon_rtx_dlss_fg_status.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_dlss_fg_max_mult'):
        lib.rp_toon_rtx_dlss_fg_max_mult.argtypes = []
        lib.rp_toon_rtx_dlss_fg_max_mult.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_dlss_fg_active_mult'):
        lib.rp_toon_rtx_dlss_fg_active_mult.argtypes = []
        lib.rp_toon_rtx_dlss_fg_active_mult.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_dlss_fg_info'):
        lib.rp_toon_rtx_dlss_fg_info.argtypes = []
        lib.rp_toon_rtx_dlss_fg_info.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_rtx_gpu_name'):
        lib.rp_toon_rtx_gpu_name.argtypes = []
        lib.rp_toon_rtx_gpu_name.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_rtx_gpu_series'):
        lib.rp_toon_rtx_gpu_series.argtypes = []
        lib.rp_toon_rtx_gpu_series.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_reset_samples'):
        lib.rp_toon_rtx_reset_samples.argtypes = []
        lib.rp_toon_rtx_reset_samples.restype = None
    if hasattr(lib, 'rp_toon_rtx_fg_on_playback_stop'):
        lib.rp_toon_rtx_fg_on_playback_stop.argtypes = []
        lib.rp_toon_rtx_fg_on_playback_stop.restype = None
    if hasattr(lib, 'rp_toon_rtx_fg_has_pending'):
        lib.rp_toon_rtx_fg_has_pending.argtypes = []
        lib.rp_toon_rtx_fg_has_pending.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_fg_due'):
        lib.rp_toon_rtx_fg_due.argtypes = []
        lib.rp_toon_rtx_fg_due.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_fg_next_delay_ms'):
        lib.rp_toon_rtx_fg_next_delay_ms.argtypes = []
        lib.rp_toon_rtx_fg_next_delay_ms.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_fg_stats'):
        lib.rp_toon_rtx_fg_stats.argtypes = []
        lib.rp_toon_rtx_fg_stats.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_debug_force_playback'):
        lib.rp_toon_debug_force_playback.argtypes = [c.c_int]
        lib.rp_toon_debug_force_playback.restype = None
    if hasattr(lib, 'rp_toon_rtx_proxy_begin'):
        lib.rp_toon_rtx_proxy_begin.argtypes = []
        lib.rp_toon_rtx_proxy_begin.restype = None
    if hasattr(lib, 'rp_toon_rtx_proxy_reuse_asset'):
        lib.rp_toon_rtx_proxy_reuse_asset.argtypes = [c.c_char_p]
        lib.rp_toon_rtx_proxy_reuse_asset.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_proxy_add_asset'):
        lib.rp_toon_rtx_proxy_add_asset.argtypes = [
            c.c_char_p,
            c.c_int, c.c_void_p,
            c.c_int, c.c_void_p, c.c_void_p,
            c.c_int, c.c_void_p, c.c_void_p,
            c.c_int, c.c_void_p,
        ]
        lib.rp_toon_rtx_proxy_add_asset.restype = None
    if hasattr(lib, 'rp_toon_rtx_proxy_add_node'):
        lib.rp_toon_rtx_proxy_add_node.argtypes = [c.c_char_p, c.c_char_p, c.c_char_p, c.c_int]
        lib.rp_toon_rtx_proxy_add_node.restype = None
    if hasattr(lib, 'rp_toon_rtx_proxy_end'):
        lib.rp_toon_rtx_proxy_end.argtypes = []
        lib.rp_toon_rtx_proxy_end.restype = None
    if hasattr(lib, 'rp_toon_invalidate_lights'):
        lib.rp_toon_invalidate_lights.argtypes = []
        lib.rp_toon_invalidate_lights.restype = None
    if hasattr(lib, 'rp_toon_flush_panel_events'):
        lib.rp_toon_flush_panel_events.argtypes = []
        lib.rp_toon_flush_panel_events.restype = None
    if hasattr(lib, 'rp_toon_set_lights_off_mode'):
        lib.rp_toon_set_lights_off_mode.argtypes = [c.c_int]
        lib.rp_toon_set_lights_off_mode.restype = None
    if hasattr(lib, 'rp_toon_get_lights_off_mode'):
        lib.rp_toon_get_lights_off_mode.argtypes = []
        lib.rp_toon_get_lights_off_mode.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_lines_before_effects'):
        lib.rp_toon_set_lines_before_effects.argtypes = [c.c_int]
        lib.rp_toon_set_lines_before_effects.restype = None
    if hasattr(lib, 'rp_toon_get_lines_before_effects'):
        lib.rp_toon_get_lines_before_effects.argtypes = []
        lib.rp_toon_get_lines_before_effects.restype = c.c_int
    if hasattr(lib, 'rp_toon_is_panel_suspended'):
        lib.rp_toon_is_panel_suspended.argtypes = [c.c_char_p]
        lib.rp_toon_is_panel_suspended.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_active'):
        lib.rp_toon_rtx_active.argtypes = []
        lib.rp_toon_rtx_active.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_rtx_dynamic_res'):
        lib.rp_toon_set_rtx_dynamic_res.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_dynamic_res.restype = None
    if hasattr(lib, 'rp_toon_set_rtx_smooth_mesh'):
        lib.rp_toon_set_rtx_smooth_mesh.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_smooth_mesh.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_smooth_mesh'):
        lib.rp_toon_get_rtx_smooth_mesh.argtypes = []
        lib.rp_toon_get_rtx_smooth_mesh.restype = c.c_int
    if hasattr(lib, 'rp_toon_resample_place2d'):
        lib.rp_toon_resample_place2d.argtypes = [
            c.c_void_p, c.c_int, c.c_int,
            c.c_void_p, c.c_int, c.c_int,
            c.c_float, c.c_float, c.c_float, c.c_float,
            c.c_float, c.c_float, c.c_int, c.c_int,
        ]
        lib.rp_toon_resample_place2d.restype = None
    if hasattr(lib, 'rp_toon_blend_layer'):
        lib.rp_toon_blend_layer.argtypes = [
            c.c_void_p, c.c_int, c.c_int,
            c.c_void_p, c.c_int, c.c_int,
            c.c_float, c.c_float, c.c_float,
            c.c_void_p, c.c_int, c.c_int, c.c_int,
            c.c_float, c.c_int, c.c_int,
        ]
        lib.rp_toon_blend_layer.restype = None
    if hasattr(lib, 'rp_toon_remap_hsv_rgba'):
        lib.rp_toon_remap_hsv_rgba.argtypes = [
            c.c_void_p, c.c_void_p, c.c_int,
            c.c_float, c.c_float, c.c_float, c.c_float,
            c.c_void_p, c.c_void_p, c.c_void_p,
        ]
        lib.rp_toon_remap_hsv_rgba.restype = None
    if hasattr(lib, 'rp_toon_remap_hsv_rgb'):
        lib.rp_toon_remap_hsv_rgb.argtypes = [
            c.c_void_p, c.c_void_p, c.c_int,
            c.c_float, c.c_float, c.c_float, c.c_float,
            c.c_void_p, c.c_void_p, c.c_void_p,
        ]
        lib.rp_toon_remap_hsv_rgb.restype = None
    if hasattr(lib, 'rp_toon_filter_proxy_paths'):
        lib.rp_toon_filter_proxy_paths.argtypes = [c.c_char_p]
        lib.rp_toon_filter_proxy_paths.restype = c.c_int
    if hasattr(lib, 'rp_toon_scan_scene_meshes'):
        lib.rp_toon_scan_scene_meshes.argtypes = []
        lib.rp_toon_scan_scene_meshes.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_remap_value_rgba'):
        lib.rp_toon_remap_value_rgba.argtypes = [
            c.c_void_p, c.c_void_p, c.c_int,
            c.c_int, c.c_int, c.c_float, c.c_float,
            c.c_float, c.c_float, c.c_float, c.c_float,
            c.c_void_p,
        ]
        lib.rp_toon_remap_value_rgba.restype = None
    if hasattr(lib, 'rp_toon_decode_u8_rgba'):
        lib.rp_toon_decode_u8_rgba.argtypes = [
            c.c_void_p, c.c_int, c.c_int, c.c_int,
            c.c_void_p, c.c_int, c.c_int,
        ]
        lib.rp_toon_decode_u8_rgba.restype = None
    if hasattr(lib, 'rp_toon_preinit_rtx_async'):
        lib.rp_toon_preinit_rtx_async.argtypes = [c.c_char_p]
        lib.rp_toon_preinit_rtx_async.restype = None
    if hasattr(lib, 'rp_toon_rtx_compile_status'):
        lib.rp_toon_rtx_compile_status.argtypes = [c.POINTER(c.c_int), c.POINTER(c.c_int), c.POINTER(c.c_int)]
        lib.rp_toon_rtx_compile_status.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_compile_stage'):
        lib.rp_toon_rtx_compile_stage.argtypes = []
        lib.rp_toon_rtx_compile_stage.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_begin_material_update'):
        lib.rp_toon_begin_material_update.argtypes = [c.c_int]
        lib.rp_toon_begin_material_update.restype = c.c_int
    if hasattr(lib, 'rp_toon_end_materials_only'):
        lib.rp_toon_end_materials_only.argtypes = []
        lib.rp_toon_end_materials_only.restype = c.c_int
    if hasattr(lib, 'rp_toon_get_rtx_dynamic_res'):
        lib.rp_toon_get_rtx_dynamic_res.argtypes = []
        lib.rp_toon_get_rtx_dynamic_res.restype = c.c_int
    if hasattr(lib, 'rp_toon_wave_mode'):
        lib.rp_toon_wave_mode.argtypes = [c.c_uint]
        lib.rp_toon_wave_mode.restype = None
    if hasattr(lib, 'rp_toon_set_playback_overlap'):
        lib.rp_toon_set_playback_overlap.argtypes = [c.c_int]
        lib.rp_toon_set_playback_overlap.restype = None
    if hasattr(lib, 'rp_toon_set_playback_mode'):
        lib.rp_toon_set_playback_mode.argtypes = [c.c_int]
        lib.rp_toon_set_playback_mode.restype = None
    if hasattr(lib, 'rp_toon_set_playback_performance'):
        lib.rp_toon_set_playback_performance.argtypes = [c.c_int]
        lib.rp_toon_set_playback_performance.restype = None
        lib.rp_toon_playback_cache_info.argtypes = []
        lib.rp_toon_playback_cache_info.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_set_rtx_orbit_boost'):
        lib.rp_toon_set_rtx_orbit_boost.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_orbit_boost.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_orbit_boost'):
        lib.rp_toon_get_rtx_orbit_boost.argtypes = []
        lib.rp_toon_get_rtx_orbit_boost.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_last_render_ms'):
        lib.rp_toon_rtx_last_render_ms.argtypes = []
        lib.rp_toon_rtx_last_render_ms.restype = c.c_double
    if hasattr(lib, 'rp_toon_debug_force_interaction'):
        lib.rp_toon_debug_force_interaction.argtypes = [c.c_int]
        lib.rp_toon_debug_force_interaction.restype = None
    if hasattr(lib, 'rp_toon_rtx_has_async_ready'):
        lib.rp_toon_rtx_has_async_ready.argtypes = []
        lib.rp_toon_rtx_has_async_ready.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_is_async_busy'):
        lib.rp_toon_rtx_is_async_busy.argtypes = []
        lib.rp_toon_rtx_is_async_busy.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_has_pending_edit'):
        lib.rp_toon_rtx_has_pending_edit.argtypes = []
        lib.rp_toon_rtx_has_pending_edit.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_rtx_async_decoupled'):
        lib.rp_toon_set_rtx_async_decoupled.argtypes = [c.c_int]
        lib.rp_toon_set_rtx_async_decoupled.restype = None
    if hasattr(lib, 'rp_toon_get_rtx_async_decoupled'):
        lib.rp_toon_get_rtx_async_decoupled.argtypes = []
        lib.rp_toon_get_rtx_async_decoupled.restype = c.c_int
    if hasattr(lib, 'rp_toon_rtx_last_reprojected'):
        lib.rp_toon_rtx_last_reprojected.argtypes = []
        lib.rp_toon_rtx_last_reprojected.restype = c.c_int
    if hasattr(lib, 'rp_toon_set_rtx_imager_params'):
        lib.rp_toon_set_rtx_imager_params.argtypes = [
            c.c_int, c.c_float, c.c_float, c.c_float, c.c_float, c.c_void_p,
        ]
        lib.rp_toon_set_rtx_imager_params.restype = None
    if hasattr(lib, 'rp_toon_rtx_samples'):
        lib.rp_toon_rtx_samples.argtypes = []
        lib.rp_toon_rtx_samples.restype = c.c_uint
    if hasattr(lib, 'rp_toon_rtx_last_error'):
        lib.rp_toon_rtx_last_error.argtypes = []
        lib.rp_toon_rtx_last_error.restype = c.c_char_p
    if hasattr(lib, 'rp_toon_rtx_reset'):
        lib.rp_toon_rtx_reset.argtypes = []
        lib.rp_toon_rtx_reset.restype = None
    if hasattr(lib, 'rp_toon_rtx_needs_refine'):
        lib.rp_toon_rtx_needs_refine.argtypes = []
        lib.rp_toon_rtx_needs_refine.restype = c.c_int
    if hasattr(lib, 'rp_toon_load_rtx_sky_hdr'):
        lib.rp_toon_load_rtx_sky_hdr.argtypes = [c.c_char_p, c.POINTER(c.c_float)]
        lib.rp_toon_load_rtx_sky_hdr.restype = c.c_int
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
        _apply_rtx_options()
        _dirty = True
        _watchers_stale = True
        _start_scene_callbacks()
        if hasattr(lib, 'rp_ink_packet') and not cmds.about(batch=True):
            from . import rtx_ink
            rtx_ink.install(lib)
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
    from . import post_animation, osl_sources, osl_jit
    osl_jit.reset_active_jit()
    osl_sources.reset()
    post_animation.uninstall()
    import sys
    ink = sys.modules.get(__package__+'.rtx_ink')
    if ink:
        ink.uninstall()
    global _library, _plugin, _dirty, _watchers_stale, _next_tex_id, _next_udim_id, _active_udim_tile
    global _drag_filter, _playback_only
    _playback_only = False
    if _drag_filter:
        _drag_filter.stop()
        if _drag_filter.clicks:
            _drag_filter.clicks.reset()
        _drag_filter.deleteLater()
        _drag_filter = None
    _stop_rtx_fg_timer()
    _stop_rtx_compile_monitor()
    _remove_callbacks(_callbacks)
    _clear_node_watches()
    _tex_cache.clear()
    _udim_cache.clear()
    _sync_udim_cache.clear()
    _file_raw_cache.clear()
    _subgraph_cache.clear()
    _next_tex_id = 0
    _next_udim_id = 0
    _active_udim_tile = None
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


# --- Shader Graph Helpers (OpenMaya API 2.0 fast path) ---

def _om_dep(node):
    """Return cached MFnDependencyNode for node (20x faster than maya.cmds MEL queries)."""
    if not node:
        return None
    if _in_sync_eval:
        dep = _sync_dep_cache.get(node)
        if dep is not None:
            return dep
    try:
        sel = om.MSelectionList()
        sel.add(node)
        dep = om.MFnDependencyNode(sel.getDependNode(0))
        if _in_sync_eval:
            _sync_dep_cache[node] = dep
        return dep
    except Exception:
        return None


def _om_type(node):
    """Fast nodeType lookup via OpenMaya API 2.0 (falls back to cmds.nodeType)."""
    dep = _om_dep(node)
    if dep is not None:
        return dep.typeName
    try:
        return cmds.nodeType(node)
    except Exception:
        return ''


def _om_find_plug(node, attr):
    """Resolve simple or single-indexed attribute (e.g. 'inputs[0].color') via OpenMaya API 2.0."""
    dep = _om_dep(node)
    if dep is None:
        return None
    if '[' not in attr and '.' not in attr:
        try:
            if not dep.hasAttribute(attr):
                return None
            return dep.findPlug(attr, False)
        except Exception:
            return None
    try:
        parts = attr.split('.')
        p0 = parts[0]
        if '[' in p0:
            base, idx_s = p0.split('[', 1)
            idx = int(idx_s.rstrip(']'))
            if not dep.hasAttribute(base):
                return None
            plug = dep.findPlug(base, False).elementByLogicalIndex(idx)
        else:
            if not dep.hasAttribute(p0):
                return None
            plug = dep.findPlug(p0, False)
        for part in parts[1:]:
            if '[' in part:
                base, idx_s = part.split('[', 1)
                idx = int(idx_s.rstrip(']'))
                child_attr = dep.attribute(base)
                plug = plug.child(child_attr).elementByLogicalIndex(idx)
            else:
                child_attr = dep.attribute(part)
                plug = plug.child(child_attr)
        return plug
    except Exception:
        return None


def _attr_exists(node, attr):
    if '[' not in attr and '.' not in attr:
        dep = _om_dep(node)
        if dep is not None:
            try:
                return bool(dep.hasAttribute(attr))
            except Exception:
                pass
    else:
        if _om_find_plug(node, attr) is not None:
            return True
    try:
        return bool(cmds.objExists(f'{node}.{attr}'))
    except Exception:
        return False


def _get_float(node, attr, default=0.0):
    plug = _om_find_plug(node, attr)
    if plug is not None:
        try:
            if plug.isCompound and plug.numChildren() > 0:
                plug = plug.child(0)
            aobj = plug.attribute()
            if aobj.hasFn(om.MFn.kUnitAttribute):
                ut = om.MFnUnitAttribute(aobj).unitType()
                if ut == om.MFnUnitAttribute.kAngle:
                    return float(plug.asMAngle().asUnits(om.MAngle.kDegrees))
            return float(plug.asFloat())
        except Exception:
            pass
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
    plug = _om_find_plug(node, attr)
    if plug is not None:
        try:
            return bool(plug.asBool())
        except Exception:
            pass
    if not _attr_exists(node, attr):
        return bool(default)
    try:
        return bool(cmds.getAttr(f'{node}.{attr}'))
    except Exception:
        return bool(default)


def _get_rgb(node, attr, default=(0.0, 0.0, 0.0)):
    plug = _om_find_plug(node, attr)
    if plug is not None:
        try:
            if plug.isCompound and plug.numChildren() >= 3:
                return (
                    float(plug.child(0).asFloat()),
                    float(plug.child(1).asFloat()),
                    float(plug.child(2).asFloat()),
                )
        except Exception:
            pass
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
        plug = _om_find_plug(node, attr)
        if plug is not None:
            try:
                conns = plug.connectedTo(True, False)
                if conns:
                    src = conns[0]
                    return om.MFnDependencyNode(src.node()).name(), src.partialName(useLongNames=True)
                continue
            except Exception:
                pass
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
    if _in_sync_eval and _sync_acescg is not None:
        return _sync_acescg
    try:
        if not cmds.colorManagementPrefs(q=True, cmEnabled=True):
            return False
        rs = (cmds.colorManagementPrefs(q=True, renderingSpaceName=True) or '').lower()
        return 'acescg' in rs
    except Exception:
        return False


def _upload_texture_array(rgba_f32, cache_key, replace=False):
    """Upload an (H, W, 4) float32 RGBA array to C++ texture slot, deduplicated by key."""
    global _next_tex_id, _next_udim_id, _tex_revision
    if _library is None:
        return -1
    if _preview_cpu and not replace and id(rgba_f32) in _preview_slots:
        return _live_texture(('preview', *_preview_slots[id(rgba_f32)][1:]), rgba_f32)
    existing = _tex_cache.get(cache_key)
    if existing is not None and not replace:
        return existing[0]
    tex_id = existing[0] if existing else _next_tex_id
    if tex_id >= UDIM_TEX_ID_BASE:
        tex_id = 0
        _tex_cache.clear()
        _udim_cache.clear()
        _next_tex_id = 0
        _next_udim_id = 0
        if hasattr(_library, 'rp_toon_clear_udim_sets'):
            _library.rp_toon_clear_udim_sets()
    if existing is None:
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
    global _next_tex_id, _next_udim_id, _tex_revision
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
    if tex_id >= UDIM_TEX_ID_BASE:
        tex_id = 0
        _tex_cache.clear()
        _udim_cache.clear()
        _next_tex_id = 0
        _next_udim_id = 0
        if hasattr(_library, 'rp_toon_clear_udim_sets'):
            _library.rp_toon_clear_udim_sets()
    _next_tex_id = tex_id + 1
    rev = _tex_revision
    _tex_revision += 1

    u8 = np.ascontiguousarray(np.round(np.clip(mask_f32_2d, 0.0, 1.0) * 255.0).astype(np.uint8))
    h, w = u8.shape[0], u8.shape[1]
    _library.rp_toon_set_texture_r8(tex_id, u8.ctypes.data, w, h, rev)
    _tex_cache[cache_key] = (tex_id, rev)
    return tex_id


def _build_udim_grid(tile_tex_map):
    """Pack {(tu, tv): tex_id} into (min_u, min_v, cols, rows, flat_ids, fallback_id) or None."""
    valid = {
        (int(k[0]), int(k[1])): int(v)
        for k, v in (tile_tex_map or {}).items()
        if v is not None and 0 <= int(v) < UDIM_TEX_ID_BASE
    }
    if not valid:
        return None
    min_u = min(u for u, _ in valid)
    max_u = max(u for u, _ in valid)
    min_v = min(v for _, v in valid)
    max_v = max(v for _, v in valid)
    cols = max_u - min_u + 1
    rows = max_v - min_v + 1
    if cols <= 0 or rows <= 0 or cols > 64 or rows > 64:
        return None
    flat = [-1] * (cols * rows)
    for (tu, tv), tid in valid.items():
        flat[(tv - min_v) * cols + (tu - min_u)] = tid
    fallback_id = valid.get((0, 0), valid[min(valid.keys(), key=lambda kv: (kv[1], kv[0]))])
    return min_u, min_v, cols, rows, flat, fallback_id


def _upload_udim_set(tile_tex_map, cache_key):
    """Register a virtual UDIM texture set (>= 2048) mapping (tu, tv) tiles to bindless texture IDs."""
    global _next_udim_id
    if _library is None:
        return -1
    grid = _build_udim_grid(tile_tex_map)
    if grid is None:
        return -1
    min_u, min_v, cols, rows, flat, fallback_id = grid
    if cols == 1 and rows == 1 and min_u == 0 and min_v == 0:
        return flat[0]
    if not hasattr(_library, 'rp_toon_set_udim_set'):
        return fallback_id
    full_key = (min_u, min_v, cols, rows, tuple(flat), fallback_id)
    existing = _udim_cache.get(full_key)
    if existing is not None:
        return existing
    udim_idx = _next_udim_id
    if udim_idx >= MAX_UDIM_SETS:
        udim_idx = 0
        _udim_cache.clear()
        _next_udim_id = 0
        if hasattr(_library, 'rp_toon_clear_udim_sets'):
            _library.rp_toon_clear_udim_sets()
    _next_udim_id = udim_idx + 1
    arr = (c.c_int * len(flat))(*flat)
    vid = int(_library.rp_toon_set_udim_set(udim_idx, min_u, min_v, cols, rows, arr, len(flat), fallback_id))
    if vid < 0:
        return fallback_id
    _udim_cache[full_key] = vid
    return vid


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
        max_dim = 1024
        max_pixels = 1024 * 1024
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
        raw = np.frombuffer(qimg.constBits(), dtype=np.uint8, count=h * bpl)
        lib = _library
        if lib is not None and hasattr(lib, 'rp_toon_decode_u8_rgba'):
            out = np.empty((h, w, 4), dtype=np.float32)
            is_srgb = 1 if 'srgb' in cs else 0
            to_aces = 1 if (is_srgb and acescg and 'acescg' not in cs) else 0
            lib.rp_toon_decode_u8_rgba(
                raw.ctypes.data, int(w), int(h), int(bpl),
                out.ctypes.data, is_srgb, to_aces,
            )
            return out
        # Flip vertically to bottom-up OpenGL row order (matching MImage)
        u8 = raw.reshape((h, bpl))[::-1, :w * 4].reshape((h, w, 4))
        return _decode_u8_rgba_to_linear(u8, cs, acescg)
    except Exception:
        return None


_UDIM_TOKEN_RE = re.compile(r'(<UDIM(?::\d+)?>|%\(UDIM\)(?:0?\d+)?d|####)', re.IGNORECASE)
_UDIM_CONCRETE_RE = re.compile(r'(?<=[._\-/\\])(\d{4})(?=[._\-]|$)')


def _udim_number_to_uv(udim_num):
    """Convert Mari UDIM tile number (1001..1640+) to (tile_u, tile_v) or None if invalid."""
    n = int(udim_num)
    if n < 1001 or n > 9999:
        return None
    offset = n - 1001
    tu = offset % 10
    tv = offset // 10
    if tv >= 64:
        return None
    return (tu, tv)


def _resolve_existing_parent_dir(raw_path):
    """Resolve raw texture path (absolute or Maya workspace-relative) into (parent_dir, filename)."""
    norm = str(raw_path).replace('\\', '/')
    p = Path(norm)
    if p.parent.is_dir():
        return p.parent, p.name
    try:
        ws_root = cmds.workspace(q=True, rd=True) or ''
        if ws_root:
            for sub in ('', 'sourceimages'):
                cand = Path(ws_root) / sub / norm
                if cand.parent.is_dir():
                    return cand.parent, cand.name
    except Exception:
        pass
    return p.parent, p.name


def _scan_udim_tiles_for_path(raw_path, allow_concrete_tile=False):
    """Scan disk for all UDIM tiles matching raw_path. Returns dict[(tu, tv), full_path_str]."""
    if not raw_path:
        return {}
    parent_dir, fname = _resolve_existing_parent_dir(raw_path)
    m = _UDIM_TOKEN_RE.search(fname)
    if m is not None:
        prefix = fname[:m.start()]
        suffix = fname[m.end():]
    elif allow_concrete_tile:
        # Match last 4-digit >= 1001 token in filename (e.g. body_BaseColor.1001.exr or body_1021.png)
        matches = [cm for cm in _UDIM_CONCRETE_RE.finditer(fname) if _udim_number_to_uv(int(cm.group(1))) is not None]
        if not matches:
            return {}
        cm = matches[-1]
        prefix = fname[:cm.start(1)]
        suffix = fname[cm.end(1):]
    else:
        return {}
    if not parent_dir.is_dir():
        return {}
    pat = re.compile(r'^' + re.escape(prefix) + r'(\d{4})' + re.escape(suffix) + r'$', re.IGNORECASE)
    tiles = {}
    try:
        with os.scandir(str(parent_dir)) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                em = pat.match(entry.name)
                if em is None:
                    continue
                uv = _udim_number_to_uv(int(em.group(1)))
                if uv is not None:
                    tiles[uv] = str(Path(entry.path))
    except OSError:
        return {}
    return dict(sorted(tiles.items(), key=lambda kv: (kv[0][1], kv[0][0])))


def _is_udim_tile_dict_active(tiles):
    """True when tiles represent multi-tile UDIM or an offset non-(0,0) UDIM tile."""
    return bool(tiles) and (len(tiles) > 1 or any(tu != 0 or tv != 0 for (tu, tv) in tiles))


def _get_node_texture_path_and_cs(node):
    """Read (path_str, colorSpace_lower, uv_tiling_mode) from a Maya file or Arnold aiImage node."""
    path = ''
    cs = ''
    tiling_mode = 0
    try:
        dep = _om_dep(node)
        if dep is not None and dep.hasAttribute('fileTextureName'):
            path = dep.findPlug('fileTextureName', False).asString() or ''
            cs = (dep.findPlug('colorSpace', False).asString() if dep.hasAttribute('colorSpace') else '').lower()
            if dep.hasAttribute('uvTilingMode'):
                tiling_mode = int(dep.findPlug('uvTilingMode', False).asInt())
        elif dep is not None and dep.hasAttribute('filename'):
            path = dep.findPlug('filename', False).asString() or ''
            cs = (dep.findPlug('colorSpace', False).asString() if dep.hasAttribute('colorSpace') else '').lower()
        else:
            has_fn = cmds.attributeQuery('filename', node=node, exists=True)
            attr = 'filename' if has_fn else 'fileTextureName'
            path = cmds.getAttr(f'{node}.{attr}') or ''
            cs = (cmds.getAttr(f'{node}.colorSpace') or '').lower() if cmds.attributeQuery('colorSpace', node=node, exists=True) else ''
            if not has_fn and cmds.attributeQuery('uvTilingMode', node=node, exists=True):
                tiling_mode = int(cmds.getAttr(f'{node}.uvTilingMode') or 0)
    except Exception:
        pass
    return path, cs, tiling_mode


def _detect_udim_tiles(node):
    """Return cached dict[(tu, tv), path_str] of UDIM tiles for a file or aiImage node (empty if non-UDIM)."""
    if not node:
        return {}
    if _in_sync_eval and node in _sync_udim_cache:
        return _sync_udim_cache[node]
    path, _, tiling_mode = _get_node_texture_path_and_cs(node)
    allow_concrete = (tiling_mode == 3)
    tiles = _scan_udim_tiles_for_path(path, allow_concrete_tile=allow_concrete) if path else {}
    if _in_sync_eval:
        _sync_udim_cache[node] = tiles
    return tiles


def _resolve_node_tile_path(node, raw_path):
    """Resolve effective file path for node under the current _active_udim_tile context."""
    tiles = _detect_udim_tiles(node)
    if tiles:
        if _active_udim_tile is not None:
            return tiles.get(_active_udim_tile, '')
        return tiles.get((0, 0)) or tiles[min(tiles.keys(), key=lambda kv: (kv[1], kv[0]))]
    if not raw_path:
        return ''
    if _UDIM_TOKEN_RE.search(str(raw_path)):
        return ''
    return str(Path(raw_path))


def _collect_udim_tiles_in_subgraph(node, depth=0, visited=None):
    """Return sorted list of unique (tu, tv) UDIM tile coordinates used anywhere upstream of node."""
    if not node or depth > 10:
        return []
    if visited is None:
        visited = set()
    if node in visited:
        return []
    visited.add(node)
    dep = _om_dep(node)
    if dep is None:
        return []
    nt = dep.typeName
    if nt in ('file', 'aiImage'):
        tiles = _detect_udim_tiles(node)
        if _is_udim_tile_dict_active(tiles):
            return sorted(tiles.keys(), key=lambda kv: (kv[1], kv[0]))
        return []
    if nt in ('place2dTexture', 'place3dTexture', 'colorManagementGlobals', 'defaultColorMgtGlobals', 'samplerInfo', 'aiCurvature'):
        return []
    found = set()
    try:
        conns = cmds.listConnections(node, s=True, d=False) or []
    except Exception:
        conns = []
    for src in dict.fromkeys(conns):
        for t in _collect_udim_tiles_in_subgraph(src, depth + 1, visited):
            found.add(t)
    return sorted(found, key=lambda kv: (kv[1], kv[0]))


def _decode_float_rgba_to_linear(arr, cs, acescg):
    """Apply color space conversion to a float32 (H, W, 4) linear image read from EXR/HDR."""
    np.nan_to_num(arr, copy=False, nan=0.0, posinf=65504.0, neginf=0.0)
    if not cs or 'raw' in cs or 'data' in cs or 'acescg' in cs or 'aces2065' in cs:
        return arr
    if 'srgb' in cs or 'rec709' in cs or 'rec.709' in cs or 'rec_709' in cs:
        is_linear_cs = ('linear' in cs) or ('lin_' in cs) or ('scene-linear' in cs)
        if not is_linear_cs:
            rgb = np.maximum(arr[..., :3], np.float32(0.0))
            arr[..., :3] = np.where(
                rgb <= np.float32(0.04045),
                rgb / np.float32(12.92),
                np.power((rgb + np.float32(0.055)) / np.float32(1.055), np.float32(2.4)),
            )
        if acescg:
            m = _REC709_TO_ACESCG
            r = arr[..., 0].copy()
            g = arr[..., 1].copy()
            b = arr[..., 2].copy()
            arr[..., 0] = m[0, 0] * r + m[0, 1] * g + m[0, 2] * b
            arr[..., 1] = m[1, 0] * r + m[1, 1] * g + m[1, 2] * b
            arr[..., 2] = m[2, 0] * r + m[2, 1] * g + m[2, 2] * b
    return arr


def _downsample_float_hwc(raw, max_dim=1024):
    """Downsample an (H, W, C) float32 image cleanly in NumPy (box-filter when integer-divisible)."""
    h, w, ch = raw.shape
    max_pixels = max_dim * max_dim
    scale = 1.0
    if w > max_dim or h > max_dim:
        scale = min(scale, max_dim / float(max(w, h)))
    if (w * scale) * (h * scale) > max_pixels:
        scale = min(scale, math.sqrt(max_pixels / float(w * h)))
    if scale >= 0.999:
        return raw
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    if h % nh == 0 and w % nw == 0:
        fh = h // nh
        fw = w // nw
        return raw.reshape((nh, fh, nw, fw, ch)).mean(axis=(1, 3), dtype=np.float32)
    yi = np.linspace(0, h - 1, nh).astype(np.int32)
    xi = np.linspace(0, w - 1, nw).astype(np.int32)
    return raw[np.ix_(yi, xi)]


def _read_image_path_rgba(p_str, cs, acescg):
    """Read a concrete image file path into a cached (H, W, 4) float32 linear RGBA array (bottom-up for GL/DXR)."""
    import stat as _stat
    if not p_str:
        return None
    if _in_sync_eval and p_str in _sync_stat_cache:
        mtime = _sync_stat_cache[p_str]
        if mtime is None:
            return None
    else:
        try:
            st = os.stat(p_str)
            if not _stat.S_ISREG(st.st_mode):
                if _in_sync_eval:
                    _sync_stat_cache[p_str] = None
                return None
            mtime = st.st_mtime
            if _in_sync_eval:
                _sync_stat_cache[p_str] = mtime
        except OSError:
            if _in_sync_eval:
                _sync_stat_cache[p_str] = None
            return None

    cache_key = (os.path.normcase(os.path.normpath(p_str)), cs, mtime, acescg)
    cached = _file_raw_cache.get(cache_key)
    if cached is not None:
        return cached

    arr = _decode_image_worker(p_str, cs, acescg)
    if arr is not None:
        _file_raw_cache[cache_key] = arr
        return arr

    ext = os.path.splitext(p_str)[1].lower()
    if ext in ('.exr', '.hdr', '.tx', '.tif', '.tiff'):
        try:
            img_f = om.MImage()
            img_f.readFromFile(p_str, om.MImage.kFloat)
            w, h = img_f.getSize()
            depth_bytes = int(img_f.depth())
            ptr_f = img_f.floatPixels()
            if w > 0 and h > 0 and ptr_f and depth_bytes in (4, 8, 12, 16):
                n_ch = depth_bytes // 4
                buf_f = (c.c_float * (w * h * n_ch)).from_address(int(ptr_f))
                raw_f = np.frombuffer(buf_f, dtype=np.float32).reshape((h, w, n_ch))
                ds = _downsample_float_hwc(raw_f, max_dim=1024)
                nh, nw, _ = ds.shape
                arr = np.empty((nh, nw, 4), dtype=np.float32)
                if n_ch == 4:
                    arr[...] = ds
                elif n_ch == 3:
                    arr[..., :3] = ds
                    arr[..., 3] = 1.0
                elif n_ch == 2:
                    arr[..., :2] = ds
                    arr[..., 2] = 0.0
                    arr[..., 3] = 1.0
                else:
                    arr[..., 0] = ds[..., 0]
                    arr[..., 1] = ds[..., 0]
                    arr[..., 2] = ds[..., 0]
                    arr[..., 3] = 1.0
                arr = _decode_float_rgba_to_linear(arr, cs, acescg)
                _file_raw_cache[cache_key] = arr
                return arr
        except Exception:
            pass

    p = Path(p_str)
    try:
        img = om.MImage()
        img.readFromFile(str(p))
        w, h = img.getSize()
        if w <= 0 or h <= 0:
            return None
        max_dim = 1024
        max_pixels = 1024 * 1024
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


def _predecode_scene_textures(used_sgs=None):
    """Decode uncached file & aiImage textures (including all UDIM tiles) referenced by active shadingEngines in parallel."""
    import stat as _stat
    from concurrent.futures import ThreadPoolExecutor
    acescg = _is_acescg_workspace()
    if used_sgs:
        try:
            hist = cmds.listHistory(list(used_sgs), pruneDagObjects=True) or []
            file_nodes = [n for n in dict.fromkeys(hist) if cmds.nodeType(n) in ('file', 'aiImage')]
        except Exception:
            file_nodes = (cmds.ls(type='file') or []) + (cmds.ls(type='aiImage') or [])
    else:
        file_nodes = (cmds.ls(type='file') or []) + (cmds.ls(type='aiImage') or [])
    candidates = {}
    for fnode in file_nodes:
        try:
            path, cs, _ = _get_node_texture_path_and_cs(fnode)
            if not path:
                continue
            udim_tiles = _detect_udim_tiles(fnode)
            paths_to_load = list(udim_tiles.values()) if udim_tiles else [str(Path(path))]
            for p_str in paths_to_load:
                if not p_str or _UDIM_TOKEN_RE.search(p_str):
                    continue
                identity = os.path.normcase(os.path.normpath(p_str))
                candidates.setdefault(identity, (p_str, set()))[1].add(cs)
        except Exception:
            continue

    budget = work_budget_bytes()
    _file_raw_cache.set_limit(budget // 4)
    _subgraph_cache.set_limit(3 * budget // 8)
    _sync_eval_cache.set_limit(budget // 4)
    if not candidates:
        return True

    def inspect_path(item):
        identity, (path, color_spaces) = item
        try:
            st = os.stat(path)
            mtime = st.st_mtime if _stat.S_ISREG(st.st_mode) else None
        except OSError:
            mtime = None
        keys = [(identity, cs, mtime, acescg) for cs in sorted(color_spaces)]
        missing = [key for key in keys if key not in _file_raw_cache]
        sizes = estimate_texture(path) if mtime is not None and missing else (None, None)
        return path, mtime, keys, missing, sizes

    workers = min(16, max(8, os.cpu_count() or 8), len(candidates))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        metadata = list(pool.map(inspect_path, candidates.items()))

    # Limit speculative reads to pixels we can retain. The material extractor
    # reads any remaining textures on demand, including non-Qt formats.
    jobs = []
    available = _file_raw_cache.limit - _file_raw_cache.bytes_used
    total_output = 0
    for path, mtime, keys, missing, (work, output) in metadata:
        if _in_sync_eval:
            _sync_stat_cache[path] = mtime
        if mtime is None:
            continue
        reserved = output or (1024 * 1024 * 16)
        total_output += reserved * len(missing)
        for key in keys:
            if key not in missing:
                total_output += _file_raw_cache[key].nbytes
        if os.path.splitext(path)[1].lower() in ('.png', '.jpg', '.jpeg', '.bmp', '.tga', '.tif', '.tiff'):
            for key in missing:
                if reserved <= available:
                    jobs.append((key, path, work))
                    available -= reserved

    def decode(job):
        key, path, _ = job
        return _decode_image_worker(path, key[1], acescg)

    for job, arr in weighted_map(decode, jobs, lambda job: job[2], workers):
        if arr is not None:
            _file_raw_cache[job[0]] = arr
    return total_output <= _file_raw_cache.limit


def _file_exposure(node):
    ev = _get_float(node, 'exposure', 0.0)
    return ev if math.isfinite(ev) else 0.0


def _file_key(path, cs, placement, ev):
    # MtoA's image.multiply includes 2 ** file.exposure. Two Maya file nodes
    # can share the same bitmap and UVs with different exposure settings.
    key = ('file', path, cs, placement)
    return key + (ev,) if ev else key


def _placed_file_rgba(raw, placement, ev):
    arr = _apply_place2d_sample(raw, placement)
    if not ev:
        return arr
    # Placement may return a shared decoder buffer. Keep alpha and the
    # original linear pixels untouched, even for a second use of this file.
    result = arr.copy()
    result[..., :3] *= np.float32(2.0 ** max(-126., min(126., ev)))
    return result


def _read_file_texture_rgba(file_node):
    """Read a Maya file or Arnold aiImage node into a cached (H, W, 4) float32 linear RGBA array (UDIM-aware)."""
    path, cs, _ = _get_node_texture_path_and_cs(file_node)
    if not path:
        return None
    eff_path = _resolve_node_tile_path(file_node, path)
    if not eff_path:
        return None
    return _read_image_path_rgba(eff_path, cs, _is_acescg_workspace())


def _get_place2d_params(node):
    """Read connected place2dTexture transform parameters (repeatUV, offsetUV, rotateUV, rotateFrame, wrapUV)."""
    p2d, _ = _source_node(node, 'uvCoord')
    if not p2d or not cmds.objExists(p2d) or cmds.nodeType(p2d) != 'place2dTexture':
        return (1.0, 1.0, 0.0, 0.0, 0.0, 0.0, True, True)
    ru = _get_float(p2d, 'repeatU', 1.0)
    rv = _get_float(p2d, 'repeatV', 1.0)
    ou = _get_float(p2d, 'offsetU', 0.0)
    ov = _get_float(p2d, 'offsetV', 0.0)
    rot = _get_float(p2d, 'rotateUV', 0.0)
    rot_f = _get_float(p2d, 'rotateFrame', 0.0)
    wu = _get_bool(p2d, 'wrapU', True)
    wv = _get_bool(p2d, 'wrapV', True)
    return (ru, rv, ou, ov, rot, rot_f, wu, wv)


def _apply_place2d_sample(arr, params, out_w=None, out_h=None):
    """Resample an (H, W, 4) bottom-up RGBA texture through Maya place2dTexture repeat/offset/rotate."""
    if len(params) >= 8:
        ru, rv, ou, ov, rot, rot_f, wu, wv = params[:8]
    else:
        ru, rv, ou, ov, rot, wu, wv = params
        rot_f = 0.0
    if (abs(ru - 1.0) < 1e-5 and abs(rv - 1.0) < 1e-5 and abs(ou) < 1e-5 and abs(ov) < 1e-5
            and abs(rot) < 1e-5 and abs(rot_f) < 1e-5):
        if out_w is None or (arr.shape[1] == out_w and arr.shape[0] == out_h):
            return arr
    src_h, src_w = arr.shape[0], arr.shape[1]
    max_rep = max(abs(ru), abs(rv))
    max_cap = 2048 if max_rep >= 6.0 else 1024
    w = out_w or max(src_w, max_cap if max_rep > 2.0 else src_w)
    h = out_h or max(src_h, max_cap if max_rep > 2.0 else src_h)
    w = min(w, max_cap)
    h = min(h, max_cap)

    lib = _library
    if lib is not None and hasattr(lib, 'rp_toon_resample_place2d'):
        src_c = np.ascontiguousarray(arr, dtype=np.float32)
        dst = np.empty((h, w, 4), dtype=np.float32)
        lib.rp_toon_resample_place2d(
            src_c.ctypes.data, int(src_w), int(src_h),
            dst.ctypes.data, int(w), int(h),
            float(ru), float(rv), float(ou), float(ov),
            float(rot), float(rot_f), int(bool(wu)), int(bool(wv)),
        )
        return dst

    u = np.linspace(0.0, 1.0, w, endpoint=False, dtype=np.float32) + 0.5 / w
    v = np.linspace(0.0, 1.0, h, endpoint=False, dtype=np.float32) + 0.5 / h
    uu, vv = np.meshgrid(u, v)

    # Maya place2dTexture order: 1) rotateFrame around (0.5, 0.5), 2) repeatUV + offsetUV, 3) rotateUV
    if abs(rot_f) > 1e-5:
        rad_f = math.radians(rot_f)
        cf, sf = math.cos(rad_f), math.sin(rad_f)
        du, dv = uu - 0.5, vv - 0.5
        uu = du * cf - dv * sf + 0.5
        vv = du * sf + dv * cf + 0.5

    uu = uu * ru + ou
    vv = vv * rv + ov

    if abs(rot) > 1e-5:
        rad = math.radians(rot)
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


def _maya_ramp_noise_2d(uu, vv, noise_amp, noise_freq):
    """Fast pure-NumPy 2D Perlin gradient noise matching Arnold/MtoA ramp.noise/noiseFreq.

    MtoA translates Maya ramp.noise / ramp.noiseFreq into Arnold's noise shader
    (scale = 16 * noiseFreq, offset = 0.75, mode = scalar) feeding uv_transform.offset,
    which produces unipolar [0, +noise_amp] (mean ~0.5 * noise_amp) smooth Perlin blobs.
    """
    freq = np.float32(16.0 * max(0.0, float(noise_freq)))
    px = uu * freq + np.float32(0.75)
    py = vv * freq + np.float32(0.75)
    ix = np.floor(px).astype(np.int32)
    iy = np.floor(py).astype(np.int32)
    fx = px - ix
    fy = py - iy
    # Quintic Perlin fade: 6t^5 - 15t^4 + 10t^3
    sx = fx * fx * fx * (fx * (fx * np.float32(6.0) - np.float32(15.0)) + np.float32(10.0))
    sy = fy * fy * fy * (fy * (fy * np.float32(6.0) - np.float32(15.0)) + np.float32(10.0))

    # 16 unit-circle gradient directions for smooth isotropic Perlin noise
    _ang = np.arange(16, dtype=np.float32) * np.float32(2.0 * math.pi / 16.0)
    _gx = np.cos(_ang)
    _gy = np.sin(_ang)

    def _gdot(x, y, dx, dy):
        h = (x.astype(np.uint32) * np.uint32(374761393)) + (y.astype(np.uint32) * np.uint32(668265263))
        h = (h ^ (h >> np.uint32(13))) * np.uint32(1274126177)
        idx = (h ^ (h >> np.uint32(16))) & np.uint32(15)
        return _gx[idx] * dx + _gy[idx] * dy

    n00 = _gdot(ix, iy, fx, fy)
    n10 = _gdot(ix + 1, iy, fx - np.float32(1.0), fy)
    n01 = _gdot(ix, iy + 1, fx, fy - np.float32(1.0))
    n11 = _gdot(ix + 1, iy + 1, fx - np.float32(1.0), fy - np.float32(1.0))
    nx0 = n00 + (n10 - n00) * sx
    nx1 = n01 + (n11 - n01) * sx
    perlin = nx0 + (nx1 - nx0) * sy
    # Map Perlin [-0.707, +0.707] -> unipolar [0, 1] matching Arnold scalar noise (~[0.10..0.90], mean 0.5)
    n01_val = np.clip(np.float32(0.5) + np.float32(0.625) * perlin, np.float32(0.0), np.float32(1.0))
    return n01_val * np.float32(noise_amp)


def _eval_2d_maya_ramp_np(rtype, interp_mode, entries, p2d, rw, rh, u_wave=0.0, v_wave=0.0, noise_amp=0.0, noise_freq=0.5):
    """Evaluate a 2D Maya ramp analytically in NumPy with place2dTexture, uWave/vWave, noise, and exact Circular radius."""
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

    ru, rv, ou, ov, rot, rot_f, wu, wv = p2d
    has_wave = (abs(u_wave) > 1e-5 or abs(v_wave) > 1e-5)
    has_p2d = (abs(ru - 1.0) > 1e-5 or abs(rv - 1.0) > 1e-5 or
               abs(ou) > 1e-5 or abs(ov) > 1e-5 or
               abs(rot) > 1e-5 or abs(rot_f) > 1e-5)

    u_1d = np.linspace(0.0, 1.0, rw, endpoint=False, dtype=np.float32) + (0.5 / rw) if rw > 1 else np.array([0.5], dtype=np.float32)
    v_1d = np.linspace(0.0, 1.0, rh, endpoint=False, dtype=np.float32) + (0.5 / rh) if rh > 1 else np.array([0.5], dtype=np.float32)
    uu, vv = np.meshgrid(u_1d, v_1d)

    if has_p2d:
        # Maya place2dTexture order: 1) rotateFrame around (0.5, 0.5), 2) repeatUV + offsetUV, 3) rotateUV
        if abs(rot_f) > 1e-5:
            rad_f = math.radians(rot_f)
            cf, sf = math.cos(rad_f), math.sin(rad_f)
            du, dv = uu - 0.5, vv - 0.5
            uu = du * cf - dv * sf + 0.5
            vv = du * sf + dv * cf + 0.5
        uu = uu * ru + ou
        vv = vv * rv + ov
        if abs(rot) > 1e-5:
            rad = math.radians(rot)
            ca, sa = math.cos(rad), math.sin(rad)
            du, dv = uu - 0.5, vv - 0.5
            uu = du * ca - dv * sa + 0.5
            vv = du * sa + dv * ca + 0.5
        uu = np.mod(uu, 1.0) if wu else np.clip(uu, 0.0, 1.0)
        vv = np.mod(vv, 1.0) if wv else np.clip(vv, 0.0, 1.0)

    if has_wave:
        u_w = uu + np.float32(u_wave) * np.sin(vv * np.float32(2.0 * math.pi))
        v_w = vv + np.float32(v_wave) * np.sin(uu * np.float32(2.0 * math.pi))
        uu, vv = u_w, v_w

    if abs(noise_amp) > 1e-5:
        n_off = _maya_ramp_noise_2d(uu, vv, noise_amp, noise_freq)
        uu = np.mod(uu + n_off, np.float32(1.0)) if wu else np.clip(uu + n_off, np.float32(0.0), np.float32(1.0))
        vv = np.mod(vv + n_off, np.float32(1.0)) if wv else np.clip(vv + n_off, np.float32(0.0), np.float32(1.0))

    if rtype == 0:      # V Ramp
        coord = vv
    elif rtype == 1:    # U Ramp
        coord = uu
    elif rtype == 2:    # Diagonal
        coord = 0.5 * (uu + vv)
    elif rtype == 3:    # Radial
        coord = (np.arctan2(vv - 0.5, uu - 0.5) / (2.0 * math.pi)) % 1.0
    elif rtype == 5:    # Box Ramp
        coord = np.maximum(np.abs(uu - 0.5), np.abs(vv - 0.5)) * 2.0
    else:               # 4=Circular Ramp (Maya radius reaches 1.0 at corners: hypot(du,dv) * sqrt(2))
        coord = np.hypot(uu - 0.5, vv - 0.5) * np.float32(math.sqrt(2.0))

    coord = np.clip(coord, 0.0, 1.0)
    idx_f = np.clip(coord * 511.0, 0.0, 511.0).astype(np.int32)
    rgb = lut[idx_f]
    rgba = np.empty((rh, rw, 4), dtype=np.float32)
    rgba[..., :3] = rgb
    rgba[..., 3] = np.mean(rgb, axis=-1)
    return rgba


def _eval_2d_maya_ramp(ramp_node, w, h, lut_only=False):
    """Evaluate a 2D Maya ramp node into (H, W, 4) float32 RGBA (bottom-up v=0..1).

    Supports uWave, vWave, exact Circular Ramp radius, and fast pure-NumPy procedural noise.
    """
    rtype = int(_get_float(ramp_node, 'type', 0.0))
    interp_mode = int(_get_float(ramp_node, 'interpolation', 1.0))
    indices = cmds.getAttr(f'{ramp_node}.colorEntryList', multiIndices=True) or []
    entries = []
    for idx in indices:
        pos = _get_float(ramp_node, f'colorEntryList[{idx}].position', 0.0)
        col = _get_rgb(ramp_node, f'colorEntryList[{idx}].color', (0.0, 0.0, 0.0))
        entries.append((pos, col))
    entries.sort(key=lambda e: e[0])

    if lut_only:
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
                    if interp_mode == 2:
                        u = u * u
                    elif interp_mode == 3:
                        u = 1.0 - (1.0 - u) * (1.0 - u)
                    elif interp_mode == 4:
                        u = 0.5 * (1.0 - np.cos(u * math.pi))
                    ca_arr = np.asarray(ca, dtype=np.float32)
                    cb_arr = np.asarray(cb, dtype=np.float32)
                    lut[mask] = ca_arr[None, :] * (1.0 - u[:, None]) + cb_arr[None, :] * u[:, None]
        return lut

    u_wave = _get_float(ramp_node, 'uWave', 0.0)
    v_wave = _get_float(ramp_node, 'vWave', 0.0)
    noise_amp = _get_float(ramp_node, 'noise', 0.0)
    noise_freq = _get_float(ramp_node, 'noiseFreq', 0.5)
    p2d = _get_place2d_params(ramp_node)
    no_rot = (abs(p2d[4]) < 1e-4 and abs(p2d[5]) < 1e-4)
    has_2d_fx = (abs(u_wave) > 1e-5 or abs(v_wave) > 1e-5 or abs(noise_amp) > 1e-5)

    if rtype == 0 and no_rot and not has_2d_fx:
        rh, rw = min(h, 256), 1
    elif rtype == 1 and no_rot and not has_2d_fx:
        rh, rw = 1, min(w, 256)
    else:
        rh, rw = min(h, 256), min(w, 256)

    return _eval_2d_maya_ramp_np(
        rtype, interp_mode, entries, p2d, rw, rh,
        u_wave=u_wave, v_wave=v_wave, noise_amp=noise_amp, noise_freq=noise_freq,
    )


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


def _scalar_curve_lut(node, attr):
    """Build a 512-entry float32 LUT + identity flag for a Maya ramp/curve attribute (main thread)."""
    indices = cmds.getAttr(f'{node}.{attr}', multiIndices=True) or []
    entries = []
    for idx in indices:
        pos = _get_float(node, f'{attr}[{idx}].{attr}_Position', 0.0)
        val = _get_float(node, f'{attr}[{idx}].{attr}_FloatValue', 0.0)
        interp = int(_get_float(node, f'{attr}[{idx}].{attr}_Interp', 1.0))
        entries.append((pos, (val, val, val), interp))
    if not entries:
        return None, True
    if len(entries) == 2:
        se = sorted(entries, key=lambda e: e[0])
        if (abs(se[0][0]) < 1e-4 and abs(se[0][1][0]) < 1e-4 and
                abs(se[1][0] - 1.0) < 1e-4 and abs(se[1][1][0] - 1.0) < 1e-4 and se[0][2] == 1):
            return None, True
    lut = _eval_1d_ramp_entries(entries, 512)[:, 0].astype(np.float32)
    return lut, False


def _apply_remap_hsv_fast(rgb, imin, imax, omin, omax, h_lut, h_id, s_lut, s_id, v_lut, v_id):
    """Multi-threaded native C++ remapHsv fast path (with pure-NumPy fallback)."""
    arr = np.ascontiguousarray(rgb, dtype=np.float32)
    lib = _library
    if lib is not None and hasattr(lib, 'rp_toon_remap_hsv_rgb') and arr.ndim >= 2 and arr.shape[-1] == 3:
        n_px = int(arr.size // 3)
        if n_px >= 1024:
            out = np.empty_like(arr)
            hl = np.ascontiguousarray(h_lut, dtype=np.float32) if (not h_id and h_lut is not None) else None
            sl = np.ascontiguousarray(s_lut, dtype=np.float32) if (not s_id and s_lut is not None) else None
            vl = np.ascontiguousarray(v_lut, dtype=np.float32) if (not v_id and v_lut is not None) else None
            lib.rp_toon_remap_hsv_rgb(
                arr.ctypes.data, out.ctypes.data, n_px,
                float(imin), float(imax), float(omin), float(omax),
                hl.ctypes.data if hl is not None else 0,
                sl.ctypes.data if sl is not None else 0,
                vl.ctypes.data if vl is not None else 0,
            )
            return out
    span = max(imax - imin, 1e-6)
    if h_id and s_id:
        v = np.maximum(np.maximum(arr[..., 0], arr[..., 1]), arr[..., 2])
        v_norm = np.clip((v - imin) / span, 0.0, 1.0)
        if not v_id and v_lut is not None:
            v_mapped = v_lut[np.clip(v_norm * 511.0, 0.0, 511.0).astype(np.int32)]
        else:
            v_mapped = v_norm
        v_new = (omin + v_mapped * (omax - omin)).astype(np.float32)
        zero_mask = (v <= 1e-7)
        scale = np.where(zero_mask, 0.0, v_new / np.maximum(v, 1e-7)).astype(np.float32)
        out_rgb = (arr * scale[..., None]).astype(np.float32)
        if np.any(zero_mask):
            out_rgb[zero_mask] = v_new[zero_mask, None]
        return out_rgb
    h, s, v = _rgb_to_hsv_np(arr)
    v_norm = np.clip((v - imin) / span, 0.0, 1.0)
    if not h_id and h_lut is not None:
        h = h_lut[np.clip(h * 511.0, 0.0, 511.0).astype(np.int32)]
    if not s_id and s_lut is not None:
        s = s_lut[np.clip(s * 511.0, 0.0, 511.0).astype(np.int32)]
    if not v_id and v_lut is not None:
        v_mapped = v_lut[np.clip(v_norm * 511.0, 0.0, 511.0).astype(np.int32)]
    else:
        v_mapped = v_norm
    v = omin + v_mapped * (omax - omin)
    return _hsv_to_rgb_np(h, s, v)


def _apply_remap_hsv_rgb(node, rgb):
    """Apply Maya remapHsv (inputMin/Max, hue/sat/value curves, outputMin/Max) to (..., 3) float32 RGB."""
    imin = _get_float(node, 'inputMin', 0.0)
    imax = _get_float(node, 'inputMax', 1.0)
    omin = _get_float(node, 'outputMin', 0.0)
    omax = _get_float(node, 'outputMax', 1.0)
    h_lut, h_id = _scalar_curve_lut(node, 'hue')
    s_lut, s_id = _scalar_curve_lut(node, 'saturation')
    v_lut, v_id = _scalar_curve_lut(node, 'value')
    return _apply_remap_hsv_fast(rgb, imin, imax, omin, omax, h_lut, h_id, s_lut, s_id, v_lut, v_id)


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
        ru, rv, ou, ov, rot, rot_f, wu, wv = _get_place2d_params(img_src)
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

        # Evaluate raw un-transformed 2D ramp (preserving noise, uWave, vWave!)
        rtype = int(_get_float(img_src, 'type', 0.0))
        interp_mode = int(_get_float(img_src, 'interpolation', 1.0))
        u_wave = _get_float(img_src, 'uWave', 0.0)
        v_wave = _get_float(img_src, 'vWave', 0.0)
        noise_amp = _get_float(img_src, 'noise', 0.0)
        noise_freq = _get_float(img_src, 'noiseFreq', 0.5)
        indices = cmds.getAttr(f'{img_src}.colorEntryList', multiIndices=True) or []
        entries = []
        for idx in indices:
            pos = _get_float(img_src, f'colorEntryList[{idx}].position', 0.0)
            col = _get_rgb(img_src, f'colorEntryList[{idx}].color', (0.0, 0.0, 0.0))
            entries.append((pos, col))
        entries.sort(key=lambda e: e[0])
        has_2d_distort = (abs(noise_amp) > 1e-5 or abs(u_wave) > 1e-5 or abs(v_wave) > 1e-5)
        if has_2d_distort or rtype not in (0, 1):
            arr_2d = _eval_2d_maya_ramp_np(
                rtype, interp_mode, entries, (1.0, 1.0, 0.0, 0.0, 0.0, 0.0, wu, wv),
                DEFAULT_TEX_RES, DEFAULT_TEX_RES,
                u_wave=u_wave, v_wave=v_wave, noise_amp=noise_amp, noise_freq=noise_freq,
            )
        else:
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
            else:               # V Ramp -> 1 x 1024
                arr_2d = np.ones((1024, 1, 4), dtype=np.float32)
                arr_2d[:, 0, :3] = lut
        img_sig = (
            'raw_ramp', img_src, rtype, interp_mode,
            round(u_wave, 4), round(v_wave, 4), round(noise_amp, 4), round(noise_freq, 4),
            tuple((round(p, 5), tuple(round(x, 4) for x in c)) for p, c in entries),
        )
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
    """Inspect aiMatte.opacity (or opacityR/G/B) and return ('uv', mask_2d, sig) or ('proj', proj_node, mat16, alpha_2d, sig) or None."""
    if not matte_node or not cmds.objExists(matte_node):
        return None
    op_src, op_plug = _source_node(matte_node, 'opacity', 'opacityR', 'opacityG', 'opacityB')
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

    if nt == 'projection':
        proj = _extract_projection_2d(op_src)
        if proj is not None:
            pnode, mat, arr, psig = proj
            alpha_2d = np.clip(arr[..., 0], 0.0, 1.0).astype(np.float32)
            return ('proj', pnode, mat, alpha_2d, ('opacity_proj', psig))

    # General UV opacity graph fallback (e.g. remapHsv with colorR/G/B <- file.outAlpha, reverse, remapValue, layeredTexture)
    op_const, op_arr, op_sig = _evaluate_color_source(op_src, out_plug=op_plug)
    if op_arr is not None:
        use_scalar = bool(op_plug and ('Alpha' in op_plug or 'outValue' in op_plug or op_plug.endswith(('R', 'G', 'B', 'X', 'Y', 'Z'))))
        if use_scalar:
            _, mask = _extract_plug_scalar(op_arr, op_const, op_src, op_plug)
            mask = np.clip(mask, 0.0, 1.0).astype(np.float32)
        else:
            mask = np.clip(op_arr[..., 0], 0.0, 1.0).astype(np.float32)
        return ('uv', mask, ('opacity_uv_eval_r8', op_sig, op_plug))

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
    """In-place layeredTexture compositor (native C++ GIL-free fast path with NumPy fallback)."""
    out = np.empty((target_h, target_w, 4), dtype=np.float32)
    lib = _library
    if lib is not None and hasattr(lib, 'rp_toon_blend_layer'):
        fn = lib.rp_toon_blend_layer
        first_layer = True
        for idx, bm, c_const, c_arr, _, a_const, a_arr, _ in active_layers:
            if a_arr is None and bm != 0 and float(a_const) == 0.0:
                continue
            if c_arr is not None:
                top_c = c_arr if (c_arr.dtype == np.float32 and c_arr.flags['C_CONTIGUOUS']) else np.ascontiguousarray(c_arr, dtype=np.float32)
                t_ptr = top_c.ctypes.data
                t_w = int(top_c.shape[1])
                t_h = int(top_c.shape[0])
                tr = tg = tb = 0.0
            else:
                t_ptr = None
                t_w = t_h = 0
                tr, tg, tb = float(c_const[0]), float(c_const[1]), float(c_const[2])
            if a_arr is not None:
                a_c = a_arr if (a_arr.dtype == np.float32 and a_arr.flags['C_CONTIGUOUS']) else np.ascontiguousarray(a_arr, dtype=np.float32)
                a_ptr = a_c.ctypes.data
                a_h = int(a_c.shape[0])
                a_w = int(a_c.shape[1])
                a_stride = 1 if (a_c.ndim == 2 or a_c.shape[2] == 1) else 4
                a_val = 1.0
            else:
                a_ptr = None
                a_w = a_h = 0
                a_stride = 1
                a_val = float(a_const)
            fn(
                out.ctypes.data, int(target_w), int(target_h),
                t_ptr, t_w, t_h, tr, tg, tb,
                a_ptr, a_w, a_h, a_stride, a_val,
                int(bm), 1 if first_layer else 0,
            )
            first_layer = False
        if first_layer:
            out[..., :3] = 0.0
            out[..., 3] = 1.0
        return out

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
            if a_arr.ndim == 2:
                alpha = a_arr[..., None]
            elif a_arr.shape[2] == 1:
                alpha = a_arr
            else:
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
        elif bm == 10:  # Arnold layer_rgba hard_light (Maya layeredTexture Saturate -> mtoa hard_light; branches on accum <= 0.5)
            hl = np.where(accum <= np.float32(0.5), np.float32(2.0) * accum * top, one32 - np.float32(2.0) * (one32 - accum) * (one32 - top))
            if scalar_alpha == 1.0:
                accum[...] = hl
            else:
                inv = (one32 - alpha) if a_arr is not None else np.float32(1.0 - scalar_alpha)
                accum *= inv
                accum += hl * alpha
        elif bm == 11:  # Arnold layer_rgba exclusion (Maya layeredTexture Desaturate -> mtoa exclusion)
            ex = accum + top - np.float32(2.0) * accum * top
            if scalar_alpha == 1.0:
                accum[...] = ex
            else:
                inv = (one32 - alpha) if a_arr is not None else np.float32(1.0 - scalar_alpha)
                accum *= inv
                accum += ex * alpha
        elif bm == 12:  # Illuminate: base * (2 * top * alpha + (1 - alpha))
            if scalar_alpha == 1.0:
                accum *= (np.float32(2.0) * top)
            else:
                inv = (one32 - alpha) if a_arr is not None else np.float32(1.0 - scalar_alpha)
                accum *= (np.float32(2.0) * top * alpha + inv)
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


def _extract_plug_scalar(arr, const_rgb, src_node, src_plug, depth=0):
    """Extract a 2D float32 scalar map (or float scalar if arr is None) from a connected plug."""
    plug = src_plug or ''
    nt = cmds.nodeType(src_node) if (src_node and cmds.objExists(src_node)) else ''
    use_alpha = ('Alpha' in plug)
    channel = 0
    if plug.endswith(('G', 'Y')) or 'outColorG' in plug:
        channel = 1
    elif plug.endswith(('B', 'Z')) or 'outColorB' in plug:
        channel = 2
    if arr is None:
        if use_alpha and nt == 'file':
            val = float(0.2126 * const_rgb[0] + 0.7152 * const_rgb[1] + 0.0722 * const_rgb[2])
            ag = _get_float(src_node, 'alphaGain', 1.0)
            ao = _get_float(src_node, 'alphaOffset', 0.0)
            val = val * ag + ao
        else:
            val = float(const_rgb[channel])
        return val, None

    if use_alpha:
        if nt == 'file':
            if _get_bool(src_node, 'alphaIsLuminance', False):
                ch = (0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2]).astype(np.float32)
            else:
                ch = arr[..., 3].astype(np.float32)
            ag_src, ag_plug = _source_node(src_node, 'alphaGain')
            if ag_src and depth < 5:
                ag_c, ag_arr, _ = _evaluate_color_source(ag_src, depth + 1, out_plug=ag_plug)
                ag_s, ag_2d = _extract_plug_scalar(ag_arr, ag_c, ag_src, ag_plug, depth + 1)
                if ag_2d is not None:
                    if ag_2d.shape != ch.shape:
                        yi = np.linspace(0, ag_2d.shape[0] - 1, ch.shape[0]).astype(np.int32)
                        xi = np.linspace(0, ag_2d.shape[1] - 1, ch.shape[1]).astype(np.int32)
                        ag_2d = ag_2d[np.ix_(yi, xi)]
                    ch = ch * ag_2d
                else:
                    ch = ch * np.float32(ag_s)
            else:
                ag = _get_float(src_node, 'alphaGain', 1.0)
                if abs(ag - 1.0) > 1e-5:
                    ch = ch * np.float32(ag)
            ao = _get_float(src_node, 'alphaOffset', 0.0)
            if abs(ao) > 1e-5:
                ch = ch + np.float32(ao)
            return 1.0, np.clip(ch, 0.0, 1.0).astype(np.float32)
        if nt in ('ramp', 'remapHsv', 'remapValue', 'luminance', 'fractal', 'layeredTexture'):
            ch = (0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2]).astype(np.float32)
            return 1.0, np.clip(ch, 0.0, 1.0).astype(np.float32)
        return 1.0, np.clip(arr[..., 3], 0.0, 1.0).astype(np.float32)
    return 1.0, arr[..., channel].astype(np.float32)


def _collect_layered_texture(node, depth=0):
    """Read Maya attributes of a layeredTexture on the main thread."""
    indices = cmds.getAttr(f'{node}.inputs', multiIndices=True) or []
    active_layers = []
    any_2d = False
    target_h = DEFAULT_TEX_RES
    target_w = DEFAULT_TEX_RES

    # Cull layers completely hidden beneath an opaque None/Over top layer (lower index = higher in Maya layeredTexture)
    vis_indices = [i for i in sorted(indices) if _get_bool(node, f'inputs[{i}].isVisible', True)]
    culled_top_down = []
    for idx in vis_indices:
        culled_top_down.append(idx)
        bm_top = int(_get_float(node, f'inputs[{idx}].blendMode', 1.0))
        if bm_top == 0:
            break
        a_src_top, _ = _source_node(node, f'inputs[{idx}].alpha')
        if bm_top == 1 and not a_src_top and _get_float(node, f'inputs[{idx}].alpha', 1.0) >= 0.9999:
            break

    for idx in reversed(culled_top_down):
        bm = int(_get_float(node, f'inputs[{idx}].blendMode', 1.0))

        c_src, c_plug = _source_node(node, f'inputs[{idx}].color')
        if c_src:
            c_const, c_arr, c_sig = _evaluate_color_source(c_src, depth + 1, out_plug=c_plug)
        else:
            c_const = _get_rgb(node, f'inputs[{idx}].color', (0.0, 0.0, 0.0))
            c_arr, c_sig = None, ('c', tuple(round(x, 5) for x in c_const))

        if bm == 0:
            # Blend mode 0 (None / overwrite) ignores layer alpha; skip expensive alpha-source evaluation.
            a_const = 1.0
            a_arr, a_sig = None, ('a', 1.0)
        else:
            a_src, a_plug = _source_node(node, f'inputs[{idx}].alpha')
            if a_src:
                a_const_rgb, a_arr_raw, a_sig = _evaluate_color_source(a_src, depth + 1, out_plug=a_plug)
                # Zero-copy fast path: if alpha comes directly from a contiguous RGBA array's ch3
                # (e.g. remapValue.outValue or plain file.outAlpha), pass it directly to rp_toon_blend_layer (alphaStride=4)!
                a_fast = False
                if a_arr_raw is not None and a_arr_raw.ndim == 3 and a_arr_raw.shape[2] == 4:
                    a_nt = _om_dep(a_src).typeName if _om_dep(a_src) is not None else (cmds.nodeType(a_src) if cmds.objExists(a_src) else '')
                    if a_nt == 'remapValue' and not (a_plug and 'outColor' in a_plug):
                        a_const, a_arr, a_fast = 1.0, a_arr_raw, True
                    elif a_nt == 'file' and a_plug and 'Alpha' in a_plug:
                        if (not _get_bool(a_src, 'alphaIsLuminance', False)
                                and _source_node(a_src, 'alphaGain')[0] is None
                                and abs(_get_float(a_src, 'alphaGain', 1.0) - 1.0) <= 1e-5
                                and abs(_get_float(a_src, 'alphaOffset', 0.0)) <= 1e-5):
                            a_const, a_arr, a_fast = 1.0, a_arr_raw, True
                if not a_fast:
                    a_const, a_2d = _extract_plug_scalar(a_arr_raw, a_const_rgb, a_src, a_plug, depth + 1)
                    a_arr = np.clip(a_2d, 0.0, 1.0).astype(np.float32) if a_2d is not None else None
                a_sig = ('ap', a_sig, a_plug)
            else:
                a_const = _get_float(node, f'inputs[{idx}].alpha', 1.0)
                a_arr, a_sig = None, ('a', round(a_const, 5))

        if c_arr is not None:
            if not any_2d:
                target_h, target_w = c_arr.shape[0], c_arr.shape[1]
            else:
                target_h = max(target_h, c_arr.shape[0])
                target_w = max(target_w, c_arr.shape[1])
            any_2d = True
        if a_arr is not None:
            if not any_2d:
                target_h, target_w = a_arr.shape[0], a_arr.shape[1]
            else:
                target_h = max(target_h, a_arr.shape[0])
                target_w = max(target_w, a_arr.shape[1])
            any_2d = True
        active_layers.append((idx, bm, c_const, c_arr, c_sig, a_const, a_arr, a_sig))
    return active_layers, any_2d, target_h, target_w


def _run_hsv_job(job):
    arr_in, imin, imax, omin, omax, h_lut, h_id, s_lut, s_id, v_lut, v_id = job
    lib = _library
    if lib is not None and hasattr(lib, 'rp_toon_remap_hsv_rgba'):
        src_c = np.ascontiguousarray(arr_in, dtype=np.float32)
        out = np.empty_like(src_c)
        hl = np.ascontiguousarray(h_lut, dtype=np.float32) if (not h_id and h_lut is not None) else None
        sl = np.ascontiguousarray(s_lut, dtype=np.float32) if (not s_id and s_lut is not None) else None
        vl = np.ascontiguousarray(v_lut, dtype=np.float32) if (not v_id and v_lut is not None) else None
        lib.rp_toon_remap_hsv_rgba(
            src_c.ctypes.data, out.ctypes.data, int(src_c.shape[0] * src_c.shape[1]),
            float(imin), float(imax), float(omin), float(omax),
            hl.ctypes.data if hl is not None else None,
            sl.ctypes.data if sl is not None else None,
            vl.ctypes.data if vl is not None else None,
        )
        return out
    out = arr_in.copy()
    out[..., :3] = _apply_remap_hsv_fast(arr_in[..., :3], imin, imax, omin, omax, h_lut, h_id, s_lut, s_id, v_lut, v_id)
    return out

def _run_rv_job(job):
    arr_in, in_nt, plug, ail, ag, ao, imin, imax, omin, omax, v_lut, v_id = job
    lib = _library
    if lib is not None and hasattr(lib, 'rp_toon_remap_value_rgba'):
        src_c = np.ascontiguousarray(arr_in, dtype=np.float32)
        out = np.empty_like(src_c)
        if 'Alpha' in plug:
            ch_mode = 3 if in_nt == 'file' else 4
        elif plug.endswith('G') or 'outColorG' in plug:
            ch_mode = 1
        elif plug.endswith('B') or 'outColorB' in plug:
            ch_mode = 2
        else:
            ch_mode = 0
        vl = np.ascontiguousarray(v_lut, dtype=np.float32) if (not v_id and v_lut is not None) else None
        lib.rp_toon_remap_value_rgba(
            src_c.ctypes.data, out.ctypes.data, int(src_c.shape[0] * src_c.shape[1]),
            ch_mode, 1 if ail else 0, float(ag), float(ao),
            float(imin), float(imax), float(omin), float(omax),
            vl.ctypes.data if vl is not None else None,
        )
        return out
    if 'Alpha' in plug:
        if in_nt == 'file':
            ch = (0.2126 * arr_in[..., 0] + 0.7152 * arr_in[..., 1] + 0.0722 * arr_in[..., 2]).astype(np.float32) if ail else arr_in[..., 3].astype(np.float32)
            if abs(ag - 1.0) > 1e-5:
                ch = ch * np.float32(ag)
            if abs(ao) > 1e-5:
                ch = ch + np.float32(ao)
            ch = np.clip(ch, 0.0, 1.0)
        else:
            ch = np.clip(0.2126 * arr_in[..., 0] + 0.7152 * arr_in[..., 1] + 0.0722 * arr_in[..., 2], 0.0, 1.0).astype(np.float32)
    elif plug.endswith('G') or 'outColorG' in plug:
        ch = arr_in[..., 1].astype(np.float32)
    elif plug.endswith('B') or 'outColorB' in plug:
        ch = arr_in[..., 2].astype(np.float32)
    else:
        ch = arr_in[..., 0].astype(np.float32)
    t = np.clip((ch - imin) / max(imax - imin, 1e-6), 0.0, 1.0)
    cv = v_lut[np.clip(t * 511.0, 0.0, 511.0).astype(np.int32)] if (not v_id and v_lut is not None) else t
    ov = (omin + cv * (omax - omin)).astype(np.float32)
    out = np.empty((ch.shape[0], ch.shape[1], 4), dtype=np.float32)
    out[..., 0] = ov
    out[..., 1] = ov
    out[..., 2] = ov
    out[..., 3] = np.clip(ov, 0.0, 1.0)
    return out

def _plan_preblend_remap(node, ntype, source, source_type, plug, child_sig, arr, pending):
    """Plan the same RGBA operation for parallel warm-up and an evicted result."""
    use_file_alpha = ntype == 'remapValue' and source_type == 'file' and 'Alpha' in (plug or '')
    if use_file_alpha and _source_node(source, 'alphaGain')[0]:
        return None, None
    imin = _get_float(node, 'inputMin', 0.0)
    imax = _get_float(node, 'inputMax', 1.0)
    omin = _get_float(node, 'outputMin', 0.0)
    omax = _get_float(node, 'outputMax', 1.0)
    if ntype == 'remapHsv':
        sig = ('remapHsv', child_sig, _remap_hsv_sig(node))
        if sig in _subgraph_cache or sig in pending:
            return sig, None
        curves = tuple(value for attr in ('hue', 'saturation', 'value') for value in _scalar_curve_lut(node, attr))
        return sig, (arr, imin, imax, omin, omax, *curves)

    indices = cmds.getAttr(f'{node}.value', multiIndices=True) or []
    v_sig = tuple((
        round(_get_float(node, f'value[{i}].value_Position', 0.0), 4),
        round(_get_float(node, f'value[{i}].value_FloatValue', 0.0), 4),
        int(_get_float(node, f'value[{i}].value_Interp', 1.0)),
    ) for i in indices)
    sig = ('remapValue', (child_sig, plug), round(imin, 4), round(imax, 4),
           round(omin, 4), round(omax, 4), v_sig)
    if sig in _subgraph_cache or sig in pending:
        return sig, None
    ail = _get_bool(source, 'alphaIsLuminance', False) if use_file_alpha else False
    ag = _get_float(source, 'alphaGain', 1.0) if use_file_alpha else 1.0
    ao = _get_float(source, 'alphaOffset', 0.0) if use_file_alpha else 0.0
    return sig, (arr, source_type, plug or '', ail, ag, ao, imin, imax, omin, omax,
                 *_scalar_curve_lut(node, 'value'))


def _replay_preblend_remap(node, ntype):
    source, plug = _source_node(node, 'color' if ntype == 'remapHsv' else 'inputValue')
    if source not in _sync_preblend_nodes:
        return None
    dep = _om_dep(source)
    if dep is None or dep.typeName not in ('file', 'ramp'):
        return None
    source_type = dep.typeName
    if source_type == 'file' and _detect_udim_tiles(source):
        return None
    if source_type == 'ramp' and _is_facing_ratio_ramp(source):
        return None
    # Warm-up takes the RGBA leaf before selecting a remap input channel.
    _, arr, child_sig = _evaluate_color_source(source, out_plug='outColor')
    if arr is None:
        return None
    sig, job = _plan_preblend_remap(node, ntype, source, source_type, plug, child_sig, arr, ())
    if sig is None:
        return None
    if job is None:
        const, result = _subgraph_cache[sig]
    else:
        result = _run_hsv_job(job) if ntype == 'remapHsv' else _run_rv_job(job)
        const = (1.0, 1.0, 1.0)
        _subgraph_cache[sig] = (const, result)
    return const, result, sig


def _has_gpu_preblend_layer(node):
    if not rtx_enabled():
        return False
    for index in cmds.getAttr(f'{node}.inputs', multiIndices=True) or []:
        if not _get_bool(node, f'inputs[{index}].isVisible', True):
            continue
        for attr in ('color', 'alpha'):
            src, plug = _source_node(node, f'inputs[{index}].{attr}')
            if src and _extract_world_proj_chain(src, out_plug=plug) is not None:
                return True
    return False


def _collect_preblend_layers(node, depth):
    # The warm-up enters each top-level layered texture at depth zero, then
    # uses the ordinary traversal limit within that graph. Match that entry
    # point when a wrapper requests an evicted composite during extraction.
    if node in _collecting_layers:
        return [], False, 0, 0
    if (depth and not _collecting_layers and _active_udim_tile is None
            and node in _sync_preblend_nodes and not _has_gpu_preblend_layer(node)):
        depth = 0
    _collecting_layers.add(node)
    try:
        return _collect_layered_texture(node, depth)
    finally:
        _collecting_layers.remove(node)


def _preblend_layered_textures(used_sgs, warm=True):
    """Evaluate all uncached file/ramp/remapValue/remapHsv/layeredTexture graphs in parallel waves.

    Phase A (main thread, pure Maya attribute reads — zero heavy NumPy work): builds immutable plans.
    Phase B (ThreadPoolExecutor across up to 12 cores — GIL-free NumPy): runs Wave 1 (file+place2d, ramp),
    Wave 2 (remapValue, remapHsv, luminance), and Wave 3+ (bottom-up layeredTexture) into _subgraph_cache.
    """
    from concurrent.futures import ThreadPoolExecutor
    # RTX resolves its graph on demand. Prewarming all remaps here would run
    # the CPU graph even when the shader consumes only its leaf and a LUT.
    if not used_sgs or rtx_enabled():
        return
    try:
        hist = cmds.listHistory(list(used_sgs), pruneDagObjects=True) or []
    except Exception:
        hist = cmds.ls(type=['file', 'ramp', 'remapValue', 'remapHsv', 'layeredTexture']) or []
    uniq_hist = list(dict.fromkeys(hist))
    _sync_preblend_nodes.clear()
    _sync_preblend_nodes.update(uniq_hist)
    if not warm or not uniq_hist:
        return

    max_workers = min(12, os.cpu_count() or 8)

    # These waves are optional: the same nodes are evaluated during material
    # extraction when a speculative batch would retain too many image buffers.
    wave_limit = min(work_budget_bytes() // 2, _subgraph_cache.limit, _sync_eval_cache.limit)
    planned = 0
    # Wave 1: file + place2dTexture & 2D ramp nodes (pure leaves)
    file_jobs = {}
    ramp_jobs = {}
    file_sig_map = {}
    ramp_sig_map = {}

    for node in uniq_hist:
        try:
            nt = cmds.nodeType(node)
        except Exception:
            continue
        if nt == 'file':
            try:
                if _detect_udim_tiles(node):
                    continue
                path = cmds.getAttr(f'{node}.fileTextureName') or ''
                cs = cmds.getAttr(f'{node}.colorSpace') or ''
                p2d = _get_place2d_params(node)
                ev = _file_exposure(node)
                sig = _file_key(str(Path(path)) if path else '', cs.lower(), p2d, ev)
                file_sig_map[node] = sig
                if sig in _subgraph_cache or sig in file_jobs:
                    continue
                raw = _read_file_texture_rgba(node)
                if raw is not None:
                    repeat = max(abs(p2d[0]), abs(p2d[1]))
                    output_bytes = (2048 ** 2 * 16 if repeat >= 6 else
                                    1024 ** 2 * 16 if repeat > 2 else raw.nbytes)
                    planned += raw.nbytes + 3 * output_bytes
                    if planned > wave_limit:
                        return
                    file_jobs[sig] = (raw, p2d, ev)
            except Exception:
                continue
        elif nt == 'ramp':
            try:
                if _is_facing_ratio_ramp(node):
                    continue
                indices = cmds.getAttr(f'{node}.colorEntryList', multiIndices=True) or []
                rtype = int(_get_float(node, 'type', 0.0))
                interp_mode = int(_get_float(node, 'interpolation', 1.0))
                u_wave = _get_float(node, 'uWave', 0.0)
                v_wave = _get_float(node, 'vWave', 0.0)
                noise_amp = _get_float(node, 'noise', 0.0)
                noise_freq = _get_float(node, 'noiseFreq', 0.5)
                p2d = _get_place2d_params(node)
                entries = [(_get_float(node, f'colorEntryList[{i}].position', 0.0),
                            _get_rgb(node, f'colorEntryList[{i}].color', (0.0, 0.0, 0.0))) for i in indices]
                sig = ('ramp2d', node, rtype, interp_mode, round(u_wave, 4), round(v_wave, 4),
                       round(noise_amp, 4), round(noise_freq, 4), p2d, tuple((p, c) for p, c in entries))
                ramp_sig_map[node] = sig
                if sig in _subgraph_cache or sig in ramp_jobs:
                    continue
                has_2d_fx = (abs(u_wave) > 1e-5 or abs(v_wave) > 1e-5 or abs(noise_amp) > 1e-5)
                planned += (256 if rtype in (0, 1) and abs(p2d[4]) < 1e-4 and abs(p2d[5]) < 1e-4 and not has_2d_fx else 256 ** 2) * 64
                if planned > wave_limit:
                    return
                ramp_jobs[sig] = (rtype, interp_mode, sorted(entries, key=lambda e: e[0]), p2d, u_wave, v_wave, noise_amp, noise_freq)
            except Exception:
                continue

    def _run_ramp_job(job):
        rtype, interp_mode, entries, p2d, u_wave, v_wave, noise_amp, noise_freq = job
        no_rot = (abs(p2d[4]) < 1e-4 and abs(p2d[5]) < 1e-4)
        has_2d_fx = (abs(u_wave) > 1e-5 or abs(v_wave) > 1e-5 or abs(noise_amp) > 1e-5)
        if rtype == 0 and no_rot and not has_2d_fx:
            rh, rw = 256, 1
        elif rtype == 1 and no_rot and not has_2d_fx:
            rh, rw = 1, 256
        else:
            rh, rw = 256, 256
        return _eval_2d_maya_ramp_np(
            rtype, interp_mode, entries, p2d, rw, rh,
            u_wave=u_wave, v_wave=v_wave, noise_amp=noise_amp, noise_freq=noise_freq,
        )

    if file_jobs or ramp_jobs:
        f_items = list(file_jobs.items())
        r_items = list(ramp_jobs.items())
        if len(f_items) + len(r_items) == 1:
            for sig, job in f_items:
                _subgraph_cache[sig] = ((1.0, 1.0, 1.0), _placed_file_rgba(*job))
            for sig, job in r_items:
                _subgraph_cache[sig] = ((1.0, 1.0, 1.0), _run_ramp_job(job))
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                f_futs = [pool.submit(_placed_file_rgba, *job) for _, job in f_items]
                r_futs = [pool.submit(_run_ramp_job, job) for _, job in r_items]
                for (sig, _), fut in zip(f_items, f_futs):
                    _subgraph_cache[sig] = ((1.0, 1.0, 1.0), fut.result())
                for (sig, _), fut in zip(r_items, r_futs):
                    _subgraph_cache[sig] = ((1.0, 1.0, 1.0), fut.result())

    for node, sig in file_sig_map.items():
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            _sync_eval_cache[(node, '*')] = (cached[0], cached[1], sig)
    for node, sig in ramp_sig_map.items():
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            _sync_eval_cache[(node, '*')] = (cached[0], cached[1], sig)

    # Wave 2: remapHsv and remapValue nodes (reading directly from Wave 1 cached arrays!)
    hsv_jobs = {}
    rv_jobs = {}
    hsv_node_sig_map = {}
    rv_node_sig_map = {}
    for node in uniq_hist:
        try:
            nt = cmds.nodeType(node)
        except Exception:
            continue
        if nt not in ('remapHsv', 'remapValue'):
            continue
        try:
            source, plug = _source_node(node, 'color' if nt == 'remapHsv' else 'inputValue')
            child_sig = file_sig_map.get(source) or ramp_sig_map.get(source)
            base = _subgraph_cache.get(child_sig)
            if base is None or base[1] is None:
                continue
            arr = base[1]
            jobs, signatures = ((hsv_jobs, hsv_node_sig_map) if nt == 'remapHsv' else (rv_jobs, rv_node_sig_map))
            source_type = 'file' if source in file_sig_map else 'ramp'
            sig, job = _plan_preblend_remap(node, nt, source, source_type, plug, child_sig, arr, jobs)
            if sig is not None:
                signatures[node] = sig
            if job is not None:
                planned += arr.nbytes * 5
                if planned > wave_limit:
                    return
                jobs[sig] = job
        except Exception:
            continue

    if hsv_jobs or rv_jobs:
        h_items = list(hsv_jobs.items())
        rv_items = list(rv_jobs.items())
        if len(h_items) + len(rv_items) == 1:
            for sig, job in h_items:
                _subgraph_cache[sig] = ((1.0, 1.0, 1.0), _run_hsv_job(job))
            for sig, job in rv_items:
                _subgraph_cache[sig] = ((1.0, 1.0, 1.0), _run_rv_job(job))
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                h_futs = [pool.submit(_run_hsv_job, job) for _, job in h_items]
                rv_futs = [pool.submit(_run_rv_job, job) for _, job in rv_items]
                for (sig, _), fut in zip(h_items, h_futs):
                    _subgraph_cache[sig] = ((1.0, 1.0, 1.0), fut.result())
                for (sig, _), fut in zip(rv_items, rv_futs):
                    _subgraph_cache[sig] = ((1.0, 1.0, 1.0), fut.result())

    for node, sig in hsv_node_sig_map.items():
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            _sync_eval_cache[(node, '*')] = (cached[0], cached[1], sig)
    for node, sig in rv_node_sig_map.items():
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            _sync_eval_cache[(node, 'outValue')] = (cached[0], cached[1], sig)

    # Wave 3: layeredTexture nodes in parallel (all child file/ramp/remapHsv/remapValue already warm in _subgraph_cache!)
    # Skip layeredTexture nodes driven by GPU-evaluated projLayers (e.g. fractal/aiNoise/projection) so slider drags
    # never waste CPU time running cmds.colorAtPoint or compositing 1024x1024 CPU textures!
    lt_nodes = [n for n in uniq_hist if cmds.objExists(n) and cmds.nodeType(n) == 'layeredTexture']
    if not lt_nodes:
        return
    jobs = {}
    node_to_sig = {}
    for node in lt_nodes:
        try:
            # Skip CPU pre-bake when RTX is active and this layeredTexture uses GPU projLayers (fractal/projection/aiNoise/etc.)
            if _has_gpu_preblend_layer(node):
                continue
            active_layers, any_2d, th, tw = _collect_preblend_layers(node, depth=0)
            if not active_layers or not any_2d:
                continue
            sig = ('layeredTexture', tuple((i, bm, cs, asig) for i, bm, _, _, cs, _, _, asig in active_layers))
            node_to_sig[node] = sig
            if sig not in _subgraph_cache and sig not in jobs:
                planned += th * tw * 16 * 4 + sum(getattr(a, "nbytes", 0) for layer in active_layers for a in (layer[3], layer[6]))
                if planned > wave_limit:
                    return
                jobs[sig] = (active_layers, th, tw)
        except Exception:
            continue
    if jobs:
        items = list(jobs.items())
        workers = min(max_workers, len(items))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda kv: _blend_layered_2d(*kv[1]), items))
        for (sig, _), out in zip(items, results):
            _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out)
    for node, sig in node_to_sig.items():
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            _sync_eval_cache[(node, '*')] = (cached[0], cached[1], sig)


def _eval_cache_plug_key(ntype, out_plug):
    # Maya samples scalar placement outputs independently. Reusing outU
    # for outV folds a two-dimensional region mask onto its diagonal.
    if ntype == 'place2dTexture':
        return out_plug or 'outUV'
    if ntype == 'remapValue':
        return 'outColor' if (out_plug and 'outColor' in out_plug) else 'outValue'
    if ntype == 'file':
        if out_plug and 'Transparency' in out_plug:
            return 'outTransparency'
        return 'outColor'
    return '*'


def _evaluate_color_source(node, depth=0, out_plug=None):
    """Resolve a color/texture subgraph into (const_rgb, rgba_2d_or_None, signature)."""
    if not node:
        return (1.0, 1.0, 1.0), None, ('default',)

    dep = _om_dep(node)
    if dep is None:
        return (1.0, 1.0, 1.0), None, ('default',)
    ntype = dep.typeName

    ep_key = _eval_cache_plug_key(ntype, out_plug)
    path_key = (node, ep_key, _active_udim_tile)
    # Preblend replay can restart depth at zero. Bound the live stack as well
    # and only reject ancestors, so independent branches can reuse an input.
    if (path_key in _color_eval_path or depth > _COLOR_EVAL_MAX_DEPTH
            or len(_color_eval_path) > _COLOR_EVAL_MAX_DEPTH):
        for ancestor in _color_eval_path:
            _color_eval_path[ancestor] = False
        reason = 'cycle' if path_key in _color_eval_path else 'depth_limit'
        return (1.0, 1.0, 1.0), None, (reason, path_key)

    if _in_sync_eval:
        if _preview_cpu:
            ep_key = (ep_key, bool(depth))
        ck = (node, ep_key) if _active_udim_tile is None else (node, ep_key, _active_udim_tile)
        ep = _sync_eval_cache.get(ck)
        if ep is not None:
            return ep

    _color_eval_path[path_key] = True
    try:
        res = None
        if (_in_sync_eval and node in _sync_preblend_nodes and _active_udim_tile is None
                and (ntype == 'remapHsv' or (ntype == 'remapValue' and ep_key == 'outValue'))):
            res = _replay_preblend_remap(node, ntype)
        if res is None:
            res = _evaluate_color_source_impl(node, ntype, depth, out_plug)
    finally:
        cacheable = _color_eval_path.pop(path_key)
    if _preview_cpu and res and res[1] is not None and (depth or ntype not in ('file', 'aiImage')):
        rgb, arr, sig = res
        h, w = arr.shape[:2]
        scale = min(1., 256 / max(h, w))
        if scale < 1.:
            arr = _resize_2d(arr, max(1, round(h * scale)), max(1, round(w * scale)))
        res = rgb, arr, ('preview', node, out_plug, _active_udim_tile, sig)
        _preview_slots[id(arr)] = (arr, node, out_plug, _active_udim_tile)
    if _in_sync_eval and cacheable and res is not None:
        _sync_eval_cache[ck] = res
    return res


def _evaluate_color_source_impl(node, ntype, depth=0, out_plug=None):

    # A key edit changes the evaluated output even when the time input stays
    # fixed. Sampling the curve as a texture would cache the old key value.
    if ntype.startswith('animCurve') and out_plug == 'output':
        value = _get_float(node, 'output')
        return (value, value, value), None, (ntype, node, value)

    if ntype == 'file':
        raw_path, cs, _ = _get_node_texture_path_and_cs(node)
        eff_path = _resolve_node_tile_path(node, raw_path)
        p2d = _get_place2d_params(node)
        want_transp = bool(out_plug and 'Transparency' in out_plug)
        if not eff_path:
            if want_transp:
                return (0.0, 0.0, 0.0), None, ('file_missing_transp', raw_path, _active_udim_tile)
            c_def = _get_rgb(node, 'defaultColor', (0.5, 0.5, 0.5))
            return c_def, None, ('file_missing', raw_path, _active_udim_tile, c_def)
        ev = _file_exposure(node)
        base_sig = _file_key(eff_path, cs, p2d, ev)
        cached_base = _subgraph_cache.get(base_sig)
        if cached_base is not None:
            arr = cached_base[1]
        else:
            arr = _read_image_path_rgba(eff_path, cs, _is_acescg_workspace())
            if arr is not None:
                arr = _placed_file_rgba(arr, p2d, ev)
                _subgraph_cache[base_sig] = ((1.0, 1.0, 1.0), arr)
        if want_transp:
            if arr is None:
                return (0.0, 0.0, 0.0), None, ('file_missing_transp',)
            ail = _get_bool(node, 'alphaIsLuminance', False)
            ag = _get_float(node, 'alphaGain', 1.0)
            ao = _get_float(node, 'alphaOffset', 0.0)
            inv = _get_bool(node, 'invert', False)
            t_sig = ('file_outTransparency', base_sig, ail, round(ag, 4), round(ao, 4), inv)
            cached_t = _subgraph_cache.get(t_sig)
            if cached_t is not None:
                return cached_t[0], cached_t[1], t_sig
            if ail:
                alpha = (0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2]).astype(np.float32)
            else:
                alpha = arr[..., 3].astype(np.float32)
            if abs(ag - 1.0) > 1e-5:
                alpha = alpha * np.float32(ag)
            if abs(ao) > 1e-5:
                alpha = alpha + np.float32(ao)
            alpha = np.clip(alpha, 0.0, 1.0)
            if inv:
                alpha = 1.0 - alpha
            tr = (1.0 - alpha).astype(np.float32)
            out_arr = np.empty_like(arr)
            out_arr[..., 0] = tr
            out_arr[..., 1] = tr
            out_arr[..., 2] = tr
            out_arr[..., 3] = alpha
            _subgraph_cache[t_sig] = ((1.0, 1.0, 1.0), out_arr)
            return (1.0, 1.0, 1.0), out_arr, t_sig
        if arr is not None:
            return (1.0, 1.0, 1.0), arr, base_sig
        c_def = _get_rgb(node, 'defaultColor', (0.5, 0.5, 0.5))
        return c_def, None, ('file_missing', c_def)

    if ntype == 'ramp':
        if _is_facing_ratio_ramp(node):
            # View-dependent facingRatio ramp inside a baked 2D layeredTexture:
            # evaluate at front-facing projected-area mean (t=0.82) so grazing-edge rim layers
            # (e.g. facingRatio <= 0.56 -> 1.0, >= 0.77 -> 0.0) do not obliterate the surface texture!
            indices = cmds.getAttr(f'{node}.colorEntryList', multiIndices=True) or []
            entries = sorted(
                (_get_float(node, f'colorEntryList[{i}].position', 0.0),
                 _get_rgb(node, f'colorEntryList[{i}].color', (0.5, 0.5, 0.5)))
                for i in indices
            )
            mid_col = (0.5, 0.5, 0.5)
            if len(entries) == 1:
                mid_col = entries[0][1]
            elif len(entries) > 1:
                t_val = 0.82
                if t_val <= entries[0][0]:
                    mid_col = entries[0][1]
                elif t_val >= entries[-1][0]:
                    mid_col = entries[-1][1]
                else:
                    for j in range(len(entries) - 1):
                        pa, ca = entries[j]
                        pb, cb = entries[j + 1]
                        if pa <= t_val <= pb:
                            u = (t_val - pa) / max(pb - pa, 1e-6)
                            mid_col = tuple(ca[k] * (1.0 - u) + cb[k] * u for k in range(3))
                            break
            return mid_col, None, ('ramp_facing_front', node, tuple(round(x, 4) for x in mid_col))
        indices = cmds.getAttr(f'{node}.colorEntryList', multiIndices=True) or []
        rtype = int(_get_float(node, 'type', 0.0))
        interp_mode = int(_get_float(node, 'interpolation', 1.0))
        u_wave = _get_float(node, 'uWave', 0.0)
        v_wave = _get_float(node, 'vWave', 0.0)
        noise_amp = _get_float(node, 'noise', 0.0)
        noise_freq = _get_float(node, 'noiseFreq', 0.5)
        p2d = _get_place2d_params(node)
        sig = ('ramp2d', node, rtype, interp_mode, round(u_wave, 4), round(v_wave, 4),
               round(noise_amp, 4), round(noise_freq, 4), p2d, tuple(
            (_get_float(node, f'colorEntryList[{i}].position'), _get_rgb(node, f'colorEntryList[{i}].color'))
            for i in indices
        ))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        arr = _eval_2d_maya_ramp(node, DEFAULT_TEX_RES, DEFAULT_TEX_RES)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), arr)
        return (1.0, 1.0, 1.0), arr, sig

    if ntype == 'luminance':
        src_n, _ = _source_node(node, 'value')
        if src_n:
            c_in, arr_in, sig_in = _evaluate_color_source(src_n, depth + 1)
        else:
            c_in, arr_in, sig_in = _get_rgb(node, 'value', (0.0, 0.0, 0.0)), None, ('const',)
        sig = ('luminance', sig_in)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if arr_in is None:
            lum = float(0.2126 * c_in[0] + 0.7152 * c_in[1] + 0.0722 * c_in[2])
            res = (lum, lum, lum)
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        lum = (0.2126 * arr_in[..., 0] + 0.7152 * arr_in[..., 1] + 0.0722 * arr_in[..., 2]).astype(np.float32)
        out_arr = np.empty_like(arr_in)
        out_arr[..., 0] = lum
        out_arr[..., 1] = lum
        out_arr[..., 2] = lum
        out_arr[..., 3] = lum
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiCurvature':
        return (0.0, 0.0, 0.0), None, ('aiCurvature', 0)

    if ntype == 'samplerInfo':
        return (0.5, 0.5, 0.5), None, ('samplerInfo', 0)

    if ntype == 'fractal':
        amp = _get_float(node, 'amplitude', 1.0)
        ratio = max(0.05, min(0.95, _get_float(node, 'ratio', 0.707)))
        threshold = _get_float(node, 'threshold', 0.0)
        freq_ratio = max(1.1, min(4.0, _get_float(node, 'frequencyRatio', 2.0)))
        bias = max(-0.99, min(0.99, _get_float(node, 'bias', 0.0)))
        inflection = _get_bool(node, 'inflection', False)
        invert = _get_bool(node, 'invert', False)
        cgain = _get_rgb(node, 'colorGain', (1.0, 1.0, 1.0))
        coff = _get_rgb(node, 'colorOffset', (0.0, 0.0, 0.0))
        p2d = _get_place2d_params(node)
        sig = (
            'fractal', node, round(amp, 4), round(ratio, 4), round(threshold, 4),
            round(freq_ratio, 3), round(bias, 4), inflection, invert,
            tuple(round(x, 4) for x in cgain), tuple(round(x, 4) for x in coff), p2d,
        )
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        res = 128
        out_arr = None
        try:
            vals = cmds.colorAtPoint(node, o='RGB', su=res, sv=res, minU=0.0, maxU=1.0, minV=0.0, maxV=1.0)
            if vals and len(vals) == res * res * 3:
                # Maya cmds.colorAtPoint(su, sv) iterates U outer, V inner -> transpose(1, 0, 2) to (V, U, 3)
                rgb = np.asarray(vals, dtype=np.float32).reshape(res, res, 3).transpose(1, 0, 2)
                out_arr = np.empty((res, res, 4), dtype=np.float32)
                out_arr[..., :3] = np.clip(rgb, 0.0, 1.0)
                out_arr[..., 3] = np.clip(0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2], 0.0, 1.0)
        except Exception:
            out_arr = None
        if out_arr is None:
            res = 256
            seed = 2166136261
            for ch in node:
                seed = ((seed ^ ord(ch)) * 16777619) & 0xFFFFFFFF
            rng = np.random.default_rng(seed)
            acc = np.zeros((res, res), dtype=np.float32)
            weight = 1.0
            w_sum = 0.0
            freq = 4.0
            u_base = np.linspace(0.0, 1.0, res, endpoint=False, dtype=np.float32)
            for _ in range(5):
                gsize = max(4, min(128, int(round(freq))))
                grid = rng.uniform(-1.0, 1.0, size=(gsize, gsize)).astype(np.float32)
                coords = u_base * float(gsize)
                i0 = np.floor(coords).astype(np.int32) % gsize
                i1 = (i0 + 1) % gsize
                f = coords - np.floor(coords)
                f = f * f * (3.0 - 2.0 * f)
                row0 = grid[i0][:, i0] * (1.0 - f)[None, :] + grid[i0][:, i1] * f[None, :]
                row1 = grid[i1][:, i0] * (1.0 - f)[None, :] + grid[i1][:, i1] * f[None, :]
                oct_v = row0 * (1.0 - f)[:, None] + row1 * f[:, None]
                if inflection:
                    oct_v = np.abs(oct_v)
                acc += oct_v * weight
                w_sum += weight
                weight *= ratio
                freq *= freq_ratio
            fbm = acc / max(w_sum, 1e-6)
            val = np.clip(threshold + 0.5 + fbm * (amp * 0.8), 0.0, 1.0)
            if abs(bias) > 1e-4:
                p = math.log(max(0.01, min(0.99, 0.5 - 0.45 * bias))) / math.log(0.5)
                val = np.power(np.clip(val, 0.0, 1.0), p)
            if invert:
                val = 1.0 - val
            val = val.astype(np.float32)
            out_arr = np.empty((res, res, 4), dtype=np.float32)
            out_arr[..., 0] = np.clip(val * cgain[0] + coff[0], 0.0, 1.0)
            out_arr[..., 1] = np.clip(val * cgain[1] + coff[1], 0.0, 1.0)
            out_arr[..., 2] = np.clip(val * cgain[2] + coff[2], 0.0, 1.0)
            out_arr[..., 3] = val
            out_arr = _apply_place2d_sample(out_arr, p2d, res, res)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype in ('cloth', 'noise'):
        p2d = _get_place2d_params(node)
        sig_attrs = [ntype, node, p2d]
        for a in ('amplitude', 'ratio', 'threshold', 'depthMax', 'frequency', 'frequencyRatio', 'time', 'uWidth', 'vWidth', 'uWave', 'vWave', 'randomness', 'widthSpread', 'brightSpread', 'invert'):
            if cmds.attributeQuery(a, node=node, exists=True):
                try:
                    val = cmds.getAttr(f'{node}.{a}')
                    sig_attrs.append((a, round(float(val), 4) if isinstance(val, (int, float)) else val))
                except Exception:
                    pass
        sig = tuple(sig_attrs)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        res = 128
        out_arr = None
        try:
            vals = cmds.colorAtPoint(node, o='RGB', su=res, sv=res, minU=0.0, maxU=1.0, minV=0.0, maxV=1.0)
            if vals and len(vals) == res * res * 3:
                # Maya cmds.colorAtPoint(su, sv) iterates U outer, V inner -> transpose(1, 0, 2) to (V, U, 3)
                rgb = np.asarray(vals, dtype=np.float32).reshape(res, res, 3).transpose(1, 0, 2)
                out_arr = np.empty((res, res, 4), dtype=np.float32)
                out_arr[..., :3] = np.clip(rgb, 0.0, 1.0)
                out_arr[..., 3] = np.clip(0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2], 0.0, 1.0)
        except Exception:
            out_arr = None
        if out_arr is not None:
            _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
            return (1.0, 1.0, 1.0), out_arr, sig
        return (0.5, 0.5, 0.5), None, sig

    if ntype == 'simplexNoise':
        amp = _get_float(node, 'amplitude', 1.0)
        scale = max(0.05, _get_float(node, 'scale', 1.0))
        octaves = max(1, min(6, int(round(_get_float(node, 'octaves', 3.0)))))
        ratio = max(0.05, min(1.0, _get_float(node, 'ratio', 0.707)))
        freq_ratio = max(0.1, _get_float(node, 'frequencyRatio', 2.0))
        p2d = _get_place2d_params(node)
        sig = ('simplexNoise', node, round(amp, 4), round(scale, 4), octaves, round(ratio, 4), round(freq_ratio, 4), p2d)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        res = 256
        # Deterministic seed per node name so different simplexNoise nodes have distinct patterns
        seed = 2166136261
        for ch in node:
            seed = ((seed ^ ord(ch)) * 16777619) & 0xFFFFFFFF
        rng = np.random.default_rng(seed)
        acc = np.zeros((res, res), dtype=np.float32)
        weight = 1.0
        w_sum = 0.0
        freq = max(1.0, scale)
        f_step = freq_ratio if freq_ratio >= 1.25 else (1.0 + freq_ratio)
        u_lin = np.linspace(0.0, 1.0, res, endpoint=False, dtype=np.float32)
        for _ in range(octaves):
            gsize = max(4, min(128, int(round(freq * 2.0))))
            grid = rng.random((gsize, gsize), dtype=np.float32)
            coords = u_lin * float(gsize)
            i0 = np.floor(coords).astype(np.int32) % gsize
            i1 = (i0 + 1) % gsize
            f = coords - np.floor(coords)
            f = f * f * f * (f * (f * 6.0 - 15.0) + 10.0)
            r0 = grid[i0][:, i0] * (1.0 - f)[None, :] + grid[i0][:, i1] * f[None, :]
            r1 = grid[i1][:, i0] * (1.0 - f)[None, :] + grid[i1][:, i1] * f[None, :]
            acc += (r0 * (1.0 - f)[:, None] + r1 * f[:, None]) * weight
            w_sum += weight
            weight *= ratio
            freq *= f_step
        n_val = acc / max(w_sum, 1e-6)
        # Stretch contrast slightly to match Maya simplexNoise [0..1] range (mean ~0.5, spanning 0..1)
        n_min, n_max = float(n_val.min()), float(n_val.max())
        if n_max > n_min + 1e-5:
            n_val = (n_val - n_min) / (n_max - n_min)
        val = np.clip(n_val * amp, 0.0, 1.0).astype(np.float32)
        out_arr = np.empty((res, res, 4), dtype=np.float32)
        out_arr[..., 0] = val
        out_arr[..., 1] = val
        out_arr[..., 2] = val
        out_arr[..., 3] = 1.0
        out_arr = _apply_place2d_sample(out_arr, p2d)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiColorCorrect':
        src_n, _ = _source_node(node, 'input')
        if src_n:
            c_in, arr_in, sig_in = _evaluate_color_source(src_n, depth + 1)
        else:
            c_in, arr_in, sig_in = _get_rgb(node, 'input', (0.5, 0.5, 0.5)), None, ('const',)
        gamma = _get_float(node, 'gamma', 1.0)
        sat = _get_float(node, 'saturation', 1.0)
        exp_v = _get_float(node, 'exposure', 0.0)
        mult = _get_rgb(node, 'multiply', (1.0, 1.0, 1.0))
        add = _get_rgb(node, 'add', (0.0, 0.0, 0.0))
        inv = _get_bool(node, 'invert', False)
        sig = ('aiColorCorrect', sig_in, round(gamma, 4), round(sat, 4), round(exp_v, 4), mult, add, inv)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        def _cc(rgb):
            x = np.maximum(rgb, 0.0)
            if abs(gamma - 1.0) > 1e-4 and gamma > 1e-4:
                x = np.power(x, 1.0 / gamma)
            if abs(sat - 1.0) > 1e-4:
                l = (0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2])[..., None]
                x = l + (x - l) * sat
            if abs(exp_v) > 1e-4:
                x = x * (2.0 ** exp_v)
            x = x * np.asarray(mult, dtype=np.float32) + np.asarray(add, dtype=np.float32)
            if inv:
                x = 1.0 - x
            return np.maximum(x, 0.0).astype(np.float32)
        if arr_in is None:
            out_c = _cc(np.asarray(c_in, dtype=np.float32))
            res = (float(out_c[0]), float(out_c[1]), float(out_c[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = arr_in.copy()
        out_arr[..., :3] = _cc(out_arr[..., :3])
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiRange':
        src_n, _ = _source_node(node, 'input')
        if src_n:
            c_in, arr_in, sig_in = _evaluate_color_source(src_n, depth + 1)
        else:
            c_in, arr_in, sig_in = _get_rgb(node, 'input', (0.5, 0.5, 0.5)), None, ('const',)
        imin = _get_float(node, 'inputMin', 0.0)
        imax = _get_float(node, 'inputMax', 1.0)
        omin = _get_float(node, 'outputMin', 0.0)
        omax = _get_float(node, 'outputMax', 1.0)
        sig = ('aiRange', sig_in, round(imin, 4), round(imax, 4), round(omin, 4), round(omax, 4))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        def _rng(x):
            t = np.clip((x - imin) / max(imax - imin, 1e-6), 0.0, 1.0)
            return (omin + t * (omax - omin)).astype(np.float32)
        if arr_in is None:
            out_c = _rng(np.asarray(c_in, dtype=np.float32))
            res = (float(out_c[0]), float(out_c[1]), float(out_c[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = arr_in.copy()
        out_arr[..., :3] = _rng(out_arr[..., :3])
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'remapValue':
        in_src, in_plug = _source_node(node, 'inputValue')
        if in_src:
            c_in, arr_in, sig_in = _evaluate_color_source(in_src, depth + 1, out_plug=in_plug)
            s_in, ch_2d = _extract_plug_scalar(arr_in, c_in, in_src, in_plug, depth + 1)
            sig_in = (sig_in, in_plug)
        else:
            s_in = _get_float(node, 'inputValue', 0.0)
            ch_2d = None
            sig_in = ('const', round(s_in, 5))

        imin = _get_float(node, 'inputMin', 0.0)
        imax = _get_float(node, 'inputMax', 1.0)
        omin = _get_float(node, 'outputMin', 0.0)
        omax = _get_float(node, 'outputMax', 1.0)
        want_color = bool(out_plug and 'outColor' in out_plug)
        if want_color:
            c_idx = cmds.getAttr(f'{node}.color', multiIndices=True) or []
            c_entries = [
                (
                    _get_float(node, f'color[{i}].color_Position', 0.0),
                    _get_rgb(node, f'color[{i}].color_Color', (0.0, 0.0, 0.0)),
                    int(_get_float(node, f'color[{i}].color_Interp', 1.0)),
                )
                for i in c_idx
            ]
            sig = ('remapValue_col', sig_in, round(imin, 4), round(imax, 4),
                   tuple((round(p, 4), tuple(round(x, 4) for x in cc), it) for p, cc, it in sorted(c_entries)))
            cached = _subgraph_cache.get(sig)
            if cached is not None:
                return cached[0], cached[1], sig
            lut = _eval_1d_ramp_entries(c_entries, 512) if c_entries else None
            if ch_2d is None:
                t = max(0.0, min(1.0, (s_in - imin) / max(imax - imin, 1e-6)))
                if lut is not None:
                    cc = lut[int(round(t * 511.0))]
                    res = (float(cc[0]), float(cc[1]), float(cc[2]))
                else:
                    res = (t, t, t)
                _subgraph_cache[sig] = (res, None)
                return res, None, sig
            t = np.clip((ch_2d - imin) / max(imax - imin, 1e-6), 0.0, 1.0)
            out_arr = np.ones((ch_2d.shape[0], ch_2d.shape[1], 4), dtype=np.float32)
            if lut is not None:
                idx_f = np.clip(t * 511.0, 0.0, 511.0).astype(np.int32)
                out_arr[..., :3] = lut[idx_f]
            else:
                out_arr[..., 0] = t
                out_arr[..., 1] = t
                out_arr[..., 2] = t
            _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
            return (1.0, 1.0, 1.0), out_arr, sig

        v_idx = cmds.getAttr(f'{node}.value', multiIndices=True) or []
        v_sig = tuple(
            (
                round(_get_float(node, f'value[{i}].value_Position', 0.0), 4),
                round(_get_float(node, f'value[{i}].value_FloatValue', 0.0), 4),
                int(_get_float(node, f'value[{i}].value_Interp', 1.0)),
            )
            for i in v_idx
        )
        sig = ('remapValue', sig_in, round(imin, 4), round(imax, 4), round(omin, 4), round(omax, 4), v_sig)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if ch_2d is None:
            t = np.array([max(0.0, min(1.0, (s_in - imin) / max(imax - imin, 1e-6)))], dtype=np.float32)
            cv = _eval_scalar_curve(node, 'value', t)[0] if v_idx else t[0]
            ov = float(omin + cv * (omax - omin))
            res = (ov, ov, ov)
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        t = np.clip((ch_2d - imin) / max(imax - imin, 1e-6), 0.0, 1.0)
        cv = _eval_scalar_curve(node, 'value', t) if v_idx else t
        ov = (omin + cv * (omax - omin)).astype(np.float32)
        out_arr = np.empty((ch_2d.shape[0], ch_2d.shape[1], 4), dtype=np.float32)
        out_arr[..., 0] = ov
        out_arr[..., 1] = ov
        out_arr[..., 2] = ov
        out_arr[..., 3] = np.clip(ov, 0.0, 1.0)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'reverse':
        in_src, in_plug = _source_node(node, 'input')
        if not in_src:
            in_src, in_plug = _source_node(node, 'inputX')
        if in_src:
            c_in, arr_in, sig_in = _evaluate_color_source(in_src, depth + 1, out_plug=in_plug)
        else:
            c_in, arr_in, sig_in = _get_rgb(node, 'input', (0.0, 0.0, 0.0)), None, ('const',)
        sig = ('reverse', sig_in, in_plug)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if arr_in is None:
            res = (max(0.0, min(1.0, 1.0 - float(c_in[0]))),
                   max(0.0, min(1.0, 1.0 - float(c_in[1]))),
                   max(0.0, min(1.0, 1.0 - float(c_in[2]))))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = arr_in.copy()
        if in_plug and 'Alpha' in in_plug:
            _, ch = _extract_plug_scalar(arr_in, c_in, in_src, in_plug, depth + 1)
            inv_ch = np.clip(1.0 - ch, 0.0, 1.0).astype(np.float32)
            out_arr[..., 0] = inv_ch
            out_arr[..., 1] = inv_ch
            out_arr[..., 2] = inv_ch
            out_arr[..., 3] = inv_ch
        else:
            out_arr[..., :3] = np.clip(1.0 - arr_in[..., :3], 0.0, 1.0).astype(np.float32)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'remapHsv':
        # Supports whole .color connection OR per-channel .colorR/.colorG/.colorB connections (e.g. file.outAlpha -> colorR/G/B)
        src_n, src_plug = _source_node(node, 'color')
        deferred_scalar_2d = None
        if src_n:
            c_in, arr_in, sig_in = _evaluate_color_source(src_n, depth + 1, out_plug=src_plug)
            if src_plug and ('Alpha' in src_plug or 'outValue' in src_plug):
                sv, c2 = _extract_plug_scalar(arr_in, c_in, src_n, src_plug, depth + 1)
                c_in = (float(sv), float(sv), float(sv))
                deferred_scalar_2d = c2
                arr_in = None
                sig_in = ('remapHsv_scalar', sig_in, src_plug)
        else:
            ch_srcs = [_source_node(node, f'color{ch}') for ch in ('R', 'G', 'B')]
            if any(s for s, _ in ch_srcs):
                if ch_srcs[0][0] and ch_srcs[0] == ch_srcs[1] == ch_srcs[2]:
                    cs_n, cs_p = ch_srcs[0]
                    cc, ca, csig = _evaluate_color_source(cs_n, depth + 1, out_plug=cs_p)
                    sv, c2 = _extract_plug_scalar(ca, cc, cs_n, cs_p, depth + 1)
                    c_in = (float(sv), float(sv), float(sv))
                    sig_in = ('remapHsv_ch_same', csig, cs_p)
                    deferred_scalar_2d = c2
                    arr_in = None
                else:
                    base_c = list(_get_rgb(node, 'color', (0.5, 0.5, 0.5)))
                    ch_2ds = [None, None, None]
                    ch_sigs = []
                    th = tw = 0
                    for ci, (cs_n, cs_p) in enumerate(ch_srcs):
                        if cs_n:
                            cc, ca, csig = _evaluate_color_source(cs_n, depth + 1, out_plug=cs_p)
                            sv, c2 = _extract_plug_scalar(ca, cc, cs_n, cs_p, depth + 1)
                            base_c[ci] = float(sv)
                            ch_2ds[ci] = c2
                            if c2 is not None and c2.shape[0] > th:
                                th, tw = c2.shape[0], c2.shape[1]
                            ch_sigs.append((csig, cs_p))
                        else:
                            ch_sigs.append(('const', round(base_c[ci], 4)))
                    sig_in = ('remapHsv_ch', tuple(ch_sigs))
                    c_in = (base_c[0], base_c[1], base_c[2])
                    if th > 0:
                        arr_in = np.ones((th, tw, 4), dtype=np.float32)
                        for ci in range(3):
                            if ch_2ds[ci] is not None:
                                arr_in[..., ci] = _resize_2d(ch_2ds[ci], th, tw) if ch_2ds[ci].shape[:2] != (th, tw) else ch_2ds[ci]
                            else:
                                arr_in[..., ci] = np.float32(base_c[ci])
                    else:
                        arr_in = None
            else:
                c_in, arr_in, sig_in = _get_rgb(node, 'color', (0.5, 0.5, 0.5)), None, ('const',)

        sig = ('remapHsv', sig_in, _remap_hsv_sig(node))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig

        if deferred_scalar_2d is not None:
            arr_in = np.ones((deferred_scalar_2d.shape[0], deferred_scalar_2d.shape[1], 4), dtype=np.float32)
            arr_in[..., 0] = deferred_scalar_2d
            arr_in[..., 1] = deferred_scalar_2d
            arr_in[..., 2] = deferred_scalar_2d

        if arr_in is None:
            rgb = np.array([[list(c_in)]], dtype=np.float32)
            out_rgb = _apply_remap_hsv_rgb(node, rgb)[0, 0]
            res = (float(out_rgb[0]), float(out_rgb[1]), float(out_rgb[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig

        out_arr = arr_in.copy()
        out_arr[..., :3] = _apply_remap_hsv_rgb(node, out_arr[..., :3])
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'remapColor':
        # Supports whole .color connection OR individual .colorR/.colorG/.colorB connections
        src_n, src_plug = _source_node(node, 'color')
        if src_n:
            c_in, arr_in, sig_in = _evaluate_color_source(src_n, depth + 1, out_plug=src_plug)
        else:
            ch_srcs = [_source_node(node, f'color{ch}') for ch in ('R', 'G', 'B')]
            if any(s for s, _ in ch_srcs):
                base_c = list(_get_rgb(node, 'color', (0.0, 0.0, 0.0)))
                ch_2ds = [None, None, None]
                ch_sigs = []
                th = tw = 0
                for ci, (cs_n, cs_p) in enumerate(ch_srcs):
                    if cs_n:
                        cc, ca, csig = _evaluate_color_source(cs_n, depth + 1, out_plug=cs_p)
                        sv, c2 = _extract_plug_scalar(ca, cc, cs_n, cs_p, depth + 1)
                        base_c[ci] = float(sv)
                        ch_2ds[ci] = c2
                        if c2 is not None and c2.shape[0] > th:
                            th, tw = c2.shape[0], c2.shape[1]
                        ch_sigs.append((csig, cs_p))
                    else:
                        ch_sigs.append(('const', round(base_c[ci], 4)))
                sig_in = ('remapColor_ch', tuple(ch_sigs))
                c_in = (base_c[0], base_c[1], base_c[2])
                if th > 0:
                    arr_in = np.ones((th, tw, 4), dtype=np.float32)
                    for ci in range(3):
                        if ch_2ds[ci] is not None:
                            arr_in[..., ci] = _resize_2d(ch_2ds[ci], th, tw) if ch_2ds[ci].shape[:2] != (th, tw) else ch_2ds[ci]
                        else:
                            arr_in[..., ci] = np.float32(base_c[ci])
                else:
                    arr_in = None
            else:
                c_in, arr_in, sig_in = _get_rgb(node, 'color', (0.0, 0.0, 0.0)), None, ('const',)

        imin = _get_float(node, 'inputMin', 0.0)
        imax = _get_float(node, 'inputMax', 1.0)
        omin = _get_float(node, 'outputMin', 0.0)
        omax = _get_float(node, 'outputMax', 1.0)
        rc_curves = []
        for cname in ('red', 'green', 'blue'):
            idxs = cmds.getAttr(f'{node}.{cname}', multiIndices=True) or []
            rc_curves.append(tuple(
                (
                    round(_get_float(node, f'{cname}[{i}].{cname}_Position', 0.0), 4),
                    round(_get_float(node, f'{cname}[{i}].{cname}_FloatValue', 0.0), 4),
                    int(_get_float(node, f'{cname}[{i}].{cname}_Interp', 1.0)),
                )
                for i in idxs
            ))
        sig = ('remapColor', sig_in, round(imin, 4), round(imax, 4), round(omin, 4), round(omax, 4), tuple(rc_curves))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        r_lut, r_id = _scalar_curve_lut(node, 'red')
        g_lut, g_id = _scalar_curve_lut(node, 'green')
        b_lut, b_id = _scalar_curve_lut(node, 'blue')
        span = max(imax - imin, 1e-6)
        def _apply_rc(rgb_arr):
            t = np.clip((rgb_arr - np.float32(imin)) / np.float32(span), 0.0, 1.0)
            out_c = np.empty_like(t, dtype=np.float32)
            for ci, (lut, is_id) in enumerate(((r_lut, r_id), (g_lut, g_id), (b_lut, b_id))):
                ch_t = t[..., ci]
                cv = lut[np.clip(ch_t * 511.0, 0.0, 511.0).astype(np.int32)] if (not is_id and lut is not None) else ch_t
                out_c[..., ci] = np.float32(omin) + cv * np.float32(omax - omin)
            return out_c
        if arr_in is None:
            out_rgb = _apply_rc(np.array([[list(c_in)]], dtype=np.float32))[0, 0]
            res = (float(out_rgb[0]), float(out_rgb[1]), float(out_rgb[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = arr_in.copy()
        out_arr[..., :3] = _apply_rc(arr_in[..., :3])
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'setRange':
        src_n, src_plug = _source_node(node, 'value')
        if src_n:
            c_in, arr_in, sig_in = _evaluate_color_source(src_n, depth + 1, out_plug=src_plug)
        else:
            ch_srcs = [_source_node(node, f'value{ch}') for ch in ('X', 'Y', 'Z')]
            if any(s for s, _ in ch_srcs):
                base_c = list(_get_rgb(node, 'value', (0.0, 0.0, 0.0)))
                ch_2ds = [None, None, None]
                ch_sigs = []
                th = tw = 0
                for ci, (cs_n, cs_p) in enumerate(ch_srcs):
                    if cs_n:
                        cc, ca, csig = _evaluate_color_source(cs_n, depth + 1, out_plug=cs_p)
                        sv, c2 = _extract_plug_scalar(ca, cc, cs_n, cs_p, depth + 1)
                        base_c[ci] = float(sv)
                        ch_2ds[ci] = c2
                        if c2 is not None and c2.shape[0] > th:
                            th, tw = c2.shape[0], c2.shape[1]
                        ch_sigs.append((csig, cs_p))
                    else:
                        ch_sigs.append(('const', round(base_c[ci], 4)))
                sig_in = ('setRange_ch', tuple(ch_sigs))
                c_in = (base_c[0], base_c[1], base_c[2])
                if th > 0:
                    arr_in = np.ones((th, tw, 4), dtype=np.float32)
                    for ci in range(3):
                        if ch_2ds[ci] is not None:
                            arr_in[..., ci] = _resize_2d(ch_2ds[ci], th, tw) if ch_2ds[ci].shape[:2] != (th, tw) else ch_2ds[ci]
                        else:
                            arr_in[..., ci] = np.float32(base_c[ci])
                else:
                    arr_in = None
            else:
                c_in, arr_in, sig_in = _get_rgb(node, 'value', (0.0, 0.0, 0.0)), None, ('const',)
        omin = np.array(_get_rgb(node, 'min', (0.0, 0.0, 0.0)), dtype=np.float32)
        omax = np.array(_get_rgb(node, 'max', (1.0, 1.0, 1.0)), dtype=np.float32)
        old_min = np.array(_get_rgb(node, 'oldMin', (0.0, 0.0, 0.0)), dtype=np.float32)
        old_max = np.array(_get_rgb(node, 'oldMax', (1.0, 1.0, 1.0)), dtype=np.float32)
        sig = ('setRange', sig_in, tuple(round(float(x), 4) for x in omin), tuple(round(float(x), 4) for x in omax),
               tuple(round(float(x), 4) for x in old_min), tuple(round(float(x), 4) for x in old_max))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        denom = np.where(np.abs(old_max - old_min) > 1e-6, old_max - old_min, np.float32(1.0))
        def _sr(x):
            t = np.clip((x - old_min) / denom, 0.0, 1.0)
            return (omin + t * (omax - omin)).astype(np.float32)
        if arr_in is None:
            oc = _sr(np.asarray(c_in, dtype=np.float32))
            res = (float(oc[0]), float(oc[1]), float(oc[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = arr_in.copy()
        out_arr[..., :3] = _sr(arr_in[..., :3])
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'clamp':
        src_n, src_plug = _source_node(node, 'input')
        if src_n:
            c_in, arr_in, sig_in = _evaluate_color_source(src_n, depth + 1, out_plug=src_plug)
        else:
            src_r, plug_r = _source_node(node, 'inputR')
            if src_r:
                c_in, arr_in, sig_in = _evaluate_color_source(src_r, depth + 1, out_plug=plug_r)
            else:
                c_in, arr_in, sig_in = _get_rgb(node, 'input', (0.0, 0.0, 0.0)), None, ('const',)
        cmin = np.array(_get_rgb(node, 'min', (0.0, 0.0, 0.0)), dtype=np.float32)
        cmax = np.array(_get_rgb(node, 'max', (1.0, 1.0, 1.0)), dtype=np.float32)
        sig = ('clamp', sig_in, tuple(round(float(x), 4) for x in cmin), tuple(round(float(x), 4) for x in cmax))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if arr_in is None:
            oc = np.clip(np.asarray(c_in, dtype=np.float32), cmin, cmax)
            res = (float(oc[0]), float(oc[1]), float(oc[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = arr_in.copy()
        out_arr[..., :3] = np.clip(arr_in[..., :3], cmin, cmax).astype(np.float32)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiClamp':
        c_in, arr_in, sig_in = _eval_color_input(node, 'input', (0.0, 0.0, 0.0), depth + 1)
        mode = int(_get_float(node, 'mode', 0.0))
        if mode == 1:
            cmin = np.array(_get_rgb(node, 'minColor', (0.0, 0.0, 0.0)), dtype=np.float32)
            cmax = np.array(_get_rgb(node, 'maxColor', (1.0, 1.0, 1.0)), dtype=np.float32)
        else:
            mn = _get_float(node, 'min', 0.0)
            mx = _get_float(node, 'max', 1.0)
            cmin = np.array((mn, mn, mn), dtype=np.float32)
            cmax = np.array((mx, mx, mx), dtype=np.float32)
        sig = ('aiClamp', mode, sig_in, tuple(round(float(x), 4) for x in cmin), tuple(round(float(x), 4) for x in cmax))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if arr_in is None:
            oc = np.clip(np.asarray(c_in, dtype=np.float32), cmin, cmax)
            res = (float(oc[0]), float(oc[1]), float(oc[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = arr_in.copy()
        out_arr[..., :3] = np.clip(arr_in[..., :3], cmin, cmax).astype(np.float32)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiRampFloat':
        in_src, in_plug = _source_node(node, 'input')
        uv_input = _arnold_uv_ramp_input(node)
        if uv_input is not None:
            s_in, ch_2d, sig_in = uv_input
        elif in_src:
            c_in, arr_in, sig_in = _evaluate_color_source(in_src, depth + 1, out_plug=in_plug)
            s_in, ch_2d = _extract_plug_scalar(arr_in, c_in, in_src, in_plug, depth + 1)
            sig_in = (sig_in, in_plug)
        else:
            s_in = _get_float(node, 'input', 0.0)
            ch_2d = None
            sig_in = ('const', round(s_in, 5))
        r_idx = cmds.getAttr(f'{node}.ramp', multiIndices=True) or []
        r_sig = tuple(
            (
                round(_get_float(node, f'ramp[{i}].ramp_Position', 0.0), 4),
                round(_get_float(node, f'ramp[{i}].ramp_FloatValue', 0.0), 4),
                int(_get_float(node, f'ramp[{i}].ramp_Interp', 1.0)),
            )
            for i in r_idx
        )
        sig = ('aiRampFloat', sig_in, r_sig)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if ch_2d is None:
            t = np.array([max(0.0, min(1.0, float(s_in)))], dtype=np.float32)
            ov = float(_eval_scalar_curve(node, 'ramp', t)[0]) if r_idx else float(t[0])
            res = (ov, ov, ov)
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        t = np.clip(ch_2d, 0.0, 1.0).astype(np.float32)
        ov = _eval_scalar_curve(node, 'ramp', t).astype(np.float32) if r_idx else t
        out_arr = np.empty((ch_2d.shape[0], ch_2d.shape[1], 4), dtype=np.float32)
        out_arr[..., 0] = ov
        out_arr[..., 1] = ov
        out_arr[..., 2] = ov
        out_arr[..., 3] = np.clip(ov, 0.0, 1.0)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiRampRgb':
        in_src, in_plug = _source_node(node, 'input')
        uv_input = _arnold_uv_ramp_input(node)
        if uv_input is not None:
            s_in, ch_2d, sig_in = uv_input
        elif in_src:
            c_in, arr_in, sig_in = _evaluate_color_source(in_src, depth + 1, out_plug=in_plug)
            s_in, ch_2d = _extract_plug_scalar(arr_in, c_in, in_src, in_plug, depth + 1)
            sig_in = (sig_in, in_plug)
        else:
            s_in = _get_float(node, 'input', 0.0)
            ch_2d = None
            sig_in = ('const', round(s_in, 5))
        ramp_attr = 'ramp' if _attr_exists(node, 'ramp') else 'aiRamp'
        r_idx = cmds.getAttr(f'{node}.{ramp_attr}', multiIndices=True) or []
        c_entries = [
            (
                _get_float(node, f'{ramp_attr}[{i}].{ramp_attr}_Position', _get_float(node, f'{ramp_attr}[{i}].aiRampp', 0.0)),
                _get_rgb(node, f'{ramp_attr}[{i}].{ramp_attr}_Color', _get_rgb(node, f'{ramp_attr}[{i}].aiRampcv', (0.0, 0.0, 0.0))),
                int(_get_float(node, f'{ramp_attr}[{i}].{ramp_attr}_Interp', _get_float(node, f'{ramp_attr}[{i}].aiRampi', 1.0))),
            )
            for i in r_idx
        ]
        sig = ('aiRampRgb_2d', sig_in, tuple((round(p, 4), tuple(round(x, 4) for x in cc), it) for p, cc, it in sorted(c_entries)))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        lut = _eval_1d_ramp_entries(c_entries, 512) if c_entries else None
        if ch_2d is None:
            t = max(0.0, min(1.0, float(s_in)))
            if lut is not None:
                cc = lut[int(round(t * 511.0))]
                res = (float(cc[0]), float(cc[1]), float(cc[2]))
            else:
                res = (t, t, t)
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = np.ones((ch_2d.shape[0], ch_2d.shape[1], 4), dtype=np.float32)
        if lut is not None:
            idx_f = np.clip(ch_2d * 511.0, 0.0, 511.0).astype(np.int32)
            out_arr[..., :3] = lut[idx_f]
        else:
            out_arr[..., 0] = ch_2d
            out_arr[..., 1] = ch_2d
            out_arr[..., 2] = ch_2d
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'layeredTexture':
        ep = _sync_eval_cache.get((node, None))
        if ep is not None:
            return ep
        active_layers, any_2d, target_h, target_w = _collect_preblend_layers(node, depth)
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
            if mode == 10:   # Arnold layer_rgba hard_light (Maya Saturate; branches on base <= 0.5)
                hl = np.where(base <= 0.5, 2.0 * base * top, 1.0 - 2.0 * (1.0 - base) * (1.0 - top))
                return hl * alpha + base * (1.0 - alpha)
            if mode == 11:   # Arnold layer_rgba exclusion (Maya Desaturate)
                return (base + top - 2.0 * base * top) * alpha + base * (1.0 - alpha)
            if mode == 12:   # Illuminate
                return base * (2.0 * top * alpha + (1.0 - alpha))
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

    # --- Tier 1: Extended Maya & Arnold 2D / Math / Color / Layer Nodes ---
    if ntype == 'aiImage':
        fn, cs, _ = _get_node_texture_path_and_cs(node)
        eff_path = _resolve_node_tile_path(node, fn)
        if eff_path:
            ss = _get_float(node, 'sscale', 1.0)
            ts = _get_float(node, 'tscale', 1.0)
            so = _get_float(node, 'soffset', 0.0)
            to = _get_float(node, 'toffset', 0.0)
            mul = _get_rgb(node, 'multiply', (1.0, 1.0, 1.0))
            off = _get_rgb(node, 'offset', (0.0, 0.0, 0.0))
            sig = ('aiImage', eff_path, cs, round(ss, 4), round(ts, 4), round(so, 4), round(to, 4), mul, off)
            cached = _subgraph_cache.get(sig)
            if cached is not None:
                return cached[0], cached[1], sig
            raw = _read_image_path_rgba(eff_path, cs, _is_acescg_workspace())
            if raw is not None:
                p2d = (ss, ts, so, to, 0.0, 0.0, True, True)
                arr = _apply_place2d_sample(raw, p2d).copy()
                arr[..., :3] = arr[..., :3] * np.asarray(mul, dtype=np.float32) + np.asarray(off, dtype=np.float32)
                _subgraph_cache[sig] = ((1.0, 1.0, 1.0), arr)
                return (1.0, 1.0, 1.0), arr, sig
        mc = _get_rgb(node, 'missingTextureColor', (0.5, 0.5, 0.5))
        return mc, None, ('aiImage_missing', fn, _active_udim_tile, mc)

    if ntype == 'blendColors':
        c1_c, c1_a, c1_s = _eval_color_input(node, 'color1', (1.0, 0.0, 0.0), depth + 1)
        c2_c, c2_a, c2_s = _eval_color_input(node, 'color2', (0.0, 0.0, 1.0), depth + 1)
        b_c, b_a, b_s = _eval_scalar_input(node, 'blender', 0.5, depth + 1)
        sig = ('blendColors', c1_s, c2_s, b_s)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if c1_a is None and c2_a is None and b_a is None:
            w = max(0.0, min(1.0, float(b_c)))
            res = tuple(float(c1_c[k] * w + c2_c[k] * (1.0 - w)) for k in range(3))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(c1_a, c2_a, b_a)
        a1 = _to_rgb_2d(c1_c, c1_a, th, tw)
        a2 = _to_rgb_2d(c2_c, c2_a, th, tw)
        w = _to_scalar_2d(b_c, b_a, th, tw)[..., None]
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = a1 * w + a2 * (1.0 - w)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'multiplyDivide':
        op = int(_get_float(node, 'operation', 1.0))
        c1_c, c1_a, c1_s = _eval_color_input(node, 'input1', (1.0, 1.0, 1.0), depth + 1, ch_suffixes=('X', 'Y', 'Z'))
        c2_c, c2_a, c2_s = _eval_color_input(node, 'input2', (1.0, 1.0, 1.0), depth + 1, ch_suffixes=('X', 'Y', 'Z'))
        sig = ('multiplyDivide', op, c1_s, c2_s)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        def _md(x, y):
            if op == 0:
                return x
            if op == 2:
                return x / np.where(np.abs(y) < 1e-6, np.float32(1e-6), y)
            if op == 3:
                return np.power(np.maximum(x, np.float32(0.0)), y)
            return x * y
        if c1_a is None and c2_a is None:
            r = _md(np.asarray(c1_c, dtype=np.float32), np.asarray(c2_c, dtype=np.float32))
            res = (float(r[0]), float(r[1]), float(r[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(c1_a, c2_a)
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = _md(_to_rgb_2d(c1_c, c1_a, th, tw), _to_rgb_2d(c2_c, c2_a, th, tw))
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'plusMinusAverage':
        op = int(_get_float(node, 'operation', 1.0))
        idxs3 = cmds.getAttr(f'{node}.input3D', multiIndices=True) or []
        idxs1 = cmds.getAttr(f'{node}.input1D', multiIndices=True) or []
        items = []
        if idxs3:
            for idx in sorted(idxs3):
                items.append(_eval_color_input(node, f'input3D[{idx}]', (0.0, 0.0, 0.0), depth + 1, ch_suffixes=('x', 'y', 'z')))
        elif idxs1:
            for idx in sorted(idxs1):
                sv, sa, ss = _eval_scalar_input(node, f'input1D[{idx}]', 0.0, depth + 1)
                a4 = None
                if sa is not None:
                    a4 = np.ones((sa.shape[0], sa.shape[1], 4), dtype=np.float32)
                    a4[..., 0] = a4[..., 1] = a4[..., 2] = sa
                items.append(((sv, sv, sv), a4, ss))
        if not items:
            return (0.0, 0.0, 0.0), None, ('pma_empty',)
        sig = ('pma', op, tuple(it[2] for it in items))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if all(it[1] is None for it in items):
            acc = np.asarray(items[0][0], dtype=np.float32).copy()
            for it in items[1:]:
                v = np.asarray(it[0], dtype=np.float32)
                if op == 2:
                    acc -= v
                elif op != 0:
                    acc += v
            if op == 3 and len(items) > 1:
                acc /= float(len(items))
            res = (float(acc[0]), float(acc[1]), float(acc[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(*(it[1] for it in items))
        acc = _to_rgb_2d(items[0][0], items[0][1], th, tw).copy()
        for it in items[1:]:
            v = _to_rgb_2d(it[0], it[1], th, tw)
            if op == 2:
                acc -= v
            elif op != 0:
                acc += v
        if op == 3 and len(items) > 1:
            acc /= np.float32(len(items))
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = acc
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'gammaCorrect':
        vc, va, vs = _eval_color_input(node, 'value', (0.0, 0.0, 0.0), depth + 1, ch_suffixes=('X', 'Y', 'Z'))
        gc, ga, gs = _eval_color_input(node, 'gamma', (1.0, 1.0, 1.0), depth + 1, ch_suffixes=('X', 'Y', 'Z'))
        sig = ('gammaCorrect', vs, gs)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if va is None and ga is None:
            gv = np.maximum(np.asarray(gc, dtype=np.float32), np.float32(1e-4))
            r = np.power(np.maximum(np.asarray(vc, dtype=np.float32), np.float32(0.0)), np.float32(1.0) / gv)
            res = (float(r[0]), float(r[1]), float(r[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(va, ga)
        g2 = np.maximum(_to_rgb_2d(gc, ga, th, tw), np.float32(1e-4))
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = np.power(np.maximum(_to_rgb_2d(vc, va, th, tw), np.float32(0.0)), np.float32(1.0) / g2)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype in ('condition', 'aiCompare'):
        is_ai = (ntype == 'aiCompare')
        op = int(_get_float(node, 'test' if is_ai else 'operation', 0.0))
        f1_c, f1_a, f1_s = _eval_scalar_input(node, 'input1' if is_ai else 'firstTerm', 0.0, depth + 1)
        f2_c, f2_a, f2_s = _eval_scalar_input(node, 'input2' if is_ai else 'secondTerm', 0.0, depth + 1)
        if is_ai:
            ct_c, ct_a, ct_s = (1.0, 1.0, 1.0), None, ('c1',)
            cf_c, cf_a, cf_s = (0.0, 0.0, 0.0), None, ('c0',)
        else:
            ct_c, ct_a, ct_s = _eval_color_input(node, 'colorIfTrue', (0.0, 0.0, 0.0), depth + 1)
            cf_c, cf_a, cf_s = _eval_color_input(node, 'colorIfFalse', (1.0, 1.0, 1.0), depth + 1)
        sig = (ntype, op, f1_s, f2_s, ct_s, cf_s)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        def _cmp(a, b):
            if op == 0: return np.abs(a - b) < 1e-5
            if op == 1: return np.abs(a - b) >= 1e-5
            if op == 2: return a > b
            if op == 3: return a >= b
            if op == 4: return a < b
            return a <= b
        if all(x is None for x in (f1_a, f2_a, ct_a, cf_a)):
            res = ct_c if bool(_cmp(f1_c, f2_c)) else cf_c
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(f1_a, f2_a, ct_a, cf_a)
        m = _cmp(_to_scalar_2d(f1_c, f1_a, th, tw), _to_scalar_2d(f2_c, f2_a, th, tw))[..., None]
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = np.where(m, _to_rgb_2d(ct_c, ct_a, th, tw), _to_rgb_2d(cf_c, cf_a, th, tw))
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype in ('rgbToHsv', 'hsvToRgb'):
        in_attr = 'inRgb' if ntype == 'rgbToHsv' else 'inHsv'
        vc, va, vs = _eval_color_input(node, in_attr, (0.0, 0.0, 0.0), depth + 1)
        sig = (ntype, vs)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        fn_conv = _maya_rgb_to_hsv_np if ntype == 'rgbToHsv' else _maya_hsv_to_rgb_np
        if va is None:
            r = fn_conv(np.array([[list(vc)]], dtype=np.float32))[0, 0]
            res = (float(r[0]), float(r[1]), float(r[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = va.copy()
        out_arr[..., :3] = fn_conv(out_arr[..., :3])
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiLayerRgba':
        layers = []
        any_2d = False
        th = tw = 1
        for i in range(1, 9):
            if i > 1 and not _get_bool(node, f'enable{i}', False):
                continue
            if i == 1 and cmds.attributeQuery('enable1', node=node, exists=True) and not _get_bool(node, 'enable1', True):
                continue
            cc, ca, cs = _eval_color_input(node, f'input{i}', (0.0, 0.0, 0.0), depth + 1)
            mc, ma, ms = _eval_scalar_input(node, f'mix{i}', 1.0, depth + 1)
            op_name = 'over'
            try:
                op_name = str(cmds.getAttr(f'{node}.operation{i}', asString=True) or 'over').lower()
            except Exception:
                pass
            if ca is not None:
                any_2d = True
                th, tw = max(th, ca.shape[0]), max(tw, ca.shape[1])
            if ma is not None:
                any_2d = True
                th, tw = max(th, ma.shape[0]), max(tw, ma.shape[1])
            layers.append((i, op_name, cc, ca, cs, mc, ma, ms))
        if not layers:
            return (0.0, 0.0, 0.0), None, ('aiLayerRgba_empty',)
        sig = ('aiLayerRgba', tuple((i, op, cs, ms) for i, op, _, _, cs, _, _, ms in layers))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if not any_2d:
            acc = np.zeros(3, dtype=np.float32)
            first = True
            for _, op_name, cc, _, _, mc, _, _ in layers:
                top = np.asarray(cc, dtype=np.float32)
                a = np.float32(max(0.0, min(1.0, float(mc))))
                acc = top * a if first else _apply_arnold_blend_op(acc, top, a, op_name)
                first = False
            res = (float(acc[0]), float(acc[1]), float(acc[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        acc = np.zeros((th, tw, 3), dtype=np.float32)
        first = True
        for _, op_name, cc, ca, _, mc, ma, _ in layers:
            top = _to_rgb_2d(cc, ca, th, tw)
            a = np.clip(_to_scalar_2d(mc, ma, th, tw), 0.0, 1.0)[..., None]
            acc = (top * a) if first else _apply_arnold_blend_op(acc, top, a, op_name)
            first = False
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = acc
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiLayerFloat':
        layers = []
        any_2d = False
        th = tw = 1
        for i in range(1, 9):
            if i > 1 and not _get_bool(node, f'enable{i}', False):
                continue
            vc, va, vs = _eval_scalar_input(node, f'input{i}', 0.0, depth + 1)
            mc, ma, ms = _eval_scalar_input(node, f'mix{i}', 1.0, depth + 1)
            if va is not None:
                any_2d = True
                th, tw = max(th, va.shape[0]), max(tw, va.shape[1])
            if ma is not None:
                any_2d = True
                th, tw = max(th, ma.shape[0]), max(tw, ma.shape[1])
            layers.append((i, vc, va, vs, mc, ma, ms))
        if not layers:
            return (0.0, 0.0, 0.0), None, ('aiLayerFloat_empty',)
        sig = ('aiLayerFloat', tuple((i, vs, ms) for i, _, _, vs, _, _, ms in layers))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if not any_2d:
            acc = 0.0
            first = True
            for _, vc, _, _, mc, _, _ in layers:
                a = max(0.0, min(1.0, float(mc)))
                acc = (vc * a) if first else (acc * (1.0 - a) + vc * a)
                first = False
            res = (float(acc), float(acc), float(acc))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        acc = np.zeros((th, tw), dtype=np.float32)
        first = True
        for _, vc, va, _, mc, ma, _ in layers:
            top = _to_scalar_2d(vc, va, th, tw)
            a = np.clip(_to_scalar_2d(mc, ma, th, tw), 0.0, 1.0)
            acc = (top * a) if first else (acc * (1.0 - a) + top * a)
            first = False
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., 0] = out_arr[..., 1] = out_arr[..., 2] = acc
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiComposite':
        ac, aa, asig = _eval_color_input(node, 'A', (0.0, 0.0, 0.0), depth + 1)
        bc, ba, bsig = _eval_color_input(node, 'B', (0.0, 0.0, 0.0), depth + 1)
        op_name = 'over'
        try:
            op_name = str(cmds.getAttr(f'{node}.operation', asString=True) or 'over').lower()
        except Exception:
            pass
        sig = ('aiComposite', op_name, asig, bsig)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if aa is None and ba is None:
            r = _apply_arnold_blend_op(np.asarray(bc, dtype=np.float32), np.asarray(ac, dtype=np.float32), np.float32(1.0), op_name)
            res = (float(r[0]), float(r[1]), float(r[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(aa, ba)
        a_rgb = _to_rgb_2d(ac, aa, th, tw)
        b_rgb = _to_rgb_2d(bc, ba, th, tw)
        alpha = aa[..., 3:4] if (aa is not None and aa.shape[:2] == (th, tw)) else (
            _resize_2d(aa[..., 3], th, tw)[..., None] if aa is not None else np.float32(1.0)
        )
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = _apply_arnold_blend_op(b_rgb, a_rgb, alpha, op_name)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiMixRgba':
        c1_c, c1_a, c1_s = _eval_color_input(node, 'input1', (0.0, 0.0, 0.0), depth + 1)
        c2_c, c2_a, c2_s = _eval_color_input(node, 'input2', (1.0, 1.0, 1.0), depth + 1)
        mc, ma, ms = _eval_scalar_input(node, 'mix', 0.5, depth + 1)
        sig = ('aiMixRgba', c1_s, c2_s, ms)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if c1_a is None and c2_a is None and ma is None:
            w = max(0.0, min(1.0, float(mc)))
            res = tuple(float(c1_c[k] * (1.0 - w) + c2_c[k] * w) for k in range(3))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(c1_a, c2_a, ma)
        w = np.clip(_to_scalar_2d(mc, ma, th, tw), 0.0, 1.0)[..., None]
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = _to_rgb_2d(c1_c, c1_a, th, tw) * (1.0 - w) + _to_rgb_2d(c2_c, c2_a, th, tw) * w
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype in ('aiAdd', 'aiSubtract', 'aiMultiply', 'aiDivide', 'aiPow', 'aiMin', 'aiMax'):
        def1 = (1.0, 1.0, 1.0) if ntype in ('aiMultiply', 'aiDivide', 'aiPow') else (0.0, 0.0, 0.0)
        c1_c, c1_a, c1_s = _eval_color_input(node, 'input1', def1, depth + 1)
        c2_c, c2_a, c2_s = _eval_color_input(node, 'input2', def1, depth + 1)
        sig = (ntype, c1_s, c2_s)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        def _binop(x, y):
            if ntype == 'aiAdd': return x + y
            if ntype == 'aiSubtract': return x - y
            if ntype == 'aiMultiply': return x * y
            if ntype == 'aiDivide': return x / np.where(np.abs(y) < 1e-6, np.float32(1e-6), y)
            if ntype == 'aiPow': return np.power(np.maximum(x, np.float32(0.0)), y)
            if ntype == 'aiMin': return np.minimum(x, y)
            return np.maximum(x, y)
        if c1_a is None and c2_a is None:
            r = _binop(np.asarray(c1_c, dtype=np.float32), np.asarray(c2_c, dtype=np.float32))
            res = (float(r[0]), float(r[1]), float(r[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(c1_a, c2_a)
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = _binop(_to_rgb_2d(c1_c, c1_a, th, tw), _to_rgb_2d(c2_c, c2_a, th, tw))
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype in ('aiAbs', 'aiNegate', 'aiComplement', 'aiExp', 'aiLog'):
        vc, va, vs = _eval_color_input(node, 'input', (0.0, 0.0, 0.0), depth + 1)
        sig = (ntype, vs)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        def _unop(x):
            if ntype == 'aiAbs': return np.abs(x)
            if ntype == 'aiNegate': return -x
            if ntype == 'aiComplement': return np.float32(1.0) - x
            if ntype == 'aiExp': return np.exp(np.clip(x, -20.0, 20.0))
            return np.log(np.maximum(x, np.float32(1e-6)))
        if va is None:
            r = _unop(np.asarray(vc, dtype=np.float32))
            res = (float(r[0]), float(r[1]), float(r[2]))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = va.copy()
        out_arr[..., :3] = _unop(out_arr[..., :3])
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype in ('aiRgbToFloat', 'aiColorToFloat', 'aiRgbaToFloat'):
        vc, va, vs = _eval_color_input(node, 'input', (0.0, 0.0, 0.0), depth + 1)
        mode = int(_get_float(node, 'mode', 3.0))  # 0=min, 1=max, 2=avg, 3=sum, 4=lum
        sig = ('aiRgbToFloat', mode, vs)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        def _r2f(rgb):
            if mode == 0: return np.min(rgb, axis=-1)
            if mode == 1: return np.max(rgb, axis=-1)
            if mode == 2: return np.mean(rgb, axis=-1)
            if mode == 3: return np.sum(rgb, axis=-1)
            return 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
        if va is None:
            v = float(_r2f(np.asarray(vc, dtype=np.float32)))
            res = (v, v, v)
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        v2 = _r2f(va[..., :3]).astype(np.float32)
        out_arr = np.ones((v2.shape[0], v2.shape[1], 4), dtype=np.float32)
        out_arr[..., 0] = out_arr[..., 1] = out_arr[..., 2] = out_arr[..., 3] = v2
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiDot':
        # Arnold vectors may be wired as a whole or on individual XYZ plugs.
        # Keep signed/HDR coefficients when using dot products as matrix rows.
        xyz = ('X', 'Y', 'Z')
        zero = (0.0, 0.0, 0.0)
        lc, la, ls = _eval_color_input(node, 'input1', zero, depth + 1, xyz)
        rc, ra, rs = _eval_color_input(node, 'input2', zero, depth + 1, xyz)
        sig = ('aiDot', ls, rs)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        th, tw = _max_hw(la, ra)
        left = np.asarray(lc, dtype=np.float32) if la is None else _to_rgb_2d(lc, la, th, tw)
        right = np.asarray(rc, dtype=np.float32) if ra is None else _to_rgb_2d(rc, ra, th, tw)
        dot = np.einsum('...i,...i->...', left, right)
        if dot.ndim == 0:
            res = (float(dot),) * 3
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = np.ones((th, tw, 4), dtype=np.float32)
        out_arr[..., :3] = dot[..., None]
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiFloatToRgba':
        rc, ra, rs = _eval_scalar_input(node, 'r', 0.0, depth + 1)
        gc, ga, gs = _eval_scalar_input(node, 'g', 0.0, depth + 1)
        bc, ba, bs = _eval_scalar_input(node, 'b', 0.0, depth + 1)
        ac, aa, asig = _eval_scalar_input(node, 'a', 1.0, depth + 1)
        sig = ('aiFloatToRgba', rs, gs, bs, asig)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        if all(x is None for x in (ra, ga, ba, aa)):
            res = (float(rc), float(gc), float(bc))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        th, tw = _max_hw(ra, ga, ba, aa)
        out_arr = np.empty((th, tw, 4), dtype=np.float32)
        out_arr[..., 0] = _to_scalar_2d(rc, ra, th, tw)
        out_arr[..., 1] = _to_scalar_2d(gc, ga, th, tw)
        out_arr[..., 2] = _to_scalar_2d(bc, ba, th, tw)
        out_arr[..., 3] = _to_scalar_2d(ac, aa, th, tw)
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiShuffle':
        vc, va, vs = _eval_color_input(node, 'color', (0.0, 0.0, 0.0), depth + 1)
        chs = [int(_get_float(node, f'channel{c}', i)) for i, c in enumerate(('R', 'G', 'B', 'A'))]
        invs = [_get_bool(node, f'negate{c}', False) for c in ('R', 'G', 'B', 'A')]
        sig = ('aiShuffle', vs, tuple(chs), tuple(invs))
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        def _pick(arr4, ci, inv):
            if ci == 4: v = np.zeros_like(arr4[..., 0])
            elif ci == 5: v = np.ones_like(arr4[..., 0])
            else: v = arr4[..., max(0, min(3, ci))]
            return (np.float32(1.0) - v) if inv else v
        if va is None:
            a4 = np.array([vc[0], vc[1], vc[2], 1.0], dtype=np.float32)
            res = tuple(float(_pick(a4, chs[k], invs[k])) for k in range(3))
            _subgraph_cache[sig] = (res, None)
            return res, None, sig
        out_arr = np.empty_like(va)
        for k in range(4):
            out_arr[..., k] = _pick(va, chs[k], invs[k])
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    if ntype == 'aiSwitch':
        idx = int(round(_get_float(node, 'index', 0.0)))
        idx = max(0, min(19, idx))
        return _eval_color_input(node, f'input{idx}', (0.0, 0.0, 0.0), depth + 1)

    if ntype == 'aiUserDataColor':
        dc = _get_rgb(node, 'defaultValue', _get_rgb(node, 'default', (0.5, 0.5, 0.5)))
        return dc, None, ('aiUserDataColor', dc)

    if ntype == 'aiUserDataFloat':
        df = _get_float(node, 'default', 0.0)
        return (df, df, df), None, ('aiUserDataFloat', round(df, 5))

    if ntype == 'aiTriplanar':
        # 2D fallback: evaluate primary input texture (DXR uses seamless 3D box projection!)
        return _eval_color_input(node, 'input', (0.5, 0.5, 0.5), depth + 1)

    if ntype == 'aiAmbientOcclusion':
        wc = _get_rgb(node, 'white', (1.0, 1.0, 1.0))
        return wc, None, ('aiAO_2d', wc)

    if ntype in ('aiNoise', 'aiCellNoise'):
        # Fast 2D procedural fallback (DXR evaluates seamless 3D aiNoise/aiCellNoise per-pixel!)
        sc = _get_rgb(node, 'scale', (1.0, 1.0, 1.0))
        octs = max(1, min(6, int(_get_float(node, 'octaves', 1.0))))
        c1 = _get_rgb(node, 'color1', (0.0, 0.0, 0.0)) if ntype == 'aiNoise' else (0.0, 0.0, 0.0)
        c2 = _get_rgb(node, 'color2', (1.0, 1.0, 1.0)) if ntype == 'aiNoise' else _get_rgb(node, 'palette', (1.0, 1.0, 1.0))
        sig = (ntype + '_2d', tuple(round(x, 3) for x in sc), octs, c1, c2)
        cached = _subgraph_cache.get(sig)
        if cached is not None:
            return cached[0], cached[1], sig
        res_n = 128
        u = np.linspace(0.0, max(0.5, abs(sc[0]) * 4.0), res_n, dtype=np.float32)
        v = np.linspace(0.0, max(0.5, abs(sc[1]) * 4.0), res_n, dtype=np.float32)
        ug, vg = np.meshgrid(u, v)
        acc = np.zeros((res_n, res_n), dtype=np.float32)
        amp = 0.5
        freq = 1.0
        norm = 0.0
        for oi in range(octs):
            px = ug * freq
            py = vg * freq
            ix, iy = np.floor(px).astype(np.int32), np.floor(py).astype(np.int32)
            fx, fy = px - ix, py - iy
            fx = fx * fx * (3.0 - 2.0 * fx)
            fy = fy * fy * (3.0 - 2.0 * fy)
            def _h2(x, y, sd):
                n = (x * 374761393 + y * 668265263 + sd * 1442695041) & 0x7FFFFFFF
                n = ((n ^ (n >> 13)) * 1274126177) & 0x7FFFFFFF
                return ((n ^ (n >> 16)) & 0xFFFF).astype(np.float32) / 65535.0
            v00 = _h2(ix, iy, oi + 1)
            v10 = _h2(ix + 1, iy, oi + 1)
            v01 = _h2(ix, iy + 1, oi + 1)
            v11 = _h2(ix + 1, iy + 1, oi + 1)
            val = (v00 * (1.0 - fx) + v10 * fx) * (1.0 - fy) + (v01 * (1.0 - fx) + v11 * fx) * fy
            acc += val * amp
            norm += amp
            amp *= 0.5
            freq *= 2.0
        n01 = np.clip(acc / max(norm, 1e-5), 0.0, 1.0)
        out_arr = np.ones((res_n, res_n, 4), dtype=np.float32)
        c1a = np.asarray(c1, dtype=np.float32)
        c2a = np.asarray(c2, dtype=np.float32)
        out_arr[..., :3] = c1a * (1.0 - n01[..., None]) + c2a * n01[..., None]
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig

    # --- Tier 2: Universal Automatic Fallback Baker for ANY remaining Maya/lookdevKit/procedural node ---
    u_const, u_arr, u_sig = _universal_sample_shading_node(node, out_plug=out_plug, depth=depth)
    if u_sig is not None:
        return u_const, u_arr, u_sig

    return (1.0, 1.0, 1.0), None, ('unknown', ntype)


# --- Tier 1 & Tier 2 Helper Evaluators ---

def _max_hw(*arrs):
    th, tw = 1, 1
    for a in arrs:
        if a is not None:
            th = max(th, int(a.shape[0]))
            tw = max(tw, int(a.shape[1]))
    return th, tw


def _resize_2d(arr, th, tw):
    if arr.shape[0] == th and arr.shape[1] == tw:
        return arr
    yi = np.linspace(0, arr.shape[0] - 1, th).astype(np.int32)
    xi = np.linspace(0, arr.shape[1] - 1, tw).astype(np.int32)
    if arr.ndim == 2:
        return arr[np.ix_(yi, xi)]
    return arr[np.ix_(yi, xi)]


def _to_rgb_2d(const_rgb, arr, th, tw):
    if arr is None:
        out = np.empty((th, tw, 3), dtype=np.float32)
        out[..., 0] = float(const_rgb[0])
        out[..., 1] = float(const_rgb[1])
        out[..., 2] = float(const_rgb[2])
        return out
    if arr.ndim == 2:
        r = _resize_2d(arr, th, tw).astype(np.float32, copy=False)
        return np.repeat(r[..., None], 3, axis=-1)
    return _resize_2d(arr[..., :3], th, tw).astype(np.float32, copy=False)


def _to_scalar_2d(const_s, arr, th, tw):
    if arr is None:
        return np.full((th, tw), float(const_s), dtype=np.float32)
    s2 = arr[..., 0] if arr.ndim == 3 else arr
    return _resize_2d(s2, th, tw).astype(np.float32, copy=False)


def _arnold_uv_ramp_input(node):
    """Arnold U/V ramps use surface UVs even when Input has a connection.

    Keep the UDIM tile origin until the ramp wrap is applied: a V ramp
    clamped over tiles 1021+ must evaluate at its final stop, not at local V
    or at a connected roughness texture. Arrays follow the bottom-up layout
    used by file textures and GPU uploads.
    """
    mode = int(_get_float(node, 'type', 0.0))
    if mode not in (1, 2):
        return None
    tile = _active_udim_tile or (0, 0)
    wrap = int(_get_float(node, 'wrap', 1.0))
    offset = _get_float(node, 'offset', 0.0)
    offset_scale = _get_float(node, 'offsetScale', 1.0)
    res = DEFAULT_TEX_RES
    t = (np.arange(res, dtype=np.float32) + np.float32(0.5)) / res
    t = t + np.float32(tile[mode - 1])
    # MtoA wrapUvs does not wrap the ordinary surface UV path. The ramp
    # wrap mode below controls these coordinates (verified against Arnold).
    t = t + np.float32(offset * offset_scale)
    if wrap == 0:
        t = t - np.floor(t)
    elif wrap == 2:
        t = np.float32(1.0) - np.abs(np.mod(t, np.float32(2.0)) - np.float32(1.0))
    else:
        t = np.clip(t, 0.0, 1.0)
    ch = np.broadcast_to(t[None, :] if mode == 1 else t[:, None], (res, res))
    sig = ('arnold_uv_ramp', mode, tile, wrap, offset, offset_scale, res)
    return 0.0, ch, sig


def _eval_scalar_input(node, attr, default=0.0, depth=0):
    src, plug = _source_node(node, attr)
    if src and cmds.objExists(src):
        cc, ca, cs = _evaluate_color_source(src, depth, out_plug=plug)
        sv, sa = _extract_plug_scalar(ca, cc, src, plug, depth)
        return float(sv), sa, (cs, plug)
    v = _get_float(node, attr, default)
    return float(v), None, ('s', round(float(v), 5))


def _eval_color_input(node, attr, default=(0.0, 0.0, 0.0), depth=0, ch_suffixes=('R', 'G', 'B')):
    src, plug = _source_node(node, attr)
    if src and cmds.objExists(src):
        return _evaluate_color_source(src, depth, out_plug=plug)
    # Check per-channel connections (e.g. input1X/Y/Z or colorR/G/B)
    ch_srcs = []
    any_conn = False
    for k, suf in enumerate(ch_suffixes):
        cs_n, cs_p = _source_node(node, f'{attr}{suf}')
        if cs_n and cmds.objExists(cs_n):
            any_conn = True
        ch_srcs.append((cs_n, cs_p))
    if any_conn:
        vals = []
        arrs = []
        sigs = []
        base_rgb = _get_rgb(node, attr, default)
        for k, (cs_n, cs_p) in enumerate(ch_srcs):
            if cs_n:
                cc, ca, cs = _evaluate_color_source(cs_n, depth, out_plug=cs_p)
                sv, sa = _extract_plug_scalar(ca, cc, cs_n, cs_p, depth)
                vals.append(float(sv))
                arrs.append(sa)
                sigs.append((cs, cs_p))
            else:
                v = float(base_rgb[k])
                vals.append(v)
                arrs.append(None)
                sigs.append(('c', round(v, 5)))
        sig = ('ch3', tuple(sigs))
        if all(a is None for a in arrs):
            return (vals[0], vals[1], vals[2]), None, sig
        th, tw = _max_hw(*arrs)
        out = np.ones((th, tw, 4), dtype=np.float32)
        for k in range(3):
            out[..., k] = _to_scalar_2d(vals[k], arrs[k], th, tw)
        return (1.0, 1.0, 1.0), out, sig
    col = _get_rgb(node, attr, default)
    return col, None, ('c', tuple(round(float(x), 5) for x in col))


def _maya_rgb_to_hsv_np(rgb):
    """Maya-compatible RGB -> HSV where H is in [0, 360], S and V in [0, 1]."""
    r = rgb[..., 0]
    g = rgb[..., 1]
    b = rgb[..., 2]
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    delta = cmax - cmin
    h = np.zeros_like(cmax, dtype=np.float32)
    nz = delta > 1e-6
    mr = nz & (cmax == r)
    mg = nz & (cmax == g) & (~mr)
    mb = nz & (~mr) & (~mg)
    h[mr] = 60.0 * (((g[mr] - b[mr]) / delta[mr]) % 6.0)
    h[mg] = 60.0 * (((b[mg] - r[mg]) / delta[mg]) + 2.0)
    h[mb] = 60.0 * (((r[mb] - g[mb]) / delta[mb]) + 4.0)
    s = np.where(cmax > 1e-6, delta / np.maximum(cmax, 1e-6), np.float32(0.0))
    return np.stack([h, s, cmax], axis=-1).astype(np.float32)


def _maya_hsv_to_rgb_np(hsv):
    """Maya-compatible HSV -> RGB where H is in [0, 360] (or wrapped), S and V in [0, 1]."""
    h = np.mod(hsv[..., 0], 360.0) / 60.0
    s = np.clip(hsv[..., 1], 0.0, 1.0)
    v = hsv[..., 2]
    i = np.floor(h).astype(np.int32) % 6
    f = h - np.floor(h)
    p = v * (1.0 - s)
    q = v * (1.0 - s * f)
    t = v * (1.0 - s * (1.0 - f))
    r = np.choose(i, [v, q, p, p, t, v])
    g = np.choose(i, [t, v, v, q, p, p])
    b = np.choose(i, [p, p, t, v, v, q])
    return np.stack([r, g, b], axis=-1).astype(np.float32)


def _apply_arnold_blend_op(base, top, alpha, op_name):
    """Arnold aiLayerRgba / aiComposite blend operation on float32 arrays or 3-vectors."""
    op = (op_name or 'over').strip().lower().replace(' ', '_')
    if op in ('overwrite', 'copy', 'none'):
        return top * alpha + base * (1.0 - alpha)
    if op in ('plus', 'add'):
        return base + top * alpha
    if op in ('minus', 'subtract'):
        return np.maximum(base - top * alpha, np.float32(0.0))
    if op == 'multiply':
        return (base * top) * alpha + base * (1.0 - alpha)
    if op == 'divide':
        dv = base / np.where(np.abs(top) < 1e-5, np.float32(1e-5), top)
        return dv * alpha + base * (1.0 - alpha)
    if op == 'screen':
        sc = 1.0 - (1.0 - base) * (1.0 - top)
        return sc * alpha + base * (1.0 - alpha)
    if op == 'overlay':
        ov = np.where(base <= 0.5, 2.0 * base * top, 1.0 - 2.0 * (1.0 - base) * (1.0 - top))
        return ov * alpha + base * (1.0 - alpha)
    if op == 'hard_light':
        hl = np.where(base <= 0.5, 2.0 * base * top, 1.0 - 2.0 * (1.0 - base) * (1.0 - top))
        return hl * alpha + base * (1.0 - alpha)
    if op == 'soft_light':
        sl = (1.0 - 2.0 * top) * base * base + 2.0 * top * base
        return sl * alpha + base * (1.0 - alpha)
    if op in ('lighten', 'max'):
        return np.maximum(base, top) * alpha + base * (1.0 - alpha)
    if op in ('darken', 'min'):
        return np.minimum(base, top) * alpha + base * (1.0 - alpha)
    if op == 'difference':
        return np.abs(base - top) * alpha + base * (1.0 - alpha)
    if op == 'exclusion':
        return (base + top - 2.0 * base * top) * alpha + base * (1.0 - alpha)
    if op == 'average':
        return (0.5 * (base + top)) * alpha + base * (1.0 - alpha)
    # Default: over
    return top * alpha + base * (1.0 - alpha)


_UNIVERSAL_UV_GRID_CACHE = {}
_UNIVERSAL_SKIP_ATTRS = frozenset((
    'caching', 'frozen', 'isHistoricallyInteresting', 'nodeState', 'binMembership',
    'message', 'identification', 'iconName', 'viewMode', 'templateVersion',
    'uiTreatment', 'customTreatment', 'creator', 'creationDate', 'rmbCommand',
    'templateName', 'templatePath', 'viewName', 'blackBox', 'publishedNodeInfo',
))


def _node_attr_sig(node, depth=0, visited=None):
    """Build a compact deterministic signature of node + upstream attributes for Tier 2 cache invalidation."""
    if visited is None:
        visited = set()
    if not node or depth > 4 or node in visited or not cmds.objExists(node):
        return ()
    visited.add(node)
    nt = cmds.nodeType(node)
    if nt.startswith('animCurve'):
        return (nt, node, _get_float(node, 'output'))
    parts = [nt, node]
    try:
        attrs = cmds.listAttr(node, read=True, write=True, scalar=True, visible=True) or []
        for a in attrs[:48]:
            if a in _UNIVERSAL_SKIP_ATTRS or '.' in a:
                continue
            try:
                v = cmds.getAttr(f'{node}.{a}')
                if isinstance(v, float):
                    parts.append((a, round(v, 4)))
                elif isinstance(v, (int, bool, str)):
                    parts.append((a, v))
            except Exception:
                pass
    except Exception:
        pass
    try:
        conns = cmds.listConnections(node, s=True, d=False, plugs=True, connections=True) or []
        up_sigs = []
        for i in range(0, len(conns), 2):
            dst_p, src_p = conns[i], conns[i + 1]
            src_n = src_p.split('.', 1)[0]
            if not cmds.objExists(src_n):
                continue
            snt = cmds.nodeType(src_n)
            if snt in ('colorManagementGlobals', 'defaultColorMgtGlobals', 'defaultTextureList', 'nodeGraphEditorInfo'):
                continue
            up_sigs.append((dst_p.split('.', 1)[-1], src_p.split('.', 1)[-1], _node_attr_sig(src_n, depth + 1, visited)))
        if up_sigs:
            parts.append(('up', tuple(up_sigs)))
    except Exception:
        pass
    return tuple(parts)


def _get_universal_uv_grid(res=128):
    cached = _UNIVERSAL_UV_GRID_CACHE.get(res)
    if cached is not None:
        return cached
    import maya.OpenMaya as om1
    n = res * res
    u_arr = om1.MFloatArray(n)
    v_arr = om1.MFloatArray(n)
    pts = om1.MFloatPointArray()
    ref_pts = om1.MFloatPointArray()
    nrms = om1.MFloatVectorArray()
    flts = om1.MFloatArray(n)
    inv_r = 1.0 / float(res)
    flt_sz = inv_r
    nrm_z = om1.MFloatVector(0.0, 0.0, 1.0)
    idx = 0
    for iy in range(res):
        v = (iy + 0.5) * inv_r
        py = v * 2.0 - 1.0
        for ix in range(res):
            u = (ix + 0.5) * inv_r
            px = u * 2.0 - 1.0
            u_arr.set(u, idx)
            v_arr.set(v, idx)
            pt = om1.MFloatPoint(px, py, 0.0)
            pts.append(pt)
            ref_pts.append(pt)
            nrms.append(nrm_z)
            flts.set(flt_sz, idx)
            idx += 1
    cam = om1.MFloatMatrix()
    cam.setToIdentity()
    cached = (cam, pts, u_arr, v_arr, nrms, ref_pts, flts)
    _UNIVERSAL_UV_GRID_CACHE[res] = cached
    return cached


def _universal_sample_shading_node(node, out_plug=None, depth=0, res=128):
    """Tier 2 universal fallback baker via Maya MRenderUtil.sampleShadingNetwork (+ safe ai* upstream passthrough)."""
    if not node or depth > 10 or not cmds.objExists(node):
        return (1.0, 1.0, 1.0), None, None
    ntype = cmds.nodeType(node)

    # Unknown Arnold ai* shaders cannot be evaluated by Maya SW sampleShadingNetwork: pass through primary upstream input
    if ntype.startswith('ai'):
        for cand_attr in ('input', 'input1', 'color', 'shader', 'shader1', 'baseColor', 'value'):
            if cmds.attributeQuery(cand_attr, node=node, exists=True):
                src_n, src_p = _source_node(node, cand_attr)
                if src_n and cmds.objExists(src_n):
                    return _evaluate_color_source(src_n, depth + 1, out_plug=src_p)
        for cand_attr in ('color', 'default', 'value', 'input', 'input1'):
            if cmds.attributeQuery(cand_attr, node=node, exists=True):
                try:
                    v = cmds.getAttr(f'{node}.{cand_attr}')
                    if isinstance(v, list) and v and isinstance(v[0], (tuple, list)) and len(v[0]) >= 3:
                        col = (float(v[0][0]), float(v[0][1]), float(v[0][2]))
                        return col, None, ('ai_fallback_rgb', ntype, col)
                    if isinstance(v, (int, float)):
                        fv = float(v)
                        return (fv, fv, fv), None, ('ai_fallback_f', ntype, round(fv, 5))
                except Exception:
                    pass
        return (1.0, 1.0, 1.0), None, None

    # Determine output plug to sample
    plug_attr = None
    if out_plug:
        short_p = out_plug.split('.', 1)[-1]
        if cmds.attributeQuery(short_p, node=node, exists=True):
            plug_attr = short_p
    if not plug_attr:
        for cand in ('outColor', 'outValue', 'output', 'outFloat', 'outAlpha', 'outTransparency'):
            if cmds.attributeQuery(cand, node=node, exists=True):
                plug_attr = cand
                break
    if not plug_attr:
        return (1.0, 1.0, 1.0), None, None

    sig = ('univ_sample', ntype, plug_attr, res, _node_attr_sig(node))
    cached = _subgraph_cache.get(sig)
    if cached is not None:
        return cached[0], cached[1], sig

    try:
        import maya.OpenMaya as om1
        import maya.OpenMayaRender as omr1
        cam, pts, u_arr, v_arr, nrms, ref_pts, flts = _get_universal_uv_grid(res)
        rc = om1.MFloatVectorArray()
        rt = om1.MFloatVectorArray()
        n = res * res
        omr1.MRenderUtil.sampleShadingNetwork(
            f'{node}.{plug_attr}', n, False, False, cam,
            pts, u_arr, v_arr, nrms, ref_pts, None, None, flts, rc, rt,
        )
        if rc.length() != n:
            return (1.0, 1.0, 1.0), None, None
        rgb = np.empty((n, 3), dtype=np.float32)
        for i in range(n):
            v = rc[i]
            rgb[i, 0] = v.x
            rgb[i, 1] = v.y
            rgb[i, 2] = v.z
        rgb = rgb.reshape(res, res, 3)
        # Scalar plugs populate x (with y,z == 0); replicate across RGB
        if plug_attr in ('outAlpha', 'outFloat', 'outValue') and float(np.max(np.abs(rgb[..., 1]))) < 1e-6 and float(np.max(np.abs(rgb[..., 2]))) < 1e-6:
            rgb[..., 1] = rgb[..., 0]
            rgb[..., 2] = rgb[..., 0]
        rgb = np.nan_to_num(rgb, nan=0.0, posinf=10.0, neginf=0.0)
        # If spatially constant across the entire UV grid, avoid allocating a GPU texture
        cmin = rgb.min(axis=(0, 1))
        cmax = rgb.max(axis=(0, 1))
        if float(np.max(cmax - cmin)) < 1e-4:
            res_c = (float(rgb[0, 0, 0]), float(rgb[0, 0, 1]), float(rgb[0, 0, 2]))
            _subgraph_cache[sig] = (res_c, None)
            return res_c, None, sig
        out_arr = np.ones((res, res, 4), dtype=np.float32)
        out_arr[..., :3] = rgb
        # Also populate alpha from outAlpha if available when sampling outColor
        if plug_attr == 'outColor' and cmds.attributeQuery('outAlpha', node=node, exists=True):
            try:
                ra = om1.MFloatVectorArray()
                rta = om1.MFloatVectorArray()
                omr1.MRenderUtil.sampleShadingNetwork(
                    f'{node}.outAlpha', n, False, False, cam,
                    pts, u_arr, v_arr, nrms, ref_pts, None, None, flts, ra, rta,
                )
                if ra.length() == n:
                    a_buf = np.fromiter((ra[i].x for i in range(n)), dtype=np.float32, count=n).reshape(res, res)
                    out_arr[..., 3] = np.clip(np.nan_to_num(a_buf, nan=1.0), 0.0, 1.0)
            except Exception:
                pass
        _subgraph_cache[sig] = ((1.0, 1.0, 1.0), out_arr)
        return (1.0, 1.0, 1.0), out_arr, sig
    except Exception:
        return (1.0, 1.0, 1.0), None, None


def _resolve_source_color_and_tex(src, src_plug=None, default=(0.8, 0.8, 0.8)):
    """Resolve an upstream color subgraph into (const_rgb, tex_id), supporting multi-tile UDIM sets."""
    global _active_udim_tile
    if not src:
        return default, -1
    if (_in_sync_eval and _active_udim_tile is None and src_plug == 'outColor'
            and cmds.nodeType(src) == 'file'):
        resident = _resident_file_texture(src)
        if resident >= 0:
            return (1., 1., 1.), resident
    udim_tiles = _collect_udim_tiles_in_subgraph(src)
    if udim_tiles:
        tile_ids = {}
        tile_sigs = []
        any_2d = False
        prev_tile = _active_udim_tile
        try:
            for tile in udim_tiles:
                _active_udim_tile = tile
                c_rgb, arr_2d, sig = _evaluate_color_source(src, out_plug=src_plug)
                if arr_2d is not None:
                    any_2d = True
                    tid = _upload_texture_array(arr_2d, ('tex2d', sig))
                else:
                    const_px = np.array([[[c_rgb[0], c_rgb[1], c_rgb[2], 1.0]]], dtype=np.float32)
                    tid = _upload_texture_array(const_px, ('tex2d_const', sig, tuple(round(x, 5) for x in c_rgb)))
                if tid >= 0:
                    tile_ids[tile] = tid
                    tile_sigs.append((tile, sig))
        finally:
            _active_udim_tile = prev_tile
        if any_2d and tile_ids:
            vid = _upload_udim_set(tile_ids, ('udim_color', tuple(tile_sigs)))
            if vid >= 0:
                return (1.0, 1.0, 1.0), vid
    const_rgb, arr_2d, sig = _evaluate_color_source(src, out_plug=src_plug)
    if arr_2d is not None:
        tex_id = _upload_texture_array(arr_2d, ('tex2d', sig))
        return (1.0, 1.0, 1.0), tex_id
    return const_rgb, -1


def _resolve_rgb_mean(node, attr, default=(1.0, 1.0, 1.0)):
    return _material_channel(node, (attr,), 'mean',
                             lambda: _resolve_rgb_mean_impl(node, attr, default))


def _resolve_rgb_mean_impl(node, attr, default=(1.0, 1.0, 1.0)):
    """Read an RGB attribute, evaluating any connected shader/UDIM graph into its representative RGB tuple."""
    src, src_plug = _source_node(node, attr)
    if not src:
        return _get_rgb(node, attr, default)
    const_rgb, arr_2d, _ = _evaluate_color_source(src, out_plug=src_plug)
    if arr_2d is not None:
        return (
            float(arr_2d[..., 0].mean()),
            float(arr_2d[..., 1].mean()),
            float(arr_2d[..., 2].mean()),
        )
    return const_rgb


def _resolve_color_and_tex(node, attr, default=(0.8, 0.8, 0.8)):
    return _material_channel(node, (attr,), ('color', tuple(default)),
                             lambda: _resolve_color_and_tex_impl(node, attr, default))


def _resolve_color_and_tex_impl(node, attr, default=(0.8, 0.8, 0.8)):
    src, src_plug = _source_node(node, attr)
    if not src:
        return _get_rgb(node, attr, default), -1
    return _resolve_source_color_and_tex(src, src_plug=src_plug, default=default)


# --- Material Spec Extraction ---

def _extract_direct_aitoon(toon_node):
    base_col, base_tex = _resolve_color_and_tex(toon_node, 'baseColor', (0.8, 0.8, 0.8))
    base_ramp_node, _ = _source_node(toon_node, 'baseTonemap')
    base_ramp_id = _material_channel(toon_node, ('baseTonemap',), 'toonRamp',
                                     lambda: _extract_ramp_lut(base_ramp_node)) if base_ramp_node else -1

    spec_col = _get_rgb(toon_node, 'specularColor', (1.0, 1.0, 1.0))
    spec_ramp_node, _ = _source_node(toon_node, 'specularTonemap')
    spec_ramp_id = _material_channel(toon_node, ('specularTonemap',), 'toonRamp',
                                     lambda: _extract_ramp_lut(spec_ramp_node)) if spec_ramp_node else -1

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


def _extract_cell_noise_params(node):
    """Read Arnold aiCellNoise parameters cleanly (pattern, density, coordSpace/coord_space, scale, etc.)."""
    sc = _get_rgb(node, 'scale', (1.0, 1.0, 1.0))
    off = _get_rgb(node, 'offset', (0.0, 0.0, 0.0))
    octs = max(1.0, min(8.0, float(_get_float(node, 'octaves', 1.0))))
    lac = max(1.0, _get_float(node, 'lacunarity', 1.92))
    rnd = _get_float(node, 'randomness', 1.0)
    amp = _get_float(node, 'amplitude', 1.0)
    t_val = _get_float(node, 'time', 0.0)
    pat = int(round(_get_float(node, 'pattern', _get_float(node, 'mode', 0.0))))
    dens = _get_float(node, 'density', 0.5)
    cspace = _get_float(node, 'coordSpace', 1.0) if _attr_exists(node, 'coordSpace') else _get_float(node, 'coord_space', 1.0)
    return sc, off, octs, lac, rnd, amp, t_val, pat, dens, cspace


def _extract_cell_noise_mask(node, uv1_nodes=None, depth=0):
    """If node is aiCellNoise (optionally wrapped in remapHsv / remapValue / reverse / clamp),
    return a GPU-evaluable cell-noise mask dict with a 512x1 1D transfer LUT, or None.
    """
    if not node or not cmds.objExists(node) or depth > 6:
        return None
    chain = []
    cur = node
    leaf = None
    for _ in range(7):
        if not cur or not cmds.objExists(cur):
            break
        nt = cmds.nodeType(cur)
        if nt == 'aiCellNoise':
            leaf = cur
            break
        if nt == 'remapHsv':
            chain.append(('remapHsv', cur))
            cur, _ = _source_node(cur, 'color')
        elif nt == 'remapValue':
            chain.append(('remapValue', cur))
            cur, _ = _source_node(cur, 'inputValue')
        elif nt == 'reverse':
            chain.append(('reverse', cur))
            nxt, _ = _source_node(cur, 'input')
            if not nxt:
                nxt, _ = _source_node(cur, 'inputX')
            cur = nxt
        elif nt == 'clamp':
            chain.append(('clamp', cur))
            cur, _ = _source_node(cur, 'input')
        elif nt == 'luminance':
            cur, _ = _source_node(cur, 'value')
        else:
            break
    if not leaf:
        return None

    sc, off, octs, lac, rnd, amp, t_val, pat, dens, cspace = _extract_cell_noise_params(leaf)
    uses_uv1 = _subgraph_uses_uv1(leaf, uv1_nodes) if uv1_nodes else False

    # Build 512x1 1D transfer LUT applying palette + wrapper ops (bottom-up from leaf to root)
    pal = _get_rgb(leaf, 'palette', (1.0, 1.0, 1.0))
    t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
    lut_rgb = np.stack([t * np.float32(pal[0]), t * np.float32(pal[1]), t * np.float32(pal[2])], axis=-1)
    op_sigs = []
    for kind, op_node in reversed(chain):
        if kind == 'remapHsv':
            lut_rgb = _apply_remap_hsv_rgb(op_node, lut_rgb)
            op_sigs.append(('remapHsv', _remap_hsv_sig(op_node)))
        elif kind == 'remapValue':
            imin = _get_float(op_node, 'inputMin', 0.0)
            imax = _get_float(op_node, 'inputMax', 1.0)
            omin = _get_float(op_node, 'outputMin', 0.0)
            omax = _get_float(op_node, 'outputMax', 1.0)
            v_lut, v_id = _scalar_curve_lut(op_node, 'value')
            tt = np.clip((lut_rgb[..., 0] - imin) / max(imax - imin, 1e-6), 0.0, 1.0)
            cv = v_lut[np.clip(tt * 511.0, 0.0, 511.0).astype(np.int32)] if (not v_id and v_lut is not None) else tt
            ov = (omin + cv * (omax - omin)).astype(np.float32)
            lut_rgb = np.stack([ov, ov, ov], axis=-1)
            v_idx = cmds.getAttr(f'{op_node}.value', multiIndices=True) or []
            v_pts = tuple((round(_get_float(op_node, f'value[{i}].value_Position', 0.0), 4),
                           round(_get_float(op_node, f'value[{i}].value_FloatValue', 0.0), 4)) for i in v_idx)
            op_sigs.append(('remapValue', round(imin, 4), round(imax, 4), round(omin, 4), round(omax, 4), v_pts))
        elif kind == 'reverse':
            lut_rgb = 1.0 - lut_rgb
            op_sigs.append(('reverse',))
        elif kind == 'clamp':
            mn = _get_rgb(op_node, 'min', (0.0, 0.0, 0.0))
            mx = _get_rgb(op_node, 'max', (1.0, 1.0, 1.0))
            for ch in range(3):
                lut_rgb[..., ch] = np.clip(lut_rgb[..., ch], mn[ch], mx[ch])
            op_sigs.append(('clamp', mn, mx))

    rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
    rgba[0, :, :3] = np.clip(lut_rgb, 0.0, 1.0)
    rgba[0, :, 3] = rgba[0, :, 0]
    lut_sig = ('toon_cell_lut', tuple(round(x, 4) for x in pal), tuple(op_sigs))
    lut_tex_id = _upload_texture_array(rgba, lut_sig)
    return dict(
        scale=sc, offset=off, octaves=octs, lacunarity=lac,
        randomness=rnd, amplitude=amp, time=t_val,
        pattern=pat, density=dens, coord_space=cspace,
        lut_tex_id=lut_tex_id, uses_uv1=uses_uv1,
    )


def _ai_layer_blend_op_code(layer_node, idx):
    """Map Arnold aiLayerRgba.operation{idx} string to GPU layered toon blend code."""
    try:
        op_name = str(cmds.getAttr(f'{layer_node}.operation{idx}', asString=True) or 'over').lower()
    except Exception:
        op_name = 'over'
    if op_name in ('plus', 'add'):
        return 1
    if op_name == 'multiply':
        return 2
    if op_name == 'screen':
        return 3
    if op_name in ('minus', 'subtract'):
        return 4
    return 0  # overwrite / over


def _resolve_toon_term_b(node, plug, uv1_nodes):
    """Resolve a 2D UV or procedural Term B mask for a layered toon combiner."""
    if not node or not cmds.objExists(node):
        return None
    cn = _extract_cell_noise_mask(node, uv1_nodes=uv1_nodes)
    if cn is not None:
        return dict(is_cell_noise=True, cell=cn, tex_id=cn['lut_tex_id'],
                    uses_uv1=cn['uses_uv1'], is_alpha=False, const_val=1.0, invert=False)
    uses_uv1 = _subgraph_uses_uv1(node, uv1_nodes) if uv1_nodes else False
    is_alpha = bool(plug and 'alpha' in plug.lower())
    nt = cmds.nodeType(node)
    # Honor file.alphaIsLuminance / alphaGain / alphaOffset / invert and non-file .outAlpha luminance
    # via _extract_plug_scalar so opaque-alpha PNG masks (A=1 everywhere, mask in RGB luminance) match Arnold!
    need_scalar_alpha = False
    if is_alpha:
        if nt == 'file':
            need_scalar_alpha = (
                _get_bool(node, 'alphaIsLuminance', False)
                or _get_bool(node, 'invert', False)
                or _source_node(node, 'alphaGain')[0] is not None
                or abs(_get_float(node, 'alphaGain', 1.0) - 1.0) > 1e-5
                or abs(_get_float(node, 'alphaOffset', 0.0)) > 1e-5
            )
        else:
            need_scalar_alpha = True
    if need_scalar_alpha:
        global _active_udim_tile
        file_inv = (nt == 'file' and _get_bool(node, 'invert', False))

        def _eval_scalar_tile():
            c_rgb, arr_2d, sig = _evaluate_color_source(node, out_plug=plug)
            sv, s2d = _extract_plug_scalar(arr_2d, c_rgb, node, plug)
            if s2d is not None:
                m2d = np.clip(s2d, 0.0, 1.0).astype(np.float32)
                if file_inv:
                    m2d = 1.0 - m2d
                return 1.0, m2d, ('toon_tb_alpha', sig, plug, file_inv)
            v = float(max(0.0, min(1.0, sv)))
            if file_inv:
                v = 1.0 - v
            return v, None, ('toon_tb_alpha_c', sig, plug, round(v, 5))

        udim_tiles = _collect_udim_tiles_in_subgraph(node)
        if udim_tiles:
            tile_ids = {}
            tile_sigs = []
            any_2d = False
            prev_tile = _active_udim_tile
            try:
                for tile in udim_tiles:
                    _active_udim_tile = tile
                    sv, m2d, msig = _eval_scalar_tile()
                    if m2d is not None:
                        any_2d = True
                        tid = _upload_mask_r8_array(m2d, msig)
                    else:
                        tid = _upload_mask_r8_array(np.array([[sv]], dtype=np.float32), msig)
                    if tid >= 0:
                        tile_ids[tile] = tid
                        tile_sigs.append((tile, msig))
            finally:
                _active_udim_tile = prev_tile
            if any_2d and tile_ids:
                vid = _upload_udim_set(tile_ids, ('udim_tb_alpha', tuple(tile_sigs)))
                if vid >= 0:
                    return dict(
                        is_cell_noise=False, cell=None, tex_id=vid,
                        uses_uv1=uses_uv1, is_alpha=False,
                        const_val=1.0, invert=False,
                    )
        sv, m2d, msig = _eval_scalar_tile()
        if m2d is not None:
            tex_id = _upload_mask_r8_array(m2d, msig)
            return dict(
                is_cell_noise=False, cell=None, tex_id=tex_id,
                uses_uv1=uses_uv1, is_alpha=False,
                const_val=1.0 if tex_id >= 0 else float(m2d.mean()), invert=False,
            )
        return dict(
            is_cell_noise=False, cell=None, tex_id=-1,
            uses_uv1=uses_uv1, is_alpha=False,
            const_val=float(sv), invert=False,
        )

    const_rgb, tex_id = _resolve_source_color_and_tex(node, src_plug=plug, default=(1.0, 1.0, 1.0))
    return dict(
        is_cell_noise=False, cell=None, tex_id=tex_id,
        uses_uv1=uses_uv1, is_alpha=is_alpha,
        const_val=float(const_rgb[0]), invert=False,
    )


def _trace_toon_layer_combiner(mix_src, mix_plug, uv1_nodes):
    """Trace a mix{idx} network into (term_a_tuple, term_b_dict, combine_op).

    Supports direct aiToon/facingRatio/projection, binary Arnold/Maya math combiners
    (aiAdd, aiMultiply, aiSubtract, aiMax, aiMin, multiplyDivide, plusMinusAverage),
    and pure 2D UV / aiCellNoise masks.
    combine_op: 0=A only, 1=A*B, 2=A+B, 3=A-B, 4=B-A, 5=B only, 6=max(A,B), 7=min(A,B).
    """
    if not mix_src or not cmds.objExists(mix_src):
        return None, None, 0

    direct = _trace_toon_mask(mix_src)
    if direct[0] is not None or direct[2] is not None or direct[3] is not None:
        return direct, None, 0

    nt = cmds.nodeType(mix_src)
    bin_op = None
    in1_attr, in2_attr = 'input1', 'input2'
    if nt == 'aiMultiply':
        bin_op = 1
    elif nt == 'aiAdd':
        bin_op = 2
    elif nt == 'aiSubtract':
        bin_op = 3
    elif nt == 'aiMax':
        bin_op = 6
    elif nt == 'aiMin':
        bin_op = 7
    elif nt == 'multiplyDivide':
        md_op = int(round(_get_float(mix_src, 'operation', 1.0)))
        if md_op == 1:
            bin_op = 1
    elif nt == 'plusMinusAverage':
        pma_op = int(round(_get_float(mix_src, 'operation', 1.0)))
        if pma_op in (1, 2):
            bin_op = 2 if pma_op == 1 else 3
            in1_attr, in2_attr = 'input3D[0]', 'input3D[1]'

    if bin_op is not None:
        s1, p1 = _source_node(mix_src, in1_attr)
        s2, p2 = _source_node(mix_src, in2_attr)
        if not s1 and in1_attr == 'input1':
            s1, p1 = _source_node(mix_src, 'input1X')
        if not s2 and in2_attr == 'input2':
            s2, p2 = _source_node(mix_src, 'input2X')
        a1 = _trace_toon_mask(s1) if s1 else (None, False, None, None, None)
        a2 = _trace_toon_mask(s2) if s2 else (None, False, None, None, None)
        has1 = (a1[0] is not None or a1[2] is not None or a1[3] is not None)
        has2 = (a2[0] is not None or a2[2] is not None or a2[3] is not None)
        if has1 and not has2:
            tb = _resolve_toon_term_b(s2, p2, uv1_nodes) if s2 else dict(
                is_cell_noise=False, cell=None, tex_id=-1, uses_uv1=False, is_alpha=False,
                const_val=float(_get_rgb(mix_src, in2_attr, (1.0, 1.0, 1.0) if bin_op == 1 else (0.0, 0.0, 0.0))[0]),
                invert=False,
            )
            return a1, tb, bin_op
        if has2 and not has1:
            op_swapped = 4 if bin_op == 3 else bin_op
            tb = _resolve_toon_term_b(s1, p1, uv1_nodes) if s1 else dict(
                is_cell_noise=False, cell=None, tex_id=-1, uses_uv1=False, is_alpha=False,
                const_val=float(_get_rgb(mix_src, in1_attr, (1.0, 1.0, 1.0) if bin_op == 1 else (0.0, 0.0, 0.0))[0]),
                invert=False,
            )
            return a2, tb, op_swapped

    # Pure 2D UV or procedural mask (no aiToon/facingRatio/projection)
    tb = _resolve_toon_term_b(mix_src, mix_plug, uv1_nodes)
    if tb is not None and (tb['tex_id'] >= 0 or tb['is_cell_noise'] or tb['const_val'] > 1e-4):
        return None, tb, 5
    return None, None, 0


def _extract_layered_toon(layer_node, allow_flat=True, matte_node=None, uv1_nodes=None):
    """Extract studio aiMatte -> aiLayerRgba (nomal_key + midtone + shadow + rim + hight_light) network."""
    # Layer 1: base / key color (enabled by default on aiLayerRgba)
    key_src, _ = _source_node(layer_node, 'input1')
    base_file_node = _primary_file_node(key_src) if key_src else None
    key_col, key_tex = _resolve_color_and_tex(layer_node, 'input1', (0.8, 0.8, 0.8))
    key_uses_uv1 = _subgraph_uses_uv1(key_src, uv1_nodes) if (key_src and uv1_nodes) else False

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

    # Multi-layer GPU stack entries (packed into RtxWorldProjLayer when needed for >1 shadow / combiners / UV1 / specColor)
    gpu_toon_layers = []
    diffuse_layer_count = 0
    needs_gpu_stack = bool(key_uses_uv1)

    def _resolve_layer_col(attr_name, default_col):
        dedup = _try_resolve_tinted_same_tex(layer_node, attr_name, base_file_node, key_tex)
        if dedup is not None:
            return dedup
        return _resolve_color_and_tex(layer_node, attr_name, default_col)

    def _append_gpu_toon_layer(
        layer_col, layer_tex, col_uses_uv1, blend_op,
        mask_type_a, invert_a, proj_tex_a, weight_a,
        combine_op, term_b,
        outside_val=0.0, spec_aniso_v=0.0, spec_rot_v=0.0,
        proj_mat16=None, extra_facing_id=-1,
    ):
        flags = (blend_op & 15) | ((mask_type_a & 15) << 4)
        if invert_a:
            flags |= (1 << 8)
        flags |= ((combine_op & 7) << 9)
        if col_uses_uv1:
            flags |= (1 << 13)
        uv_mask_tex = -1
        mat16 = proj_mat16
        if term_b is not None:
            if term_b.get('invert'):
                flags |= (1 << 12)
            if term_b.get('uses_uv1'):
                flags |= (1 << 14)
            if term_b.get('is_alpha'):
                flags |= (1 << 17)
            uv_mask_tex = int(term_b.get('tex_id', -1))
            if term_b.get('is_cell_noise') and term_b.get('cell') is not None:
                flags |= (1 << 15)
                cn = term_b['cell']
                sc, off = cn['scale'], cn['offset']
                mat16 = (
                    float(sc[0]), float(sc[1]), float(sc[2]), float(cn['pattern']),
                    float(off[0]), float(off[1]), float(off[2]), float(cn['lacunarity']),
                    float(cn['randomness']), float(cn['density']), float(cn['amplitude']), float(cn['octaves']),
                    float(cn['time']), float(cn['coord_space']), float(spec_aniso_v), float(spec_rot_v),
                )
            elif uv_mask_tex < 0 and mask_type_a != 2 and mask_type_a != 5:
                outside_val = float(term_b.get('const_val', 1.0))
        if mat16 is None:
            ef = float(extra_facing_id) if extra_facing_id >= 0 else -1.0
            if extra_facing_id >= 0:
                flags |= (1 << 16)
            mat16 = (
                0.0, 0.0, 0.0, ef,
                0.0, 0.0, 0.0, 0.0,
                0.0, 0.0, 0.0, 0.0,
                0.0, 0.0, float(spec_aniso_v), float(spec_rot_v),
            )
        gpu_toon_layers.append((
            mat16,
            (float(layer_col[0]), float(layer_col[1]), float(layer_col[2])),
            float(weight_a),
            int(layer_tex),
            int(proj_tex_a),
            int(uv_mask_tex),
            int(flags),
            float(outside_val),
        ))

    for idx in range(2, 9):
        if not _get_bool(layer_node, f'enable{idx}', False):
            continue
        mix_src, mix_plug = _source_node(layer_node, f'mix{idx}')
        blend_op = _ai_layer_blend_op_code(layer_node, idx)
        if blend_op != 0:
            needs_gpu_stack = True

        in_src, _ = _source_node(layer_node, f'input{idx}')
        col_uses_uv1 = _subgraph_uses_uv1(in_src, uv1_nodes) if (in_src and uv1_nodes) else False
        if col_uses_uv1:
            needs_gpu_stack = True

        if not mix_src:
            mix_val = _get_float(layer_node, f'mix{idx}', 0.0)
            if mix_val > 1e-4:
                l_col, l_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
                needs_gpu_stack = True
                found_toon = True
                _append_gpu_toon_layer(
                    l_col, l_tex, col_uses_uv1, blend_op,
                    0, False, -1, mix_val,
                    0, None,
                )
            continue

        term_a, term_b, combine_op = _trace_toon_layer_combiner(mix_src, mix_plug, uv1_nodes)
        if term_a is None and term_b is None:
            continue
        found_toon = True
        if combine_op != 0:
            needs_gpu_stack = True
        if term_b is not None and (term_b.get('uses_uv1') or term_b.get('is_cell_noise')):
            needs_gpu_stack = True

        layer_name = (cmds.getAttr(f'{layer_node}.name{idx}') or '').lower() if _attr_exists(layer_node, f'name{idx}') else ''
        is_hl_layer = ('light' in layer_name or 'spec' in layer_name or 'hi' in layer_name)
        is_rim_layer = ('rim' in layer_name)

        if term_a is None:
            # Pure 2D UV or procedural mask layer
            l_col, l_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            _append_gpu_toon_layer(
                l_col, l_tex, col_uses_uv1, blend_op,
                0, False, -1, 1.0,
                5, term_b,
            )
            continue

        toon_node, inverted, facing_ramp, proj_info, remap_node = term_a

        if toon_node is None and proj_info is not None:
            # Pure 3D planar projection mask (e.g. anime window reflection stripes)
            l_col, l_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            spec_col, highlight_tex = l_col, l_tex
            highlight_source = 3
            highlight_facing_id = -1
            highlight_mix = 1.0
            proj_data = proj_info
            proj_target = 1
            _, p_mat16, p_rgba, p_sig = proj_info
            p_tid = _upload_texture_array(p_rgba, ('proj2d', p_sig))
            _append_gpu_toon_layer(
                l_col, l_tex, col_uses_uv1, blend_op,
                4, inverted, p_tid, 1.0,
                combine_op, term_b, proj_mat16=tuple(float(v) for v in p_mat16),
            )
            continue

        if toon_node is None and facing_ramp is not None:
            # Pure samplerInfo.facingRatio ramp (optionally combined with 2D UV mask via aiAdd/aiMultiply)
            l_col, l_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            fr_lut_id = _extract_facing_ramp_lut(facing_ramp)
            _append_gpu_toon_layer(
                l_col, l_tex, col_uses_uv1, blend_op,
                3, inverted, fr_lut_id, 1.0,
                combine_op, term_b,
            )
            if is_rim_layer:
                rim_col = l_col
                rim_facing_ramp = facing_ramp
                rim_weight = 1.0
                rim_width = -1.0  # Marks Over-blend L4(rim) using shadowFacingSampler.g
            elif is_hl_layer or shadow_mix > 0.0:
                spec_col, highlight_tex = l_col, l_tex
                highlight_source = 2
                highlight_facing_id = fr_lut_id
                highlight_mix = 1.0
            else:
                shadow_col, shadow_tex = l_col, l_tex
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
            l_col, l_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            spec_col, highlight_tex = l_col, l_tex
            spec_weight = t_spec
            spec_rough = _get_float(toon_node, 'specularRoughness', 0.2)
            spec_aniso = _get_float(toon_node, 'specularAnisotropy', 0.0)
            spec_rot = _get_float(toon_node, 'specularRotation', 0.0)
            sr_node, _ = _source_node(toon_node, 'specularTonemap')
            spec_ramp_id = _extract_ramp_lut(sr_node, remap_hsv_node=remap_node) if sr_node else -1
            highlight_source = 0
            hf_id = _extract_facing_ramp_lut(facing_ramp) if facing_ramp is not None else -1
            highlight_facing_id = hf_id
            rough_proj = _extract_spec_roughness_proj(toon_node)
            if rough_proj is not None and proj_data is None:
                proj_data = rough_proj
                proj_target = 2
            highlight_mix = 1.0

            # Honor aiToon.specularColor connection (e.g. remapHsv -> aiCellNoise for fractured ice highlights!)
            layer_term_b = term_b
            layer_combine = combine_op
            sc_src, sc_plug = _source_node(toon_node, 'specularColor')
            if sc_src and layer_term_b is None:
                sc_tb = _resolve_toon_term_b(sc_src, sc_plug, uv1_nodes)
                if sc_tb is not None and (sc_tb['is_cell_noise'] or sc_tb['tex_id'] >= 0):
                    layer_term_b = sc_tb
                    layer_combine = 1  # multiply specular lobe by specularColor texture/procedural
                    needs_gpu_stack = True
            elif not sc_src:
                # Scalar specularColor scales the specular mask amplitude
                spec_weight = t_spec * float(t_spec_col[0])

            _append_gpu_toon_layer(
                l_col, l_tex, col_uses_uv1, blend_op,
                2, inverted, spec_ramp_id, spec_weight,
                layer_combine, layer_term_b,
                outside_val=spec_rough, spec_aniso_v=spec_aniso, spec_rot_v=spec_rot,
                extra_facing_id=hf_id,
            )
        elif is_rim_switch:
            l_col, l_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            rim_col = l_col
            rim_weight = t_rim
            rim_width = _get_float(toon_node, 'rimLightWidth', 0.2)
            rim_tint = _get_float(toon_node, 'rimLightTint', 0.0)
            _append_gpu_toon_layer(
                l_col, l_tex, col_uses_uv1, blend_op,
                5, inverted, -1, rim_weight,
                combine_op, term_b, outside_val=rim_width,
            )
        elif (is_hl_layer or shadow_mix > 0.0) and facing_ramp is not None and not inverted:
            # Highlight masked by diffuse litMask * facingRatio ramp (e.g. AAA.mb shdsg4)
            l_col, l_tex = _resolve_layer_col(f'input{idx}', (1.0, 1.0, 1.0))
            spec_col, highlight_tex = l_col, l_tex
            highlight_source = 1
            hf_id = _extract_facing_ramp_lut(facing_ramp)
            highlight_facing_id = hf_id
            highlight_mix = 1.0
            br_node, _ = _source_node(toon_node, 'baseTonemap')
            this_br_id = _extract_ramp_lut(br_node, remap_hsv_node=remap_node) if br_node else -1
            if base_ramp_id < 0:
                base_weight = t_base
                base_ramp_id = this_br_id
            _append_gpu_toon_layer(
                l_col, l_tex, col_uses_uv1, blend_op,
                1, False, this_br_id, t_base,
                combine_op, term_b, extra_facing_id=hf_id,
            )
        else:
            l_col, l_tex = _resolve_layer_col(f'input{idx}', (0.3, 0.3, 0.3))
            diffuse_layer_count += 1
            if diffuse_layer_count > 1:
                needs_gpu_stack = True
            br_node, _ = _source_node(toon_node, 'baseTonemap')
            if br_node and _is_facing_ratio_ramp(br_node):
                # aiRampRgb.input <- samplerInfo.facingRatio overrides N.L with N.V (e.g. ccc.mb glass dome)
                base_weight = 0.0
                base_ramp_id = -1
                shadow_col, shadow_tex = l_col, l_tex
                shadow_mix = 1.0
                shadow_invert = 1
                shadow_facing_ramp = (br_node, inverted)
                fr_lut_id = _extract_facing_ramp_lut(br_node)
                _append_gpu_toon_layer(
                    l_col, l_tex, col_uses_uv1, blend_op,
                    3, inverted, fr_lut_id, 1.0,
                    combine_op, term_b,
                )
            else:
                this_br_id = _extract_ramp_lut(br_node, remap_hsv_node=remap_node) if br_node else -1
                sf_id = _extract_facing_ramp_lut(facing_ramp) if facing_ramp is not None else -1
                _append_gpu_toon_layer(
                    l_col, l_tex, col_uses_uv1, blend_op,
                    1, inverted, this_br_id, t_base,
                    combine_op, term_b, extra_facing_id=sf_id,
                )
                shadow_col, shadow_tex = l_col, l_tex
                base_weight = t_base
                base_ramp_id = this_br_id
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

    spec = dict(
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
        rtx_base_uv_set=1 if key_uses_uv1 else 0,
        source_kind='layered_aiLayerRgba',
        source_node=layer_node,
    )
    if needs_gpu_stack and gpu_toon_layers:
        spec['rtx_proj_layers'] = tuple(gpu_toon_layers)
    return spec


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
            elif c_src and cmds.nodeType(c_src) == 'aiOslShader' and cmds.objExists(c_src + '.Pigment'):
                p_src, _ = _source_node(c_src, 'Pigment')
                if p_src and cmds.nodeType(p_src) == 'aiLayerRgba':
                    rgba_node = p_src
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

    key_tid = _upload_texture_array(key_rgba, ('layerShader_key', layer_shader_node, tuple(sigs)))
    shd_tid = _upload_texture_array(shd_rgba, ('layerShader_shd', layer_shader_node, tuple(sigs)))
    base_spec['base_color'] = (1.0, 1.0, 1.0)
    base_spec['base_tex_id'] = key_tid
    base_spec['shadow_color'] = (1.0, 1.0, 1.0)
    base_spec['shadow_tex_id'] = shd_tid
    # Keep layered RTX stack in sync with the blended shadow texture so hasLayeredStack
    # does not override the blended aiLayerShader shadow with layers[0]'s unblended color.
    if base_spec.get('rtx_proj_layers'):
        updated_layers = []
        patched_shd = False
        for item in base_spec['rtx_proj_layers']:
            mat16, col, alpha_w, c_tid, p_tid, u_tid, flg, out_v = item
            mask_type_a = (int(flg) >> 4) & 15
            blend_op = int(flg) & 15
            if not patched_shd and mask_type_a == 1 and blend_op == 0:
                updated_layers.append((mat16, (1.0, 1.0, 1.0), alpha_w, int(shd_tid), p_tid, u_tid, flg, out_v))
                patched_shd = True
            else:
                updated_layers.append(item)
        base_spec['rtx_proj_layers'] = tuple(updated_layers)
    base_spec['source_kind'] = 'layered_aiLayerShader'
    base_spec['source_node'] = layer_shader_node
    return base_spec


# --- Real-Time Arnold aiStandardSurface PBR + aiSkyDomeLight HDRI IBL ---

def _read_hdr_rgbe(path_str):
    """Pure-Python/NumPy Radiance .hdr (32-bit RLE RGBE) decoder -> top-down (H, W, 3) float32."""
    with open(path_str, 'rb') as f:
        data = f.read()
    pos = 0
    n_bytes = len(data)
    # Skip header lines until blank line
    while pos < n_bytes:
        nl = data.find(b'\n', pos)
        if nl < 0:
            return None
        line = data[pos:nl].strip()
        pos = nl + 1
        if not line:
            break
    # Parse resolution string (e.g. "-Y 2048 +X 4096")
    nl = data.find(b'\n', pos)
    if nl < 0:
        return None
    parts = data[pos:nl].decode('ascii', errors='ignore').split()
    pos = nl + 1
    if len(parts) < 4:
        return None
    h = int(parts[1])
    w = int(parts[3])
    if h <= 0 or w <= 0:
        return None

    rgbe = np.empty((h, w, 4), dtype=np.uint8)
    mv = memoryview(data)
    for y in range(h):
        if pos + 4 > n_bytes:
            return None
        b0, b1, b2, b3 = data[pos], data[pos + 1], data[pos + 2], data[pos + 3]
        if b0 == 2 and b1 == 2 and ((b2 << 8) | b3) == w:
            pos += 4
            for ch in range(4):
                row = bytearray(w)
                x = 0
                while x < w:
                    code = data[pos]
                    pos += 1
                    if code > 128:
                        cnt = code - 128
                        val = data[pos]
                        pos += 1
                        row[x:x + cnt] = bytes((val,)) * cnt
                        x += cnt
                    else:
                        cnt = code
                        row[x:x + cnt] = mv[pos:pos + cnt]
                        pos += cnt
                        x += cnt
                rgbe[y, :, ch] = np.frombuffer(row, dtype=np.uint8)
        else:
            # Uncompressed RGBE scanline
            stride = w * 4
            rgbe[y] = np.frombuffer(mv[pos:pos + stride], dtype=np.uint8).reshape((w, 4))
            pos += stride

    e = rgbe[..., 3].astype(np.int32)
    nz = e > 0
    scale = np.zeros((h, w), dtype=np.float32)
    scale[nz] = np.ldexp(np.float32(1.0), e[nz] - 136)
    rgb = (rgbe[..., :3].astype(np.float32) + np.float32(0.5)) * scale[..., None]
    rgb[~nz] = 0.0
    rgb = np.nan_to_num(rgb, nan=0.0, posinf=50000.0, neginf=0.0)
    return rgb


def _box_downsample_rgb(img, out_h, out_w):
    """Energy-conserving area-average resize of (H, W, 3) float32."""
    h, w, _ = img.shape
    if h == out_h and w == out_w:
        return img.astype(np.float32, copy=False)
    if h >= out_h and w >= out_w and (h % out_h == 0) and (w % out_w == 0):
        fh = h // out_h
        fw = w // out_w
        return img.reshape(out_h, fh, out_w, fw, 3).mean(axis=(1, 3)).astype(np.float32)
    # Bilinear fallback
    yy = np.linspace(0.0, h - 1.0, out_h, dtype=np.float32)
    xx = np.linspace(0.0, w - 1.0, out_w, dtype=np.float32)
    y0 = np.floor(yy).astype(np.int32)
    x0 = np.floor(xx).astype(np.int32)
    y1 = np.minimum(y0 + 1, h - 1)
    x1 = np.minimum(x0 + 1, w - 1)
    wy = (yy - y0)[:, None, None]
    wx = (xx - x0)[None, :, None]
    c00 = img[np.ix_(y0, x0)]
    c10 = img[np.ix_(y0, x1)]
    c01 = img[np.ix_(y1, x0)]
    c11 = img[np.ix_(y1, x1)]
    return ((c00 * (1.0 - wx) + c10 * wx) * (1.0 - wy) + (c01 * (1.0 - wx) + c11 * wx) * wy).astype(np.float32)


def _compute_sky_ibl_from_env(env_topdown_rgb):
    """Precompute L2 Spherical Harmonics (9x3) and 5-band GGX prefiltered equirectangular atlas (512 x 1280 RGBA)."""
    # Band 0 (mirror): crisp 512 x 256 energy-conserved
    band_w, band_h = 512, 256
    band0 = _box_downsample_rgb(env_topdown_rgb, band_h, band_w)

    # Spherical grid (64 x 32) for exact L2 SH and spherical GGX convolution
    sw, sh = 64, 32
    small = _box_downsample_rgb(band0, sh, sw)

    # Match Arnold skydome_light latlong direction mapping used in GLSL sampleSkyEnv:
    # u = fract(0.5 - atan2(dx, dz)/(2*PI)) => phi = (0.5 - u) * 2*PI
    u = (np.arange(sw, dtype=np.float32) + 0.5) / float(sw)
    v = (np.arange(sh, dtype=np.float32) + 0.5) / float(sh)  # top-down: 0 = +Y, 1 = -Y
    uu, vv = np.meshgrid(u, v)
    theta = vv * np.float32(math.pi)
    phi = (np.float32(0.5) - uu) * np.float32(2.0 * math.pi)

    sin_t = np.sin(theta)
    dx = sin_t * np.sin(phi)
    dy = np.cos(theta)
    dz = sin_t * np.cos(phi)

    d_omega = sin_t * np.float32((math.pi / sh) * (2.0 * math.pi / sw))
    dirs = np.stack([dx, dy, dz], axis=-1).reshape(-1, 3)            # (N, 3)
    rad = small.reshape(-1, 3)                                      # (N, 3)
    w_rad = rad * d_omega.reshape(-1, 1)

    # Real L2 Spherical Harmonics pre-multiplied by Lambertian cosine transfer / PI:
    # L0: 1.0, L1: 2/3, L2: 1/4
    x, y, z = dirs[:, 0], dirs[:, 1], dirs[:, 2]
    basis = np.stack([
        np.full_like(x, 0.282095 * 1.0),
        (0.488603 * (2.0 / 3.0)) * y,
        (0.488603 * (2.0 / 3.0)) * z,
        (0.488603 * (2.0 / 3.0)) * x,
        (1.092548 * 0.25) * (x * y),
        (1.092548 * 0.25) * (y * z),
        (0.315392 * 0.25) * (3.0 * z * z - 1.0),
        (1.092548 * 0.25) * (x * z),
        (0.546274 * 0.25) * (x * x - y * y),
    ], axis=0)  # (9, N)
    sh_coeffs = (basis @ w_rad).astype(np.float32)  # (9, 3)

    # Exact spherical GGX prefilter for roughness bands [0.25, 0.50, 0.75, 1.0]
    cos_mat = np.clip(dirs @ dirs.T, 0.0, 1.0)  # (N, N)
    d_om_row = d_omega.reshape(1, -1)

    bands_gl = [band0[::-1]]  # Flip top-down -> bottom-up for OpenGL texture upload
    for rough in (0.25, 0.50, 0.75, 1.0):
        # Match GGX lobe concentration over reflection direction R: half-angle cosine = sqrt((1 + cos(R.L))/2)
        a = max(rough * rough, 0.02)
        a2 = a * a
        ndoth2 = 0.5 * (1.0 + cos_mat)
        denom = ndoth2 * (a2 - 1.0) + 1.0
        D = a2 / np.maximum(denom * denom, 1e-6)
        weights = D * cos_mat * d_om_row
        w_sum = np.maximum(weights.sum(axis=1, keepdims=True), 1e-6)
        filtered = (weights @ rad) / w_sum
        filtered_2d = filtered.reshape(sh, sw, 3)
        up_2d = _box_downsample_rgb(filtered_2d, band_h, band_w)
        bands_gl.append(up_2d[::-1])

    # Stack bands vertically: band 0 at bottom (v=0..0.2), band 4 at top (v=0.8..1.0)
    atlas_rgb = np.concatenate(bands_gl, axis=0)  # (5 * 256 = 1280, 512, 3)
    atlas_rgba = np.ones((atlas_rgb.shape[0], atlas_rgb.shape[1], 4), dtype=np.float32)
    atlas_rgba[..., :3] = atlas_rgb
    return sh_coeffs.reshape(-1), atlas_rgba


def _watch_light_input(root):
    if not root:
        return
    for name in dict.fromkeys([root] + (cmds.listHistory(root, pruneDagObjects=True) or [])):
        try:
            sel = om.MSelectionList()
            sel.add(name)
            obj = sel.getDependNode(0)
            fn = om.MFnDependencyNode(obj)
            if fn.typeName in _UNWATCHABLE_NODE_TYPES or obj.hasFn(om.MFn.kMesh):
                continue
            _watch_single_obj(obj)
            _light_tex_nodes.add(fn.name())
        except RuntimeError:
            continue


def _sync_light_gobos():
    """Evaluate Arnold aiGobo slidemap filters attached to spotLights and upload as bindless textures."""
    if _library is None or not hasattr(_library, 'rp_toon_clear_light_gobos'):
        return
    _library.rp_toon_clear_light_gobos()
    spots = cmds.ls(type='spotLight', long=True) or []
    for sp in spots:
        if not cmds.attributeQuery('aiFilters', n=sp, ex=True):
            continue
        flts = cmds.listConnections(f'{sp}.aiFilters', s=True, d=False) or []
        for flt in flts:
            if not cmds.objExists(flt) or cmds.nodeType(flt) != 'aiGobo':
                continue
            _watch_light_input(flt)
            density = max(0.0, min(1.0, _get_float(flt, 'density', 0.0)))
            sscale = _get_float(flt, 'sscale', 1.0)
            tscale = _get_float(flt, 'tscale', 1.0)
            off = _get_float(flt, 'offsetX', 0.0), _get_float(flt, 'offsetY', 0.0)
            try:
                ov = cmds.getAttr(f'{flt}.offset')
                if isinstance(ov, list) and ov and isinstance(ov[0], (tuple, list)) and len(ov[0]) >= 2:
                    off = (float(ov[0][0]), float(ov[0][1]))
            except Exception:
                pass
            rot_deg = 0.0
            try:
                rv = cmds.getAttr(f'{flt}.rotate')
                if isinstance(rv, (int, float)):
                    rot_deg = float(rv)
            except Exception:
                pass
            src_n, src_plug = _source_node(flt, 'slidemap')
            arr = None
            sig = None
            if src_n and cmds.objExists(src_n):
                c_rgb, arr, sig = _evaluate_color_source(src_n, out_plug=src_plug)
                if arr is None:
                    arr = np.empty((4, 4, 4), dtype=np.float32)
                    arr[..., 0] = c_rgb[0]
                    arr[..., 1] = c_rgb[1]
                    arr[..., 2] = c_rgb[2]
                    arr[..., 3] = 1.0
                    sig = ('gobo_const', c_rgb)
            else:
                c_rgb = _get_rgb(flt, 'slidemap', (1.0, 1.0, 1.0))
                if abs(c_rgb[0] - 1.0) < 1e-4 and abs(c_rgb[1] - 1.0) < 1e-4 and abs(c_rgb[2] - 1.0) < 1e-4 and density <= 1e-4:
                    continue
                arr = np.empty((4, 4, 4), dtype=np.float32)
                arr[..., 0] = c_rgb[0]
                arr[..., 1] = c_rgb[1]
                arr[..., 2] = c_rgb[2]
                arr[..., 3] = 1.0
                sig = ('gobo_const', c_rgb)
            if arr is not None:
                ru = 1.0 / max(abs(sscale), 1e-4)
                rv = 1.0 / max(abs(tscale), 1e-4)
                if abs(ru - 1.0) > 1e-4 or abs(rv - 1.0) > 1e-4 or abs(off[0]) > 1e-4 or abs(off[1]) > 1e-4 or abs(rot_deg) > 1e-4:
                    arr = _apply_place2d_sample(arr, (ru, rv, off[0], off[1], math.radians(rot_deg), 0.0, True, True))
                gobo_sig = ('aiGobo_slide', sig, round(ru, 4), round(rv, 4), round(off[0], 4), round(off[1], 4), round(rot_deg, 2))
                tex_id = _upload_texture_array(arr, gobo_sig)
                if tex_id >= 0:
                    _library.rp_toon_set_light_gobo(sp.encode('utf-8'), int(tex_id), float(density))
            break

    # Also evaluate textured .color connections on Arnold aiAreaLight / aiMeshLight / Maya areaLight nodes
    area_lights = cmds.ls(type=['aiAreaLight', 'aiMeshLight', 'areaLight'], long=True) or []
    # Query the dependency nodes once. Resolving full DAG strings twice per
    # mesh via cmds.attributeQuery/getAttr can stall light edits for seconds.
    meshes = om.MItDependencyNodes(om.MFn.kMesh)
    while not meshes.isDone():
        fn = om.MFnDagNode(meshes.thisNode())
        try:
            if not fn.isIntermediateObject and fn.findPlug('aiTranslator', False).asString() == 'mesh_light':
                area_lights.extend(path.fullPathName() for path in fn.getAllPaths())
        except RuntimeError:
            pass  # mtoa may not be loaded
        meshes.next()
    for al in area_lights:
        src_n, src_plug = _source_node(al, 'color')
        _watch_light_input(src_n)
        if not src_n or not cmds.objExists(src_n):
            continue
        c_rgb, arr, sig = _evaluate_color_source(src_n, out_plug=src_plug)
        if arr is None:
            arr = np.empty((4, 4, 4), dtype=np.float32)
            arr[..., 0] = c_rgb[0]
            arr[..., 1] = c_rgb[1]
            arr[..., 2] = c_rgb[2]
            arr[..., 3] = 1.0
            sig = ('area_col_const', c_rgb)
        area_sig = ('areaLight_color', sig)
        tex_id = _upload_texture_array(arr, area_sig)
        if tex_id >= 0:
            _library.rp_toon_set_light_gobo(al.encode('utf-8'), int(tex_id), 0.0)


def _sync_arnold_imagers():
    """Sync enabled Arnold Imagers (aiImagerColorCurves, aiImagerExposure, aiImagerColorCorrect) to RTX GL composite."""
    if _library is None or not hasattr(_library, 'rp_toon_set_rtx_imager_params'):
        return
    try:
        if not cmds.objExists('defaultArnoldRenderOptions') or not cmds.attributeQuery('imagers', node='defaultArnoldRenderOptions', exists=True):
            _library.rp_toon_set_rtx_imager_params(0, 1.0, 1.0, 1.0, 0.18, None)
            return
        try:
            sel_opt = om.MSelectionList()
            sel_opt.add('defaultArnoldRenderOptions')
            _watch_single_obj(sel_opt.getDependNode(0))
        except Exception:
            pass
        roots = cmds.listConnections('defaultArnoldRenderOptions.imagers', s=True, d=False) or []
        if not roots:
            _library.rp_toon_set_rtx_imager_params(0, 1.0, 1.0, 1.0, 0.18, None)
            return
        # Walk each imager's upstream .input chain so execution matches Arnold's exact imager order
        ordered = []
        visited = set()
        def _walk(n):
            if not n or n in visited or not cmds.objExists(n):
                return
            visited.add(n)
            if cmds.attributeQuery('input', node=n, exists=True):
                ins = cmds.listConnections(f'{n}.input', s=True, d=False) or []
                for inp in ins:
                    _walk(inp)
            ordered.append(n)
        for r in roots:
            _walk(r)

        any_active = False
        exp_mul = 1.0
        sat = 1.0
        contrast = 1.0
        pivot = 0.18
        lut = np.linspace(0.0, 1.0, 256, dtype=np.float32)[:, None].repeat(3, axis=1)

        for n in ordered:
            nt = cmds.nodeType(n)
            if nt not in _IMAGER_NODE_TYPES:
                continue
            try:
                _watch_single_obj(_om_dep(n).object() if _om_dep(n) is not None else om.MSelectionList().add(n).getDependNode(0))
            except Exception:
                pass
            if not _get_bool(n, 'enable', True):
                continue
            if nt == 'aiImagerExposure':
                ev = _get_float(n, 'exposure', 0.0)
                if abs(ev) > 1e-5:
                    exp_mul *= float(2.0 ** ev)
                    any_active = True
            elif nt == 'aiImagerColorCorrect':
                ev = _get_float(n, 'exposure', 0.0)
                s_v = _get_float(n, 'mainSaturation', _get_float(n, 'saturation', 1.0))
                c_v = _get_float(n, 'mainContrast', _get_float(n, 'contrast', 1.0))
                gain = np.asarray(_get_rgb(n, 'mainGain', (1.,1.,1.)), dtype=np.float32)
                offset = np.asarray(_get_rgb(n, 'mainOffset', (0.,0.,0.)), dtype=np.float32)
                gamma = max(.001, _get_float(n, 'mainGamma', 1.))
                if abs(gamma-1.)>1e-5 or np.any(gain!=1.) or np.any(offset!=0.):
                    lut = np.power(np.maximum(lut,0.),1./gamma)*gain + offset
                    any_active = True
                p_v = _get_float(n, 'contrastPivot', 0.18)
                if abs(ev) > 1e-5 or abs(s_v - 1.0) > 1e-4 or abs(c_v - 1.0) > 1e-4:
                    exp_mul *= float(2.0 ** ev)
                    sat *= float(max(0.0, s_v))
                    contrast *= float(max(0.01, c_v))
                    pivot = float(max(1e-4, p_v))
                    any_active = True
            elif nt == 'aiImagerColorCurves':
                def _read_curve(attr_name):
                    if not cmds.attributeQuery(attr_name, node=n, exists=True):
                        return None
                    idxs = cmds.getAttr(f'{n}.{attr_name}', multiIndices=True) or []
                    pts = []
                    for i in idxs:
                        pos = _get_float(n, f'{attr_name}[{i}].{attr_name}_Position', 0.0)
                        val = _get_float(n, f'{attr_name}[{i}].{attr_name}_FloatValue', 0.0)
                        itp = int(_get_float(n, f'{attr_name}[{i}].{attr_name}_Interp', 1.0))
                        pts.append((pos, (val, val, val), itp))
                    if not pts:
                        return None
                    # Check if curve differs from identity [(0,0), (1,1)]
                    c_lut = _eval_1d_ramp_entries(pts, 256)[:, 0]
                    ident = np.linspace(0.0, 1.0, 256, dtype=np.float32)
                    if float(np.max(np.abs(c_lut - ident))) <= 1e-5:
                        return None
                    return c_lut

                c_rgb = _read_curve('rampRGB')
                c_r = _read_curve('rampR')
                c_g = _read_curve('rampG')
                c_b = _read_curve('rampB')
                if c_rgb is not None:
                    for ch in range(3):
                        idx_f = np.clip(lut[:, ch] * 255.0, 0.0, 255.0)
                        i0 = np.floor(idx_f).astype(np.int32)
                        i1 = np.minimum(i0 + 1, 255)
                        t = idx_f - i0
                        lut[:, ch] = c_rgb[i0] * (1.0 - t) + c_rgb[i1] * t
                    any_active = True
                for ch, c_ch in enumerate((c_r, c_g, c_b)):
                    if c_ch is not None:
                        idx_f = np.clip(lut[:, ch] * 255.0, 0.0, 255.0)
                        i0 = np.floor(idx_f).astype(np.int32)
                        i1 = np.minimum(i0 + 1, 255)
                        t = idx_f - i0
                        lut[:, ch] = c_ch[i0] * (1.0 - t) + c_ch[i1] * t
                        any_active = True

        if any_active:
            lut_c = np.ascontiguousarray(lut, dtype=np.float32)
            _library.rp_toon_set_rtx_imager_params(
                1, float(exp_mul), float(sat), float(contrast), float(pivot), lut_c.ctypes.data,
            )
        else:
            _library.rp_toon_set_rtx_imager_params(0, 1.0, 1.0, 1.0, 0.18, None)
    except Exception:
        pass


def _sync_sky_dome_ibl():
    """Detect visible aiSkyDomeLight, build/cache L2 SH + 5-band GGX env atlas, upload to C++."""
    if _library is None or not hasattr(_library, 'rp_toon_set_sky_ibl'):
        return False
    try:
        skies = cmds.ls(type='aiSkyDomeLight', long=True) or []
    except Exception:
        skies = []

    active_sky = None
    for s in skies:
        try:
            p = (cmds.listRelatives(s, parent=True, fullPath=True) or [s])[0]
            cur = p
            vis = bool(cmds.getAttr(s + '.visibility'))
            while vis and cur:
                if not cmds.getAttr(cur + '.visibility'):
                    vis = False
                    break
                par = cmds.listRelatives(cur, parent=True, fullPath=True)
                cur = par[0] if par else None
            if vis:
                active_sky = s
                break
        except Exception:
            continue

    if not active_sky:
        _library.rp_toon_set_sky_ibl(0, -1, 5.0, None)
        return False

    f27 = c.c_float * 27
    col_src, _ = _source_node(active_sky, 'color')
    if col_src and cmds.objExists(col_src):
        _watch_light_input(col_src)
    col_nt = cmds.nodeType(col_src) if (col_src and cmds.objExists(col_src)) else ''
    if col_src and col_nt in ('file', 'aiImage'):
        path = (cmds.getAttr(col_src + ('.filename' if col_nt == 'aiImage' else '.fileTextureName')) or '')
        cs = (cmds.getAttr(col_src + '.colorSpace') or '').lower() if cmds.attributeQuery('colorSpace', node=col_src, exists=True) else ''
        acescg = _is_acescg_workspace()
        if path and os.path.isfile(path):
            ext = os.path.splitext(path)[1].lower()
            # Fast native C++ .hdr loader (~15ms vs ~3.5s Python + CPU SH/GGX prefilter) when Hardware RTX is enabled!
            if ext == '.hdr' and rtx_enabled() and hasattr(_library, 'rp_toon_load_rtx_sky_hdr'):
                m_ptr = None
                if acescg and ('srgb' in cs or 'rec.709' in cs or 'rec709' in cs):
                    m9 = (c.c_float * 9)(*[float(v) for v in _REC709_TO_ACESCG.reshape(-1)])
                    m_ptr = m9
                if _library.rp_toon_load_rtx_sky_hdr(path.encode('utf-8'), m_ptr):
                    return True

            mtime = os.path.getmtime(path)
            key = ('sky_hdr', str(Path(path)), cs, mtime, acescg)
            cached = _sky_ibl_cache.get(key)
            if cached is None:
                env_rgb = None
                if ext == '.hdr':
                    env_rgb = _read_hdr_rgbe(path)
                    if env_rgb is not None and acescg and ('srgb' in cs or 'rec.709' in cs or 'rec709' in cs):
                        m = _REC709_TO_ACESCG
                        r, g, b = env_rgb[..., 0], env_rgb[..., 1], env_rgb[..., 2]
                        out = np.empty_like(env_rgb)
                        out[..., 0] = m[0, 0] * r + m[0, 1] * g + m[0, 2] * b
                        out[..., 1] = m[1, 0] * r + m[1, 1] * g + m[1, 2] * b
                        out[..., 2] = m[2, 0] * r + m[2, 1] * g + m[2, 2] * b
                        env_rgb = out
                else:
                    arr = _read_file_texture_rgba(col_src)
                    if arr is not None:
                        env_rgb = arr[::-1, :, :3]  # Convert GL bottom-up -> top-down
                if env_rgb is not None:
                    # Box-downsample linear HDRI to 1024x512 RGBA32F for DXR 1.1 2D Importance Sampling
                    sh, sw = env_rgb.shape[:2]
                    tw, th = min(sw, 1024), min(sh, 512)
                    if sw >= tw * 2 and sh >= th * 2 and (sw % tw == 0) and (sh % th == 0):
                        fy, fx = sh // th, sw // tw
                        rtx_rgb = env_rgb.reshape(th, fy, tw, fx, 3).mean(axis=(1, 3)).astype(np.float32)
                    else:
                        yi = np.linspace(0, sh - 1, th).astype(np.int32)
                        xi = np.linspace(0, sw - 1, tw).astype(np.int32)
                        rtx_rgb = env_rgb[np.ix_(yi, xi)].astype(np.float32)
                    rtx_rgba = np.ones((th, tw, 4), dtype=np.float32)
                    rtx_rgba[..., :3] = np.maximum(rtx_rgb, 0.0)
                    rtx_rgba = np.ascontiguousarray(rtx_rgba, dtype=np.float32)
                    sh27, atlas_rgba = _compute_sky_ibl_from_env(env_rgb)
                    cached = (sh27, atlas_rgba, rtx_rgba)
                    _sky_ibl_cache[key] = cached
            if cached is not None:
                sh27, atlas_rgba, rtx_rgba = cached
                tex_id = _upload_texture_array(atlas_rgba, ('sky_env_atlas', key))
                _library.rp_toon_set_sky_ibl(1, int(tex_id), 5.0, f27(*sh27.tolist()))
                if hasattr(_library, 'rp_toon_set_rtx_sky_env') and rtx_rgba is not None:
                    _library.rp_toon_set_rtx_sky_env(
                        int(rtx_rgba.shape[1]),
                        int(rtx_rgba.shape[0]),
                        rtx_rgba.ctypes.data_as(c.c_void_p),
                    )
                return True

    if col_src and col_nt not in ('file', 'aiImage') and rtx_enabled():
        _, image, _ = _evaluate_color_source(col_src, out_plug='outColor')
        if image is not None and hasattr(_library, 'rp_toon_set_rtx_sky_env'):
            env = np.ascontiguousarray(_resize_2d(image[::-1], 512, 1024), dtype=np.float32)
            _library.rp_toon_set_sky_ibl(1, -1, 5.0, None)
            _library.rp_toon_set_rtx_sky_env(1024, 512, env.ctypes.data_as(c.c_void_p))
            return True

    # Solid-color aiSkyDomeLight (no texture attached)
    sh_const = np.zeros(27, dtype=np.float32)
    # Uniform 1.0 radiance: c0 = 4*PI * 0.282095 = 3.5449077 (tinted live by skyColorTint in C++)
    sh_const[0] = sh_const[1] = sh_const[2] = 3.5449077
    atlas_const = np.ones((20, 16, 4), dtype=np.float32)
    tex_id = _upload_texture_array(atlas_const, ('sky_env_const', 1))
    _library.rp_toon_set_sky_ibl(1, int(tex_id), 5.0, f27(*sh_const.tolist()))
    if hasattr(_library, 'rp_toon_set_rtx_sky_env'):
        const_rtx = np.ascontiguousarray(np.ones((4, 8, 4), dtype=np.float32))
        _library.rp_toon_set_rtx_sky_env(8, 4, const_rtx.ctypes.data_as(c.c_void_p))
    return True


def _height_to_normal_rgba(hmap, depth, arnold_scale=False):
    """Convert a 2D height map to a tangent-space normal RGBA texture (edge-clamped, seam-free for UDIMs)."""
    h_f32 = hmap.astype(np.float32, copy=False)
    padded = np.pad(h_f32, 1, mode='edge')
    gx = padded[1:-1, 2:] - padded[1:-1, :-2]
    gy = padded[2:, 1:-1] - padded[:-2, 1:-1]
    d = float(depth)
    if arnold_scale:
        # Arnold aiBump2d/aiBump3d/autobump use physical height units (typically 0.005..2.0 on 1K-4K maps)
        # where central-difference gradient scales with resolution while staying responsive across 0.01..5.0.
        res_ref = min(max(float(h_f32.shape[0]), float(h_f32.shape[1])) * 0.125, 128.0)
        gain = res_ref / (1.0 + 1.5 * abs(d))
        scale = d * gain
    else:
        scale = d * 2.5
    nx = -gx * scale
    ny = -gy * scale
    nz = np.ones_like(h_f32, dtype=np.float32)
    inv_len = 1.0 / np.sqrt(nx * nx + ny * ny + nz * nz + 1e-8)
    nmap = np.ones((h_f32.shape[0], h_f32.shape[1], 4), dtype=np.float32)
    nmap[..., 0] = (nx * inv_len) * 0.5 + 0.5
    nmap[..., 1] = (ny * inv_len) * 0.5 + 0.5
    nmap[..., 2] = (nz * inv_len) * 0.5 + 0.5
    return nmap


def _resize_rgba_bilinear(arr, target_h, target_w):
    """Fast bilinear resize of an (H, W, 4) float32 array in NumPy."""
    sh, sw = arr.shape[0], arr.shape[1]
    if sh == target_h and sw == target_w:
        return arr
    ys = np.linspace(0.0, max(sh - 1, 0), target_h, dtype=np.float32)
    xs = np.linspace(0.0, max(sw - 1, 0), target_w, dtype=np.float32)
    y0 = np.floor(ys).astype(np.int32)
    x0 = np.floor(xs).astype(np.int32)
    y1 = np.minimum(y0 + 1, sh - 1)
    x1 = np.minimum(x0 + 1, sw - 1)
    wy = (ys - y0)[:, None, None]
    wx = (xs - x0)[None, :, None]
    c00 = arr[y0[:, None], x0[None, :]]
    c10 = arr[y0[:, None], x1[None, :]]
    c01 = arr[y1[:, None], x0[None, :]]
    c11 = arr[y1[:, None], x1[None, :]]
    return ((c00 * (1.0 - wx) + c10 * wx) * (1.0 - wy) + (c01 * (1.0 - wx) + c11 * wx) * wy).astype(np.float32)


def _rnm_blend_normals_rgba(base_rgba, detail_rgba, base_strength=1.0, detail_strength=1.0):
    """Combine two [0,1]-encoded tangent-space normal maps via Reoriented Normal Mapping (RNM)."""
    th = max(base_rgba.shape[0], detail_rgba.shape[0])
    tw = max(base_rgba.shape[1], detail_rgba.shape[1])
    b_arr = _resize_rgba_bilinear(base_rgba, th, tw)
    d_arr = _resize_rgba_bilinear(detail_rgba, th, tw)

    t = b_arr[..., :3].astype(np.float32) * 2.0 - 1.0
    t[..., :2] *= float(base_strength)
    t_len = np.sqrt(np.sum(t * t, axis=-1, keepdims=True) + 1e-8)
    t = t / t_len
    t[..., 2] = np.maximum(t[..., 2], 1e-3) + 1.0

    u = d_arr[..., :3].astype(np.float32) * 2.0 - 1.0
    u[..., :2] *= float(detail_strength)
    u_len = np.sqrt(np.sum(u * u, axis=-1, keepdims=True) + 1e-8)
    u = u / u_len
    u[..., 0] = -u[..., 0]
    u[..., 1] = -u[..., 1]
    u[..., 2] = np.maximum(u[..., 2], 1e-3)

    dot_tu = np.sum(t * u, axis=-1, keepdims=True)
    r = t * (dot_tu / np.maximum(t[..., 2:3], 1e-4)) - u
    inv_len = 1.0 / np.sqrt(np.sum(r * r, axis=-1, keepdims=True) + 1e-8)
    r *= inv_len
    out = np.ones((th, tw, 4), dtype=np.float32)
    out[..., :3] = r * 0.5 + 0.5
    return out


def _eval_normal_node_rgba(nc_src, depth=0):
    """Recursively evaluate aiNormalMap / bump2d / aiBump2d / aiBump3d into (nmap_rgba, strength, sig) for active tile."""
    if not nc_src or depth > 6 or not cmds.objExists(nc_src):
        return None, 1.0, None
    nt = cmds.nodeType(nc_src)

    if nt == 'aiNormalMap':
        strength = _get_float(nc_src, 'strength', 1.0)
        inv_x = _get_bool(nc_src, 'invertX', False)
        inv_y = _get_bool(nc_src, 'invertY', False)
        inv_z = _get_bool(nc_src, 'invertZ', False)
        col_to_signed = _get_bool(nc_src, 'colorToSigned', True)
        in_src, in_plug = _source_node(nc_src, 'input')
        if not in_src:
            return None, 1.0, None
        _, arr, sig = _evaluate_color_source(in_src, out_plug=in_plug)
        if arr is None:
            return None, 1.0, None
        out = arr.astype(np.float32, copy=True)
        if not col_to_signed:
            # Input is already signed [-1, 1] float normals -> pack into [0, 1] storage
            out[..., :3] = out[..., :3] * 0.5 + 0.5
        if inv_x:
            out[..., 0] = 1.0 - out[..., 0]
        if inv_y:
            out[..., 1] = 1.0 - out[..., 1]
        if inv_z:
            out[..., 2] = 1.0 - out[..., 2]
        out[..., 3] = 1.0
        nsig = ('aiNormalMap', sig, inv_x, inv_y, inv_z, col_to_signed)
        return out, strength, nsig

    if nt in ('bump2d', 'aiBump2d', 'aiBump3d'):
        is_arnold = nt in ('aiBump2d', 'aiBump3d')
        b_depth = _get_float(nc_src, 'bumpHeight' if is_arnold else 'bumpDepth', 1.0)
        interp = 0 if is_arnold else int(_get_float(nc_src, 'bumpInterp', 0.0))
        bv_src, bv_plug = _source_node(nc_src, 'bumpMap' if is_arnold else 'bumpValue')
        bump_arr, bump_str, bump_sig = None, 1.0, None
        if bv_src:
            b_c, arr, sig = _evaluate_color_source(bv_src, out_plug=bv_plug)
            if arr is not None:
                if interp == 1:  # Maya bump2d Tangent Space Normals
                    bump_arr = arr.astype(np.float32, copy=False)
                    bump_str = b_depth
                    bump_sig = ('normal_bump_ts', sig)
                else:
                    _, hmap = _extract_plug_scalar(arr, b_c, bv_src, bv_plug)
                    if hmap is None:
                        hmap = arr[..., 0].astype(np.float32)
                    bump_arr = _height_to_normal_rgba(hmap, b_depth, arnold_scale=is_arnold)
                    bump_str = 1.0
                    bump_sig = ('bump2normal', nt, sig, bv_plug, round(b_depth, 5))

        # Support chained normal input (e.g. aiNormalMap.outValue -> aiBump2d.normal / aiBump3d.normal / bump2d.normalCamera!)
        chain_src, _ = _source_node(nc_src, 'normal' if is_arnold else 'normalCamera')
        chain_arr, chain_str, chain_sig = None, 1.0, None
        if chain_src:
            chain_arr, chain_str, chain_sig = _eval_normal_node_rgba(chain_src, depth + 1)

        if chain_arr is not None and bump_arr is not None:
            blended = _rnm_blend_normals_rgba(chain_arr, bump_arr, base_strength=chain_str, detail_strength=bump_str)
            return blended, 1.0, ('rnm_normal_chain', chain_sig, round(chain_str, 4), bump_sig, round(bump_str, 4))
        if bump_arr is not None:
            return bump_arr, bump_str, bump_sig
        if chain_arr is not None:
            return chain_arr, chain_str, chain_sig
    return None, 1.0, None


def _extract_normal_map(shader, normal_attr='normalCamera'):
    return _material_channel(shader, (normal_attr,), 'normal',
                             lambda: _extract_normal_map_impl(shader, normal_attr))


def _extract_normal_map_impl(shader, normal_attr='normalCamera'):
    """Extract normalCamera (aiNormalMap / bump2d / aiBump2d / aiBump3d + chained normal inputs) into tangent-space RGBA (UDIM-aware)."""
    global _active_udim_tile
    nc_src, _ = _source_node(shader, normal_attr)
    if not nc_src or not cmds.objExists(nc_src):
        return -1, 1.0
    udim_tiles = _collect_udim_tiles_in_subgraph(nc_src)
    if udim_tiles:
        tile_ids = {}
        tile_sigs = []
        eff_strength = 1.0
        prev_tile = _active_udim_tile
        try:
            for tile in udim_tiles:
                _active_udim_tile = tile
                nmap, nstr, nsig = _eval_normal_node_rgba(nc_src)
                if nmap is not None:
                    tid = _upload_texture_array(nmap, ('normal_node', nsig))
                    if tid >= 0:
                        tile_ids[tile] = tid
                        tile_sigs.append((tile, nsig))
                        eff_strength = nstr
        finally:
            _active_udim_tile = prev_tile
        if tile_ids:
            vid = _upload_udim_set(tile_ids, ('udim_normal_node', round(eff_strength, 4), tuple(tile_sigs)))
            if vid >= 0:
                return vid, eff_strength
        return -1, 1.0

    nmap, nstr, nsig = _eval_normal_node_rgba(nc_src)
    if nmap is not None:
        tid = _upload_texture_array(nmap, ('normal_node', nsig))
        if tid >= 0:
            return tid, nstr
    return -1, 1.0


def _sg_displacement_autobump_info(sg):
    """Query Arnold aiDispAutobump / aiDispHeight hints across member meshes of sg."""
    has_any_attr = False
    want_autobump = False
    heights = []
    try:
        members = cmds.sets(sg, q=True) or []
        seen = set()
        for m in members[:32]:
            base = m.split('.')[0]
            if base in seen or not cmds.objExists(base):
                continue
            seen.add(base)
            nt = cmds.nodeType(base)
            shape = base
            if nt == 'transform':
                sh = cmds.listRelatives(base, s=True, ni=True, f=True) or []
                shape = sh[0] if sh else ''
            if not shape or not cmds.objExists(shape) or cmds.nodeType(shape) != 'mesh':
                continue
            try:
                sel_m = om.MSelectionList()
                sel_m.add(shape)
                m_obj = sel_m.getDependNode(0)
                _watch_single_obj(m_obj)
                _node_to_sgs.setdefault(om.MFnDependencyNode(m_obj).name(), set()).add(sg)
            except Exception:
                pass
            if cmds.attributeQuery('aiDispAutobump', n=shape, ex=True):
                has_any_attr = True
                if bool(cmds.getAttr(shape + '.aiDispAutobump')):
                    want_autobump = True
            if cmds.attributeQuery('aiDispHeight', n=shape, ex=True):
                h = float(cmds.getAttr(shape + '.aiDispHeight') or 1.0)
                if abs(h) > 1e-6:
                    heights.append(h)
    except Exception:
        pass
    avg_h = (sum(heights) / len(heights)) if heights else 1.0
    # Default autobump ON when Arnold attribute is absent so scalar displacement maps always show crisp micro-detail
    return (want_autobump if has_any_attr else True), avg_h


def _eval_displacement_tile(disp_src, disp_plug, disp_mode, vec_enc):
    """Evaluate active UDIM tile of a displacement source into (disp_rgba_f32, scalar_hmap_or_None, sig)."""
    c_val, arr, sig = _evaluate_color_source(disp_src, out_plug=disp_plug)
    if arr is None:
        return None, None, None
    if disp_mode == 1:
        _, hmap = _extract_plug_scalar(arr, c_val, disp_src, disp_plug)
        if hmap is None:
            hmap = arr[..., 0].astype(np.float32)
        else:
            hmap = hmap.astype(np.float32, copy=False)
        out = np.zeros((hmap.shape[0], hmap.shape[1], 4), dtype=np.float32)
        out[..., 0] = hmap
        out[..., 1] = hmap
        out[..., 2] = hmap
        out[..., 3] = 1.0
        return out, hmap, ('disp_scalar', sig, disp_plug)
    # Vector displacement (Object / Tangent / World VDM)
    out = arr.astype(np.float32, copy=True)
    if vec_enc == 1:
        # Signed normalized [0..1] -> [-1..1]
        out[..., :3] = out[..., :3] * 2.0 - 1.0
    out[..., 3] = 1.0
    return out, None, ('disp_vdm', sig, disp_plug, disp_mode, vec_enc)


def _extract_displacement_map(sg, spec, shader=None, independent_detail=False):
    """Extract shadingEngine.displacementShader (Scalar / Vector VDM, UDIM-aware) + optional Arnold aiDispAutobump.

    Populates spec['disp_tex_id'], spec['disp_scale'], spec['disp_mode'], and RNM-blends
    high-frequency autobump micro-normals into spec['normal_tex_id'] when enabled.
    """
    global _active_udim_tile
    spec.setdefault('disp_tex_id', -1)
    spec.setdefault('disp_scale', 0.0)
    spec.setdefault('disp_mode', 0)

    disp_node, disp_out_plug = _source_node(sg, 'displacementShader', 'aiDisplacementShader')
    if not disp_node or not cmds.objExists(disp_node):
        return

    nt = cmds.nodeType(disp_node)
    disp_src = None
    disp_plug = None
    disp_scale = 1.0
    disp_mode = 0  # 1=scalar normal, 2=object VDM, 3=tangent VDM, 4=world VDM
    vec_enc = 0    # 0=float absolute, 1=signed normalized [0..1]->[-1..1]

    if nt in ('displacementShader', 'aiDisplacementShader'):
        disp_scale = _get_float(disp_node, 'scale', 1.0)
        vd_src, vd_plug = _source_node(disp_node, 'vectorDisplacement')
        if vd_src and cmds.objExists(vd_src):
            vec_space = int(_get_float(disp_node, 'vectorSpace', 1.0))
            vec_enc = int(_get_float(disp_node, 'vectorEncoding', 0.0))
            if cmds.nodeType(vd_src) == 'aiVectorMap':
                disp_scale *= _get_float(vd_src, 'scale', 1.0)
                if _get_bool(vd_src, 'tangentSpace', True):
                    vec_space = 2
                if _get_bool(vd_src, 'colorToSigned', False):
                    vec_enc = 1
                in_s, in_p = _source_node(vd_src, 'input')
                if in_s:
                    vd_src, vd_plug = in_s, in_p
            disp_src, disp_plug = vd_src, vd_plug
            disp_mode = 4 if vec_space == 0 else (3 if vec_space == 2 else 2)
        else:
            sd_src, sd_plug = _source_node(disp_node, 'displacement')
            if sd_src and cmds.objExists(sd_src):
                if cmds.nodeType(sd_src) == 'aiVectorMap':
                    disp_scale *= _get_float(sd_src, 'scale', 1.0)
                    vec_space = 2 if _get_bool(sd_src, 'tangentSpace', True) else 1
                    vec_enc = 1 if _get_bool(sd_src, 'colorToSigned', False) else 0
                    in_s, in_p = _source_node(sd_src, 'input')
                    if in_s:
                        disp_src, disp_plug = in_s, in_p
                        disp_mode = 3 if vec_space == 2 else 2
                else:
                    disp_src, disp_plug = sd_src, sd_plug
                    disp_mode = 1
    elif nt == 'aiVectorMap':
        disp_scale = _get_float(disp_node, 'scale', 1.0)
        vec_space = 2 if _get_bool(disp_node, 'tangentSpace', True) else 1
        vec_enc = 1 if _get_bool(disp_node, 'colorToSigned', False) else 0
        in_s, in_p = _source_node(disp_node, 'input')
        if in_s:
            disp_src, disp_plug = in_s, in_p
            disp_mode = 3 if vec_space == 2 else 2
    else:
        disp_src, disp_plug = disp_node, disp_out_plug
        disp_mode = 1

    if not disp_src or disp_mode == 0 or abs(disp_scale) < 1e-7:
        return

    want_autobump, avg_mesh_h = _sg_displacement_autobump_info(sg) if disp_mode == 1 else (False, 1.0)
    eff_autobump_depth = disp_scale * avg_mesh_h
    nc_src = None
    if want_autobump and shader and not independent_detail and cmds.objExists(shader):
        nc_src, _ = _source_node(shader, 'normalCamera')

    disp_tiles = _collect_udim_tiles_in_subgraph(disp_src)
    norm_tiles = _collect_udim_tiles_in_subgraph(nc_src) if nc_src else []
    all_tiles = sorted(set(disp_tiles) | set(norm_tiles), key=lambda kv: (kv[1], kv[0]))

    if all_tiles:
        disp_tile_ids = {}
        disp_tile_sigs = []
        norm_tile_ids = {}
        norm_tile_sigs = []
        prev_tile = _active_udim_tile
        try:
            for tile in all_tiles:
                _active_udim_tile = tile
                d_rgba, hmap, d_sig = _eval_displacement_tile(disp_src, disp_plug, disp_mode, vec_enc)
                if d_rgba is not None:
                    dtid = _upload_texture_array(d_rgba, ('disp_tex', d_sig))
                    if dtid >= 0:
                        disp_tile_ids[tile] = dtid
                        disp_tile_sigs.append((tile, d_sig))
                if want_autobump:
                    ab_arr = _height_to_normal_rgba(hmap, eff_autobump_depth, arnold_scale=True) if hmap is not None else None
                    base_n, base_str, base_sig = _eval_normal_node_rgba(nc_src) if nc_src else (None, 1.0, None)
                    if base_n is not None and ab_arr is not None:
                        comb = _rnm_blend_normals_rgba(base_n, ab_arr, base_strength=base_str, detail_strength=1.0)
                        csig = ('rnm_disp_ab', base_sig, round(base_str, 4), d_sig, round(eff_autobump_depth, 5))
                        ntid = _upload_texture_array(comb, csig)
                        if ntid >= 0:
                            norm_tile_ids[tile] = ntid
                            norm_tile_sigs.append((tile, csig))
                    elif ab_arr is not None:
                        asig = ('disp_autobump', d_sig, round(eff_autobump_depth, 5))
                        ntid = _upload_texture_array(ab_arr, asig)
                        if ntid >= 0:
                            norm_tile_ids[tile] = ntid
                            norm_tile_sigs.append((tile, asig))
                    elif base_n is not None:
                        bsig = ('normal_node', base_sig)
                        ntid = _upload_texture_array(base_n, bsig)
                        if ntid >= 0:
                            norm_tile_ids[tile] = ntid
                            norm_tile_sigs.append((tile, bsig))
        finally:
            _active_udim_tile = prev_tile

        if disp_tile_ids:
            d_vid = _upload_udim_set(disp_tile_ids, ('udim_disp_tex', disp_mode, tuple(disp_tile_sigs)))
            if d_vid >= 0:
                spec['disp_tex_id'] = d_vid
                spec['disp_scale'] = float(disp_scale)
                spec['disp_mode'] = int(disp_mode)
        if want_autobump and norm_tile_ids:
            n_vid = _upload_udim_set(norm_tile_ids, ('udim_disp_autobump', tuple(norm_tile_sigs)))
            if n_vid >= 0:
                spec['normal_tex_id'] = n_vid
                spec['normal_strength'] = 1.0
        return

    # Single-tile (non-UDIM) displacement
    d_rgba, hmap, d_sig = _eval_displacement_tile(disp_src, disp_plug, disp_mode, vec_enc)
    if d_rgba is None:
        return
    dtid = _upload_texture_array(d_rgba, ('disp_tex', d_sig))
    if dtid >= 0:
        spec['disp_tex_id'] = dtid
        spec['disp_scale'] = float(disp_scale)
        spec['disp_mode'] = int(disp_mode)
    if want_autobump and hmap is not None:
        ab_arr = _height_to_normal_rgba(hmap, eff_autobump_depth, arnold_scale=True)
        base_n, base_str, base_sig = _eval_normal_node_rgba(nc_src) if nc_src else (None, 1.0, None)
        if base_n is not None:
            comb = _rnm_blend_normals_rgba(base_n, ab_arr, base_strength=base_str, detail_strength=1.0)
            csig = ('rnm_disp_ab', base_sig, round(base_str, 4), d_sig, round(eff_autobump_depth, 5))
            ntid = _upload_texture_array(comb, csig)
        else:
            asig = ('disp_autobump', d_sig, round(eff_autobump_depth, 5))
            ntid = _upload_texture_array(ab_arr, asig)
        if ntid >= 0:
            spec['normal_tex_id'] = ntid
            spec['normal_strength'] = 1.0


def _subgraph_uses_uv1(node, uv1_nodes, depth=0):
    """True if node or any upstream texture/ramp node is uv-linked to the mesh's secondary UV set (uv1)."""
    if not node or not uv1_nodes or depth > 6 or not cmds.objExists(node):
        return False
    if node in uv1_nodes:
        return True
    nt = cmds.nodeType(node)
    if nt in ('file', 'ramp'):
        return False
    conns = cmds.listConnections(node, s=True, d=False) or []
    for src in dict.fromkeys(conns):
        snt = cmds.nodeType(src)
        if snt in ('place2dTexture', 'colorManagementGlobals', 'defaultColorMgtGlobals', 'place3dTexture', 'samplerInfo', 'aiCurvature'):
            continue
        if _subgraph_uses_uv1(src, uv1_nodes, depth + 1):
            return True
    return False


def _resolve_base_color_dual_uv(shader, uv1_nodes=None, attr='baseColor'):
    """Resolve shader color attr with full dual-UV (uv0/uv1) support for multi-UV layeredTextures.

    Returns (base_col, base_tex_id, base_uv_set, detail_tex_id, detail_uv_set, detail_bm, detail_alpha).
    """
    src, src_plug = _source_node(shader, attr)
    if not src:
        return _get_rgb(shader, attr, (0.8, 0.8, 0.8)), -1, 0, -1, 0, 1, 1.0

    if uv1_nodes and cmds.objExists(src):
        if cmds.nodeType(src) == 'layeredTexture':
            indices = sorted((cmds.getAttr(f'{src}.inputs', multiIndices=True) or []), reverse=True)
            vis = [i for i in indices if _get_bool(src, f'inputs[{i}].isVisible', True)]
            # Drop bottom layers completely replaced by an opaque Over (bm=1, a>=0.999) or None (bm=0) layer above
            start_pos = 0
            for pos_k, idx in enumerate(vis):
                bm = int(_get_float(src, f'inputs[{idx}].blendMode', 1.0))
                a_src, _ = _source_node(src, f'inputs[{idx}].alpha')
                a_val = _get_float(src, f'inputs[{idx}].alpha', 1.0)
                if not a_src and (bm == 0 or (bm == 1 and a_val >= 0.999)):
                    start_pos = pos_k
            eff_vis = vis[start_pos:]
            # Classify each effective layer's UV set (0=uv0, 1=uv1, -1=constant/none)
            layer_uvs = []
            for idx in eff_vis:
                c_src, _ = _source_node(src, f'inputs[{idx}].color')
                a_src, _ = _source_node(src, f'inputs[{idx}].alpha')
                # Skip zero-alpha curvature layers (aiCurvature evaluates to 0)
                if a_src and cmds.objExists(a_src) and cmds.nodeType(a_src) == 'luminance':
                    v_src, _ = _source_node(a_src, 'value')
                    if v_src and cmds.objExists(v_src) and cmds.nodeType(v_src) == 'aiCurvature':
                        layer_uvs.append((idx, -2))
                        continue
                if c_src:
                    layer_uvs.append((idx, 1 if _subgraph_uses_uv1(c_src, uv1_nodes) else 0))
                else:
                    layer_uvs.append((idx, -1))
            active_uvs = [(idx, uv) for idx, uv in layer_uvs if uv != -2]
            uv_set_vals = {uv for _, uv in active_uvs if uv >= 0}
            if uv_set_vals == {1}:
                # All active layers use uv1 (e.g. tree_leaf_shd3/4/5/9 canopy ramp on uv1 while opacity is on uv0!)
                c_rgb, tex_id = _resolve_source_color_and_tex(src, src_plug=src_plug)
                if tex_id >= 0:
                    return (1.0, 1.0, 1.0), tex_id, 1, -1, 0, 1, 1.0
                return c_rgb, -1, 0, -1, 0, 1, 1.0
            if uv_set_vals == {0, 1} and len(active_uvs) >= 2:
                # Split into bottom UV group -> baseTex, and top opposite-UV layer -> detailTex!
                top_idx, top_uv = active_uvs[-1]
                base_indices = [idx for idx, uv in active_uvs[:-1]]
                base_uvs = {uv for _, uv in active_uvs[:-1] if uv >= 0}
                if top_uv >= 0 and len(base_uvs) == 1:
                    base_uv = next(iter(base_uvs))
                    # Collect & bake bottom group layers
                    all_layers, any_2d, th, tw = _collect_layered_texture(src, depth=0)
                    base_set = set(base_indices)
                    base_layers = [l for l in all_layers if l[0] in base_set]
                    top_layers = [l for l in all_layers if l[0] == top_idx]
                    if base_layers and top_layers:
                        b_any_2d = any(l[3] is not None or l[6] is not None for l in base_layers)
                        b_h = max([DEFAULT_TEX_RES] + [l[3].shape[0] for l in base_layers if l[3] is not None] + [l[6].shape[0] for l in base_layers if l[6] is not None])
                        b_w = max([DEFAULT_TEX_RES] + [l[3].shape[1] for l in base_layers if l[3] is not None] + [l[6].shape[1] for l in base_layers if l[6] is not None])
                        if b_any_2d:
                            b_arr = _blend_layered_2d(base_layers, b_h, b_w)
                            b_sig = ('lt_split_base', src, tuple((l[0], l[1], l[4], l[7]) for l in base_layers))
                            base_tex = _upload_texture_array(b_arr, b_sig)
                            base_col = (1.0, 1.0, 1.0)
                        else:
                            base_tex = -1
                            base_col = base_layers[-1][2]
                        tl = top_layers[0]
                        _, t_bm, t_c_const, t_c_arr, t_c_sig, t_a_const, t_a_arr, _ = tl
                        if t_c_arr is not None:
                            d_arr = t_c_arr.copy()
                            if t_a_arr is not None:
                                a2 = t_a_arr if t_a_arr.ndim == 2 else t_a_arr[..., 3]
                                if a2.shape != d_arr.shape[:2]:
                                    yi = np.linspace(0, a2.shape[0] - 1, d_arr.shape[0]).astype(np.int32)
                                    xi = np.linspace(0, a2.shape[1] - 1, d_arr.shape[1]).astype(np.int32)
                                    a2 = a2[np.ix_(yi, xi)]
                                d_arr[..., 3] = a2
                            else:
                                d_arr[..., 3] = 1.0
                            d_sig = ('lt_split_detail', src, top_idx, t_c_sig)
                            detail_tex = _upload_texture_array(d_arr, d_sig)
                            return base_col, base_tex, int(base_uv), detail_tex, int(top_uv), int(t_bm), float(t_a_const)
        elif _subgraph_uses_uv1(src, uv1_nodes):
            c_rgb, tex_id = _resolve_source_color_and_tex(src, src_plug=src_plug)
            if tex_id >= 0:
                return (1.0, 1.0, 1.0), tex_id, 1, -1, 0, 1, 1.0
            return c_rgb, -1, 0, -1, 0, 1, 1.0

    base_col, base_tex = _resolve_color_and_tex(shader, attr, (0.8, 0.8, 0.8))
    return base_col, base_tex, 0, -1, 0, 1, 1.0


def _eval_facing_ramp_1d_rgba(ramp_node):
    """Evaluate a Maya ramp, aiRampRgb, or aiRampFloat driven by samplerInfo.facingRatio into (1, RAMP_WIDTH, 4) float32 + sig."""
    nt = cmds.nodeType(ramp_node)
    t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
    lut = np.zeros((RAMP_WIDTH, 3), dtype=np.float32)
    if nt == 'ramp':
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
        sig = ('fr_ramp', ramp_node, interp_mode, tuple((round(p, 5), tuple(round(x, 4) for x in c)) for p, c in entries))
    else:
        indices = cmds.getAttr(f'{ramp_node}.ramp', multiIndices=True) or []
        entries = []
        for idx in indices:
            pos = _get_float(ramp_node, f'ramp[{idx}].ramp_Position', 0.0)
            if nt == 'aiRampFloat':
                fv = _get_float(ramp_node, f'ramp[{idx}].ramp_FloatValue', 0.0)
                col = (fv, fv, fv)
            else:
                col = _get_rgb(ramp_node, f'ramp[{idx}].ramp_Color', (1.0, 1.0, 1.0))
            interp = int(_get_float(ramp_node, f'ramp[{idx}].ramp_Interp', 1.0))
            entries.append((pos, col, interp))
        if not entries:
            return None, None
        lut = _eval_1d_ramp_entries(entries, RAMP_WIDTH)
        sig = ('fr_airamp', ramp_node, tuple((round(p, 5), tuple(round(x, 4) for x in c), ip) for p, c, ip in entries))
    rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
    rgba[0, :, :3] = lut
    return rgba, sig


def _extract_world_proj_rgb_input(node, compound_attr, ch_suffixes, default_rgb, depth):
    """Resolve either compound input (e.g. .color) OR per-channel inputs (.colorR/.colorG/.colorB)
    into a world-proj / dynamic-DXR chain dict."""
    src_n, src_p = _source_node(node, compound_attr)
    if src_n:
        return _extract_world_proj_chain(src_n, depth + 1, out_plug=src_p)
    ch_srcs = [_source_node(node, f'{compound_attr}{s}') for s in ch_suffixes]
    if not any(s for s, _ in ch_srcs):
        return None
    # Fast path: all 3 channels connected to the exact same source plug (e.g. samplerInfo.facingRatio -> colorR/G/B)
    s0, p0 = ch_srcs[0]
    if s0 and all(sn == s0 and sp == p0 for sn, sp in ch_srcs):
        sub = _extract_world_proj_chain(s0, depth + 1, out_plug=p0)
        if sub is None:
            return None
        # Broadcast the selected scalar channel to all 3 RGB channels if p0 selects a single channel
        if p0 and (p0.endswith(('R', 'G', 'B', 'X', 'Y', 'Z')) or 'Alpha' in p0):
            arr = sub['arr'].copy()
            if 'Alpha' in p0:
                ch = arr[..., 3]
                oc = float(0.2126 * sub['outside_rgb'][0] + 0.7152 * sub['outside_rgb'][1] + 0.0722 * sub['outside_rgb'][2])
            elif p0.endswith(('G', 'Y')):
                ch = arr[..., 1]
                oc = float(sub['outside_rgb'][1])
            elif p0.endswith(('B', 'Z')):
                ch = arr[..., 2]
                oc = float(sub['outside_rgb'][2])
            else:
                ch = arr[..., 0]
                oc = float(sub['outside_rgb'][0])
            arr[..., 0] = arr[..., 1] = arr[..., 2] = ch
            sub = dict(sub)
            sub['arr'] = arr
            sub['outside_rgb'] = (oc, oc, oc)
            sub['sig'] = ('wproj_ch3', sub['sig'], p0)
        return sub
    # Mixed channels: combine dynamic channel(s) with static constant values on unconnected channels
    base_c = list(_get_rgb(node, compound_attr, default_rgb))
    ch_subs = [None, None, None]
    ref_sub = None
    for ci, (sn, sp) in enumerate(ch_srcs):
        if sn:
            csub = _extract_world_proj_chain(sn, depth + 1, out_plug=sp)
            if csub is not None:
                ch_subs[ci] = (csub, sp)
                if ref_sub is None:
                    ref_sub = csub
            else:
                cc, ca, _ = _evaluate_color_source(sn, depth + 1, out_plug=sp)
                sv, _ = _extract_plug_scalar(ca, cc, sn, sp, depth + 1)
                base_c[ci] = float(sv)
    if ref_sub is None:
        return None
    arr = np.ones_like(ref_sub['arr'], dtype=np.float32)
    out_rgb = [base_c[0], base_c[1], base_c[2]]
    ch_sigs = []
    for ci in range(3):
        if ch_subs[ci] is not None:
            csub, sp = ch_subs[ci]
            if csub['arr'].shape != arr.shape:
                ch_sigs.append(('const', round(base_c[ci], 4)))
                arr[..., ci] = np.float32(base_c[ci])
                continue
            sp_s = sp or ''
            if 'Alpha' in sp_s:
                arr[..., ci] = csub['arr'][..., 3]
                out_rgb[ci] = float(0.2126 * csub['outside_rgb'][0] + 0.7152 * csub['outside_rgb'][1] + 0.0722 * csub['outside_rgb'][2])
            elif sp_s.endswith(('G', 'Y')):
                arr[..., ci] = csub['arr'][..., 1]
                out_rgb[ci] = float(csub['outside_rgb'][1])
            elif sp_s.endswith(('B', 'Z')):
                arr[..., ci] = csub['arr'][..., 2]
                out_rgb[ci] = float(csub['outside_rgb'][2])
            else:
                arr[..., ci] = csub['arr'][..., 0]
                out_rgb[ci] = float(csub['outside_rgb'][0])
            ch_sigs.append((csub['sig'], sp_s))
        else:
            arr[..., ci] = np.float32(base_c[ci])
            ch_sigs.append(('const', round(base_c[ci], 4)))
    res = dict(ref_sub)
    res['arr'] = arr
    res['outside_rgb'] = (float(out_rgb[0]), float(out_rgb[1]), float(out_rgb[2]))
    res['sig'] = ('wproj_chmix', tuple(ch_sigs))
    return res


def _extract_world_proj_chain(node, depth=0, out_plug=None):
    """Walk unary color/scalar wrappers (luminance/reverse/remapHsv/remapValue/remapColor/setRange/clamp),
    blendColors/aiMixRgba/condition, and layeredTexture(Multiply: proj * uv_mask) down to a 3D Maya projection node
    OR a real-time DXR dynamic node (samplerInfo.facingRatio/flippedNormal, aiFacingRatio, aiAmbientOcclusion,
    aiCurvature, aiTriplanar, 3D aiNoise/aiCellNoise).

    Returns dict(mat16, arr, sig, clamp_outside, outside_rgb, uv_mask_tex, uv_mask_is_alpha,
                 is_facing_ratio, dyn_flags) or None.
    """
    if not node or depth > 8 or not cmds.objExists(node):
        return None
    nt = cmds.nodeType(node)

    if nt == 'samplerInfo':
        plug_s = str(out_plug or '')
        if 'flippedNormal' in plug_s:
            t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
            rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
            rgba[0, :, 0] = t
            rgba[0, :, 1] = t
            rgba[0, :, 2] = t
            return dict(
                mat16=_IDENTITY_MAT16,
                arr=rgba,
                sig=('fn_direct', 'samplerInfo'),
                clamp_outside=False,
                outside_rgb=(0.0, 0.0, 0.0),
                uv_mask_tex=-1,
                uv_mask_is_alpha=False,
                is_facing_ratio=False,
                dyn_flags=65536,
            )
        if not plug_s or 'facingRatio' in plug_s:
            t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
            rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
            rgba[0, :, 0] = t
            rgba[0, :, 1] = t
            rgba[0, :, 2] = t
            return dict(
                mat16=_IDENTITY_MAT16,
                arr=rgba,
                sig=('fr_direct', 'samplerInfo'),
                clamp_outside=False,
                outside_rgb=(0.0, 0.0, 0.0),
                uv_mask_tex=-1,
                uv_mask_is_alpha=False,
                is_facing_ratio=True,
                dyn_flags=0,
            )
        _coord_axes = {
            'pointWorldX': 0, 'pointWorldY': 1, 'pointWorldZ': 2,
            'pointObjX': 0, 'pointObjY': 1, 'pointObjZ': 2,
        }
        if plug_s in _coord_axes:
            ax = _coord_axes[plug_s]
            t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
            rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
            rgba[0, :, 0] = t
            rgba[0, :, 1] = t
            rgba[0, :, 2] = t
            mat16 = (
                1.0 if ax == 0 else 0.0, 1.0 if ax == 1 else 0.0, 1.0 if ax == 2 else 0.0, 0.0,
                0.0, 0.0, 0.0, 0.0,
                0.0, 0.0, 0.0, 0.0,
                0.0, 0.0, 0.0, 1.0,
            )
            return dict(
                mat16=mat16,
                arr=rgba,
                sig=('wcoord_direct', plug_s),
                clamp_outside=False,
                outside_rgb=(0.0, 0.0, 0.0),
                uv_mask_tex=-1,
                uv_mask_is_alpha=False,
                is_facing_ratio=False,
                dyn_flags=262144,
                raw_coord_axis=ax,
            )
        return None

    if nt == 'aiAmbientOcclusion':
        far_clip = _get_float(node, 'farClip', 100.0)
        if far_clip <= 1e-4:
            far_clip = 100.0
        spread = max(0.01, min(1.0, _get_float(node, 'spread', 1.0)))
        falloff = max(0.0, _get_float(node, 'falloff', 0.0))
        inv_n = 1.0 if _get_bool(node, 'invertNormals', False) else 0.0
        white = _get_rgb(node, 'white', (1.0, 1.0, 1.0))
        black = _get_rgb(node, 'black', (0.0, 0.0, 0.0))
        t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
        rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
        for ci in range(3):
            rgba[0, :, ci] = np.float32(black[ci]) * (1.0 - t) + np.float32(white[ci]) * t
        mat16 = (
            float(far_clip), float(spread), float(falloff), float(inv_n),
            float(white[0]), float(white[1]), float(white[2]), 0.0,
            float(black[0]), float(black[1]), float(black[2]), 0.0,
            0.0, 0.0, 0.0, 1.0,
        )
        return dict(
            mat16=mat16,
            arr=rgba,
            sig=('dxr_ao', round(far_clip, 4), round(spread, 4), round(falloff, 4), int(inv_n), white, black),
            clamp_outside=False,
            outside_rgb=white,
            uv_mask_tex=-1,
            uv_mask_is_alpha=False,
            is_facing_ratio=False,
            dyn_flags=4096,
        )

    if nt == 'aiCurvature':
        radius = max(1e-4, _get_float(node, 'radius', 0.1))
        bias = max(0.001, min(0.999, _get_float(node, 'bias', 0.5)))
        mult = max(0.0, _get_float(node, 'multiply', 1.0))
        mode = int(_get_float(node, 'output', 0.0))  # 0=convex, 1=concave, 2=both
        thresh = max(0.0, _get_float(node, 'threshold', 0.0))
        t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
        rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
        rgba[0, :, 0] = t
        rgba[0, :, 1] = t
        rgba[0, :, 2] = t
        mat16 = (
            float(radius), float(bias), float(mult), float(mode),
            float(thresh), 0.0, 0.0, 0.0,
            0.0, 0.0, 0.0, 0.0,
            0.0, 0.0, 0.0, 1.0,
        )
        return dict(
            mat16=mat16,
            arr=rgba,
            sig=('dxr_curv', round(radius, 5), round(bias, 4), round(mult, 4), mode, round(thresh, 4)),
            clamp_outside=False,
            outside_rgb=(0.0, 0.0, 0.0),
            uv_mask_tex=-1,
            uv_mask_is_alpha=False,
            is_facing_ratio=False,
            dyn_flags=8192,
        )

    if nt == 'aiTriplanar':
        in_c, in_a, in_s = _eval_color_input(node, 'input', (0.5, 0.5, 0.5), depth + 1)
        if in_a is None:
            in_a = np.ones((4, 4, 4), dtype=np.float32)
            in_a[..., 0] = in_c[0]
            in_a[..., 1] = in_c[1]
            in_a[..., 2] = in_c[2]
        sc = _get_rgb(node, 'scale', (1.0, 1.0, 1.0))
        off = _get_rgb(node, 'offset', (0.0, 0.0, 0.0))
        rot = _get_rgb(node, 'rotate', (0.0, 0.0, 0.0))
        blend = max(0.0, min(1.0, _get_float(node, 'blend', 0.0)))
        mat16 = (
            float(sc[0]), float(sc[1]), float(sc[2]), float(blend),
            float(off[0]), float(off[1]), float(off[2]), 0.0,
            math.radians(rot[0]), math.radians(rot[1]), math.radians(rot[2]), 0.0,
            0.0, 0.0, 0.0, 1.0,
        )
        return dict(
            mat16=mat16,
            arr=in_a,
            sig=('dxr_triplanar', in_s, tuple(round(x, 4) for x in sc), tuple(round(x, 4) for x in off),
                 tuple(round(x, 2) for x in rot), round(blend, 4)),
            clamp_outside=False,
            outside_rgb=(0.0, 0.0, 0.0),
            uv_mask_tex=-1,
            uv_mask_is_alpha=False,
            is_facing_ratio=False,
            dyn_flags=16384,
        )

    if nt in ('aiNoise', 'aiCellNoise'):
        is_cell = (nt == 'aiCellNoise')
        sc = _get_rgb(node, 'scale', (1.0, 1.0, 1.0))
        off = _get_rgb(node, 'offset', (0.0, 0.0, 0.0))
        octs = max(1.0, min(8.0, float(_get_float(node, 'octaves', 1.0))))
        lac = max(1.0, _get_float(node, 'lacunarity', 1.92))
        dist = _get_float(node, 'distortion', 0.0) if not is_cell else _get_float(node, 'randomness', 1.0)
        amp = _get_float(node, 'amplitude', 1.0)
        t_val = _get_float(node, 'time', 0.0)
        mode_n = int(round(_get_float(node, 'pattern', _get_float(node, 'mode', 0.0)))) if is_cell else int(_get_float(node, 'mode', 0.0))
        dens = _get_float(node, 'density', 0.5) if is_cell else 1.0
        cspace = _get_float(node, 'coordSpace', 0.0) if _attr_exists(node, 'coordSpace') else _get_float(node, 'coord_space', 1.0 if is_cell else 0.0)
        c1 = _get_rgb(node, 'color1', (0.0, 0.0, 0.0)) if not is_cell else (0.0, 0.0, 0.0)
        c2 = _get_rgb(node, 'color2', (1.0, 1.0, 1.0)) if not is_cell else _get_rgb(node, 'palette', (1.0, 1.0, 1.0))
        t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
        rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
        for ci in range(3):
            rgba[0, :, ci] = np.float32(c1[ci]) * (1.0 - t) + np.float32(c2[ci]) * t
        mat16 = (
            float(sc[0]), float(sc[1]), float(sc[2]), float(octs),
            float(off[0]), float(off[1]), float(off[2]), float(lac),
            float(dist), 1.0 if is_cell else 0.0, float(amp), float(mode_n),
            float(t_val), float(cspace), float(dens), 1.0,
        )
        return dict(
            mat16=mat16,
            arr=rgba,
            sig=('dxr_noise3d', mat16, nt, tuple(round(x, 4) for x in sc), tuple(round(x, 4) for x in off),
                 round(octs, 2), round(lac, 3), round(dist, 3), round(amp, 3), mode_n, round(dens, 4), c1, c2),
            clamp_outside=False,
            outside_rgb=c1,
            uv_mask_tex=-1,
            uv_mask_is_alpha=False,
            is_facing_ratio=False,
            dyn_flags=32768,
        )

    if nt == 'fractal' or (nt == 'noise' and rtx_enabled()):
        # Real-time per-pixel infinite-resolution GPU MayaFractal (dyn_flags = 524288)
        amp = max(0.0, _get_float(node, 'amplitude', 1.0))
        ratio = max(0.0, min(1.0, _get_float(node, 'ratio', 0.707)))
        threshold = _get_float(node, 'threshold', 0.0)
        freq_ratio = max(1.01, _get_float(node, 'frequencyRatio', 2.0))
        lmin = _get_float(node, 'levelMin', 2.0)
        lmax = _get_float(node, 'levelMax', 9.0)
        inflection = _get_bool(node, 'inflection', False)
        invert = _get_bool(node, 'invert', False)
        animated = nt == 'noise' or _get_bool(node, 'animated', False)
        if nt == 'noise':
            lmin, lmax = 1., max(1., _get_float(node, 'depthMax', 3.))
        time_val = _get_float(node, 'time', 0.0) if animated else 0.0
        cgain = _get_rgb(node, 'colorGain', (1.0, 1.0, 1.0))
        coff = _get_rgb(node, 'colorOffset', (0.0, 0.0, 0.0))
        dcol = _get_rgb(node, 'defaultColor', (0.5, 0.5, 0.5))
        p2d_node, _ = _source_node(node, 'uvCoord')
        ru, rv, ou, ov, rot, rot_f, wu, wv = _get_place2d_params(node)
        mirror_u = _get_bool(p2d_node, 'mirrorU', False) if (p2d_node and cmds.objExists(p2d_node)) else False
        mirror_v = _get_bool(p2d_node, 'mirrorV', False) if (p2d_node and cmds.objExists(p2d_node)) else False
        stagger = _get_bool(p2d_node, 'stagger', False) if (p2d_node and cmds.objExists(p2d_node)) else False
        rot_rad = math.radians(float(rot) + float(rot_f))
        cos_r = math.cos(rot_rad)
        sin_r = math.sin(rot_rad)
        fbits = (
            (1 if inflection else 0)
            | (2 if animated else 0)
            | (4 if wu else 0)
            | (8 if wv else 0)
            | (16 if mirror_u else 0)
            | (32 if mirror_v else 0)
            | (64 if stagger else 0)
        )
        # Deterministic per-node seed offset so distinct fractal nodes don't correlate
        seed_h = 2166136261
        for ch in node:
            seed_h = ((seed_h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
        seed_off = float((seed_h % 10000) * 0.037)
        t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
        if invert:
            t = 1.0 - t
        rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
        if out_plug and 'Alpha' in out_plug:
            again = _get_float(node, 'alphaGain', 1.0)
            aoff = _get_float(node, 'alphaOffset', 0.0)
            av = np.clip(t * again + aoff, 0.0, 1.0).astype(np.float32)
            rgba[0, :, 0] = av
            rgba[0, :, 1] = av
            rgba[0, :, 2] = av
            rgba[0, :, 3] = av
        else:
            rgba[0, :, 0] = np.clip(t * cgain[0] + coff[0], 0.0, 1.0)
            rgba[0, :, 1] = np.clip(t * cgain[1] + coff[1], 0.0, 1.0)
            rgba[0, :, 2] = np.clip(t * cgain[2] + coff[2], 0.0, 1.0)
        mat16 = (
            float(ru), float(rv), float(ou), float(ov),
            float(cos_r), float(sin_r), float(amp), float(ratio),
            float(threshold), float(freq_ratio), float(lmin), float(lmax),
            float(time_val), float(fbits | (128 if nt == 'noise' else 0)), float(seed_off),
            _get_float(node, 'frequency', 8.) if nt == 'noise' else 1.0,
        )
        return dict(
            mat16=mat16,
            arr=rgba,
            sig=('dxr_fractal2d', node, round(ru, 4), round(rv, 4), round(ou, 4), round(ov, 4),
                 round(rot_rad, 4), round(amp, 4), round(ratio, 4), round(threshold, 4),
                 round(freq_ratio, 4), round(lmin, 3), round(lmax, 3), round(time_val, 4),
                 fbits, invert, tuple(round(x, 4) for x in cgain), tuple(round(x, 4) for x in coff),
                 out_plug or ''),
            clamp_outside=(not wu) or (not wv),
            outside_rgb=dcol,
            uv_mask_tex=-1,
            uv_mask_is_alpha=False,
            is_facing_ratio=False,
            dyn_flags=524288,
        )

    if nt == 'aiFacingRatio':
        bias = max(0.001, min(0.999, _get_float(node, 'bias', 0.5)))
        gain = max(0.001, min(0.999, _get_float(node, 'gain', 0.5)))
        inv = _get_bool(node, 'invert', False)
        linear = _get_bool(node, 'linear', False)
        t = np.linspace(0.0, 1.0, RAMP_WIDTH, dtype=np.float32)
        v = (1.0 - (2.0 / math.pi) * np.arccos(np.clip(t, 0.0, 1.0))) if linear else t
        if inv:
            v = 1.0 - v
        if abs(bias - 0.5) > 1e-4:
            v = np.power(np.clip(v, 1e-6, 1.0), math.log(bias) / math.log(0.5))
        if abs(gain - 0.5) > 1e-4:
            p = math.log(1.0 - gain) / math.log(0.5)
            v = np.where(v < 0.5, 0.5 * np.power(np.clip(2.0 * v, 1e-6, 1.0), p),
                         1.0 - 0.5 * np.power(np.clip(2.0 * (1.0 - v), 1e-6, 1.0), p))
        v = np.clip(v, 0.0, 1.0).astype(np.float32)
        rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
        rgba[0, :, 0] = v
        rgba[0, :, 1] = v
        rgba[0, :, 2] = v
        return dict(
            mat16=_IDENTITY_MAT16,
            arr=rgba,
            sig=('fr_aifr', round(bias, 4), round(gain, 4), inv, linear),
            clamp_outside=False,
            outside_rgb=(0.0, 0.0, 0.0),
            uv_mask_tex=-1,
            uv_mask_is_alpha=False,
            is_facing_ratio=True,
        )

    if nt == 'aiDot' or (nt == 'vectorProduct' and int(_get_float(node, 'operation', 1.0)) == 1):
        # Real-time world-space normal directional mask: aiDot(aiStateVector.N, dir) / vectorProduct(N, dir)
        s1_n, s1_p = _source_node(node, 'input1')
        s2_n, s2_p = _source_node(node, 'input2')
        def _is_normal_state(sn, sp):
            if not sn or not cmds.objExists(sn):
                return False
            snt = cmds.nodeType(sn)
            if snt == 'aiStateVector':
                if sp in ('N', 'Nf', 'Ng', 'normal'):
                    return True
                if sp in (None, '', 'outValue', 'outValueX', 'outValueY', 'outValueZ'):
                    try:
                        vstr = str(cmds.getAttr(f'{sn}.variable', asString=True) or '').strip()
                        return vstr in ('N', 'Nf', 'Ng', 'Ns')
                    except Exception:
                        return True
            if snt == 'samplerInfo' and sp and 'normal' in sp.lower():
                return True
            return False
        other_attr = None
        if _is_normal_state(s1_n, s1_p):
            other_attr = 'input2'
        elif _is_normal_state(s2_n, s2_p):
            other_attr = 'input1'
        if other_attr is not None:
            dv = _get_rgb(node, other_attr, (0.0, 1.0, 0.0))
            if nt == 'vectorProduct' and _get_bool(node, 'normalizeOutput', False):
                dl = math.sqrt(dv[0] * dv[0] + dv[1] * dv[1] + dv[2] * dv[2])
                if dl > 1e-6:
                    dv = (dv[0] / dl, dv[1] / dl, dv[2] / dl)
            t = np.linspace(-1.0, 1.0, RAMP_WIDTH, dtype=np.float32)
            rgba = np.ones((1, RAMP_WIDTH, 4), dtype=np.float32)
            rgba[0, :, 0] = t
            rgba[0, :, 1] = t
            rgba[0, :, 2] = t
            mat16 = (
                float(dv[0]), float(dv[1]), float(dv[2]), 0.0,
                0.0, 0.0, 0.0, 0.0,
                0.0, 0.0, 0.0, 0.0,
                0.0, 0.0, 0.0, 1.0,
            )
            return dict(
                mat16=mat16,
                arr=rgba,
                sig=('dxr_ndot', round(dv[0], 4), round(dv[1], 4), round(dv[2], 4)),
                clamp_outside=False,
                outside_rgb=(0.0, 0.0, 0.0),
                uv_mask_tex=-1,
                uv_mask_is_alpha=False,
                is_facing_ratio=False,
                dyn_flags=131072,
            )

    if nt in ('ramp', 'aiRampRgb', 'aiRampFloat') and _is_facing_ratio_ramp(node):
        rgba, fsig = _eval_facing_ramp_1d_rgba(node)
        if rgba is not None:
            return dict(
                mat16=_IDENTITY_MAT16,
                arr=rgba,
                sig=fsig,
                clamp_outside=False,
                outside_rgb=(0.0, 0.0, 0.0),
                uv_mask_tex=-1,
                uv_mask_is_alpha=False,
                is_facing_ratio=True,
            )

    if nt == 'projection':
        proj = _extract_projection_2d(node)
        if proj is None:
            return None
        _, mat16, arr_2d, psig = proj
        clamp_outside = False
        outside_rgb = (0.0, 0.0, 0.0)
        if not _get_bool(node, 'wrap', True):
            clamp_outside = True
            outside_rgb = _get_rgb(node, 'defaultColor', (0.0, 0.0, 0.0))
        else:
            img_src, _ = _source_node(node, 'image')
            if img_src and cmds.objExists(img_src) and cmds.nodeType(img_src) == 'file':
                p2d = _get_place2d_params(img_src)
                if (not p2d[6]) or (not p2d[7]):
                    clamp_outside = True
                    outside_rgb = _get_rgb(img_src, 'defaultColor', (0.0, 0.0, 0.0))
        return dict(
            mat16=mat16,
            arr=arr_2d,
            sig=('wproj', psig, clamp_outside, tuple(round(x, 4) for x in outside_rgb)),
            clamp_outside=clamp_outside,
            outside_rgb=outside_rgb,
            uv_mask_tex=-1,
            uv_mask_is_alpha=False,
        )

    if nt == 'luminance':
        sub = _extract_world_proj_rgb_input(node, 'value', ('R', 'G', 'B'), (0.0, 0.0, 0.0), depth)
        if sub is None:
            return None
        arr = sub['arr']
        lum = np.clip(0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2], 0.0, 1.0).astype(np.float32)
        out = np.empty_like(arr)
        out[..., 0] = lum
        out[..., 1] = lum
        out[..., 2] = lum
        out[..., 3] = lum
        or_, og_, ob_ = sub['outside_rgb']
        olum = max(0.0, min(1.0, 0.2126 * or_ + 0.7152 * og_ + 0.0722 * ob_))
        sub = dict(sub)
        sub['arr'] = out
        sub['outside_rgb'] = (olum, olum, olum)
        sub['sig'] = ('wproj_lum', sub['sig'])
        return sub

    if nt == 'reverse':
        sub = _extract_world_proj_rgb_input(node, 'input', ('X', 'Y', 'Z'), (0.0, 0.0, 0.0), depth)
        if sub is None:
            return None
        arr = sub['arr'].copy()
        arr[..., :3] = np.clip(1.0 - arr[..., :3], 0.0, 1.0).astype(np.float32)
        or_, og_, ob_ = sub['outside_rgb']
        sub = dict(sub)
        sub['arr'] = arr
        sub['outside_rgb'] = (max(0.0, min(1.0, 1.0 - or_)), max(0.0, min(1.0, 1.0 - og_)), max(0.0, min(1.0, 1.0 - ob_)))
        sub['sig'] = ('wproj_rev', sub['sig'])
        return sub

    if nt == 'remapHsv':
        sub = _extract_world_proj_rgb_input(node, 'color', ('R', 'G', 'B'), (0.5, 0.5, 0.5), depth)
        if sub is None:
            return None
        arr = sub['arr'].copy()
        arr[..., :3] = _apply_remap_hsv_rgb(node, arr[..., :3])
        out_c = _apply_remap_hsv_rgb(node, np.array([[list(sub['outside_rgb'])]], dtype=np.float32))[0, 0]
        sub = dict(sub)
        sub['arr'] = arr
        sub['outside_rgb'] = (float(out_c[0]), float(out_c[1]), float(out_c[2]))
        sub['sig'] = ('wproj_rhsv', sub['sig'], _remap_hsv_sig(node))
        return sub

    if nt == 'remapColor':
        sub = _extract_world_proj_rgb_input(node, 'color', ('R', 'G', 'B'), (0.0, 0.0, 0.0), depth)
        if sub is None:
            return None
        imin = _get_float(node, 'inputMin', 0.0)
        imax = _get_float(node, 'inputMax', 1.0)
        omin = _get_float(node, 'outputMin', 0.0)
        omax = _get_float(node, 'outputMax', 1.0)
        span = max(imax - imin, 1e-6)
        r_lut, r_id = _scalar_curve_lut(node, 'red')
        g_lut, g_id = _scalar_curve_lut(node, 'green')
        b_lut, b_id = _scalar_curve_lut(node, 'blue')
        def _rc_w(rgb_arr):
            t = np.clip((rgb_arr - np.float32(imin)) / np.float32(span), 0.0, 1.0)
            oc = np.empty_like(t, dtype=np.float32)
            for ci, (lut, is_id) in enumerate(((r_lut, r_id), (g_lut, g_id), (b_lut, b_id))):
                ch_t = t[..., ci]
                cv = lut[np.clip(ch_t * 511.0, 0.0, 511.0).astype(np.int32)] if (not is_id and lut is not None) else ch_t
                oc[..., ci] = np.float32(omin) + cv * np.float32(omax - omin)
            return oc
        arr = sub['arr'].copy()
        arr[..., :3] = _rc_w(arr[..., :3])
        out_c = _rc_w(np.array([[list(sub['outside_rgb'])]], dtype=np.float32))[0, 0]
        sub = dict(sub)
        sub['arr'] = arr
        sub['outside_rgb'] = (float(out_c[0]), float(out_c[1]), float(out_c[2]))
        r_sig = tuple(np.round(r_lut[::16], 3).tolist()) if (not r_id and r_lut is not None) else 'id'
        g_sig = tuple(np.round(g_lut[::16], 3).tolist()) if (not g_id and g_lut is not None) else 'id'
        b_sig = tuple(np.round(b_lut[::16], 3).tolist()) if (not b_id and b_lut is not None) else 'id'
        sub['sig'] = ('wproj_rcol', sub['sig'], round(imin, 4), round(imax, 4), round(omin, 4), round(omax, 4), r_sig, g_sig, b_sig)
        return sub

    if nt in ('remapValue', 'aiRange', 'setRange', 'clamp'):
        if nt == 'remapValue':
            src_n, src_p = _source_node(node, 'inputValue')
            sub = _extract_world_proj_chain(src_n, depth + 1, out_plug=src_p)
        elif nt == 'setRange':
            sub = _extract_world_proj_rgb_input(node, 'value', ('X', 'Y', 'Z'), (0.0, 0.0, 0.0), depth)
        else:
            sub = _extract_world_proj_rgb_input(node, 'input', ('R', 'G', 'B'), (0.0, 0.0, 0.0), depth)
        if sub is None:
            return None
        arr = sub['arr'].copy()
        out_rgb = np.array(list(sub['outside_rgb']), dtype=np.float32)
        raw_ax = sub.get('raw_coord_axis', None)
        new_mat16 = sub['mat16']
        if nt == 'remapValue':
            imin, imax = _get_float(node, 'inputMin', 0.0), _get_float(node, 'inputMax', 1.0)
            omin, omax = _get_float(node, 'outputMin', 0.0), _get_float(node, 'outputMax', 1.0)
            v_lut, v_id = _scalar_curve_lut(node, 'value')
            if raw_ax is not None:
                # Fold world-coordinate [imin, imax] range directly into mat16 row 0; LUT spans normalized t in [0, 1]
                denom = (imax - imin) if abs(imax - imin) > 1e-6 else 1.0
                inv_d = 1.0 / denom
                new_mat16 = (
                    inv_d if raw_ax == 0 else 0.0,
                    inv_d if raw_ax == 1 else 0.0,
                    inv_d if raw_ax == 2 else 0.0,
                    -imin * inv_d,
                    0.0, 0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0, 1.0,
                )
                t = np.clip(arr[..., 0], 0.0, 1.0).astype(np.float32)
                raw_ax = None
            else:
                lum = (0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2]).astype(np.float32)
                t = np.clip((lum - imin) / max(imax - imin, 1e-6), 0.0, 1.0)
            cv = v_lut[np.clip(t * 511.0, 0.0, 511.0).astype(np.int32)] if (not v_id and v_lut is not None) else t
            ov = (omin + cv * (omax - omin)).astype(np.float32)
            arr[..., 0] = arr[..., 1] = arr[..., 2] = ov
            ol = float(0.2126 * out_rgb[0] + 0.7152 * out_rgb[1] + 0.0722 * out_rgb[2])
            ot = max(0.0, min(1.0, (ol - imin) / max(imax - imin, 1e-6)))
            ocv = float(v_lut[int(round(ot * 511.0))]) if (not v_id and v_lut is not None) else ot
            oov = float(omin + ocv * (omax - omin))
            out_rgb = np.array([oov, oov, oov], dtype=np.float32)
            v_sig = tuple(np.round(v_lut[::16], 3).tolist()) if (not v_id and v_lut is not None) else 'id'
            wsig = ('wproj_rval', sub['sig'], round(imin, 4), round(imax, 4), round(omin, 4), round(omax, 4), v_sig)
        elif nt == 'aiRange':
            imin, imax = _get_float(node, 'inputMin', 0.0), _get_float(node, 'inputMax', 1.0)
            omin, omax = _get_float(node, 'outputMin', 0.0), _get_float(node, 'outputMax', 1.0)
            if raw_ax is not None:
                denom = (imax - imin) if abs(imax - imin) > 1e-6 else 1.0
                inv_d = 1.0 / denom
                new_mat16 = (
                    inv_d if raw_ax == 0 else 0.0,
                    inv_d if raw_ax == 1 else 0.0,
                    inv_d if raw_ax == 2 else 0.0,
                    -imin * inv_d,
                    0.0, 0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0, 1.0,
                )
                arr[..., :3] = (omin + np.clip(arr[..., :3], 0.0, 1.0) * (omax - omin)).astype(np.float32)
                raw_ax = None
            else:
                span = max(imax - imin, 1e-6)
                arr[..., :3] = (omin + np.clip((arr[..., :3] - imin) / span, 0.0, 1.0) * (omax - omin)).astype(np.float32)
                out_rgb = (omin + np.clip((out_rgb - imin) / span, 0.0, 1.0) * (omax - omin)).astype(np.float32)
            wsig = ('wproj_airng', sub['sig'], round(imin, 4), round(imax, 4), round(omin, 4), round(omax, 4))
        elif nt == 'setRange':
            omin = np.array(_get_rgb(node, 'min', (0.0, 0.0, 0.0)), dtype=np.float32)
            omax = np.array(_get_rgb(node, 'max', (1.0, 1.0, 1.0)), dtype=np.float32)
            old_min = np.array(_get_rgb(node, 'oldMin', (0.0, 0.0, 0.0)), dtype=np.float32)
            old_max = np.array(_get_rgb(node, 'oldMax', (1.0, 1.0, 1.0)), dtype=np.float32)
            if raw_ax is not None:
                imin_s = float(old_min[0])
                imax_s = float(old_max[0])
                denom_s = (imax_s - imin_s) if abs(imax_s - imin_s) > 1e-6 else 1.0
                inv_d = 1.0 / denom_s
                new_mat16 = (
                    inv_d if raw_ax == 0 else 0.0,
                    inv_d if raw_ax == 1 else 0.0,
                    inv_d if raw_ax == 2 else 0.0,
                    -imin_s * inv_d,
                    0.0, 0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0, 1.0,
                )
                arr[..., :3] = (omin + np.clip(arr[..., :3], 0.0, 1.0) * (omax - omin)).astype(np.float32)
                raw_ax = None
            else:
                denom = np.where(np.abs(old_max - old_min) > 1e-6, old_max - old_min, np.float32(1.0))
                arr[..., :3] = (omin + np.clip((arr[..., :3] - old_min) / denom, 0.0, 1.0) * (omax - omin)).astype(np.float32)
                out_rgb = (omin + np.clip((out_rgb - old_min) / denom, 0.0, 1.0) * (omax - omin)).astype(np.float32)
            wsig = ('wproj_srng', sub['sig'], tuple(round(float(x), 4) for x in omin), tuple(round(float(x), 4) for x in omax))
        else:
            cmin = np.array(_get_rgb(node, 'min', (0.0, 0.0, 0.0)), dtype=np.float32)
            cmax = np.array(_get_rgb(node, 'max', (1.0, 1.0, 1.0)), dtype=np.float32)
            arr[..., :3] = np.clip(arr[..., :3], cmin, cmax).astype(np.float32)
            out_rgb = np.clip(out_rgb, cmin, cmax).astype(np.float32)
            wsig = ('wproj_clmp', sub['sig'], tuple(round(float(x), 4) for x in cmin), tuple(round(float(x), 4) for x in cmax))
        sub = dict(sub)
        sub['mat16'] = new_mat16
        sub['arr'] = arr
        sub['outside_rgb'] = (float(out_rgb[0]), float(out_rgb[1]), float(out_rgb[2]))
        sub['sig'] = wsig
        sub['raw_coord_axis'] = raw_ax
        return sub

    if nt == 'gammaCorrect':
        sub = _extract_world_proj_rgb_input(node, 'value', ('R', 'G', 'B'), (0.0, 0.0, 0.0), depth)
        if sub is None:
            return None
        gv = np.array(_get_rgb(node, 'gamma', (1.0, 1.0, 1.0)), dtype=np.float32)
        inv_g = 1.0 / np.maximum(gv, np.float32(1e-4))
        arr = sub['arr'].copy()
        arr[..., :3] = np.power(np.clip(arr[..., :3], 0.0, 1.0), inv_g).astype(np.float32)
        out_c = np.power(np.clip(np.array(list(sub['outside_rgb']), dtype=np.float32), 0.0, 1.0), inv_g)
        sub = dict(sub)
        sub['arr'] = arr
        sub['outside_rgb'] = (float(out_c[0]), float(out_c[1]), float(out_c[2]))
        sub['sig'] = ('wproj_gamma', sub['sig'], tuple(round(float(x), 4) for x in gv))
        return sub

    if nt == 'multiplyDivide':
        sub1 = _extract_world_proj_rgb_input(node, 'input1', ('X', 'Y', 'Z'), (1.0, 1.0, 1.0), depth)
        sub2 = _extract_world_proj_rgb_input(node, 'input2', ('X', 'Y', 'Z'), (1.0, 1.0, 1.0), depth)
        if (sub1 is not None) != (sub2 is not None):
            op = int(_get_float(node, 'operation', 1.0))
            if sub1 is not None:
                c2, a2, s2 = _eval_color_input(node, 'input2', (1.0, 1.0, 1.0), depth + 1)
                if a2 is None:
                    v2 = np.asarray(c2, dtype=np.float32)
                    arr = sub1['arr'].copy()
                    oc = np.array(list(sub1['outside_rgb']), dtype=np.float32)
                    if op == 1:
                        arr[..., :3] = arr[..., :3] * v2
                        oc = oc * v2
                    elif op == 2:
                        den = np.where(np.abs(v2) > 1e-6, v2, np.float32(1.0))
                        arr[..., :3] = arr[..., :3] / den
                        oc = oc / den
                    elif op == 3:
                        arr[..., :3] = np.power(np.maximum(arr[..., :3], 0.0), v2)
                        oc = np.power(np.maximum(oc, 0.0), v2)
                    sub = dict(sub1)
                    sub['arr'] = np.clip(arr, 0.0, 4.0).astype(np.float32)
                    sub['outside_rgb'] = (float(oc[0]), float(oc[1]), float(oc[2]))
                    sub['sig'] = ('wproj_md1', op, sub1['sig'], s2)
                    return sub
            else:
                c1, a1, s1 = _eval_color_input(node, 'input1', (1.0, 1.0, 1.0), depth + 1)
                if a1 is None:
                    v1 = np.asarray(c1, dtype=np.float32)
                    arr = sub2['arr'].copy()
                    oc = np.array(list(sub2['outside_rgb']), dtype=np.float32)
                    if op == 1:
                        arr[..., :3] = v1 * arr[..., :3]
                        oc = v1 * oc
                    elif op == 2:
                        den = np.where(np.abs(arr[..., :3]) > 1e-6, arr[..., :3], np.float32(1.0))
                        arr[..., :3] = v1 / den
                        oc = v1 / np.where(np.abs(oc) > 1e-6, oc, np.float32(1.0))
                    elif op == 3:
                        arr[..., :3] = np.power(np.maximum(v1, 0.0), arr[..., :3])
                        oc = np.power(np.maximum(v1, 0.0), oc)
                    sub = dict(sub2)
                    sub['arr'] = np.clip(arr, 0.0, 4.0).astype(np.float32)
                    sub['outside_rgb'] = (float(oc[0]), float(oc[1]), float(oc[2]))
                    sub['sig'] = ('wproj_md2', op, s1, sub2['sig'])
                    return sub

    if nt in ('blendColors', 'aiMixRgba', 'condition'):
        # Bake 1D dynamic selector (flippedNormal, facingRatio, aiAO, aiCurvature, aiNoise) with constant colors into 1D LUT!
        if nt == 'blendColors':
            sel_n, sel_p = _source_node(node, 'blender')
        elif nt == 'aiMixRgba':
            sel_n, sel_p = _source_node(node, 'mix')
        else:
            sel_n, sel_p = _source_node(node, 'firstTerm')
        if sel_n:
            sub = _extract_world_proj_chain(sel_n, depth + 1, out_plug=sel_p)
            if sub is not None and sub['arr'].shape[0] == 1:
                arr = sub['arr'].copy()
                w = np.clip(0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2], 0.0, 1.0)
                if nt == 'blendColors':
                    c1, a1, s1 = _eval_color_input(node, 'color1', (1.0, 0.0, 0.0), depth + 1)
                    c2, a2, s2 = _eval_color_input(node, 'color2', (0.0, 0.0, 1.0), depth + 1)
                    if a1 is None and a2 is None:
                        c1a, c2a = np.asarray(c1, dtype=np.float32), np.asarray(c2, dtype=np.float32)
                        arr[..., :3] = c1a * w[..., None] + c2a * (1.0 - w[..., None])
                        sub = dict(sub)
                        sub['arr'] = arr
                        sub['sig'] = ('wproj_blend', sub['sig'], s1, s2)
                        return sub
                elif nt == 'aiMixRgba':
                    c1, a1, s1 = _eval_color_input(node, 'input1', (0.0, 0.0, 0.0), depth + 1)
                    c2, a2, s2 = _eval_color_input(node, 'input2', (1.0, 1.0, 1.0), depth + 1)
                    if a1 is None and a2 is None:
                        c1a, c2a = np.asarray(c1, dtype=np.float32), np.asarray(c2, dtype=np.float32)
                        arr[..., :3] = c1a * (1.0 - w[..., None]) + c2a * w[..., None]
                        sub = dict(sub)
                        sub['arr'] = arr
                        sub['sig'] = ('wproj_aimix', sub['sig'], s1, s2)
                        return sub
                else:
                    op = int(_get_float(node, 'operation', 0.0))
                    f2 = _get_float(node, 'secondTerm', 0.0)
                    ct, at, st = _eval_color_input(node, 'colorIfTrue', (0.0, 0.0, 0.0), depth + 1)
                    cf, af, sf = _eval_color_input(node, 'colorIfFalse', (1.0, 1.0, 1.0), depth + 1)
                    if at is None and af is None:
                        if op == 0: m = np.abs(w - f2) < 0.05
                        elif op == 1: m = np.abs(w - f2) >= 0.05
                        elif op == 2: m = w > f2
                        elif op == 3: m = w >= f2
                        elif op == 4: m = w < f2
                        else: m = w <= f2
                        cta, cfa = np.asarray(ct, dtype=np.float32), np.asarray(cf, dtype=np.float32)
                        arr[..., :3] = np.where(m[..., None], cta, cfa)
                        sub = dict(sub)
                        sub['arr'] = arr
                        sub['sig'] = ('wproj_cond', sub['sig'], op, round(f2, 4), st, sf)
                        return sub

    if nt == 'layeredTexture':
        # Handle common pattern: layeredTexture(Over projection, Multiply uv_mask [e.g. fractal])
        indices = sorted((cmds.getAttr(f'{node}.inputs', multiIndices=True) or []), reverse=True)
        vis_layers = []
        for idx in indices:
            if not _get_bool(node, f'inputs[{idx}].isVisible', True):
                continue
            bm = int(_get_float(node, f'inputs[{idx}].blendMode', 1.0))
            c_src, c_plug = _source_node(node, f'inputs[{idx}].color')
            a_src, a_plug = _source_node(node, f'inputs[{idx}].alpha')
            vis_layers.append((idx, bm, c_src, c_plug, a_src, a_plug))
        if len(vis_layers) == 2:
            # Bottom layer [0] = Over/None projection, Top layer [1] = Multiply UV mask (e.g. fractal8)
            _, bm0, c0, p0, _, _ = vis_layers[0]
            _, bm1, c1, p1, _, _ = vis_layers[1]
            if bm1 == 6 and c0 and c1:
                sub = _extract_world_proj_chain(c0, depth + 1, out_plug=p0)
                if sub is not None and _extract_world_proj_chain(c1, depth + 1, out_plug=p1) is None:
                    mc, marr, msig = _evaluate_color_source(c1, depth + 1, out_plug=p1)
                    if marr is not None:
                        m_tex = _upload_texture_array(marr, ('tex2d', msig))
                        sub = dict(sub)
                        sub['uv_mask_tex'] = m_tex
                        sub['uv_mask_is_alpha'] = bool(p1 and 'Alpha' in p1)
                        sub['sig'] = ('wproj_ltmul', sub['sig'], msig)
                        return sub
    return None


def _make_world_proj_layer_tuple(
    mat16, color3, alpha, color_tex_id, proj_tex_id, uv_mask_tex_id,
    blend_mode=1, proj_is_alpha=False, clamp_outside=False, invert_proj=False,
    target_channel=0, uv_mask_is_alpha=False, outside_val=0.0, is_facing_ratio=False,
    dyn_flags=0,
):
    flags = (
        (int(blend_mode) & 0xF)
        | (16 if proj_is_alpha else 0)
        | (32 if clamp_outside else 0)
        | (64 if invert_proj else 0)
        | ((int(target_channel) & 0x3) << 8)
        | (1024 if uv_mask_is_alpha else 0)
        | (2048 if is_facing_ratio else 0)
        | int(dyn_flags)
    )
    return (
        tuple(float(x) for x in mat16),
        (float(color3[0]), float(color3[1]), float(color3[2])),
        float(alpha),
        int(color_tex_id),
        int(proj_tex_id),
        int(uv_mask_tex_id),
        int(flags),
        float(outside_val),
    )


_IDENTITY_MAT16 = (
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
)


# High byte of projection flags is shared with liveGraphOp in rtx_pathtracer.hlsl.
_LIVE_OPS = {'aiClamp': 11, 'aiRampRgb': 13, 'aiRampFloat': 13,
             'aiColorCorrect': 1, 'reverse': 2, 'aiRange': 3, 'remapHsv': 4,
             'remapColor': 5, 'remapValue': 6, 'clamp': 11, 'multiplyDivide': 12}
_LIVE_PROCS = ('noise', 'fractal', 'aiNoise', 'aiCellNoise')


def _live_lut(node, op):
    t = np.linspace(0, 1, 512, dtype=np.float32)
    rgba = np.ones((1, 512, 4), dtype=np.float32)
    if op == 13:
        entries = []
        rgb = cmds.nodeType(node) == 'aiRampRgb'
        for i in cmds.getAttr(node + '.ramp', multiIndices=True) or []:
            a = f'ramp[{i}].ramp_'
            value = _get_rgb(node, a+'Color', (0.,)*3) if rgb else (_get_float(node, a+'FloatValue', 0.),)*3
            entries.append((_get_float(node, a+'Position', 0.), value, int(_get_float(node, a+'Interp', 1))))
        rgba[0, :, :3] = _eval_1d_ramp_entries(entries, 512)
    elif op == 7:
        entries = [(_get_float(node, f'color[{i}].color_Position', 0.0),
                    _get_rgb(node, f'color[{i}].color_Color', (0., 0., 0.)),
                    int(_get_float(node, f'color[{i}].color_Interp', 1)))
                   for i in cmds.getAttr(node + '.color', multiIndices=True) or []]
        rgba[0, :, :3] = _eval_1d_ramp_entries(entries, 512) if entries else t[:, None]
    else:
        attrs = {4: ('hue', 'saturation', 'value'), 5: ('red', 'green', 'blue'), 6: ('value',)}
        for i, name in enumerate(attrs[op]):
            curve, identity = _scalar_curve_lut(node, name)
            rgba[0, :, i] = t if identity else curve
        if op == 6:
            rgba[0, :, 1:3] = rgba[0, :, :1]
    return _live_texture(('curve', node, op), rgba)


def _live_texture(key, arr):
    # Reserve a distinct mutable slot per semantic output. Never overwrite
    # immutable file/UDIM cache entries or allocate a new id on each drag tick.
    key = ('live', key)
    cached = _tex_cache.get(key)
    digest = hash(arr.tobytes())
    if cached and _live_hashes.get(key) == digest:
        return cached[0]
    slot = _upload_texture_array(arr, key, replace=True)
    if slot >= 0:
        _live_hashes[key] = digest
    return slot


_live_hashes = {}


_ARNOLD_BINARY = {'aiAdd': 15, 'aiSubtract': 16, 'aiMultiply': 17, 'aiLayerRgba': 18}
_graph_records = None


def _operand(node, attr, uv1_nodes, depth, stack):
    src, plug = _source_node(node, attr)
    if src:
        return _gpu_chain(src, plug, 0, uv1_nodes, depth, stack)
    # A scalar connection to input1R must leave G/B at their authored values.
    if attr == 'mix2' or any(_source_node(node, attr+c)[0] for c in 'GB'):
        return []
    r, output = _source_node(node, attr+'R')
    prefix = _gpu_chain(r, output, 0, uv1_nodes, depth, stack) if r else []
    if r and not prefix:
        return []
    op = 19 if r else 8
    args = (node, 'operand', attr, op, op << 24)
    layer = _graph_instruction(*args)
    if _graph_records is not None:
        _graph_records[id(layer)] = (layer, args)
    return prefix + [layer]


def _gpu_chain(src, plug, dst, uv1_nodes, depth=0, stack=0):
    if not src or not rtx_enabled() or not hasattr(_library, 'rp_toon_set_last_bucket_rtx_proj_extras'):
        return []
    chain = []
    layers = []
    node = src
    while node and depth + len(chain) < 12:
        nt = cmds.nodeType(node)
        output = (plug or '').split('.')[-1]
        sw = {'outColorR': 1, 'outColorG': 2, 'outColorB': 3,
              'outputX': 1, 'outputY': 2, 'outputZ': 3}.get(output, 0)
        if output == 'outAlpha':
            if nt == 'file':
                if _get_float(node, 'alphaGain', 1) != 1 or _get_float(node, 'alphaOffset', 0):
                    return []
                sw = 5 if _get_bool(node, 'alphaIsLuminance', False) else 4
            elif nt not in _LIVE_PROCS:
                return []
        elif not sw and output not in ('outColor', 'output', 'outValue'):
            return []
        if nt in _ARNOLD_BINARY:
            if stack >= 2:
                return []
            mix = nt == 'aiLayerRgba'
            if mix and (not _get_bool(node, 'enable1', True) or not _get_bool(node, 'enable2', False)
                        or any(_get_bool(node, f'enable{i}', False) for i in range(3, 9))
                        or _get_float(node, 'mix1', 1) != 1 or cmds.getAttr(node+'.operation2', asString=True).lower() != 'over'
                        or cmds.listConnections(node+'.input2', s=True, d=False)):
                return []
            level = depth + len(chain) + 1
            left = _operand(node, 'input1', uv1_nodes, level, stack)
            right = _operand(node, 'mix2' if mix else 'input2', uv1_nodes, level, stack+1)
            if not left or not right:
                return []
            push = _make_world_proj_layer_tuple(_IDENTITY_MAT16, (0.,)*3, 1., -1, -1, -1, dyn_flags=14 << 24)
            layers = left + [push] + right
            chain.append((node, nt, plug, _ARNOLD_BINARY[nt], sw))
            break
        if nt in _LIVE_PROCS or nt in ('file', 'aiImage', 'ramp', 'aiCurvature', 'aiTriplanar'):
            if nt == 'ramp' and (_is_facing_ratio_ramp(node) or _get_float(node, 'type', 0) > 5
                                 or cmds.listConnections(node + '.colorEntryList', source=True, destination=False)):
                return []
            if (not chain and dst == 1 and nt in ('file', 'aiImage')
                    and (_graph_records is None or not _detect_udim_tiles(node))):
                return []
            op = 10 if nt == 'ramp' else 8 if nt in ('file', 'aiImage') else 9
            chain.append((node, nt, plug, op, sw))
            break
        if nt in ('aiRampRgb', 'aiRampFloat') and int(_get_float(node, 'type', 0)) in (1, 2):
            chain.append((node, nt, plug, 13, sw))
            break
        if nt == 'aiClamp' and _get_float(node, 'mode', 0) != 0:
            return []
        if nt not in _LIVE_OPS:
            return []
        op = 7 if nt == 'remapValue' and 'outColor' in output else _LIVE_OPS[nt]
        chain.append((node, nt, plug, op, sw))
        attr = {4: 'color', 5: 'color', 6: 'inputValue', 7: 'inputValue', 12: 'input1'}.get(op, 'input')
        if op == 12 and cmds.listConnections(node + '.input2', source=True, destination=False):
            return []
        prev, plug = _source_node(node, attr)
        if not prev and op in (4, 5):
            channels = [_source_node(node, attr + suffix) for suffix in 'RGB']
            if len(set(channels)) == 1:
                prev, plug = channels[0]
        node = prev
    else:
        return []

    uv = int(_subgraph_uses_uv1(src, uv1_nodes)) << 23
    for i, (node, nt, plug, op, sw) in enumerate(reversed(chain)):
        target = dst if i == len(chain)-1 else 0
        # Bits 8..10 plus unused bit 7: bit 11 already denotes a dynamic projection.
        destination = ((target & 7) << 8) | ((target & 8) << 4)
        args = (node, nt, plug, op, (op << 24) | uv | (sw << 20) | destination)
        layer = _graph_instruction(*args)
        if layer is None:
            return []
        if _graph_records is not None:
            _graph_records[id(layer)] = (layer, args)
        layers.append(layer)
    return layers


def _resident_file_texture(node):
    """Resolve an uploaded image from the same keys as _evaluate_color_source_impl.

    No node-name cache: a changed path, tile list, placement or color space must
    resolve to its own texture. A miss uses the ordinary evaluation/upload path.
    """
    raw, cs, _ = _get_node_texture_path_and_cs(node)
    tiles = _detect_udim_tiles(node)
    placement = _get_place2d_params(node)
    ev = _file_exposure(node)
    if not tiles:
        path = _resolve_node_tile_path(node, raw)
        entry = _tex_cache.get(('tex2d', _file_key(path, cs, placement, ev)))
        return entry[0] if entry else -1
    ids = {}
    for tile, path in tiles.items():
        entry = _tex_cache.get(('tex2d', _file_key(path, cs, placement, ev)))
        if not entry:
            return -1
        ids[tile] = entry[0]
    # _upload_udim_set checks the live tile grid before allocating a descriptor.
    return _upload_udim_set(ids, None)


def _graph_instruction(node, nt, plug, op, flags):
    params = ()
    color = (1., 1., 1.)
    tex = lut = -1
    if nt == 'operand':
        color = _get_rgb(node, plug, (0.,)*3)
    elif op == 8:
        if nt == 'file' and _in_sync_eval and _active_udim_tile is None:
            tex = _resident_file_texture(node)
        if tex < 0:
            color, tex = _resolve_source_color_and_tex(node, plug)
    elif op == 10:
        ru, rv, ou, ov, rot, frame, wu, wv = _get_place2d_params(node)
        rot, frame = math.radians(rot), math.radians(frame)
        params = (ru, rv, ou, ov, math.cos(frame), math.sin(frame),
                  math.cos(rot), math.sin(rot), _get_float(node, 'type', 0), wu, wv)
        ramp = np.ones((1, 512, 4), dtype=np.float32)
        ramp[0, :, :3] = _eval_2d_maya_ramp(node, 512, 1, lut_only=True)
        lut = _live_texture(('ramp', node), ramp)
    elif op == 9:
        proc = _extract_world_proj_chain(node, out_plug=plug)
        if not proc:
            return None
        params = proc['mat16']
        flags |= proc['dyn_flags']
        lut = _live_texture(('proc', node, plug), proc['arr'])
    elif op == 1:
        params = (_get_float(node, 'gamma', 1), _get_float(node, 'saturation', 1),
                  _get_float(node, 'exposure', 0), float(_get_bool(node, 'invert', False)),
                  *_get_rgb(node, 'multiply', (1., 1., 1.)), 0.,
                  *_get_rgb(node, 'add', (0., 0., 0.)))
    elif op == 18:
        color = _get_rgb(node, 'input2', (0.,)*3)
    elif op in (15, 16, 17):
        pass
    elif op == 13:
        params = (_get_float(node, 'offset', 0), _get_float(node, 'offsetScale', 1),
                  _get_float(node, 'wrap', 1), _get_float(node, 'type', 0))
        lut = _live_lut(node, op)
    elif nt == 'aiClamp':
        if _get_float(node, 'mode', 0) != 0:
            return None
        params = (_get_float(node, 'min', 0),)*3 + (0.,) + (_get_float(node, 'max', 1),)*3
    elif op == 11:
        params = (*_get_rgb(node, 'min', (0., 0., 0.)), 0., *_get_rgb(node, 'max', (1., 1., 1.)))
    elif op == 12:
        params = (*_get_rgb(node, 'input2', (1., 1., 1.)), _get_float(node, 'operation', 1))
    elif op >= 3:
        params = tuple(_get_float(node, a, v) for a, v in
                       (('inputMin', 0), ('inputMax', 1), ('outputMin', 0), ('outputMax', 1)))
        if op >= 4:
            lut = _live_lut(node, op)
    return _make_world_proj_layer_tuple(
        tuple(params) + (0.,) * (16-len(params)), color, 1., tex, lut, -1,
        outside_val=float(np.mean(proc['outside_rgb'])) if op == 9 else 0.,
        dyn_flags=flags)



def _resolve_base_color_with_world_proj(shader, uv1_nodes, attr='baseColor'):
    return _material_channel(shader, (attr,), 'base',
                             lambda: _resolve_base_color_with_world_proj_impl(shader, uv1_nodes, attr))


def _resolve_base_color_with_world_proj_impl(shader, uv1_nodes, attr='baseColor'):
    """Resolve baseColor with full support for 3D world-space projection layers inside layeredTexture.

    Returns (base_col, base_tex, base_uv_set, detail_tex, detail_uv_set, detail_bm, detail_alpha, proj_layers_list).
    """
    src, src_plug = _source_node(shader, attr)
    graph = _gpu_chain(src, src_plug, 1, uv1_nodes)
    if graph:
        return (1., 1., 1.), -1, int(_subgraph_uses_uv1(src, uv1_nodes)), -1, 0, 1, 1., graph
    if src and cmds.objExists(src) and cmds.nodeType(src) == 'layeredTexture':
        indices = sorted((cmds.getAttr(f'{src}.inputs', multiIndices=True) or []), reverse=True)
        layer_descs = []
        for idx in indices:
            if not _get_bool(src, f'inputs[{idx}].isVisible', True):
                continue
            bm = int(_get_float(src, f'inputs[{idx}].blendMode', 1.0))
            c_src, c_plug = _source_node(src, f'inputs[{idx}].color')
            a_src, a_plug = _source_node(src, f'inputs[{idx}].alpha')
            c_proj = _extract_world_proj_chain(c_src, out_plug=c_plug) if c_src else None
            a_proj = _extract_world_proj_chain(a_src, out_plug=a_plug) if a_src else None
            c_uv = (1 if (uv1_nodes and _subgraph_uses_uv1(c_src, uv1_nodes)) else 0) if (c_src and c_proj is None) else -1
            a_uv = (1 if (uv1_nodes and _subgraph_uses_uv1(a_src, uv1_nodes)) else 0) if (a_src and a_proj is None) else -1
            layer_descs.append((idx, bm, c_src, c_plug, a_src, a_plug, c_proj, a_proj, c_uv, a_uv))

        # Drop bottom layers completely replaced by an opaque Over (bm=1, a>=0.999) or None (bm=0) layer above
        start_pos = 0
        for pos_k, desc in enumerate(layer_descs):
            idx, bm, _, _, a_src, _, _, a_proj, _, _ = desc
            if not a_src and a_proj is None:
                a_val = _get_float(src, f'inputs[{idx}].alpha', 1.0)
                if bm == 0 or (bm == 1 and a_val >= 0.999):
                    start_pos = pos_k
        eff_descs = layer_descs[start_pos:]

        first_proj_k = next((k for k, d in enumerate(eff_descs) if d[6] is not None or d[7] is not None), -1)
        all_uvs = {u for d in eff_descs for u in (d[8], d[9]) if u >= 0}
        has_mixed_uv = (len(all_uvs) > 1)
        base_uv = 0
        first_split_k = first_proj_k
        if has_mixed_uv:
            # Find the UV set of the bottom-most UV-bearing layer(s), then split at the earliest
            # layer that introduces a different UV set, mixed color/alpha UV, or 3D projection.
            for d in eff_descs:
                if d[8] >= 0:
                    base_uv = d[8]
                    break
                if d[9] >= 0:
                    base_uv = d[9]
                    break
            first_uv_split = -1
            for k, d in enumerate(eff_descs):
                if (d[8] >= 0 and d[8] != base_uv) or (d[9] >= 0 and d[9] != base_uv):
                    first_uv_split = k
                    break
            if first_uv_split >= 0:
                first_split_k = first_uv_split if first_split_k < 0 else min(first_split_k, first_uv_split)

        if first_split_k >= 0:
            # Bake bottom contiguous same-UV layers [0 .. first_split_k - 1] cleanly into base_col / base_tex
            base_col = (1.0, 1.0, 1.0)
            base_tex = -1
            if first_split_k > 0:
                pre_layers = []
                any_2d = False
                th = tw = 1
                for idx, bm, c_src, c_plug, a_src, a_plug, _, _, _, _ in eff_descs[:first_split_k]:
                    if c_src:
                        c_c, c_a, c_s = _evaluate_color_source(c_src, out_plug=c_plug)
                    else:
                        c_c = _get_rgb(src, f'inputs[{idx}].color', (0.0, 0.0, 0.0))
                        c_a, c_s = None, ('const', c_c)
                    if a_src:
                        ac, aa, asig = _evaluate_color_source(a_src, out_plug=a_plug)
                        a_c, a_a = _extract_plug_scalar(aa, ac, a_src, a_plug)
                    else:
                        a_c = _get_float(src, f'inputs[{idx}].alpha', 1.0)
                        a_a, asig = None, ('const', a_c)
                    if c_a is not None:
                        any_2d = True
                        th = max(th, c_a.shape[0])
                        tw = max(tw, c_a.shape[1])
                    if a_a is not None:
                        any_2d = True
                        th = max(th, a_a.shape[0])
                        tw = max(tw, a_a.shape[1])
                    pre_layers.append((idx, bm, c_c, c_a, c_s, a_c, a_a, asig))
                if any_2d:
                    arr = _blend_layered_2d(pre_layers, th, tw)
                    psig = ('lt_preproj', src, tuple((i, bm, cs, asig) for i, bm, _, _, cs, _, _, asig in pre_layers))
                    base_tex = _upload_texture_array(arr, ('tex2d', psig))
                    base_col = (1.0, 1.0, 1.0)
                else:
                    # Evaluate scalar pre-layers
                    acc = np.zeros(3, dtype=np.float32)
                    first_s = True
                    for _, bm, c_c, _, _, a_c, _, _ in pre_layers:
                        top = np.asarray(c_c, dtype=np.float32)
                        a = float(max(0.0, min(1.0, a_c)))
                        if bm == 0:
                            acc = top
                        elif first_s:
                            acc = np.zeros(3, dtype=np.float32) if bm in (5, 6) else (top * a)
                        elif bm == 4:
                            acc = acc + top * a
                        elif bm == 5:
                            acc = np.maximum(acc - top * a, 0.0)
                        elif bm == 6:
                            acc = (acc * top) * a + acc * (1.0 - a)
                        elif bm == 7:
                            acc = acc * (1.0 - a) + np.abs(acc - top) * a
                        elif bm == 8:
                            acc = acc * (1.0 - a) + np.maximum(acc, top) * a
                        elif bm == 9:
                            acc = acc * (1.0 - a) + np.minimum(acc, top) * a
                        elif bm == 10:
                            hl = np.where(acc <= 0.5, 2.0 * acc * top, 1.0 - 2.0 * (1.0 - acc) * (1.0 - top))
                            acc = acc * (1.0 - a) + hl * a
                        elif bm == 11:
                            ex = acc + top - 2.0 * acc * top
                            acc = acc * (1.0 - a) + ex * a
                        elif bm == 12:
                            acc = acc * (2.0 * top * a + (1.0 - a))
                        else:
                            acc = top * a + acc * (1.0 - a)
                        first_s = False
                    base_col = (float(acc[0]), float(acc[1]), float(acc[2]))
            else:
                base_col = (0.0, 0.0, 0.0)

            proj_layers = []
            for idx, bm, c_src, c_plug, a_src, a_plug, c_proj, a_proj, c_uv, a_uv in eff_descs[first_split_k:]:
                uv_flags = (0x200000 | (0x800000 if c_uv == 1 else 0) | (0x400000 if a_uv == 1 else 0)) if has_mixed_uv else 0
                if a_proj is not None:
                    p_tex = _upload_texture_array(a_proj['arr'], ('wproj_tex', a_proj['sig']))
                    out_lum = float(0.2126 * a_proj['outside_rgb'][0] + 0.7152 * a_proj['outside_rgb'][1] + 0.0722 * a_proj['outside_rgb'][2])
                    if c_src:
                        c_c, c_a, c_s = _evaluate_color_source(c_src, out_plug=c_plug)
                        c_tex = _upload_texture_array(c_a, ('tex2d', c_s)) if c_a is not None else -1
                        col3 = (1.0, 1.0, 1.0) if c_tex >= 0 else c_c
                    else:
                        c_tex = -1
                        col3 = _get_rgb(src, f'inputs[{idx}].color', (0.0, 0.0, 0.0))
                    proj_layers.append(_make_world_proj_layer_tuple(
                        mat16=a_proj['mat16'], color3=col3, alpha=1.0,
                        color_tex_id=c_tex, proj_tex_id=p_tex,
                        uv_mask_tex_id=a_proj['uv_mask_tex'],
                        blend_mode=bm, proj_is_alpha=True,
                        clamp_outside=a_proj['clamp_outside'], invert_proj=False,
                        target_channel=0, uv_mask_is_alpha=a_proj['uv_mask_is_alpha'],
                        outside_val=out_lum, is_facing_ratio=bool(a_proj.get('is_facing_ratio', False)),
                        dyn_flags=int(a_proj.get('dyn_flags', 0)) | uv_flags,
                    ))
                elif c_proj is not None:
                    p_tex = _upload_texture_array(c_proj['arr'], ('wproj_tex', c_proj['sig']))
                    out_lum = float(0.2126 * c_proj['outside_rgb'][0] + 0.7152 * c_proj['outside_rgb'][1] + 0.0722 * c_proj['outside_rgb'][2])
                    if a_src:
                        ac, aa, asig = _evaluate_color_source(a_src, out_plug=a_plug)
                        a_s, a_2d = _extract_plug_scalar(aa, ac, a_src, a_plug)
                        if a_2d is not None:
                            uvm_key = ('tex2d_a', asig, a_plug)
                            existing_uvm = _tex_cache.get(uvm_key)
                            if existing_uvm is not None:
                                uvm = existing_uvm[0]
                            else:
                                a_rgba = np.repeat(np.clip(a_2d, 0.0, 1.0)[..., None], 4, axis=-1).astype(np.float32)
                                uvm = _upload_texture_array(a_rgba, uvm_key)
                            a_val = 1.0
                        else:
                            uvm = c_proj['uv_mask_tex']
                            a_val = float(a_s)
                    else:
                        uvm = c_proj['uv_mask_tex']
                        a_val = _get_float(src, f'inputs[{idx}].alpha', 1.0)
                    proj_layers.append(_make_world_proj_layer_tuple(
                        mat16=c_proj['mat16'], color3=(1.0, 1.0, 1.0), alpha=a_val,
                        color_tex_id=-1, proj_tex_id=p_tex, uv_mask_tex_id=uvm,
                        blend_mode=bm, proj_is_alpha=False,
                        clamp_outside=c_proj['clamp_outside'], invert_proj=False,
                        target_channel=0, uv_mask_is_alpha=c_proj['uv_mask_is_alpha'],
                        outside_val=out_lum, is_facing_ratio=bool(c_proj.get('is_facing_ratio', False)),
                        dyn_flags=int(c_proj.get('dyn_flags', 0)) | uv_flags,
                    ))
                else:
                    # Pure 2D UV/constant layer stacked ABOVE a projection or opposite-UV layer (exact Arnold order!)
                    if c_src:
                        c_c, c_a, c_s = _evaluate_color_source(c_src, out_plug=c_plug)
                        c_tex = _upload_texture_array(c_a, ('tex2d', c_s)) if c_a is not None else -1
                        col3 = (1.0, 1.0, 1.0) if c_tex >= 0 else c_c
                    else:
                        c_tex = -1
                        col3 = _get_rgb(src, f'inputs[{idx}].color', (0.0, 0.0, 0.0))
                    uvm = -1
                    proj_is_a = False
                    if a_src:
                        ac, aa, asig = _evaluate_color_source(a_src, out_plug=a_plug)
                        a_s, a_2d = _extract_plug_scalar(aa, ac, a_src, a_plug)
                        if a_2d is not None:
                            uvm_key = ('tex2d_a', asig, a_plug)
                            existing_uvm = _tex_cache.get(uvm_key)
                            if existing_uvm is not None:
                                uvm = existing_uvm[0]
                            else:
                                a_rgba = np.repeat(np.clip(a_2d, 0.0, 1.0)[..., None], 4, axis=-1).astype(np.float32)
                                uvm = _upload_texture_array(a_rgba, uvm_key)
                            a_val = 1.0
                            proj_is_a = True
                        else:
                            a_val = float(a_s)
                    else:
                        a_val = _get_float(src, f'inputs[{idx}].alpha', 1.0)
                    proj_layers.append(_make_world_proj_layer_tuple(
                        mat16=_IDENTITY_MAT16, color3=col3, alpha=a_val,
                        color_tex_id=c_tex, proj_tex_id=-1, uv_mask_tex_id=uvm,
                        blend_mode=bm, proj_is_alpha=proj_is_a,
                        clamp_outside=False, invert_proj=False,
                        target_channel=0, uv_mask_is_alpha=False, outside_val=0.0,
                        dyn_flags=uv_flags,
                    ))
            return base_col, base_tex, int(base_uv), -1, 0, 1, 1.0, proj_layers

    if src and cmds.objExists(src):
        direct_proj = _extract_world_proj_chain(src, out_plug=src_plug)
        if direct_proj is not None:
            p_tex = _upload_texture_array(direct_proj['arr'], ('wproj_tex', direct_proj['sig']))
            out_lum = float(0.2126 * direct_proj['outside_rgb'][0] + 0.7152 * direct_proj['outside_rgb'][1] + 0.0722 * direct_proj['outside_rgb'][2])
            layer = _make_world_proj_layer_tuple(
                mat16=direct_proj['mat16'], color3=(1.0, 1.0, 1.0), alpha=1.0,
                color_tex_id=-1, proj_tex_id=p_tex, uv_mask_tex_id=direct_proj['uv_mask_tex'],
                blend_mode=0, proj_is_alpha=False,
                clamp_outside=direct_proj['clamp_outside'], invert_proj=False,
                target_channel=0, uv_mask_is_alpha=direct_proj['uv_mask_is_alpha'],
                outside_val=out_lum, is_facing_ratio=bool(direct_proj.get('is_facing_ratio', False)),
                dyn_flags=int(direct_proj.get('dyn_flags', 0)),
            )
            return (1.0, 1.0, 1.0), -1, 0, -1, 0, 1, 1.0, [layer]

    bc, bt, buv, dt, duv, dbm, da = _resolve_base_color_dual_uv(shader, uv1_nodes, attr=attr)
    return bc, bt, buv, dt, duv, dbm, da, []


def _extract_standard_surface(shader, uv1_nodes=None):
    global _graph_records
    previous, _graph_records = _graph_records, {}
    try:
        spec = _extract_standard_surface_impl(shader, uv1_nodes)
        records = tuple((i, _graph_records[id(layer)][1])
                        for i, layer in enumerate(spec['rtx_proj_layers']) if id(layer) in _graph_records)
        if records:
            spec['_graph_records'] = records
        return spec
    finally:
        _graph_records = previous


# Bound to one SG compilation. Entries contain descriptors and GPU instructions,
# never image buffers. A new table is published only after successful extraction.
_channel_context = None
_branch_revision = 0
_input_revisions = {}


def _linked_variant(node, attrs, kind, shader):
    """Identify expensive, immutable output slots even after a temporary detach."""
    if kind not in ('normal', 'displacement', 'opacity', 'coat', 'transmission') and not (
            isinstance(kind, tuple) and kind[0] in ('packed', 'color', 'mean')):
        return None
    links = tuple(_source_node(node, attr) for attr in attrs)
    if not any(src for src, _ in links):
        return None
    if kind == 'displacement' and (not rtx_enabled() or cmds.nodeType(shader) != 'aiStandardSurface'):
        links += (_source_node(shader, 'normalCamera'),)
    # A different utility being created or edited must not evict this branch.
    # Include the entire upstream network even when this input is now detached.
    upstream = set()
    for src, _ in links:
        if src:
            upstream.add(src)
            upstream.update(cmds.listHistory(src, pruneDagObjects=True) or ())
    # Maya does not emit attribute-set events for all Graph Editor edits.
    revisions = tuple(sorted((name, _input_revisions.get(name, 0),
                              _get_float(name, 'output') if _om_type(name).startswith('animCurve') else None)
                             for name in upstream))
    return (_branch_revision, cmds.currentTime(query=True), links, revisions)


def _material_channel(node, attrs, kind, build):
    if _channel_context is None:
        return build()
    reusable, compiled, variants, shader = _channel_context
    key = (node, tuple(attrs), kind)
    variant = None
    if key not in reusable and not _preview_cpu:
        signature = _linked_variant(node, attrs, kind, shader)
        if signature is not None:
            variant = (key, signature)
    if key in reusable or variant in variants:
        value, records = reusable[key] if key in reusable else variants[variant]
        if _graph_records is not None:
            _graph_records.update(records)
    else:
        before = set(_graph_records or ())
        value = build()
        records = {i: r for i, r in (_graph_records or {}).items() if i not in before}
    if variant is not None:
        variants[variant] = (value, records)
        while len(variants) > 16:
            del variants[next(iter(variants))]
    compiled[key] = (value, records)
    return value


def _changed_inputs(sg, owner):
    """Follow changed utilities to their consuming plugs, including shared branches."""
    pending = list(_channel_edits.get(sg, ()))
    changed = set(_edited_plugs.get(sg, ()))
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited or node == sg:
            continue
        visited.add(node)
        if node == owner:
            if not any(n == owner for n, _ in changed):
                return None
            continue
        if not cmds.objExists(node) or cmds.nodeType(node) == 'mesh':
            return None
        for plug in cmds.listConnections(node, source=False, destination=True, plugs=True) or ():
            dest, attr = plug.split('.', 1)
            if dest == sg or sg in _node_to_sgs.get(dest, ()):
                changed.add((dest, attr.split('[')[0].split('.')[0]))
                pending.append(dest)
    if not changed or any(n == sg and a not in ('displacementShader', 'aiDisplacementShader')
                          for n, a in changed):
        return None
    return changed


def _patch_material_channels(sg, spec, uv1_nodes):
    entries = spec.get('_channels')
    if not entries or not rtx_enabled():
        return False
    owner = spec['_channel_owner']
    changed = _changed_inputs(sg, owner)
    if not changed:
        return False
    # Match child plugs too (e.g. baseColorR, opacityG). Reassemble program
    # offsets from the resulting channel order, not from the old layer count.
    reusable = {}
    for key, entry in entries.items():
        node, attrs, kind = key
        if any(n == node and (a in attrs or (a.endswith(tuple('RGBXYZ')) and a[:-1] in attrs))
               for n, a in changed):
            continue
        if kind == 'displacement' and not spec.get('_independent_detail') and any(a in ('normalCamera', 'normal') for _, a in changed):
            continue
        reusable[key] = entry
    variants = dict(spec.get('_variants', {}))
    fresh = _compile_material(sg, owner, uv1_nodes, _last_include_maya_std, reusable, variants)
    if fresh is None:
        return False
    spec.clear()
    spec.update(fresh)
    return True


def _compile_material(sg, shader, uv1_nodes, include_maya_standard, reusable, variants=None):
    global _channel_context
    previous = _channel_context
    compiled = {}
    if variants is None:
        variants = {}
    _channel_context = (reusable, compiled, variants, shader)
    try:
        pending = _osl_pending_generation
        spec = _extract_shader_node(shader, uv1_nodes=uv1_nodes, include_maya_standard=include_maya_standard)
        if pending != _osl_pending_generation and sg not in _dirty_sgs_has_conn:
            # Keep the last complete OSL evaluation while the new uniform or
            # UV result is pending. A real disconnect must clear the binding.
            key = (sg, include_maya_standard, tuple(sorted(uv1_nodes or ())))
            prior = _sg_spec_cache.get(key)
            if prior and prior.get('_channel_owner') == shader and prior.get('_osl_chain'):
                return prior
        if spec is None:
            return None
        independent = rtx_enabled() and spec.get('toon_mode') == 2
        spec['_independent_detail'] = independent
        def displacement():
            result = {}
            _extract_displacement_map(sg, result, shader=shader, independent_detail=independent)
            return result
        disp = _material_channel(sg, ('displacementShader', 'aiDisplacementShader'),
                                 'displacement', displacement)
        if (independent and spec.get('normal_tex_id', -1) >= 0
                and spec.get('normal_strength', 1.) > 1e-4 and 'normal_tex_id' in disp):
            # The trailing RNM instruction keeps both independently cached textures resident.
            detail = _make_world_proj_layer_tuple(_IDENTITY_MAT16, (0.,)*3, 1.,
                                                  disp['normal_tex_id'], -1, -1, dyn_flags=27 << 24)
            spec['rtx_proj_layers'] = tuple(spec.get('rtx_proj_layers', ())) + (detail,)
            disp = {k: v for k, v in disp.items() if k not in ('normal_tex_id', 'normal_strength')}
        spec.update(disp)
        spec['_channels'] = compiled
        spec['_variants'] = variants
        spec['_channel_owner'] = shader
        return spec
    finally:
        _channel_context = previous


def _patch_graph_inputs(sg, spec):
    """Replace only instructions sourced by edited nodes. Bail out on shared CPU consumers."""
    edits = _channel_edits.get(sg)
    records = spec.get('_graph_records')
    if not edits or not records or sg in _dirty_sgs_has_conn or not rtx_enabled():
        return False
    names = {args[0] for _, args in records}
    if not edits <= names:
        return False
    targets = ('', 'baseColor', 'specularRoughness', 'metalness', 'specular', 'subsurfaceColor',
               'coat', 'emissionColor', 'transmissionColor', 'specularColor', 'coatColor', 'coatRoughness',
               'transmission', 'opacity')
    aliases = _ARNOLD_FIELDS.get(spec.get('source_kind'), {})
    outputs = {aliases.get(name, name) for name in (targets[((args[4] >> 8) & 7) | ((args[4] >> 4) & 8)] for _, args in records)}
    pending = list(edits)
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        for plug in cmds.listConnections(node, source=False, destination=True, plugs=True) or []:
            dest, attr = plug.split('.', 1)
            if dest == spec['source_node'] and attr in outputs:
                continue
            if dest in names:
                pending.append(dest)
            elif sg in _node_to_sgs.get(dest, ()) or dest == sg:
                return False
    layers = list(spec['rtx_proj_layers'])
    for i, args in records:
        if args[0] not in edits:
            continue
        # Recompile if enabled layers or topology may have changed.
        if args[3] not in (1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 16, 17, 19):
            return False
        if args[1] in ('file', 'aiImage') and args[2] == 'outAlpha':
            # alphaIsLuminance changes the swizzle and gain may require CPU evaluation.
            return False
        if args[3] == 13 and layers[i][0][3] != _get_float(args[0], 'type', 0):
            return False  # UV and custom ramps have different input graphs.
        layer = _graph_instruction(*args)
        if layer is None:
            return False
        layers[i] = layer
    spec['rtx_proj_layers'] = tuple(layers)
    # A later rewire must not resurrect instructions from before a slider edit.
    channels = spec.get('_channels', {})
    for key, (_, saved) in list(channels.items()):
        if any(args[0] in edits for _, args in saved.values()):
            del channels[key]
    return True


def _opacity_channel(shader, field):
    global _active_udim_tile
    op_tex_id = -1
    op_source = 0
    alpha_cutout = 0
    scalar_opacity = 1.0
    op_src, op_plug = _source_node(shader, field('opacity'))
    # MtoA exports the direct compound file.outTransparency -> opacity as
    # image.a. Only undo the transparency inversion for this exact link.
    # The shared path handles placement, alpha adjustments and UDIM masks.
    if (op_src and op_plug == 'outTransparency' and _om_type(op_src) == 'file'
            and _om_type(shader) in ('aiStandardSurface', 'standardSurface')):
        return _extract_maya_transparency_opacity(op_src, op_plug, 'standard_file_alpha')
    if not op_src:
        # Animated component plugs are constants at the evaluated frame.
        # Use the same RGB average as unkeyed opacity, retaining real masks.
        for channel in ('opacityR', 'opacityG', 'opacityB'):
            src, output = _source_node(shader, channel)
            if src and not _om_type(src).startswith('animCurve'):
                op_src, op_plug = src, output
                break
    if op_src and cmds.objExists(op_src):
        op_udim_tiles = _collect_udim_tiles_in_subgraph(op_src)
        if op_udim_tiles:
            tile_ids = {}
            tile_sigs = []
            mid_fracs = []
            any_op2d = False
            first_op_sv = 1.0
            use_scalar = bool(op_plug and ('Alpha' in op_plug or 'outValue' in op_plug or op_plug.endswith(('R', 'G', 'B', 'X', 'Y', 'Z'))))
            prev_tile = _active_udim_tile
            try:
                for idx_t, tile in enumerate(op_udim_tiles):
                    _active_udim_tile = tile
                    op_const, op_arr, op_sig = _evaluate_color_source(op_src, out_plug=op_plug)
                    if op_arr is not None:
                        any_op2d = True
                        if use_scalar:
                            _, mask = _extract_plug_scalar(op_arr, op_const, op_src, op_plug)
                            mask = np.clip(mask, 0.0, 1.0).astype(np.float32)
                        else:
                            mask = np.clip(op_arr[..., 0], 0.0, 1.0).astype(np.float32)
                        mid_fracs.append(float(np.mean((mask > 0.12) & (mask < 0.88))))
                        tid = _upload_mask_r8_array(mask, ('pbr_opacity_r8', op_sig, op_plug))
                    else:
                        if op_plug and ('Alpha' in op_plug or 'outValue' in op_plug):
                            sv, _ = _extract_plug_scalar(None, op_const, op_src, op_plug)
                            sv = float(max(0.0, min(1.0, sv)))
                        else:
                            sv = float(max(0.0, min(1.0, sum(op_const) / 3.0)))
                        if idx_t == 0:
                            first_op_sv = sv
                        tid = _upload_mask_r8_array(np.full((1, 1), sv, dtype=np.float32), ('pbr_opacity_r8_c', op_sig, op_plug, round(sv, 5)))
                    if tid >= 0:
                        tile_ids[tile] = tid
                        tile_sigs.append((tile, op_sig))
            finally:
                _active_udim_tile = prev_tile
            if any_op2d and tile_ids:
                op_tex_id = _upload_udim_set(tile_ids, ('udim_pbr_opacity_r8', op_plug, tuple(tile_sigs)))
                avg_mid = (sum(mid_fracs) / len(mid_fracs)) if mid_fracs else 0.0
                alpha_cutout = 1 if avg_mid < 0.25 else 0
                op_source = 1
            else:
                scalar_opacity = first_op_sv
        else:
            op_const, op_arr, op_sig = _evaluate_color_source(op_src, out_plug=op_plug)
            if op_arr is not None:
                use_scalar = bool(op_plug and ('Alpha' in op_plug or 'outValue' in op_plug or op_plug.endswith(('R', 'G', 'B', 'X', 'Y', 'Z'))))
                if use_scalar:
                    _, mask = _extract_plug_scalar(op_arr, op_const, op_src, op_plug)
                    mask = np.clip(mask, 0.0, 1.0).astype(np.float32)
                else:
                    mask = np.clip(op_arr[..., 0], 0.0, 1.0).astype(np.float32)
                # Check if mask is mostly binary cutout (foliage/decals) vs smooth semi-transparent
                mid_frac = float(np.mean((mask > 0.12) & (mask < 0.88)))
                alpha_cutout = 1 if mid_frac < 0.25 else 0
                op_tex_id = _upload_mask_r8_array(mask, ('pbr_opacity_r8', op_sig, op_plug))
                op_source = 1
            else:
                if op_plug and ('Alpha' in op_plug or 'outValue' in op_plug):
                    sv, _ = _extract_plug_scalar(None, op_const, op_src, op_plug)
                    scalar_opacity = float(max(0.0, min(1.0, sv)))
                else:
                    scalar_opacity = float(max(0.0, min(1.0, sum(op_const) / 3.0)))
    else:
        op_rgb = _get_rgb(shader, field('opacity'), (1.0, 1.0, 1.0))
        scalar_opacity = float(max(0.0, min(1.0, (op_rgb[0] + op_rgb[1] + op_rgb[2]) / 3.0)))
    return op_tex_id, op_source, alpha_cutout, scalar_opacity


def _coat_channel(shader, field):
    global _active_udim_tile
    rtx_proj_layers = []
    coat_weight = _get_float(shader, field('coat'), 0.0)
    coat_tex_id = -1
    coat_src, coat_plug = _source_node(shader, field('coat'))
    if coat_src and cmds.objExists(coat_src):
        c_proj = _extract_world_proj_chain(coat_src, out_plug=coat_plug)
        if c_proj is not None:
            cp_tex = _upload_texture_array(c_proj['arr'], ('wproj_coat', c_proj['sig']))
            c_out_lum = float(0.2126 * c_proj['outside_rgb'][0] + 0.7152 * c_proj['outside_rgb'][1] + 0.0722 * c_proj['outside_rgb'][2])
            rtx_proj_layers.append(_make_world_proj_layer_tuple(
                mat16=c_proj['mat16'], color3=(1.0, 1.0, 1.0), alpha=1.0,
                color_tex_id=-1, proj_tex_id=cp_tex, uv_mask_tex_id=c_proj['uv_mask_tex'],
                blend_mode=1, proj_is_alpha=True,
                clamp_outside=c_proj['clamp_outside'], invert_proj=False,
                target_channel=1, uv_mask_is_alpha=c_proj['uv_mask_is_alpha'],
                outside_val=c_out_lum, is_facing_ratio=bool(c_proj.get('is_facing_ratio', False)),
                dyn_flags=int(c_proj.get('dyn_flags', 0)),
            ))
            coat_weight = 1.0
        else:
            coat_udim_tiles = _collect_udim_tiles_in_subgraph(coat_src)
            if coat_udim_tiles:
                tile_ids = {}
                tile_sigs = []
                any_c2d = False
                first_c_sv = 0.0
                prev_tile = _active_udim_tile
                try:
                    for idx_t, tile in enumerate(coat_udim_tiles):
                        _active_udim_tile = tile
                        cc, ca, cs = _evaluate_color_source(coat_src, out_plug=coat_plug)
                        c_sv, c_2d = _extract_plug_scalar(ca, cc, coat_src, coat_plug)
                        if idx_t == 0:
                            first_c_sv = float(c_sv)
                        if c_2d is not None:
                            any_c2d = True
                            c_rgba = np.repeat(np.clip(c_2d, 0.0, 1.0)[..., None], 4, axis=-1).astype(np.float32)
                            tid = _upload_texture_array(c_rgba, ('pbr_coat_tex', cs, coat_plug))
                        else:
                            v = max(0.0, min(1.0, float(c_sv)))
                            c_rgba = np.full((1, 1, 4), v, dtype=np.float32)
                            tid = _upload_texture_array(c_rgba, ('pbr_coat_tex_c', cs, coat_plug, round(v, 5)))
                        if tid >= 0:
                            tile_ids[tile] = tid
                            tile_sigs.append((tile, cs))
                finally:
                    _active_udim_tile = prev_tile
                if any_c2d and tile_ids:
                    coat_tex_id = _upload_udim_set(tile_ids, ('udim_coat_tex', coat_plug, tuple(tile_sigs)))
                    coat_weight = 1.0
                else:
                    coat_weight = max(0.0, min(1.0, first_c_sv))
            else:
                cc, ca, cs = _evaluate_color_source(coat_src, out_plug=coat_plug)
                c_s_val, c_2d = _extract_plug_scalar(ca, cc, coat_src, coat_plug)
                if c_2d is not None:
                    c_rgba = np.repeat(np.clip(c_2d, 0.0, 1.0)[..., None], 4, axis=-1).astype(np.float32)
                    coat_tex_id = _upload_texture_array(c_rgba, ('pbr_coat_tex', cs, coat_plug))
                    coat_weight = 1.0
                else:
                    coat_weight = max(0.0, min(1.0, float(c_s_val)))
    return coat_weight, coat_tex_id, rtx_proj_layers


def _packed_channels(met_src, met_plug, rough_src, rough_plug, spec_src, spec_plug,
                     trans_w_src, trans_w_plug):
    global _active_udim_tile
    met_val = spec_rough = spec_weight = trans_weight = None
    pbr_maps_tex = -1
    if met_src or rough_src or spec_src or trans_w_src:
        def _pack_pbr_channels(m_s_val, m_2d, r_s_val, r_2d, s_s_val, s_2d, t_s_val, t_2d,
                               fill_scalar_m=False, fill_scalar_r=False, fill_scalar_s=False, fill_scalar_t=False):
            arrays = [a for a in (m_2d, r_2d, s_2d, t_2d) if a is not None]
            if arrays:
                th = max(a.shape[0] for a in arrays)
                tw = max(a.shape[1] for a in arrays)
            elif fill_scalar_m or fill_scalar_r or fill_scalar_s or fill_scalar_t:
                th = tw = 1
            else:
                return None
            packed = np.ones((th, tw, 4), dtype=np.float32)
            def _fit_ch(ch):
                if ch.shape[0] != th or ch.shape[1] != tw:
                    yi = np.linspace(0, ch.shape[0] - 1, th).astype(np.int32)
                    xi = np.linspace(0, ch.shape[1] - 1, tw).astype(np.int32)
                    ch = ch[np.ix_(yi, xi)]
                return ch
            if m_2d is not None:
                packed[..., 0] = _fit_ch(m_2d)
            elif fill_scalar_m:
                packed[..., 0] = float(m_s_val)
            if r_2d is not None:
                packed[..., 1] = _fit_ch(r_2d)
            elif fill_scalar_r:
                packed[..., 1] = float(r_s_val)
            if s_2d is not None:
                packed[..., 2] = _fit_ch(s_2d)
            elif fill_scalar_s:
                packed[..., 2] = float(s_s_val)
            if t_2d is not None:
                packed[..., 3] = np.clip(_fit_ch(t_2d), 0.0, 1.0)
            elif fill_scalar_t:
                packed[..., 3] = max(0.0, min(1.0, float(t_s_val)))
            return packed

        pbr_udim_set = set()
        for src_p in (met_src, rough_src, spec_src, trans_w_src):
            if src_p:
                pbr_udim_set.update(_collect_udim_tiles_in_subgraph(src_p))
        pbr_udim_tiles = sorted(pbr_udim_set, key=lambda kv: (kv[1], kv[0]))
        if pbr_udim_tiles:
            tile_evals = {}
            any_m = any_r = any_s = any_t = False
            prev_tile = _active_udim_tile
            try:
                for tile in pbr_udim_tiles:
                    _active_udim_tile = tile
                    m_c, m_a, m_s = _evaluate_color_source(met_src, out_plug=met_plug) if met_src else ((1.0, 1.0, 1.0), None, ('c',))
                    r_c, r_a, r_s = _evaluate_color_source(rough_src, out_plug=rough_plug) if rough_src else ((1.0, 1.0, 1.0), None, ('c',))
                    s_c, s_a, s_s = _evaluate_color_source(spec_src, out_plug=spec_plug) if spec_src else ((1.0, 1.0, 1.0), None, ('c',))
                    t_c, t_a, t_s = _evaluate_color_source(trans_w_src, out_plug=trans_w_plug) if trans_w_src else ((1.0, 1.0, 1.0), None, ('c',))
                    m_sv, m_2d = _extract_plug_scalar(m_a, m_c, met_src, met_plug) if met_src else (1.0, None)
                    r_sv, r_2d = _extract_plug_scalar(r_a, r_c, rough_src, rough_plug) if rough_src else (1.0, None)
                    s_sv, s_2d = _extract_plug_scalar(s_a, s_c, spec_src, spec_plug) if spec_src else (1.0, None)
                    t_sv, t_2d = _extract_plug_scalar(t_a, t_c, trans_w_src, trans_w_plug) if trans_w_src else (1.0, None)
                    any_m = any_m or (m_2d is not None)
                    any_r = any_r or (r_2d is not None)
                    any_s = any_s or (s_2d is not None)
                    any_t = any_t or (t_2d is not None)
                    tile_evals[tile] = (m_sv, m_2d, m_s, r_sv, r_2d, r_s, s_sv, s_2d, s_s, t_sv, t_2d, t_s)
            finally:
                _active_udim_tile = prev_tile
            first_ev = tile_evals[pbr_udim_tiles[0]]
            if met_src:
                met_val = 1.0 if any_m else float(first_ev[0])
            if rough_src:
                spec_rough = 1.0 if any_r else float(first_ev[3])
            if spec_src:
                spec_weight = 1.0 if any_s else float(first_ev[6])
            if trans_w_src:
                trans_weight = 1.0 if any_t else max(0.0, min(1.0, float(first_ev[9])))
            if any_m or any_r or any_s or any_t:
                tile_ids = {}
                tile_sigs = []
                for tile in pbr_udim_tiles:
                    m_sv, m_2d, m_s, r_sv, r_2d, r_s, s_sv, s_2d, s_s, t_sv, t_2d, t_s = tile_evals[tile]
                    packed = _pack_pbr_channels(
                        m_sv, m_2d, r_sv, r_2d, s_sv, s_2d, t_sv, t_2d,
                        fill_scalar_m=any_m, fill_scalar_r=any_r, fill_scalar_s=any_s, fill_scalar_t=any_t,
                    )
                    if packed is not None:
                        tsig = ('pbr_maps', m_s, met_plug, r_s, rough_plug, s_s, spec_plug, t_s, trans_w_plug)
                        tid = _upload_texture_array(packed, tsig)
                        if tid >= 0:
                            tile_ids[tile] = tid
                            tile_sigs.append((tile, tsig))
                if tile_ids:
                    pbr_maps_tex = _upload_udim_set(tile_ids, ('udim_pbr_maps', tuple(tile_sigs)))
        else:
            m_c, m_a, m_s = _evaluate_color_source(met_src, out_plug=met_plug) if met_src else ((1.0, 1.0, 1.0), None, ('c',))
            r_c, r_a, r_s = _evaluate_color_source(rough_src, out_plug=rough_plug) if rough_src else ((1.0, 1.0, 1.0), None, ('c',))
            s_c, s_a, s_s = _evaluate_color_source(spec_src, out_plug=spec_plug) if spec_src else ((1.0, 1.0, 1.0), None, ('c',))
            t_c, t_a, t_s = _evaluate_color_source(trans_w_src, out_plug=trans_w_plug) if trans_w_src else ((1.0, 1.0, 1.0), None, ('c',))
            m_s_val, m_2d = _extract_plug_scalar(m_a, m_c, met_src, met_plug) if met_src else (1.0, None)
            r_s_val, r_2d = _extract_plug_scalar(r_a, r_c, rough_src, rough_plug) if rough_src else (1.0, None)
            s_s_val, s_2d = _extract_plug_scalar(s_a, s_c, spec_src, spec_plug) if spec_src else (1.0, None)
            t_s_val, t_2d = _extract_plug_scalar(t_a, t_c, trans_w_src, trans_w_plug) if trans_w_src else (1.0, None)
            if met_src:
                met_val = 1.0 if m_2d is not None else float(m_s_val)
            if rough_src:
                spec_rough = 1.0 if r_2d is not None else float(r_s_val)
            if spec_src:
                spec_weight = 1.0 if s_2d is not None else float(s_s_val)
            if trans_w_src:
                trans_weight = 1.0 if t_2d is not None else max(0.0, min(1.0, float(t_s_val)))
            packed = _pack_pbr_channels(m_s_val, m_2d, r_s_val, r_2d, s_s_val, s_2d, t_s_val, t_2d)
            if packed is not None:
                pbr_maps_tex = _upload_texture_array(packed, ('pbr_maps', m_s, met_plug, r_s, rough_plug, s_s, spec_plug, t_s, trans_w_plug))
    return pbr_maps_tex, met_val, spec_rough, spec_weight, trans_weight


def _transmission_channel(shader, field):
    global _active_udim_tile
    rtx_proj_layers = []
    trans_w_src, trans_w_plug = _source_node(shader, field('transmission'))
    trans_weight = max(0.0, min(1.0, _get_float(shader, field('transmission'), 0.0)))
    if trans_w_src:
        t_proj = _extract_world_proj_chain(trans_w_src, out_plug=trans_w_plug)
        if t_proj is not None:
            tp_tex = _upload_texture_array(t_proj['arr'], ('wproj_trans', t_proj['sig']))
            t_out_lum = float(0.2126 * t_proj['outside_rgb'][0] + 0.7152 * t_proj['outside_rgb'][1] + 0.0722 * t_proj['outside_rgb'][2])
            rtx_proj_layers.append(_make_world_proj_layer_tuple(
                mat16=t_proj['mat16'], color3=(1.0, 1.0, 1.0), alpha=1.0,
                color_tex_id=-1, proj_tex_id=tp_tex, uv_mask_tex_id=t_proj['uv_mask_tex'],
                blend_mode=1, proj_is_alpha=True,
                clamp_outside=t_proj['clamp_outside'], invert_proj=False,
                target_channel=2, uv_mask_is_alpha=t_proj['uv_mask_is_alpha'],
                outside_val=t_out_lum, is_facing_ratio=bool(t_proj.get('is_facing_ratio', False)),
                dyn_flags=int(t_proj.get('dyn_flags', 0)),
            ))
            trans_weight = 1.0
            trans_w_src = None
    return trans_w_src, trans_w_plug, trans_weight, rtx_proj_layers


def _extract_standard_surface_impl(shader, uv1_nodes=None):
    """Extract Arnold aiStandardSurface into a real-time PBR bucket (toon_mode=2)."""
    aliases = _ARNOLD_FIELDS.get(cmds.nodeType(shader), {})
    def field(name):
        return aliases.get(name, name)
    base_weight = _get_float(shader, field('base'), 1.0)
    base_col, base_tex, base_uv_set, detail_tex, detail_uv_set, detail_bm, detail_alpha, rtx_proj_layers = (
        _resolve_base_color_with_world_proj(shader, uv1_nodes, attr=field('baseColor'))
    )
    rtx_proj_layers = list(rtx_proj_layers)
    diff_rough = _get_float(shader, field('diffuseRoughness'), 0.0)

    met_val = _get_float(shader, field('metalness'), 0.0)
    spec_weight = _get_float(shader, field('specular'), 1.0)
    spec_col = _get_rgb(shader, field('specularColor'), (1.0, 1.0, 1.0))
    spec_rough = _get_float(shader, field('specularRoughness'), 0.2)
    spec_ior = _get_float(shader, field('specularIOR'), 1.5)
    spec_aniso = _get_float(shader, field('specularAnisotropy'), 0.0)
    spec_rot = _get_float(shader, 'specularRotation', 0.0)

    # Optional scalar maps for metalness / specularRoughness / specular / transmission -> pack into 1 RGBA pbrMapsTex
    # A directly keyed scalar already has its evaluated value on the plug.
    # Packing the animation curve as a texture can reuse a stale value when
    # an animator changes a key without changing the current time.
    def scalar_map(attr):
        src, output = _source_node(shader, field(attr))
        if src and _om_type(src).startswith('animCurve'):
            return None, None
        return src, output

    # Metalness mixes reflection lobes. On an emission-only surface a leftover
    # metal map would enable a separate Fresnel lobe in the preview. Check
    # connections too: a mapped weight can be zero only at the sampled UV.
    emis_weight = _get_float(shader, field('emission'), 0.0)
    emission_only = (
        emis_weight > 0. and base_weight == spec_weight == 0.
        and not any(scalar_map(a)[0] for a in ('base', 'specular'))
        and not any(_get_float(shader, field(a), 0.) or scalar_map(a)[0]
                    for a in ('transmission', 'subsurface', 'coat', 'sheen'))
    )
    if emission_only:
        met_val = 0.
        met_src = met_plug = rough_src = rough_plug = None
    else:
        met_src, met_plug = scalar_map('metalness')
        rough_src, rough_plug = scalar_map('specularRoughness')
    def gpu_input(attr, dst, node, output):
        return _material_channel(shader, (field(attr),), ('gpu', dst),
                                 lambda: _gpu_chain(node, output, dst, uv1_nodes))

    for dst, node, output in ((2, rough_src, rough_plug), (3, met_src, met_plug)):
        if not node:
            continue
        graph = gpu_input('specularRoughness' if dst == 2 else 'metalness', dst, node, output)
        if graph:
            rtx_proj_layers.extend(graph)
            if dst == 2:
                rough_src, spec_rough = None, 1.
            else:
                met_src, met_val = None, 1.
    spec_src, spec_plug = scalar_map('specular')
    graph = gpu_input('specular', 4, spec_src, spec_plug)
    if graph:
        rtx_proj_layers.extend(graph)
        spec_src, spec_weight = None, 1.
    # Ray candidates have UVs but no world projection context.
    def ray_graph(attr, dst):
        layers = gpu_input(attr, dst, *_source_node(shader, field(attr)))
        return layers if all((pl[6] >> 24) != 9 for pl in layers) else []

    trans_w_src, trans_w_plug = scalar_map('transmission')
    trans_layers = ray_graph('transmission', 12) if trans_w_src else []
    if not trans_w_src:
        trans_weight = max(0.0, min(1.0, _get_float(shader, field('transmission'), 0.0)))
    elif trans_layers:
        trans_w_src, trans_w_plug, trans_weight = None, None, 1.
    else:
        trans_w_src, trans_w_plug, trans_weight, trans_layers = _material_channel(
            shader, (field('transmission'),), 'transmission', lambda: _transmission_channel(shader, field))
    trans_proj_local_idx = len(rtx_proj_layers) if trans_layers else -1
    rtx_proj_layers.extend(trans_layers)
    # Only the fallback scalar sources share an RGBA texture. GPU programs
    # remain independent and changing one need not rebuild the packed maps.
    sources = (met_src, met_plug if met_src else None, rough_src, rough_plug if rough_src else None,
               spec_src, spec_plug if spec_src else None, trans_w_src, trans_w_plug if trans_w_src else None)
    packed_attrs = tuple(field(name) for name, src in zip(
        ('metalness', 'specularRoughness', 'specular', 'transmission'), sources[::2]) if src)
    pbr_maps_tex, m, r, sp, tr = _material_channel(
        shader, packed_attrs, ('packed', sources), lambda: _packed_channels(*sources))
    if m is not None: met_val = m
    if r is not None: spec_rough = r
    if sp is not None: spec_weight = sp
    if tr is not None: trans_weight = tr

    # Transmission & Subsurface Scattering (exact Arnold aiStandardSurface parameters)
    def bind_graph(attr, dst):
        layers = gpu_input(attr, dst, *_source_node(shader, field(attr)))
        rtx_proj_layers.extend(layers)
        return bool(layers)

    trans_col, trans_tex = (1., 1., 1.), -1
    if trans_weight > 0. and not bind_graph('transmissionColor', 8):
        trans_col, trans_tex = _resolve_color_and_tex(shader, field('transmissionColor'), trans_col)
    bind_graph('specularColor', 9)
    trans_depth = max(0.0, _get_float(shader, 'transmissionDepth', 0.0))
    trans_scatter = _get_rgb(shader, 'transmissionScatter', (0.0, 0.0, 0.0))
    trans_scatter_aniso = max(-0.95, min(0.95, _get_float(shader, 'transmissionScatterAnisotropy', 0.0)))
    trans_extra_rough = max(0.0, min(1.0, _get_float(shader, field('transmissionExtraRoughness'), 0.0)))
    thin_walled = 1 if _get_bool(shader, field('thinWalled'), False) else 0
    thin_film_thickness = max(0.0, _get_float(shader, 'thinFilmThickness', 0.0))
    thin_film_ior = max(1.0, _get_float(shader, 'thinFilmIOR', 1.5))
    trans_dispersion = max(0.0, _get_float(shader, 'transmissionDispersion', 0.0))

    sss_weight = max(0.0, min(1.0, _get_float(shader, field('subsurface'), 0.0)))
    sss_col, sss_tex = (1., 1., 1.), -1
    if sss_weight > 0.0:
        graph = gpu_input('subsurfaceColor', 5, *_source_node(shader, field('subsurfaceColor')))
        if graph:
            rtx_proj_layers.extend(graph)
        else:
            sss_col, sss_tex = _resolve_color_and_tex(shader, field('subsurfaceColor'), sss_col)
    sss_radius = _resolve_rgb_mean(shader, field('subsurfaceRadius'), (1.0, 1.0, 1.0)) if sss_weight > 0.0 else _get_rgb(shader, field('subsurfaceRadius'), (1.0, 1.0, 1.0))
    sss_scale = max(0.0, _get_float(shader, field('subsurfaceScale'), 1.0))
    sss_aniso = max(-0.95, min(0.95, _get_float(shader, field('subsurfaceAnisotropy'), 0.0)))
    sss_type = int(_get_float(shader, 'subsurfaceType', 1.0))

    # Clearcoat & Sheen (supports UV maps and 3D world-space planar projection masks, e.g. floor puddles!)
    if bind_graph('coat', 6):
        coat_weight, coat_tex_id = 1., -1
    else:
        coat_weight, coat_tex_id, coat_layers = _material_channel(
            shader, (field('coat'),), 'coat', lambda: _coat_channel(shader, field))
        rtx_proj_layers.extend(coat_layers)
    bind_graph('coatColor', 10)
    bind_graph('coatRoughness', 11)
    coat_col = _get_rgb(shader, 'coatColor', (1.0, 1.0, 1.0))
    coat_rough = _get_float(shader, 'coatRoughness', 0.1)
    coat_ior = _get_float(shader, 'coatIOR', 1.5)
    sheen_weight = _get_float(shader, field('sheen'), 0.0)
    sheen_col = _get_rgb(shader, field('sheenColor'), (1.0, 1.0, 1.0))
    sheen_rough = _get_float(shader, field('sheenRoughness'), 0.3)

    # Emission -> reuse emissionColor + highlightTexture slot when textured
    emis_col, emis_tex = (0., 0., 0.), -1
    if emis_weight > 0.:
        emis_col = (1., 1., 1.)
        if not bind_graph('emissionColor', 7):
            emis_col, emis_tex = _resolve_color_and_tex(shader, 'emissionColor', emis_col)

    # Opacity (RGB constant or connected texture; supports compound .opacity and per-channel .opacityR/G/B)
    opacity_graph = ray_graph('opacity', 13)
    if opacity_graph:
        # Bit 30 tags a material-relative program offset for evalHitOpacity.
        op_tex_id, op_source, alpha_cutout, scalar_opacity = 0x40000000 | len(rtx_proj_layers), 3, 0, 1.
        rtx_proj_layers.extend(opacity_graph)
    else:
        op_tex_id, op_source, alpha_cutout, scalar_opacity = _material_channel(
            shader, (field('opacity'), 'opacity'), 'opacity', lambda: _opacity_channel(shader, field))

    normal_tex, normal_strength = _extract_normal_map(shader, field('normalCamera'))

    return dict(
        toon_mode=2,
        base_weight=base_weight,
        base_color=base_col,
        indirect_diffuse=0.0,
        shadow_color=sss_col,
        shadow_mix=0.0,
        shadow_invert=0,
        spec_weight=spec_weight,
        spec_color=spec_col,
        spec_roughness=spec_rough,
        spec_anisotropy=spec_aniso,
        spec_rotation=spec_rot,
        highlight_mix=0.0,
        rim_weight=0.0,
        rim_color=(1.0, 1.0, 1.0),
        rim_width=0.2,
        rim_tint=0.0,
        emission_weight=emis_weight,
        emission_color=emis_col,
        clamp_output=0,
        base_tex_id=base_tex,
        shadow_tex_id=sss_tex,
        base_ramp_id=-1,
        spec_ramp_id=-1,
        highlight_tex_id=emis_tex,
        opacity_tex_id=op_tex_id,
        opacity_source=op_source,
        pbr_diffuse_roughness=diff_rough,
        pbr_metalness=met_val,
        pbr_spec_ior=spec_ior,
        pbr_subsurface=sss_weight,
        pbr_transmission=trans_weight,
        pbr_trans_color=trans_col,
        pbr_trans_depth=trans_depth,
        pbr_trans_scatter=trans_scatter,
        pbr_trans_scatter_aniso=trans_scatter_aniso,
        pbr_trans_extra_rough=trans_extra_rough,
        pbr_trans_tex_id=trans_tex,
        pbr_sss_radius=sss_radius,
        pbr_sss_scale=sss_scale,
        pbr_sss_aniso=sss_aniso,
        pbr_sss_type=sss_type,
        pbr_thin_walled=thin_walled,
        pbr_thin_film_thickness=thin_film_thickness,
        pbr_thin_film_ior=thin_film_ior,
        pbr_trans_dispersion=trans_dispersion,
        pbr_coat_weight=coat_weight,
        pbr_coat_roughness=coat_rough,
        pbr_coat_ior=coat_ior,
        pbr_coat_color=coat_col,
        pbr_sheen_weight=sheen_weight,
        pbr_sheen_roughness=sheen_rough,
        pbr_sheen_color=sheen_col,
        pbr_scalar_opacity=scalar_opacity,
        pbr_alpha_cutout=alpha_cutout,
        normal_tex_id=normal_tex,
        normal_strength=normal_strength,
        pbr_maps_tex_id=pbr_maps_tex,
        rtx_base_uv_set=base_uv_set,
        rtx_detail_tex_id=detail_tex,
        rtx_detail_uv_set=detail_uv_set,
        rtx_detail_bm=detail_bm,
        rtx_detail_alpha=detail_alpha,
        pbr_coat_tex_id=coat_tex_id,
        pbr_trans_proj_local_idx=trans_proj_local_idx,
        rtx_proj_layers=tuple(rtx_proj_layers),
        source_kind='aiStandardSurface',
        source_node=shader,
    )


def _extract_standard_volume(shader):
    """Extract Arnold aiStandardVolume into a real-time DXR 1.1 volumetric mesh bucket (flags bit 7 = 128)."""
    density = max(0.0, _get_float(shader, 'density', 1.0))
    scatter = max(0.0, _get_float(shader, 'scatter', 1.0))
    scatter_col = _get_rgb(shader, 'scatterColor', (0.5, 0.5, 0.5))
    aniso = max(-0.95, min(0.95, _get_float(shader, 'scatterAnisotropy', 0.0)))
    transparent = _get_rgb(shader, 'transparent', (0.36787945, 0.36787945, 0.36787945))
    trans_depth = max(1e-4, _get_float(shader, 'transparentDepth', 1.0))

    # Arnold emissionMode: 0=none, 1=channel (VDB grid), 2=density (polygon mesh emits!), 3=blackbody (VDB temperature grid)
    # On polygon meshes without OpenVDB heat/temperature grids, ONLY emissionMode == 2 ('density') emits!
    em_mode = 0
    try:
        if cmds.attributeQuery('emissionMode', node=shader, exists=True):
            em_mode = int(cmds.getAttr(f'{shader}.emissionMode'))
    except Exception:
        em_mode = 0
    em_w = max(0.0, _get_float(shader, 'emission', 0.0)) if em_mode == 2 else 0.0
    em_col = _get_rgb(shader, 'emissionColor', (1.0, 1.0, 1.0)) if em_w > 0.0 else (0.0, 0.0, 0.0)

    # Optional 3D procedural density field (aiNoise / aiCellNoise / volumeNoise / ramp connected to density)
    rtx_proj_layers = []
    dens_src, dens_plug = _source_node(shader, 'density')
    if dens_src and cmds.objExists(dens_src):
        d_proj = _extract_world_proj_chain(dens_src, out_plug=dens_plug)
        if d_proj is not None:
            # In Arnold, a shader/noise plugged into density directly supplies the local density value!
            density = 1.0
            p_tex = _upload_texture_array(d_proj['arr'], ('wproj_vol_dens', d_proj['sig'], dens_plug))
            rtx_proj_layers.append(_make_world_proj_layer_tuple(
                mat16=d_proj['mat16'],
                color3=(1.0, 1.0, 1.0),
                alpha=1.0,
                color_tex_id=-1,
                proj_tex_id=p_tex,
                uv_mask_tex_id=d_proj['uv_mask_tex'],
                blend_mode=0,
                proj_is_alpha=bool(d_proj.get('proj_is_alpha', False)),
                clamp_outside=bool(d_proj.get('clamp_outside', False)),
                invert_proj=False,
                target_channel=2,  # transProjLayer -> evaluated in 3D world space by integrateMeshVolumeSegment!
                uv_mask_is_alpha=bool(d_proj.get('uv_mask_is_alpha', False)),
                outside_val=0.0,
                is_facing_ratio=bool(d_proj.get('is_facing_ratio', False)),
                dyn_flags=int(d_proj.get('dyn_flags', 0)),
            ))

    return dict(
        toon_mode=2,
        # The mesh volume integrator reads its density field via transProjLayer.
        pbr_trans_proj_local_idx=0 if rtx_proj_layers else -1,
        base_weight=density,
        base_color=scatter_col,
        indirect_diffuse=0.0,
        shadow_color=(0.0, 0.0, 0.0),
        shadow_mix=0.0,
        shadow_invert=0,
        spec_weight=scatter,
        spec_color=(1.0, 1.0, 1.0),
        spec_roughness=1.0,
        spec_anisotropy=0.0,
        spec_rotation=0.0,
        highlight_mix=0.0,
        rim_weight=0.0,
        rim_color=(1.0, 1.0, 1.0),
        rim_width=0.2,
        rim_tint=0.0,
        emission_weight=em_w,
        emission_color=em_col,
        clamp_output=0,
        base_tex_id=-1,
        shadow_tex_id=-1,
        base_ramp_id=-1,
        spec_ramp_id=-1,
        highlight_tex_id=-1,
        opacity_tex_id=-1,
        opacity_source=0,
        pbr_diffuse_roughness=0.0,
        pbr_metalness=0.0,
        pbr_spec_ior=1.0,
        pbr_subsurface=0.0,
        pbr_transmission=0.0,
        pbr_trans_color=transparent,
        pbr_trans_depth=trans_depth,
        pbr_trans_scatter=(0.0, 0.0, 0.0),
        pbr_trans_scatter_aniso=aniso,
        pbr_trans_extra_rough=0.0,
        pbr_trans_tex_id=-1,
        pbr_sss_radius=(1.0, 1.0, 1.0),
        pbr_sss_scale=1.0,
        pbr_sss_aniso=0.0,
        pbr_sss_type=1,
        pbr_thin_walled=2,  # bit 1 = pbrIsVolume -> RtxMaterial::flags |= 128u!
        pbr_thin_film_thickness=0.0,
        pbr_thin_film_ior=1.5,
        pbr_trans_dispersion=0.0,
        pbr_coat_weight=0.0,
        pbr_coat_roughness=0.1,
        pbr_coat_ior=1.5,
        pbr_coat_color=(1.0, 1.0, 1.0),
        pbr_coat_tex_id=-1,
        pbr_sheen_weight=0.0,
        pbr_sheen_roughness=0.3,
        pbr_sheen_color=(1.0, 1.0, 1.0),
        pbr_scalar_opacity=1.0,
        pbr_alpha_cutout=0,
        normal_tex_id=-1,
        normal_strength=1.0,
        pbr_maps_tex_id=-1,
        rtx_base_uv_set=0,
        rtx_detail_tex_id=-1,
        rtx_detail_uv_set=0,
        rtx_detail_bm=1,
        rtx_detail_alpha=1.0,
        rtx_proj_layers=tuple(rtx_proj_layers),
        source_kind='aiStandardVolume',
        source_node=shader,
    )


def _extract_maya_transparency_opacity(t_src, t_plug, cache_prefix):
    """Extract Maya transparency/outTransparency source into (op_tex_id, op_source, alpha_cutout, scalar_opacity)."""
    global _active_udim_tile
    udim_tiles = _collect_udim_tiles_in_subgraph(t_src)
    if udim_tiles:
        tile_ids = {}
        tile_sigs = []
        mid_fracs = []
        any_2d = False
        first_sv = 1.0
        prev_tile = _active_udim_tile
        try:
            for idx_t, tile in enumerate(udim_tiles):
                _active_udim_tile = tile
                t_const, t_arr, t_sig = _evaluate_color_source(t_src, out_plug=t_plug)
                if t_arr is not None:
                    any_2d = True
                    mask = np.clip(1.0 - (t_arr[..., 0] + t_arr[..., 1] + t_arr[..., 2]) / 3.0, 0.0, 1.0).astype(np.float32)
                    mid_fracs.append(float(np.mean((mask > 0.12) & (mask < 0.88))))
                    tid = _upload_mask_r8_array(mask, (cache_prefix, t_sig, t_plug))
                else:
                    sv = float(max(0.0, min(1.0, 1.0 - sum(t_const) / 3.0)))
                    if idx_t == 0:
                        first_sv = sv
                    tid = _upload_mask_r8_array(np.full((1, 1), sv, dtype=np.float32), (cache_prefix + '_c', t_sig, t_plug, round(sv, 5)))
                if tid >= 0:
                    tile_ids[tile] = tid
                    tile_sigs.append((tile, t_sig))
        finally:
            _active_udim_tile = prev_tile
        if any_2d and tile_ids:
            vid = _upload_udim_set(tile_ids, ('udim_' + cache_prefix, t_plug, tuple(tile_sigs)))
            avg_mid = (sum(mid_fracs) / len(mid_fracs)) if mid_fracs else 0.0
            return vid, 1, (1 if avg_mid < 0.25 else 0), 1.0
        return -1, 0, 0, first_sv
    t_const, t_arr, t_sig = _evaluate_color_source(t_src, out_plug=t_plug)
    if t_arr is not None:
        mask = np.clip(1.0 - (t_arr[..., 0] + t_arr[..., 1] + t_arr[..., 2]) / 3.0, 0.0, 1.0).astype(np.float32)
        mid_frac = float(np.mean((mask > 0.12) & (mask < 0.88)))
        return _upload_mask_r8_array(mask, (cache_prefix, t_sig, t_plug)), 1, (1 if mid_frac < 0.25 else 0), 1.0
    return -1, 0, 0, float(max(0.0, min(1.0, 1.0 - sum(t_const) / 3.0)))


def _extract_maya_standard_shader(shader, ntype, uv1_nodes=None):
    """Extract Maya lambert/blinn/phong/phongE/surfaceShader into a real-time PBR/RTX bucket (toon_mode=2)."""
    if ntype == 'standardSurface':
        return _extract_standard_surface(shader, uv1_nodes=uv1_nodes)

    if ntype == 'surfaceShader':
        ss_bc, ss_bt, ss_buv, ss_dt, ss_duv, ss_dbm, ss_da, ss_proj_layers = (
            _resolve_base_color_with_world_proj(shader, uv1_nodes, attr='outColor')
        )
        if ss_proj_layers:
            # Evaluate 3D projections / multi-UV layeredTexture / live graph through bCol -> unlit emission!
            base_col_ss = ss_bc
            base_tex_ss = ss_bt
            emis_col = (1.0, 1.0, 1.0)
            emis_tex = -1
        else:
            base_col_ss = (0.0, 0.0, 0.0)
            base_tex_ss = -1
            emis_col, emis_tex = ss_bc, ss_bt
            source, output = _source_node(shader, 'outColor')
            if source and output == 'outColor' and emis_tex != -1 and cmds.nodeType(source) == 'file':
                gain = _get_rgb(source, 'colorGain', (1., 1., 1.))
                emis_col = tuple(c * g for c, g in zip(emis_col, gain))
        op_tex_id = -1
        op_source = 0
        alpha_cutout = 0
        scalar_opacity = 1.0
        t_src, t_plug = _source_node(shader, 'outTransparency')
        if t_src and cmds.objExists(t_src):
            op_tex_id, op_source, alpha_cutout, scalar_opacity = _extract_maya_transparency_opacity(t_src, t_plug, 'maya_ss_op_r8')
        else:
            t_rgb = _get_rgb(shader, 'outTransparency', (0.0, 0.0, 0.0))
            scalar_opacity = float(max(0.0, min(1.0, 1.0 - sum(t_rgb) / 3.0)))
        return dict(
            toon_mode=2,
            base_weight=0.0,
            base_color=base_col_ss,
            indirect_diffuse=0.0,
            shadow_color=(0.0, 0.0, 0.0),
            shadow_mix=0.0,
            shadow_invert=0,
            spec_weight=0.0,
            spec_color=(0.0, 0.0, 0.0),
            spec_roughness=1.0,
            spec_anisotropy=0.0,
            spec_rotation=0.0,
            highlight_mix=0.0,
            rim_weight=0.0,
            rim_color=(1.0, 1.0, 1.0),
            rim_width=0.2,
            rim_tint=0.0,
            emission_weight=1.0,
            emission_color=emis_col,
            clamp_output=0,
            base_tex_id=base_tex_ss,
            shadow_tex_id=-1,
            base_ramp_id=-1,
            spec_ramp_id=-1,
            highlight_tex_id=emis_tex,
            opacity_tex_id=op_tex_id,
            opacity_source=op_source,
            pbr_diffuse_roughness=0.0,
            pbr_metalness=0.0,
            pbr_spec_ior=1.5,
            pbr_subsurface=0.0,
            pbr_transmission=0.0,
            pbr_trans_color=(1.0, 1.0, 1.0),
            pbr_trans_depth=0.0,
            pbr_trans_scatter=(0.0, 0.0, 0.0),
            pbr_trans_scatter_aniso=0.0,
            pbr_trans_extra_rough=0.0,
            pbr_trans_tex_id=-1,
            pbr_sss_radius=(1.0, 1.0, 1.0),
            pbr_sss_scale=1.0,
            pbr_sss_aniso=0.0,
            pbr_sss_type=1,
            pbr_thin_walled=0,
            pbr_coat_weight=0.0,
            pbr_coat_roughness=0.1,
            pbr_coat_ior=1.5,
            pbr_coat_color=(1.0, 1.0, 1.0),
            pbr_sheen_weight=0.0,
            pbr_sheen_roughness=0.3,
            pbr_sheen_color=(1.0, 1.0, 1.0),
            pbr_scalar_opacity=scalar_opacity,
            pbr_alpha_cutout=alpha_cutout,
            normal_tex_id=-1,
            normal_strength=1.0,
            pbr_maps_tex_id=-1,
            rtx_base_uv_set=ss_buv,
            rtx_detail_tex_id=ss_dt,
            rtx_detail_uv_set=ss_duv,
            rtx_detail_bm=ss_dbm,
            rtx_detail_alpha=ss_da,
            rtx_proj_layers=tuple(ss_proj_layers),
            source_kind='surfaceShader',
            source_node=shader,
        )

    base_weight = max(0.0, _get_float(shader, 'diffuse', 0.8))
    base_col, base_tex, base_uv_set, detail_tex, detail_uv_set, detail_bm, detail_alpha, rtx_proj_layers = (
        _resolve_base_color_with_world_proj(shader, uv1_nodes, attr='color')
    )

    spec_weight = 0.0
    spec_col = (0.0, 0.0, 0.0)
    spec_rough = 1.0
    if ntype in ('blinn', 'phong', 'phongE'):
        sc_src, _ = _source_node(shader, 'specularColor')
        if sc_src:
            sc_rgb, _, _ = _evaluate_color_source(sc_src)
            spec_col = sc_rgb
        else:
            spec_col = _get_rgb(shader, 'specularColor', (0.5, 0.5, 0.5))
        if max(spec_col) > 1e-4:
            spec_weight = 1.0
            if ntype == 'blinn':
                spec_rough = max(0.05, min(1.0, _get_float(shader, 'eccentricity', 0.3)))
            elif ntype == 'phong':
                cp = max(1.0, _get_float(shader, 'cosinePower', 20.0))
                spec_rough = max(0.05, min(1.0, math.sqrt(2.0 / (cp + 2.0))))
            else:
                spec_rough = max(0.05, min(1.0, _get_float(shader, 'roughness', 0.5)))

    emis_weight = 0.0
    emis_col = (0.0, 0.0, 0.0)
    emis_tex = -1
    inc_src, _ = _source_node(shader, 'incandescence')
    inc_val = _get_rgb(shader, 'incandescence', (0.0, 0.0, 0.0))
    if inc_src or max(inc_val) > 1e-4:
        emis_col, emis_tex = _resolve_color_and_tex(shader, 'incandescence', (0.0, 0.0, 0.0))
        emis_weight = 1.0

    op_tex_id = -1
    op_source = 0
    alpha_cutout = 0
    scalar_opacity = 1.0
    t_src, t_plug = _source_node(shader, 'transparency')
    if t_src and cmds.objExists(t_src):
        op_tex_id, op_source, alpha_cutout, scalar_opacity = _extract_maya_transparency_opacity(t_src, t_plug, 'maya_transp_op_r8')
    else:
        t_rgb = _get_rgb(shader, 'transparency', (0.0, 0.0, 0.0))
        scalar_opacity = float(max(0.0, min(1.0, 1.0 - sum(t_rgb) / 3.0)))

    normal_tex, normal_strength = _extract_normal_map(shader)

    return dict(
        toon_mode=2,
        base_weight=base_weight,
        base_color=base_col,
        indirect_diffuse=0.0,
        shadow_color=(0.0, 0.0, 0.0),
        shadow_mix=0.0,
        shadow_invert=0,
        spec_weight=spec_weight,
        spec_color=spec_col,
        spec_roughness=spec_rough,
        spec_anisotropy=0.0,
        spec_rotation=0.0,
        highlight_mix=0.0,
        rim_weight=0.0,
        rim_color=(1.0, 1.0, 1.0),
        rim_width=0.2,
        rim_tint=0.0,
        emission_weight=emis_weight,
        emission_color=emis_col,
        clamp_output=0,
        base_tex_id=base_tex,
        shadow_tex_id=-1,
        base_ramp_id=-1,
        spec_ramp_id=-1,
        highlight_tex_id=emis_tex,
        opacity_tex_id=op_tex_id,
        opacity_source=op_source,
        pbr_diffuse_roughness=0.0,
        pbr_metalness=0.0,
        pbr_spec_ior=1.5,
        pbr_subsurface=0.0,
        pbr_transmission=0.0,
        pbr_trans_color=(1.0, 1.0, 1.0),
        pbr_trans_depth=0.0,
        pbr_trans_scatter=(0.0, 0.0, 0.0),
        pbr_trans_scatter_aniso=0.0,
        pbr_trans_extra_rough=0.0,
        pbr_trans_tex_id=-1,
        pbr_sss_radius=(1.0, 1.0, 1.0),
        pbr_sss_scale=1.0,
        pbr_sss_aniso=0.0,
        pbr_sss_type=1,
        pbr_thin_walled=0,
        pbr_coat_weight=0.0,
        pbr_coat_roughness=0.1,
        pbr_coat_ior=1.5,
        pbr_coat_color=(1.0, 1.0, 1.0),
        pbr_sheen_weight=0.0,
        pbr_sheen_roughness=0.3,
        pbr_sheen_color=(1.0, 1.0, 1.0),
        pbr_scalar_opacity=scalar_opacity,
        pbr_alpha_cutout=alpha_cutout,
        normal_tex_id=normal_tex,
        normal_strength=normal_strength,
        pbr_maps_tex_id=-1,
        rtx_base_uv_set=base_uv_set,
        rtx_detail_tex_id=detail_tex,
        rtx_detail_uv_set=detail_uv_set,
        rtx_detail_bm=detail_bm,
        rtx_detail_alpha=detail_alpha,
        rtx_proj_layers=rtx_proj_layers,
        source_kind=ntype,
        source_node=shader,
    )


def _extract_ai_flat(shader, uv1_nodes=None, attr='color'):
    """Extract Arnold aiFlat (unlit flat/emissive color, supporting 2D textures & DXR dynamic nodes)."""
    base_col, base_tex, base_uv_set, detail_tex, detail_uv_set, detail_bm, detail_alpha, rtx_proj_layers = (
        _resolve_base_color_with_world_proj(shader, uv1_nodes, attr=attr)
    )
    if rtx_proj_layers:
        emis_col = (1.0, 1.0, 1.0)
        emis_tex = -1
    else:
        emis_col = base_col
        emis_tex = base_tex
        base_col = (0.0, 0.0, 0.0)
        base_tex = -1
    return dict(
        toon_mode=2,
        base_weight=0.0,
        base_color=base_col,
        indirect_diffuse=0.0,
        shadow_color=(0.0, 0.0, 0.0),
        shadow_mix=0.0,
        shadow_invert=0,
        spec_weight=0.0,
        spec_color=(0.0, 0.0, 0.0),
        spec_roughness=1.0,
        spec_anisotropy=0.0,
        spec_rotation=0.0,
        highlight_mix=0.0,
        rim_weight=0.0,
        rim_color=(1.0, 1.0, 1.0),
        rim_width=0.2,
        rim_tint=0.0,
        emission_weight=1.0,
        emission_color=emis_col,
        clamp_output=0,
        base_tex_id=base_tex,
        shadow_tex_id=-1,
        base_ramp_id=-1,
        spec_ramp_id=-1,
        highlight_tex_id=emis_tex,
        opacity_tex_id=-1,
        opacity_source=0,
        pbr_diffuse_roughness=0.0,
        pbr_metalness=0.0,
        pbr_spec_ior=1.5,
        pbr_subsurface=0.0,
        pbr_transmission=0.0,
        pbr_trans_color=(1.0, 1.0, 1.0),
        pbr_trans_depth=0.0,
        pbr_trans_scatter=(0.0, 0.0, 0.0),
        pbr_trans_scatter_aniso=0.0,
        pbr_trans_extra_rough=0.0,
        pbr_trans_tex_id=-1,
        pbr_sss_radius=(1.0, 1.0, 1.0),
        pbr_sss_scale=1.0,
        pbr_sss_aniso=0.0,
        pbr_sss_type=1,
        pbr_thin_walled=0,
        pbr_coat_weight=0.0,
        pbr_coat_roughness=0.1,
        pbr_coat_ior=1.5,
        pbr_coat_color=(1.0, 1.0, 1.0),
        pbr_sheen_weight=0.0,
        pbr_sheen_roughness=0.3,
        pbr_sheen_color=(1.0, 1.0, 1.0),
        pbr_scalar_opacity=1.0,
        pbr_alpha_cutout=0,
        normal_tex_id=-1,
        normal_strength=1.0,
        pbr_maps_tex_id=-1,
        rtx_base_uv_set=base_uv_set,
        rtx_detail_tex_id=detail_tex,
        rtx_detail_uv_set=detail_uv_set,
        rtx_detail_bm=detail_bm,
        rtx_detail_alpha=detail_alpha,
        rtx_proj_layers=rtx_proj_layers,
        source_kind='aiFlat',
        source_node=shader,
    )


def _extract_ai_mix_shader(shader, uv1_nodes=None, depth=0):
    """Extract Arnold aiMixShader blending two surface shaders via scalar, 2D mask, or DXR dynamic node."""
    if depth > 4:
        return None
    sh1, _ = _source_node(shader, 'shader1')
    sh2, _ = _source_node(shader, 'shader2')
    s1 = _extract_shader_node(sh1, uv1_nodes=uv1_nodes, include_maya_standard=True, depth=depth + 1) if sh1 else None
    s2 = _extract_shader_node(sh2, uv1_nodes=uv1_nodes, include_maya_standard=True, depth=depth + 1) if sh2 else None
    if s1 is None and s2 is None:
        return None
    if s1 is None:
        return s2
    if s2 is None:
        return s1

    mode = int(_get_float(shader, 'mode', 0.0))  # 0=blend, 1=add
    mix_src, mix_plug = _source_node(shader, 'mix')
    # Case 1: Dynamic DXR mix driver (samplerInfo.flippedNormal/facingRatio, aiAO, aiCurvature, aiNoise, projection)
    if mix_src and cmds.objExists(mix_src):
        m_proj = _extract_world_proj_chain(mix_src, out_plug=mix_plug)
        if m_proj is not None:
            out = dict(s1)
            layers = list(s1.get('rtx_proj_layers') or [])
            p_tex = _upload_texture_array(m_proj['arr'], ('wproj_mixshd', m_proj['sig']))
            out_lum = float(0.2126 * m_proj['outside_rgb'][0] + 0.7152 * m_proj['outside_rgb'][1] + 0.0722 * m_proj['outside_rgb'][2])
            s2_col = s2.get('base_color', (0.8, 0.8, 0.8))
            s2_tex = int(s2.get('base_tex_id', -1))
            if s2.get('base_weight', 1.0) <= 1e-4 and s2.get('emission_weight', 0.0) > 1e-4:
                s2_col = s2.get('emission_color', s2_col)
                s2_tex = int(s2.get('highlight_tex_id', s2_tex))
            layers.append(_make_world_proj_layer_tuple(
                mat16=m_proj['mat16'],
                color3=(1.0, 1.0, 1.0) if s2_tex >= 0 else s2_col,
                alpha=1.0,
                color_tex_id=s2_tex,
                proj_tex_id=p_tex,
                uv_mask_tex_id=m_proj['uv_mask_tex'],
                blend_mode=4 if mode == 1 else 1,  # Add or Over
                proj_is_alpha=True,
                clamp_outside=m_proj['clamp_outside'],
                invert_proj=False,
                target_channel=0,
                uv_mask_is_alpha=m_proj['uv_mask_is_alpha'],
                outside_val=out_lum,
                is_facing_ratio=bool(m_proj.get('is_facing_ratio', False)),
                dyn_flags=int(m_proj.get('dyn_flags', 0)),
            ))
            out['rtx_proj_layers'] = layers
            out['source_kind'] = 'aiMixShader'
            out['source_node'] = shader
            return out

    # Case 2 / 3: Scalar or 2D texture mask mix
    m_val, m_2d, m_sig = _eval_scalar_input(shader, 'mix', 0.5, depth=0)
    w = float(max(0.0, min(1.0, float(np.mean(m_2d)) if m_2d is not None else m_val)))
    if m_2d is None and mode == 0:
        if w <= 0.001:
            return s1
        if w >= 0.999:
            return s2

    out = dict(s1)
    def _lerp_f(k, default=0.0):
        v1 = float(s1.get(k, default))
        v2 = float(s2.get(k, default))
        return (v1 + v2 * w) if mode == 1 else (v1 * (1.0 - w) + v2 * w)
    def _lerp_rgb(k, default=(0.0, 0.0, 0.0)):
        c1 = s1.get(k, default)
        c2 = s2.get(k, default)
        if mode == 1:
            return tuple(float(c1[i] + c2[i] * w) for i in range(3))
        return tuple(float(c1[i] * (1.0 - w) + c2[i] * w) for i in range(3))

    # Blend baseColor (pixel-wise when mix is 2D or either shader has a 2D base texture)
    c1_c, c1_a, c1_s = _eval_color_input(sh1, 'baseColor' if cmds.attributeQuery('baseColor', n=sh1, ex=True) else 'color', s1.get('base_color', (0.8, 0.8, 0.8))) if sh1 else (s1.get('base_color', (0.8, 0.8, 0.8)), None, ('c1',))
    c2_c, c2_a, c2_s = _eval_color_input(sh2, 'baseColor' if cmds.attributeQuery('baseColor', n=sh2, ex=True) else 'color', s2.get('base_color', (0.8, 0.8, 0.8))) if sh2 else (s2.get('base_color', (0.8, 0.8, 0.8)), None, ('c2',))
    if m_2d is not None or c1_a is not None or c2_a is not None:
        th, tw = _max_hw(m_2d, c1_a, c2_a)
        a1 = _to_rgb_2d(c1_c, c1_a, th, tw)
        a2 = _to_rgb_2d(c2_c, c2_a, th, tw)
        wm = np.clip(_to_scalar_2d(w, m_2d, th, tw), 0.0, 1.0)[..., None]
        blended = np.ones((th, tw, 4), dtype=np.float32)
        blended[..., :3] = (a1 + a2 * wm) if mode == 1 else (a1 * (1.0 - wm) + a2 * wm)
        out['base_tex_id'] = _upload_texture_array(blended, ('aiMixShader_base', mode, c1_s, c2_s, m_sig))
        out['base_color'] = (1.0, 1.0, 1.0)
    else:
        out['base_color'] = _lerp_rgb('base_color', (0.8, 0.8, 0.8))
        out['base_tex_id'] = -1

    for fk, fd in (
        ('base_weight', 1.0), ('spec_weight', 1.0), ('spec_roughness', 0.2),
        ('emission_weight', 0.0), ('pbr_diffuse_roughness', 0.0), ('pbr_metalness', 0.0),
        ('pbr_spec_ior', 1.5), ('pbr_subsurface', 0.0), ('pbr_transmission', 0.0),
        ('pbr_coat_weight', 0.0), ('pbr_coat_roughness', 0.1), ('pbr_coat_ior', 1.5),
        ('pbr_sheen_weight', 0.0), ('pbr_sheen_roughness', 0.3), ('pbr_scalar_opacity', 1.0),
    ):
        out[fk] = _lerp_f(fk, fd)
    for ck, cd in (
        ('spec_color', (1.0, 1.0, 1.0)), ('emission_color', (0.0, 0.0, 0.0)),
        ('pbr_trans_color', (1.0, 1.0, 1.0)), ('pbr_coat_color', (1.0, 1.0, 1.0)),
        ('pbr_sheen_color', (1.0, 1.0, 1.0)),
    ):
        out[ck] = _lerp_rgb(ck, cd)
    out['source_kind'] = 'aiMixShader'
    out['source_node'] = shader
    return out


_axf_cache = {}


_async_look = 0

def _axf_preview(shader, path):
    import json
    import subprocess
    import tempfile
    import threading
    from . import arnold_external
    root = Path(cmds.pluginInfo('mtoa', q=True, path=True)).parent.parent
    scale = _get_float(shader, 'uvScale', 1.)
    key = (str(path), path.stat().st_mtime_ns, scale)
    if key in _axf_cache:
        state = _axf_cache[key]
        if state['pending']:
            state['nodes'].add(shader)
        return state['result']
    tmp = tempfile.TemporaryDirectory(prefix='ReaPencilAxF-')
    state = dict(temp=tmp, nodes={shader}, pending=True, result=None)
    _axf_cache[key] = state
    exe = Path(os.environ['MAYA_LOCATION'])/'bin'/'mayapy.exe'

    def complete(data):
        global _async_look
        if _axf_cache.get(key) is not state:
            return
        state.update(result=data, pending=False)
        if not data:
            cmds.warning('ReaPencil: AxF conversion did not produce a supported surface.')
            return
        _async_look += 1
        for node in state['nodes']:
            groups = _node_to_sgs.get(node, set()) & _active_sgs
            _dirty_sgs.update(groups)
            _dirty_sgs_full.update(groups)
        if _library is not None:
            mark_dirty()
            _schedule_vp_refresh()

    def decode():
        data = None
        try:
            subprocess.run([str(exe), '-I', str(arnold_external.__file__), str(root), str(path),
                            tmp.name, str(scale)], cwd=tmp.name, timeout=90, check=True,
                           creationflags=subprocess.CREATE_NO_WINDOW,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            data = json.loads((Path(tmp.name)/'surface.json').read_text(encoding='utf8'))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        utils.executeDeferred(complete, data)

    threading.Thread(target=decode, daemon=True).start()
    return None


def _external_surface(shader, nt, uv):
    from . import arnold_external
    from xml.etree.ElementTree import ParseError
    attr = 'axfFilePath' if nt == 'aiAxfShader' else 'materialXFilePath'
    raw = cmds.getAttr(shader+'.'+attr)
    if not raw:
        return None
    path = Path(cmds.workspace(expandName=os.path.expandvars(raw)))
    try:
        if not path.is_file():
            return None
        if nt == 'aiAxfShader':
            data = _axf_preview(shader, path)
        else:
            name = cmds.getAttr(shader+'.materialName') or ''
            data = arnold_external.materialx(path, name, path.stat().st_mtime_ns)
    except (OSError, ValueError, ParseError, KeyError):
        return None
    if data is None and nt != 'aiAxfShader':
        return None
    # Keep a bucket while decoding so completion only needs a material update.
    spec = _extract_standard_surface(shader, uv)
    spec['source_kind'] = nt
    for key,val in (data or {}).items():
        if key in spec:
            spec[key] = tuple(val) if isinstance(val,list) else val
    if data and data.get('image'):
        image = Path(data['image'])
        if image.is_file():
            arr = _read_image_path_rgba(str(image), 'Raw' if image.suffix.lower() in ('.exr','.tx','.hdr') else 'sRGB',
                                         _is_acescg_workspace())
            if arr is not None:
                spec['base_tex_id'] = _upload_texture_array(arr, ('external',str(image), image.stat().st_mtime_ns))
                spec['base_color'] = (1.,)*3
    return spec


def _layered_surface(shader, uv, depth):
    """Blend ordinary Arnold surface layers. Keep the lower layer's normal and lobe textures."""
    combined = None
    for i in range(1, 9):
        if not _get_bool(shader, f'enable{i}', i == 1):
            continue
        src, _ = _source_node(shader, f'input{i}')
        if not src:
            continue
        top = _extract_shader_node(src, uv, True, depth+1)
        if not top:
            continue
        mask, plug = _source_node(shader, f'mix{i}')
        w = 1. if mask else min(1., max(0., _get_float(shader, f'mix{i}', 1.)))
        if not mask and w <= 0.:
            continue
        if combined is None or (w == 1. and not mask):
            combined = dict(top)
            continue
        color = top['base_color']
        tex = top.get('base_tex_id', -1)
        if top.get('base_weight',1.) == 0. and top.get('emission_weight',0.) > 0.:
            color,tex = top['emission_color'],top.get('highlight_tex_id',-1)
        mask_id = -1
        mat = _IDENTITY_MAT16
        proj_tex = -1
        flags = 0
        if mask:
            proj = _extract_world_proj_chain(mask, out_plug=plug)
            if proj:
                mat = proj['mat16']
                flags = proj.get('dyn_flags',0)
                proj_tex = _upload_texture_array(proj['arr'], ('layer_mask',proj['sig']))
            else:
                const, mask_id = _resolve_source_color_and_tex(mask, plug)
                if mask_id < 0:
                    w = const[0]
        layer = _make_world_proj_layer_tuple(mat, color, w, tex, proj_tex, mask_id,
                    blend_mode=1, proj_is_alpha=bool(mask), uv_mask_is_alpha=plug=='outAlpha', dyn_flags=flags)
        combined['rtx_proj_layers'] = tuple(combined.get('rtx_proj_layers', ())) + (layer,)
        if not mask:
            for k in ('base_weight','spec_weight','spec_roughness','pbr_metalness','pbr_spec_ior',
                      'pbr_coat_weight','pbr_coat_roughness','pbr_transmission','pbr_subsurface'):
                if k in combined and k in top:
                    combined[k] += (top[k]-combined[k])*w
    if combined:
        combined.pop('_graph_records',None)
        combined.update(source_kind='aiLayerShader',source_node=shader)
    return combined


def _material_op(spec, op, color=(1., 1., 1.), params=(), alpha=1., tex=-1, aux=-1):
    # Append a modifier after the input graph. Opcodes match evaluateMaterial.
    layer = _make_world_proj_layer_tuple(tuple(params) + (0.,)*(16-len(params)),
        color, alpha, tex, aux, -1, dyn_flags=op << 24)
    spec['rtx_proj_layers'] = tuple(spec.get('rtx_proj_layers', ())) + (layer,)


def _arnold_surface(shader, nt, uv):
    spec = _extract_standard_surface(shader, uv)
    spec['source_kind'] = nt
    def value(attr, default=0.):
        return _get_float(shader, attr, default)
    if nt == 'aiOpenPBRSurface':
        if spec['opacity_tex_id'] < 0 and not _source_node(shader, 'geometryOpacity')[0]:
            spec['pbr_scalar_opacity'] = max(0., min(1., value('geometryOpacity', 1.)))
        # OpenPBR film thickness is in micrometres, the RTX film model uses nm.
        spec['pbr_thin_film_thickness'] *= 1000. * value('thinFilmWeight')
        abbe = value('transmissionDispersionAbbeNumber', 20.)
        spec['pbr_trans_dispersion'] = abbe if value('transmissionDispersionScale') > 0. else 0.
    elif nt == 'aiLambert':
        spec.update(spec_weight=0., spec_roughness=1.)
    elif nt == 'aiCarPaint' and value('flakeDensity') > 0.:
        col, tex = _resolve_color_and_tex(shader, 'flakeColor', (1.,)*3)
        _material_op(spec, 20, col, (value('flakeScale', .001), value('flakeDensity'),
                     value('flakeRoughness', .4), value('flakeCoordSpace')), .8, tex)
    elif nt == 'aiStandardHair':
        # Tinted, anisotropic surface approximation for polygon hair cards.
        pigment = max(0., min(.9999, value('melanin')))
        red = max(0., min(1., value('melaninRedness')))
        absorption = tuple((1.-pigment)**((1.-red)*e + red*r)
                           for e,r in zip((.42,.70,1.36),(.18,.43,1.15)))
        _material_op(spec, 26, absorption)
        spec['spec_anisotropy'] = .75
    elif nt == 'aiHair':
        tip, tex = _resolve_color_and_tex(shader, 'tipcolor', (1.,)*3)
        _material_op(spec, 24, tip, tex=tex)
        spec.update(spec_roughness=math.sqrt(2./(2.+max(0.,value('specGloss')))), spec_anisotropy=.75)
    elif nt == 'aiSkin':
        weights = [max(0.,value(k+'ScatterWeight')) for k in ('shallow','mid','deep')]
        total = max(sum(weights), 1e-6)
        radius = sum(w*value(k+'ScatterRadius') for w,k in zip(weights,('shallow','mid','deep')))/total
        spec['pbr_sss_radius'] = (radius,)*3
        spec['pbr_scalar_opacity'] *= value('opacity', 1.)
        if not any(_source_node(shader, k+'ScatterColor')[0] for k in ('shallow','mid','deep')):
            cols = [_get_rgb(shader,k+'ScatterColor',(1.,)*3) for k in ('shallow','mid','deep')]
            spec['shadow_color'] = tuple(sum(c[i]*w for w,c in zip(weights,cols))/total for i in range(3))
    elif nt == 'aiUtility':
        shade = int(value('shadeMode'))
        _material_op(spec, 25, params=(value('colorMode'), shade))
        if shade in (0,2):
            # Flat utility colors come from bCol in the GPU modifier.
            spec.update(base_weight=0., spec_weight=0., emission_weight=1., emission_color=(1.,)*3)
        elif shade in (1,3):
            spec['spec_weight'] = 0.
        elif shade == 5:
            spec['pbr_metalness'] = 1.
    return spec


def _arnold_special(shader, nt, uv, depth):
    def branch(attr):
        src, plug = _source_node(shader, attr)
        if src and cmds.nodeType(src) in _SURFACE_BRANCHES:
            child = _extract_shader_node(src, uv, True, depth+1)
            if child is not None:
                return dict(child)
        return _extract_ai_flat(shader, uv, attr)
    if nt == 'aiTwoSided':
        spec, back = branch('front'), branch('back')
        flat = back.get('base_weight',1.) == 0. and back.get('emission_weight',0.) > 0.
        color = back['emission_color' if flat else 'base_color']
        tex = back.get('highlight_tex_id' if flat else 'base_tex_id', -1)
        _material_op(spec, 23, color, (back.get('spec_roughness',.5),
                     back.get('pbr_metalness',0.), back.get('spec_weight',0.)), tex=tex)
        if spec['base_weight'] == 0. and spec['emission_weight'] > 0.:
            spec.update(base_color=spec['emission_color'], base_tex_id=spec['highlight_tex_id'],
                        emission_color=(1.,)*3, highlight_tex_id=-1)
    elif nt in ('aiRaySwitch','aiPassthrough','aiSwitch'):
        attr = {'aiRaySwitch':'camera','aiPassthrough':'passthrough'}.get(nt)
        spec = branch(attr or 'input%d' % int(_get_float(shader,'index',0)))
    elif nt == 'aiMatte':
        spec = _extract_ai_flat(shader, uv)
        op_tex_id, op_source, alpha_cutout, scalar_opacity = _opacity_channel(shader, lambda k: k)
        spec['opacity_tex_id'] = op_tex_id
        spec['opacity_source'] = op_source
        spec['alpha_cutout'] = alpha_cutout
        spec['pbr_scalar_opacity'] = scalar_opacity
    else:
        spec = _extract_ai_flat(shader,uv,'fillColor' if nt=='aiWireframe' else 'backgroundColor')
        bg, aux = spec['emission_color'], spec['highlight_tex_id']
        spec.update(emission_color=(1.,)*3, highlight_tex_id=-1)
        if nt == 'aiWireframe':
            c,t = _resolve_color_and_tex(shader,'lineColor',(0.,)*3)
            _material_op(spec,22,c,(*bg,float(_get_bool(shader,'rasterSpace',True)),
                         _get_float(shader,'lineWidth',1.)),tex=t,aux=aux)
        else:
            c,t = _resolve_color_and_tex(shader,'shadowColor',(0.,)*3)
            mode = _get_float(shader,'background',0)
            _material_op(spec,21,c,(*bg,mode),_get_float(shader,'shadowOpacity',1.),t,aux if mode else -1)
    spec.pop('_graph_records', None)
    spec.update(source_kind=nt,source_node=shader)
    return spec


_SURFACE_BRANCHES = set(_ARNOLD_EXTRA) | {'aiStandardSurface','aiFlat','aiMixShader','aiToon',
    'aiMatte','aiLayerShader','standardSurface','lambert','blinn','phong','phongE','surfaceShader'}


_osl_messages = {}
_osl_uploaded = {}
_osl_pending_generation = 0


def _osl_upload_runtime(rgba, node, output, key):
    # A stable slot per output avoids keeping one texture per slider move.
    slot = ('runtime_osl', node, output)
    tex = _upload_texture_array(rgba, slot, replace=_osl_uploaded.get(slot) != key)
    if tex >= 0:
        _osl_uploaded[slot] = key
    return tex


def _invalidate_osl_nodes(nodes):
    global _async_look
    if _library is None:
        return
    affected = set()
    for node in nodes:
        affected.update(_node_to_sgs.get(node, ()))
    affected.intersection_update(_active_sgs)
    if not affected:
        return
    _dirty_sgs.update(affected)
    _dirty_sgs_full.update(affected)
    _dirty_sgs_has_file.update(affected)
    _dirty_sgs_has_conn.update(affected)
    # No Maya attribute event is emitted when a worker finishes or an
    # external .osl file changes. The Live timer consumes this generation.
    _async_look += 1
    mark_dirty()
    _schedule_vp_refresh(16)


def _osl_notice(shader, message, warning=False):
    if _osl_messages.get(shader) == message:
        return
    _osl_messages[shader] = message
    if warning:
        cmds.warning(f'ReaPencil OSL [{shader}] {message}')
    if not cmds.about(batch=True):
        import html
        safe = html.escape(f'OSL · {shader} · {message}'[:155])
        def notify():
            if _osl_messages.get(shader) == message:
                try:
                    cmds.inViewMessage(amg=safe, pos='topCenter', fade=True, fadeStayTime=2500)
                except RuntimeError:
                    pass
        utils.executeDeferred(notify)


def _osl_upload_maya_texture(tex_node):
    """Upload a Maya `file` or Arnold `aiImage` node into the shared bindless GPU texture table (cached)."""
    if not tex_node or not cmds.objExists(tex_node):
        return -1
    path, cs, _ = _get_node_texture_path_and_cs(tex_node)
    if not path:
        return -1
    eff_path = _resolve_node_tile_path(tex_node, path)
    if not eff_path:
        return -1
    cache_key = ('osl_tex', eff_path, cs, _is_acescg_workspace())
    if cache_key in _tex_cache:
        return int(_tex_cache[cache_key][0])
    arr = _read_image_path_rgba(eff_path, cs, _is_acescg_workspace())
    if arr is None:
        return -1
    return int(_upload_texture_array(arr, cache_key))


def _osl_upload_maya_ramp(ramp_node):
    """Bake and upload a 1D LUT texture for Maya `ramp` or Arnold `aiRampRgb`/`aiRampFloat`."""
    if not ramp_node or not cmds.objExists(ramp_node):
        return -1
    nt = cmds.nodeType(ramp_node)
    try:
        entries = []
        if nt == 'ramp':
            idxs = cmds.getAttr(f'{ramp_node}.colorEntryList', multiIndices=True) or []
            for idx in idxs:
                pos = float(cmds.getAttr(f'{ramp_node}.colorEntryList[{idx}].position'))
                col = cmds.getAttr(f'{ramp_node}.colorEntryList[{idx}].color')[0]
                entries.append((pos, float(col[0]), float(col[1]), float(col[2])))
        elif nt in ('aiRampRgb', 'aiRampFloat'):
            idxs = cmds.getAttr(f'{ramp_node}.ramp', multiIndices=True) or []
            for idx in idxs:
                pos = float(cmds.getAttr(f'{ramp_node}.ramp[{idx}].ramp_Position'))
                if nt == 'aiRampFloat':
                    fv = float(cmds.getAttr(f'{ramp_node}.ramp[{idx}].ramp_FloatValue'))
                    entries.append((pos, fv, fv, fv))
                else:
                    col = cmds.getAttr(f'{ramp_node}.ramp[{idx}].ramp_Color')[0]
                    entries.append((pos, float(col[0]), float(col[1]), float(col[2])))
        if not entries:
            return -1
        entries.sort(key=lambda e: e[0])
        sig = ('osl_ramp_1d', nt, tuple((round(e[0], 5), round(e[1], 5), round(e[2], 5), round(e[3], 5)) for e in entries))
        if sig in _tex_cache:
            return int(_tex_cache[sig][0])
        t = np.linspace(0.0, 1.0, 256, dtype=np.float32)
        xp = np.array([e[0] for e in entries], dtype=np.float32)
        lut = np.ones((1, 256, 4), dtype=np.float32)
        for ch in range(3):
            fp = np.array([e[ch + 1] for e in entries], dtype=np.float32)
            lut[0, :, ch] = np.interp(t, xp, fp)
        return int(_upload_texture_array(lut, sig))
    except Exception:
        return -1


def _osl_bake_2d_graph(src_node, src_attr=None):
    """Evaluate a pure-2D Maya texture subgraph (layeredTexture, remapHsv, ramp, fractal, file, etc.)
    via ReaPencil's cached CPU compositor and upload it into the bindless GPU texture table.
    Returns `(tex_id, const_rgb, mean_rgb)`.
    """
    if not src_node or not cmds.objExists(src_node):
        return -1, None, None
    try:
        const_rgb, arr_2d, sig = _evaluate_color_source(src_node, out_plug=src_attr)
        if arr_2d is not None:
            tid = int(_upload_texture_array(arr_2d, ('tex2d', sig)))
            if 0 <= tid < UDIM_TEX_ID_BASE:
                mean_rgb = (
                    float(arr_2d[..., 0].mean()),
                    float(arr_2d[..., 1].mean()),
                    float(arr_2d[..., 2].mean()),
                )
                return tid, (1.0, 1.0, 1.0), mean_rgb
        if const_rgb is not None:
            c3 = (float(const_rgb[0]), float(const_rgb[1]), float(const_rgb[2]))
            return -1, c3, c3
    except Exception:
        pass
    return -1, None, None


def _extract_shader_node(shader, uv1_nodes=None, include_maya_standard=False, depth=0):
    if not shader or not cmds.objExists(shader):
        return None
    ntype = cmds.nodeType(shader)
    if depth > 5:
        return None
    if ntype in ('aiWriteFloat', 'aiWriteColor', 'aiWriteInt', 'aiWriteVector', 'aiWriteRgba'):
        from . import osl_scene_extract as _osl_ext
        unwrapped = _osl_ext.unwrap_shader_node(shader)
        if unwrapped and unwrapped != shader:
            return _extract_shader_node(unwrapped, uv1_nodes=uv1_nodes, include_maya_standard=include_maya_standard, depth=depth)
    if depth == 0 and ntype in (
        'aiMixShader', 'aiStandardSurface', 'aiOslShader', 'aiSwitch', 'aiBrushUnifiedShadow',
        'aiMatte', 'aiFlat', 'aiToon', 'aiCarPaint', 'aiStandardHair', 'aiWireframe',
        'aiShadowMatte', 'aiLayerShader', 'aiTwoSided', 'aiRaySwitch', 'aiPassthrough',
    ):
        from . import osl_runtime
        try:
            from . import osl_scene_extract as _osl_ext
            osl_chain = _osl_ext.extract_osl_chain(
                shader,
                tex_uploader=_osl_upload_maya_texture,
                ramp_uploader=_osl_upload_maya_ramp,
                graph_tex_baker=_osl_bake_2d_graph,
            )
            if shader in _osl_messages and osl_chain:
                _osl_notice(shader, 'Updated')
        except osl_runtime.Pending as exc:
            global _osl_pending_generation
            _osl_pending_generation += 1
            _osl_notice(shader, f'{exc} · Compiling…')
            osl_chain = None
        except osl_runtime.SceneRequired as exc:
            _osl_notice(shader, f'OSL scene evaluation unavailable in preview · {exc}', True)
            osl_chain = None
        except Exception as exc:
            _osl_notice(shader, str(exc), True)
            osl_chain = None
        if osl_chain is not None:
            base_sh = osl_chain.get('base_shader')
            base_spec = None
            toon_ovr = osl_chain.get('toon_base_override')
            if toon_ovr:
                pig_src, matte_src = toon_ovr
                if pig_src and cmds.objExists(pig_src):
                    pnt = cmds.nodeType(pig_src)
                    if pnt == 'aiLayerRgba':
                        base_spec = _extract_layered_toon(pig_src, allow_flat=True, matte_node=matte_src, uv1_nodes=uv1_nodes)
                    elif pnt == 'aiToon':
                        base_spec = _extract_direct_aitoon(pig_src)
            if base_spec is None and base_sh and cmds.objExists(base_sh) and cmds.nodeType(base_sh) != 'aiOslShader':
                base_spec = _extract_shader_node(base_sh, uv1_nodes=uv1_nodes, include_maya_standard=True, depth=depth + 1)
            if base_spec is None:
                base_spec = dict(
                    toon_mode=2,
                    base_weight=0.0,
                    base_color=(0.0, 0.0, 0.0),
                    indirect_diffuse=0.0,
                    shadow_color=(0.0, 0.0, 0.0),
                    shadow_mix=0.0,
                    shadow_invert=0,
                    spec_weight=0.0,
                    spec_color=(1.0, 1.0, 1.0),
                    spec_roughness=0.5,
                    highlight_mix=0.0,
                    rim_weight=0.0,
                    rim_color=(1.0, 1.0, 1.0),
                    rim_width=0.2,
                    rim_tint=0.0,
                    emission_weight=1.0,
                    emission_color=(1.0, 1.0, 1.0),
                    clamp_output=0,
                    base_tex_id=-1,
                    shadow_tex_id=-1,
                    base_ramp_id=-1,
                    spec_ramp_id=-1,
                    pbr_scalar_opacity=1.0,
                )
            if base_spec.get('toon_mode', 2) not in (0, 1):
                base_spec['toon_mode'] = 2
            if base_spec.get('toon_mode', 2) == 2:
                try:
                    base_spec.update(_osl_ext.evaluate_pbr_channels(osl_chain, _OSL_GI_FALLBACK_CACHE))
                except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                    _osl_notice(shader, f'Indirect OSL · {exc}', True)
            if osl_chain.get('binding_flags', 0) & 2:
                base_spec['opacity_tex_id'] = 0x20000000
                base_spec['pbr_scalar_opacity'] = 1.0
            base_spec['_osl_chain'] = osl_chain
            base_spec['osl_sig'] = osl_chain['signature']
            base_spec['source_kind'] = 'aiOslShader'
            base_spec['source_node'] = shader
            return base_spec
        if ntype == 'aiOslShader' and shader in _osl_messages:
            # Keep the SG in the active set so the worker can wake this material.
            return dict(source_kind=ntype, source_node=shader, toon_mode=2,
                        base_weight=0.0, base_color=(0.0, 0.0, 0.0), spec_weight=0.0,
                        emission_weight=1.0, emission_color=(0.18, 0.18, 0.18))
    if ntype in ('aiAxfShader','aiMaterialXShader'):
        return _external_surface(shader, ntype, uv1_nodes)
    if ntype in _ARNOLD_FIELDS:
        return _arnold_surface(shader, ntype, uv1_nodes)
    if ntype in _ARNOLD_EXTRA:
        return _arnold_special(shader, ntype, uv1_nodes, depth)
    if ntype == 'aiToon':
        return _extract_direct_aitoon(shader)
    if ntype == 'aiStandardSurface':
        return _extract_standard_surface(shader, uv1_nodes=uv1_nodes)
    if ntype == 'aiStandardVolume':
        return _extract_standard_volume(shader)
    if ntype == 'aiFlat':
        return _extract_ai_flat(shader, uv1_nodes=uv1_nodes)
    if ntype == 'aiMixShader':
        return _extract_ai_mix_shader(shader, uv1_nodes=uv1_nodes, depth=depth)
    if ntype in ('lambert', 'blinn', 'phong', 'phongE', 'standardSurface', 'surfaceShader'):
        return _extract_maya_standard_shader(shader, ntype, uv1_nodes=uv1_nodes)
    if ntype == 'aiMatte':
        col_src, _ = _source_node(shader, 'color')
        if col_src and cmds.nodeType(col_src) == 'aiLayerRgba':
            return _extract_layered_toon(col_src, allow_flat=True, matte_node=shader, uv1_nodes=uv1_nodes)
        if col_src and cmds.nodeType(col_src) == 'aiToon':
            return _extract_direct_aitoon(col_src)
        return _arnold_special(shader, ntype, uv1_nodes, depth)
    if ntype == 'aiLayerRgba':
        return _extract_layered_toon(shader, allow_flat=True, uv1_nodes=uv1_nodes)
    if ntype == 'aiLayerShader':
        return _extract_layer_shader(shader) or _layered_surface(shader, uv1_nodes, depth)
    # Direct diagnostic/procedural node plugged into shadingEngine (e.g. aiAmbientOcclusion, aiCurvature, checker)
    if ntype in ('aiAmbientOcclusion', 'aiCurvature', 'aiTriplanar', 'aiNoise', 'aiCellNoise'):
        d_proj = _extract_world_proj_chain(shader)
        if d_proj is not None:
            p_tex = _upload_texture_array(d_proj['arr'], ('wproj_direct_shd', d_proj['sig']))
            layer = _make_world_proj_layer_tuple(
                mat16=d_proj['mat16'], color3=(1.0, 1.0, 1.0), alpha=1.0,
                color_tex_id=-1, proj_tex_id=p_tex, uv_mask_tex_id=d_proj['uv_mask_tex'],
                blend_mode=0, proj_is_alpha=False,
                clamp_outside=d_proj['clamp_outside'], invert_proj=False,
                target_channel=0, uv_mask_is_alpha=d_proj['uv_mask_is_alpha'],
                outside_val=0.0, is_facing_ratio=bool(d_proj.get('is_facing_ratio', False)),
                dyn_flags=int(d_proj.get('dyn_flags', 0)),
            )
            spec = _extract_ai_flat(shader, uv1_nodes=uv1_nodes)
            spec['base_color'] = (1.0, 1.0, 1.0)
            spec['base_tex_id'] = -1
            spec['emission_color'] = (1.0, 1.0, 1.0)
            spec['highlight_tex_id'] = -1
            spec['rtx_proj_layers'] = [layer]
            spec['source_kind'] = ntype
            return spec
    # General fallback: unwrap unknown third-party C++ Arnold shader wrapper nodes (e.g. custom closure mixers)
    try:
        from . import osl_scene_extract as _osl_ext
        unwrapped = _osl_ext.unwrap_shader_node(shader)
        if unwrapped and unwrapped != shader:
            return _extract_shader_node(unwrapped, uv1_nodes=uv1_nodes, include_maya_standard=include_maya_standard, depth=depth + 1)
    except Exception:
        pass
    return None


def extract_shading_engine(sg, uv1_nodes=None, include_maya_standard=False):
    """Inspect a shadingEngine and return a toon/PBR/Volume Arnold material spec dict, or None if non-Arnold."""
    # Check Arnold / Maya volume shader first (Maya Assign New Material -> aiStandardVolume connects SG.volumeShader!)
    vol_shd, _ = _source_node(sg, 'aiVolumeShader', 'volumeShader')
    if vol_shd and cmds.objExists(vol_shd) and cmds.nodeType(vol_shd) == 'aiStandardVolume':
        return _extract_standard_volume(vol_shd)
    shader, _ = _source_node(sg, 'aiSurfaceShader', 'ai_surface_shader')
    if not shader:
        cand, _ = _source_node(sg, 'surfaceShader')
        allowed = _ARNOLD_EXTRA + (
            'aiToon', 'aiStandardSurface', 'aiStandardVolume', 'aiFlat', 'aiMixShader',
            'aiMatte', 'aiLayerRgba', 'aiLayerShader',
            'aiOslShader', 'aiBrushUnifiedShadow', 'aiWriteFloat', 'aiWriteColor', 'aiWriteInt', 'aiWriteVector', 'aiWriteRgba',
            'aiAmbientOcclusion', 'aiCurvature', 'aiTriplanar', 'aiNoise', 'aiCellNoise',
        )
        if include_maya_standard:
            allowed = allowed + ('lambert', 'blinn', 'phong', 'phongE', 'standardSurface', 'surfaceShader')
        if cand:
            if cmds.nodeType(cand) in allowed:
                shader = cand
            else:
                try:
                    from . import osl_scene_extract as _osl_ext
                    unw = _osl_ext.unwrap_shader_node(cand)
                    if unw and unw != cand and cmds.nodeType(unw) in allowed:
                        shader = cand
                except Exception:
                    pass
    if not shader or not cmds.objExists(shader):
        return None
    return _compile_material(sg, shader, uv1_nodes, include_maya_standard, {})


def _face_ranges(mesh_path, face_indices):
    if len(face_indices) == 0:
        return []
    indices = np.sort(np.asarray(face_indices, dtype=np.int32))
    starts = np.r_[0, np.flatnonzero(np.diff(indices) > 1) + 1]
    ends = np.r_[starts[1:] - 1, len(indices) - 1]
    return [f'{mesh_path}.f[{indices[a]}:{indices[b]}]' for a, b in zip(starts, ends)]


_UNWATCHABLE_NODE_TYPES = frozenset((
    'shadingEngine', 'materialInfo', 'lightLinker', 'partition',
    'colorManagementGlobals', 'defaultColorMgtGlobals', 'defaultRenderGlobals',
    'defaultTextureList', 'defaultShaderList', 'nodeGraphEditorInfo',
    'uvChooser', 'time', 'hyperLayout', 'displayLayer', 'renderLayer',
))
_UNWATCHABLE_SET_NAMES = frozenset(('defaultObjectSet', 'defaultLightSet'))


def _forget_deleted_groups(candidates):
    """Retire missing graphs after a committed edit, retaining stable native slots."""
    # Never run this in a connection callback. Undo may disconnect a live
    # shadingEngine and reconnect it to a different surface within the command.
    removed = {sg for sg in candidates if not cmds.objExists(sg)}
    if not removed:
        return
    for key in tuple(_sg_spec_cache):
        if key[0] in removed:
            del _sg_spec_cache[key]
    for pending in (_active_sgs, _dirty_sgs, _dirty_sgs_full, _dirty_sgs_has_file, _dirty_sgs_has_conn):
        pending.difference_update(removed)
    for sg in removed:
        for state in (_last_sg_uv1_nodes, _channel_edits, _edited_plugs, _animated_sg_inputs,
                      _vertex_ramp_targets):
            state.pop(sg, None)
        for graph, reverse in ((_sg_upstream, _node_to_sgs), (_sg_xform_drivers, _xform_to_sgs)):
            for node in graph.pop(sg, ()):
                groups = reverse.get(node)
                if groups:
                    groups.discard(sg)
                    if not groups:
                        del reverse[node]


def _register_sg_upstream(sg):
    """Replace this SG's dependencies only after a complete traversal.

    Uses explicit incoming-plug BFS via OpenMaya 2 instead of MItDependencyGraph so dynamic
    pass-through attributes on Maya `network` / `objectSet` / `aiOslShader` nodes (e.g. Brush
    Studio `Postbox_Settings.HatchDirection <- BS_HatchDirection.output <- Postal_SunShape.worldMatrix`)
    and ancestor DAG transforms of shader-driving lights / `place3dTexture` nodes are always tracked.
    """
    upstream = set()
    xform_drivers = set()
    animated = set()
    dep = _om_dep(sg)
    if dep is None:
        return
    try:
        root_obj = dep.object()
        visited = set()
        queue = [root_obj]

        def _watch_if_allowed(obj, fn, un):
            if fn.typeName in _TOON_NODE_TYPES or (
                fn.typeName not in _UNWATCHABLE_NODE_TYPES
                and not (fn.typeName == 'objectSet' and un in _UNWATCHABLE_SET_NAMES)
            ):
                _watch_single_obj(obj)

        def _enqueue_dag_ancestors(dag_obj):
            if not dag_obj.hasFn(om.MFn.kDagNode):
                return
            try:
                path = om.MDagPath.getAPathTo(dag_obj)
            except RuntimeError:
                return
            if dag_obj.hasFn(om.MFn.kTransform):
                tfn = om.MFnDependencyNode(dag_obj)
                xform_drivers.add(tfn.name())
            while path.length() > 1:
                try:
                    path.pop()
                    anc_obj = path.node()
                    if not anc_obj.hasFn(om.MFn.kTransform):
                        continue
                    afn = om.MFnDependencyNode(anc_obj)
                    aname = afn.name()
                    upstream.add(aname)
                    xform_drivers.add(aname)
                    _watch_if_allowed(anc_obj, afn, aname)
                    ah = om.MObjectHandle(anc_obj).hashCode()
                    if ah not in visited:
                        queue.append(anc_obj)
                except RuntimeError:
                    break

        while queue:
            obj = queue.pop()
            h = om.MObjectHandle(obj).hashCode()
            if h in visited:
                continue
            visited.add(h)
            fn = om.MFnDependencyNode(obj)
            nt = fn.typeName
            un = fn.name()
            is_root_sg = obj.hasFn(om.MFn.kShadingEngine)
            if not is_root_sg:
                if obj.hasFn(om.MFn.kShape) and not obj.hasFn(om.MFn.kLight) and nt not in ('place3dTexture', 'locator'):
                    continue
                if nt in _UNWATCHABLE_NODE_TYPES or (nt == 'objectSet' and un in _UNWATCHABLE_SET_NAMES):
                    continue
            upstream.add(un)
            if nt.startswith('animCurveT'):
                try:
                    for dplug in fn.findPlug('output', False).destinations():
                        dest = om.MFnDependencyNode(dplug.node()).name()
                        attr = dplug.partialName(useLongNames=True).split('[')[0]
                        animated.add((dest, attr))
                except RuntimeError:
                    pass
                continue
            _watch_if_allowed(obj, fn, un)
            if obj.hasFn(om.MFn.kLight) or nt in ('place3dTexture', 'locator'):
                _enqueue_dag_ancestors(obj)
            try:
                conns = fn.getConnections()
            except RuntimeError:
                continue
            for plug in conns:
                if not plug.isDestination:
                    continue
                try:
                    dest_attr = plug.partialName(useLongNames=True).split('.')[0].split('[')[0]
                except RuntimeError:
                    continue
                if is_root_sg:
                    if dest_attr not in _SG_SHADER_PLUGS:
                        continue
                elif dest_attr in _UPSTREAM_IGNORED_DEST_ATTRS:
                    continue
                src_plug = plug.source()
                if src_plug.isNull:
                    continue
                src_obj = src_plug.node()
                sh = om.MObjectHandle(src_obj).hashCode()
                try:
                    src_attr = src_plug.partialName(useLongNames=True).split('.')[0].split('[')[0]
                except RuntimeError:
                    src_attr = ''
                if src_obj.hasFn(om.MFn.kDagNode) and src_attr in _XFORM_DRIVER_ATTRS:
                    _enqueue_dag_ancestors(src_obj)
                if sh not in visited:
                    queue.append(src_obj)
    except Exception:
        return
    for name in _sg_upstream.get(sg, set()) - upstream:
        groups = _node_to_sgs.get(name)
        if groups:
            groups.discard(sg)
            if not groups:
                del _node_to_sgs[name]
    for name in upstream:
        _node_to_sgs.setdefault(name, set()).add(sg)
    _sg_upstream[sg] = upstream
    for name in _sg_xform_drivers.get(sg, set()) - xform_drivers:
        groups = _xform_to_sgs.get(name)
        if groups:
            groups.discard(sg)
            if not groups:
                del _xform_to_sgs[name]
    for name in xform_drivers:
        _xform_to_sgs.setdefault(name, set()).add(sg)
    _sg_xform_drivers[sg] = xform_drivers
    inputs = {(node, attr) for node, attr in animated if node in upstream}
    if inputs:
        _animated_sg_inputs[sg] = inputs
    else:
        _animated_sg_inputs.pop(sg, None)


_vertex_ramp_targets = {}


def _step_ramps(root):
    """Find discrete, input-driven Arnold color ramps above an emission texture."""
    seen, stack = set(), [root]
    while stack and len(seen) < 256:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        kind = cmds.nodeType(node)
        if kind == 'aiRampRgb' and int(_get_float(node, 'type', 0)) == 0:
            attr = 'ramp' if _attr_exists(node, 'ramp') else 'aiRamp'
            items = []
            for i in cmds.getAttr(f'{node}.{attr}', multiIndices=True) or ():
                key = f'{attr}[{i}].'
                p = _get_float(node, key + attr + '_Position', _get_float(node, key + 'aiRampp'))
                rgb = _get_rgb(node, key + attr + '_Color', _get_rgb(node, key + 'aiRampcv'))
                interp = _get_float(node, key + attr + '_Interp', _get_float(node, key + 'aiRampi', 1))
                items.append((p, rgb, interp))
            items.sort()
            if (2 <= len(items) <= 4 and all(it[2] == 0 for it in items[:-1])
                    and all(0 <= a[0] < b[0] <= 1 for a, b in zip(items, items[1:]))):
                yield node, items
        if kind not in ('file', 'aiImage', 'aiUserDataColor', 'place2dTexture', 'transform'):
            stack.extend(cmds.listConnections(node, source=True, destination=False) or ())


_BAND_MIP_FLAG = 0x10000000


def _band_opacity_file(shader):
    """Recognize a common file alpha, optionally passed through a unit multiply."""
    src, plug = _source_node(shader, 'opacity')
    if not src:
        channels = {_source_node(shader, 'opacity' + ch) for ch in 'RGB'}
        if len(channels) != 1:
            return None
        src, plug = channels.pop()
    if src and _om_type(src) == 'multiplyDivide' and plug in ('outputX', 'outputY', 'outputZ'):
        suffix = plug[-1]
        if (_get_float(src, 'operation', 1.) != 1. or _source_node(src, 'input2' + suffix)[0]
                or _get_float(src, 'input2' + suffix, 1.) != 1.):
            return None
        src, plug = _source_node(src, 'input1' + suffix)
    if (src and plug == 'outAlpha' and _om_type(src) == 'file'
            and not _get_bool(src, 'alphaIsLuminance', False)
            and not _get_bool(src, 'invert', False)
            and _get_float(src, 'alphaGain', 1.) == 1.
            and _get_float(src, 'alphaOffset', 0.) == 0.):
        return src
    return None


def _band_mip_inputs(shader, cache, size):
    """Find coverage shared by the cutout and its raw color texture."""
    if size < 4 or size & (size - 1):
        return None
    mask = _band_opacity_file(shader)
    if not mask:
        return None
    path, space, tiles = _get_node_texture_path_and_cs(mask)
    # The PNG decoder supplies straight RGB. Other formats can already be associated.
    if tiles or not path or space not in ('raw', 'utility - raw') or not path.lower().endswith('.png'):
        return None
    matched = None
    nodes = {key[0] for key in cache}
    for (node, output), (_, image, sig) in cache.items():
        if output != 'outColor' or _om_type(node) != 'file':
            continue
        if image is None or image.shape != (size, size, 4):
            return None
        other, cs, udim = _get_node_texture_path_and_cs(node)
        if udim:
            return None
        if node == mask or (other and cs == space and os.path.normcase(os.path.normpath(other)) ==
                            os.path.normcase(os.path.normpath(path))
                            and _get_place2d_params(node) == _get_place2d_params(mask)):
            consumers = cmds.listConnections(node + '.outColor', source=False, destination=True) or ()
            if nodes.intersection(consumers) and np.any(image[..., 3] < 1.):
                matched = (image[..., 3:4], sig)
    return matched


def _band_mip_atlas(image, coverage):
    """Integrate scene-linear emission over the footprint of each smaller texel."""
    size = image.shape[0]
    if coverage.shape != (size, size, 1) or image.shape != (size, size, 4):
        return None
    atlas = np.zeros((size, size + size // 2, 4), dtype=np.float32)
    # At full resolution the cutout ray already tests this exact texel.
    atlas[:size, :size] = image
    # Color ramps may include a non-linear transfer function. Applying coverage
    # before that function would raise the coverage to its exponent as well.
    radiance = image[..., :3] * np.clip(coverage, 0., 1.)
    n = size
    while n > 1:
        y = size - n
        n //= 2
        radiance = (radiance[::2, ::2] + radiance[1::2, ::2] +
                    radiance[::2, 1::2] + radiance[1::2, 1::2]) * .25
        atlas[y:y+n, size:size+n, :3] = radiance
        atlas[y:y+n, size:size+n, 3] = 1.
    return atlas


def _band_textures(root, plug, ramp, items, shader=None):
    """Bake each plateau independently, including all color transforms and UV detail."""
    global _sync_eval_cache, _in_sync_eval, _preview_cpu, _subgraph_cache
    previous = _sync_eval_cache, _in_sync_eval, _preview_cpu, _subgraph_cache
    textures = []
    try:
        _in_sync_eval, _preview_cpu = True, False
        _subgraph_cache = PixelCache(192 * _MIB, array_index=1)
        allow_mips = (shader and hasattr(_library, 'rp_toon_supports_band_mips')
                      and _active_udim_tile is None)
        originals, atlases = [], {}
        inputs = None
        for _, color, _ in items:
            # The ramp is a uniform at this level. Never leak the temporary
            # node result into the general CPU texture or material cache.
            _sync_eval_cache = {(ramp, '*'): (color, None, ('vertex_band', color))}
            rgb, image, signature = _evaluate_color_source(root, out_plug=plug)
            if image is None:
                image = np.array([[(*rgb, 1.)]], dtype=np.float32)
            originals.append((image, signature))
            if allow_mips and image.shape[0] == image.shape[1]:
                try:
                    if len(originals) == 1:
                        inputs = _band_mip_inputs(shader, _sync_eval_cache, image.shape[0])
                    if inputs and signature not in atlases:
                        atlas_key = ('vertex_band_mips', 'linear', signature, inputs[1])
                        if atlas_key in _tex_cache:
                            # The upload helper returns the resident slot before reading the array.
                            atlases[signature] = (image, atlas_key)
                        else:
                            atlas = _band_mip_atlas(image, inputs[0])
                            if atlas is not None:
                                atlases[signature] = (atlas, atlas_key)
                except (RuntimeError, TypeError, ValueError):
                    allow_mips = False
        # All plateaus must use the same filtering model.
        use_mips = allow_mips and all(sig in atlases for _, sig in originals)
        for image, signature in originals:
            if use_mips:
                image, key = atlases[signature]
            else:
                key = ('vertex_band_map', signature)
            tex = _upload_texture_array(image, key)
            if tex < 0:
                return []
            textures.append(tex | _BAND_MIP_FLAG if use_mips else tex)
        return textures
    finally:
        _sync_eval_cache, _in_sync_eval, _preview_cpu, _subgraph_cache = previous


def _bind_vertex_ramp(sg, spec, targets):
    # Interpolated secondary UVs are used only on unlit, single-UV PBR graphs.
    if targets:
        _vertex_ramp_targets.pop(sg, None)
    if (spec.get('toon_mode') != 2 or spec.get('emission_weight', 0) <= 0
            or spec.get('base_weight', 1) > 1.e-4 or spec.get('spec_weight', 1) > 1.e-4
            or spec.get('highlight_tex_id', -1) < 0 or spec.get('rtx_proj_layers')
            or spec.get('rtx_base_uv_set') or spec.get('rtx_detail_uv_set')
            or spec.get('disp_tex_id', -1) >= 0 or spec.get('_osl_binding_idx', -1) >= 0
            or not hasattr(_library, 'rp_toon_set_last_bucket_vertex_ramp')):
        return
    paths = targets.splitlines() if targets else _vertex_ramp_targets.get(sg)
    if not paths or any('.f[' in path for path in paths):
        return
    shader = spec.get('_channel_owner') or spec.get('source_node')
    root, plug = _source_node(shader, 'emissionColor')
    if not root or cmds.nodeType(root) in ('file', 'aiImage'):
        return
    from .vertex_field import compile_fields
    import sys
    for ramp, items in _step_ramps(root):
        compiled = compile_fields(sys.modules[__name__], ramp, paths)
        if not compiled:
            continue
        names, rows = compiled
        rows = np.ascontiguousarray(rows, dtype=np.float32)
        if (not 1 <= len(names) <= 8 or rows.shape != (len(paths), 1+6*len(names))
                or not np.isfinite(rows).all() or _next_tex_id + len(items) >= UDIM_TEX_ID_BASE):
            cmds.warning(f'ReaPencil: invalid vertex field or texture limit for {sg}, using emission map')
            continue
        maps = _band_textures(root, plug, ramp, items, shader)
        if len(set(maps)) < 2:
            continue
        fn = _library.rp_toon_set_last_bucket_vertex_ramp
        fn.argtypes = [c.c_char_p, c.c_char_p, c.c_int, c.c_int, c.c_void_p,
                       c.POINTER(c.c_float), c.POINTER(c.c_int), c.c_int]
        fn.restype = c.c_int
        levels = (c.c_float * 3)(*(p for p, _, _ in items[1:]))
        if fn('\n'.join(names).encode('utf-8'), '\n'.join(paths).encode('utf-8'),
              len(names), len(paths), rows.ctypes.data, levels, (c.c_int * 4)(*maps), len(maps)):
            _vertex_ramp_targets[sg] = paths
            return
        cmds.warning(f'ReaPencil: vertex ramp was rejected for {sg}, using emission map')


def _push_bucket_to_cpp(sg, spec, targets_str):
    """Upload one bucket's material parameters (and targets when not in in-place material edit mode)."""
    f3 = c.c_float * 3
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
        targets_str.encode('utf-8'),
    )
    if not ok:
        return False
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
    if int(spec['toon_mode']) == 2 and hasattr(_library, 'rp_toon_set_last_bucket_pbr'):
        _library.rp_toon_set_last_bucket_pbr(
            float(spec.get('pbr_diffuse_roughness', 0.0)),
            float(spec.get('pbr_metalness', 0.0)),
            float(spec.get('pbr_spec_ior', 1.5)),
            float(spec.get('pbr_subsurface', 0.0)),
            float(spec.get('pbr_coat_weight', 0.0)),
            float(spec.get('pbr_coat_roughness', 0.1)),
            float(spec.get('pbr_coat_ior', 1.5)),
            f3(*spec.get('pbr_coat_color', (1.0, 1.0, 1.0))),
            float(spec.get('pbr_sheen_weight', 0.0)),
            float(spec.get('pbr_sheen_roughness', 0.3)),
            f3(*spec.get('pbr_sheen_color', (1.0, 1.0, 1.0))),
            float(spec.get('pbr_scalar_opacity', 1.0)),
            int(spec.get('pbr_alpha_cutout', 0)),
            int(spec.get('normal_tex_id', -1)),
            float(spec.get('normal_strength', 1.0)),
            int(spec.get('pbr_maps_tex_id', -1)),
        )
    if int(spec['toon_mode']) in (1, 2) and hasattr(_library, 'rp_toon_set_last_bucket_rtx_detail'):
        if int(spec['toon_mode']) == 2 or int(spec.get('rtx_base_uv_set', 0)) != 0:
            _library.rp_toon_set_last_bucket_rtx_detail(
                int(spec.get('rtx_base_uv_set', 0)),
                int(spec.get('rtx_detail_tex_id', -1)),
                int(spec.get('rtx_detail_uv_set', 0)),
                int(spec.get('rtx_detail_bm', 1)),
                float(spec.get('rtx_detail_alpha', 1.0)),
            )
    if int(spec['toon_mode']) == 2 and hasattr(_library, 'rp_toon_set_last_bucket_pbr_trans_sss'):
        _library.rp_toon_set_last_bucket_pbr_trans_sss(
            float(spec.get('pbr_transmission', 0.0)),
            f3(*spec.get('pbr_trans_color', (1.0, 1.0, 1.0))),
            float(spec.get('pbr_trans_depth', 0.0)),
            f3(*spec.get('pbr_trans_scatter', (0.0, 0.0, 0.0))),
            float(spec.get('pbr_trans_scatter_aniso', 0.0)),
            float(spec.get('pbr_trans_extra_rough', 0.0)),
            int(spec.get('pbr_trans_tex_id', -1)),
            f3(*spec.get('pbr_sss_radius', (1.0, 1.0, 1.0))),
            float(spec.get('pbr_sss_scale', 1.0)),
            float(spec.get('pbr_sss_aniso', 0.0)),
            int(spec.get('pbr_sss_type', 1)),
            int(spec.get('pbr_thin_walled', 0)),
        )
    if int(spec['toon_mode']) == 2 and hasattr(_library, 'rp_toon_set_last_bucket_pbr_optics'):
        _library.rp_toon_set_last_bucket_pbr_optics(
            float(spec.get('pbr_thin_film_thickness', 0.0)),
            float(spec.get('pbr_thin_film_ior', 1.5)),
            float(spec.get('pbr_trans_dispersion', 0.0)),
        )
    if hasattr(_library, 'rp_toon_set_last_bucket_displacement'):
        _library.rp_toon_set_last_bucket_displacement(
            int(spec.get('disp_tex_id', -1)),
            float(spec.get('disp_scale', 0.0)),
            int(spec.get('disp_mode', 0)),
        )
    if hasattr(_library, 'rp_toon_set_last_bucket_osl'):
        _library.rp_toon_set_last_bucket_osl(int(spec.get('_osl_binding_idx', -1)))
    if int(spec['toon_mode']) in (1, 2) and hasattr(_library, 'rp_toon_set_last_bucket_rtx_proj_extras'):
        proj_layers = spec.get('rtx_proj_layers') or ()
        n_pl = len(proj_layers)
        if n_pl > 0:
            mats_flat = (c.c_float * (16 * n_pl))()
            cols_flat = (c.c_float * (3 * n_pl))()
            alps_flat = (c.c_float * n_pl)()
            ctex_flat = (c.c_int * n_pl)()
            ptex_flat = (c.c_int * n_pl)()
            umsk_flat = (c.c_int * n_pl)()
            flgs_flat = (c.c_uint * n_pl)()
            outs_flat = (c.c_float * n_pl)()
            for i_pl, pl in enumerate(proj_layers):
                m16, c3, alp, cti, pti, umi, flg, ov = pl
                for k_m in range(16):
                    mats_flat[i_pl * 16 + k_m] = float(m16[k_m])
                cols_flat[i_pl * 3 + 0] = float(c3[0])
                cols_flat[i_pl * 3 + 1] = float(c3[1])
                cols_flat[i_pl * 3 + 2] = float(c3[2])
                alps_flat[i_pl] = float(alp)
                ctex_flat[i_pl] = int(cti)
                ptex_flat[i_pl] = int(pti)
                umsk_flat[i_pl] = int(umi)
                flgs_flat[i_pl] = int(flg)
                outs_flat[i_pl] = float(ov)
            _library.rp_toon_set_last_bucket_rtx_proj_extras(
                int(spec.get('pbr_coat_tex_id', -1)),
                int(spec.get('pbr_trans_proj_local_idx', -1)),
                n_pl,
                mats_flat, cols_flat, alps_flat, ctex_flat, ptex_flat, umsk_flat, flgs_flat, outs_flat,
            )
        else:
            _library.rp_toon_set_last_bucket_rtx_proj_extras(
                int(spec.get('pbr_coat_tex_id', -1)),
                -1, 0,
                None, None, None, None, None, None, None, None,
            )
    try:
        _bind_vertex_ramp(sg, spec, targets_str)
    except Exception as exc:
        cmds.warning(f'ReaPencil: vertex ramp fallback for {sg}: {exc}')
    return True


_last_cpp_sync_sig = None


def _reset_cpp_sync_sig():
    global _last_cpp_sync_sig, _members_waiting_for_panel
    _members_waiting_for_panel = False
    _preview_members.clear()
    _last_cpp_sync_sig = None


def _spec_sig(spec):
    return tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in sorted(spec.items()) if not k.startswith('_'))


def _patch_pbr_scalar_spec(spec):
    """Ultra-fast (<0.15ms) in-place update of unconnected scalar/color fields on an aiStandardSurface spec.

    Returns True if patched cleanly, False if caller should fall back to full extract_shading_engine.
    """
    if not spec or spec.get('toon_mode') != 2:
        return False
    skind = spec.get('source_kind')
    shader = spec.get('source_node')
    if not shader or not cmds.objExists(shader):
        return False
    if skind == 'aiStandardVolume':
        if not _source_node(shader, 'density')[0]:
            spec['base_weight'] = max(0.0, _get_float(shader, 'density', 1.0))
        spec['spec_weight'] = max(0.0, _get_float(shader, 'scatter', 1.0))
        spec['base_color'] = _get_rgb(shader, 'scatterColor', (0.5, 0.5, 0.5))
        spec['pbr_trans_scatter_aniso'] = max(-0.95, min(0.95, _get_float(shader, 'scatterAnisotropy', 0.0)))
        spec['pbr_trans_color'] = _get_rgb(shader, 'transparent', (0.36787945, 0.36787945, 0.36787945))
        spec['pbr_trans_depth'] = max(1e-4, _get_float(shader, 'transparentDepth', 1.0))
        em_mode = 0
        try:
            if cmds.attributeQuery('emissionMode', node=shader, exists=True):
                em_mode = int(cmds.getAttr(f'{shader}.emissionMode'))
        except Exception:
            em_mode = 0
        em_w = max(0.0, _get_float(shader, 'emission', 0.0)) if em_mode == 2 else 0.0
        spec['emission_weight'] = em_w
        spec['emission_color'] = _get_rgb(shader, 'emissionColor', (1.0, 1.0, 1.0)) if em_w > 0.0 else (0.0, 0.0, 0.0)
        return True
    if skind != 'aiStandardSurface':
        return False
    # If transmission/subsurface/emission transitions from 0 -> >0 and has a connected color texture, fall back to full extract
    tw = max(0.0, min(1.0, _get_float(shader, 'transmission', 0.0)))
    if tw > 0.0 and spec.get('pbr_transmission', 0.0) <= 0.0 and _source_node(shader, 'transmissionColor')[0]:
        return False
    sw = max(0.0, min(1.0, _get_float(shader, 'subsurface', 0.0)))
    if sw > 0.0 and spec.get('pbr_subsurface', 0.0) <= 0.0 and _source_node(shader, 'subsurfaceColor')[0]:
        return False
    ew = _get_float(shader, 'emission', 0.0)
    if ew > 0.0 and spec.get('emission_weight', 0.0) <= 0.0 and _source_node(shader, 'emissionColor')[0]:
        return False

    spec['base_weight'] = _get_float(shader, 'base', 1.0)
    if spec.get('base_tex_id', -1) < 0 and not _source_node(shader, 'baseColor')[0]:
        spec['base_color'] = _get_rgb(shader, 'baseColor', (0.8, 0.8, 0.8))
    spec['pbr_diffuse_roughness'] = _get_float(shader, 'diffuseRoughness', 0.0)
    if not _source_node(shader, 'metalness')[0]:
        spec['pbr_metalness'] = _get_float(shader, 'metalness', 0.0)
    if not _source_node(shader, 'specular')[0]:
        spec['spec_weight'] = _get_float(shader, 'specular', 1.0)
    spec['spec_color'] = _get_rgb(shader, 'specularColor', (1.0, 1.0, 1.0))
    if not _source_node(shader, 'specularRoughness')[0]:
        spec['spec_roughness'] = _get_float(shader, 'specularRoughness', 0.2)
    spec['pbr_spec_ior'] = _get_float(shader, 'specularIOR', 1.5)
    spec['spec_anisotropy'] = _get_float(shader, 'specularAnisotropy', 0.0)
    spec['spec_rotation'] = _get_float(shader, 'specularRotation', 0.0)

    if not _source_node(shader, 'transmission')[0]:
        spec['pbr_transmission'] = tw
    if tw > 0.0 and spec.get('pbr_trans_tex_id', -1) < 0 and not _source_node(shader, 'transmissionColor')[0]:
        spec['pbr_trans_color'] = _get_rgb(shader, 'transmissionColor', (1.0, 1.0, 1.0))
    spec['pbr_trans_depth'] = max(0.0, _get_float(shader, 'transmissionDepth', 0.0))
    spec['pbr_trans_scatter'] = _get_rgb(shader, 'transmissionScatter', (0.0, 0.0, 0.0))
    spec['pbr_trans_scatter_aniso'] = max(-0.95, min(0.95, _get_float(shader, 'transmissionScatterAnisotropy', 0.0)))
    spec['pbr_trans_extra_rough'] = max(0.0, min(1.0, _get_float(shader, 'transmissionExtraRoughness', 0.0)))
    spec['pbr_thin_walled'] = 1 if _get_bool(shader, 'thinWalled', False) else 0
    spec['pbr_thin_film_thickness'] = max(0.0, _get_float(shader, 'thinFilmThickness', 0.0))
    spec['pbr_thin_film_ior'] = max(1.0, _get_float(shader, 'thinFilmIOR', 1.5))
    spec['pbr_trans_dispersion'] = max(0.0, _get_float(shader, 'transmissionDispersion', 0.0))

    spec['pbr_subsurface'] = sw
    if sw > 0.0 and spec.get('shadow_tex_id', -1) < 0 and not _source_node(shader, 'subsurfaceColor')[0]:
        spec['shadow_color'] = _get_rgb(shader, 'subsurfaceColor', (1.0, 1.0, 1.0))
    if not _source_node(shader, 'subsurfaceRadius')[0]:
        spec['pbr_sss_radius'] = _get_rgb(shader, 'subsurfaceRadius', (1.0, 1.0, 1.0))
    spec['pbr_sss_scale'] = max(0.0, _get_float(shader, 'subsurfaceScale', 1.0))
    spec['pbr_sss_aniso'] = max(-0.95, min(0.95, _get_float(shader, 'subsurfaceAnisotropy', 0.0)))
    spec['pbr_sss_type'] = int(_get_float(shader, 'subsurfaceType', 1.0))

    if not _source_node(shader, 'coat')[0]:
        spec['pbr_coat_weight'] = _get_float(shader, 'coat', 0.0)
    spec['pbr_coat_color'] = _get_rgb(shader, 'coatColor', (1.0, 1.0, 1.0))
    spec['pbr_coat_roughness'] = _get_float(shader, 'coatRoughness', 0.1)
    spec['pbr_coat_ior'] = _get_float(shader, 'coatIOR', 1.5)
    spec['pbr_sheen_weight'] = _get_float(shader, 'sheen', 0.0)
    spec['pbr_sheen_color'] = _get_rgb(shader, 'sheenColor', (1.0, 1.0, 1.0))
    spec['pbr_sheen_roughness'] = _get_float(shader, 'sheenRoughness', 0.3)

    spec['emission_weight'] = ew
    if ew > 0.0:
        if spec.get('highlight_tex_id', -1) < 0 and not _source_node(shader, 'emissionColor')[0]:
            spec['emission_color'] = _get_rgb(shader, 'emissionColor', (1.0, 1.0, 1.0))
    else:
        spec['emission_color'] = (0.0, 0.0, 0.0)
    return True


def _active_bucket_specs():
    """Read the exact UV variant used by each active material slot."""
    specs = {}
    for sg in _sg_order:
        if sg not in _active_sgs:
            continue
        uv_key = tuple(sorted(_last_sg_uv1_nodes.get(sg) or ()))
        spec = _sg_spec_cache.get((sg, _last_include_maya_std, uv_key))
        if spec is not None:
            specs[sg] = spec
    return specs


def _sync_osl_bindings_to_cpp(ordered_sgs, sg_specs, bucket_targets=None):
    """Assign contiguous _osl_binding_idx across active SGs, pack & upload GPU OSL buffers.

    Returns list of (sg, spec) whose _osl_binding_idx changed (so material-only fast path can
    also update shifted buckets in-place).
    """
    global _osl_scene_has_bindings
    osl_chains = []
    shifted = []
    for sg in ordered_sgs:
        if bucket_targets is not None and not (bucket_targets.get(sg) or ()):
            continue
        spec = sg_specs.get(sg)
        if spec is None:
            continue
        prev_idx = spec.get('_osl_binding_idx', -1)
        if spec.get('_osl_chain') is not None:
            new_idx = len(osl_chains)
            osl_chains.append(spec['_osl_chain'])
        else:
            new_idx = -1
        spec['_osl_binding_idx'] = new_idx
        if prev_idx != new_idx:
            shifted.append((sg, spec))

    _osl_scene_has_bindings = bool(osl_chains)
    if _library is not None and hasattr(_library, 'rp_toon_set_osl_data'):
        if osl_chains:
            from . import osl_scene_extract as _osl_ext
            jit_id_map = _maybe_dispatch_osl_jit(osl_chains)
            packed = _osl_ext.pack_osl_scene_buffers(osl_chains, jit_id_map=jit_id_map)
            c_consts = (c.c_float * len(packed['const_floats']))(*packed['const_floats']) if packed['const_floats'] else None
            c_params = (c.c_float * len(packed['param_floats']))(*packed['param_floats']) if packed['param_floats'] else None
            _library.rp_toon_set_osl_data(
                c.c_char_p(packed['instr_bytes']) if packed['instr_count'] else None,
                int(packed['instr_count']),
                c_consts,
                int(packed['const_count']),
                c_params,
                int(packed['param_count']),
                c.c_char_p(packed['probe_bytes']) if packed['probe_count'] else None,
                int(packed['probe_count']),
                c.c_char_p(packed['stage_bytes']) if packed['stage_count'] else None,
                int(packed['stage_count']),
                c.c_char_p(packed['binding_bytes']) if packed['binding_count'] else None,
                int(packed['binding_count']),
            )
        else:
            _maybe_dispatch_osl_jit([])
            _library.rp_toon_set_osl_data(None, 0, None, 0, None, 0, None, 0, None, 0, None, 0)
    return shifted


def _maybe_dispatch_osl_jit(osl_chains):
    """Return `code_hash -> jit_id` and start/install native OSL-to-HLSL DXIL JIT."""
    try:
        from . import osl_jit as _osl_jit
        return _osl_jit.ensure_jit_for_chains(osl_chains, _library)
    except Exception as exc:
        if '_osl_jit' in locals():
            _osl_jit.reset_active_jit()
        if hasattr(_library, 'rp_toon_set_osl_jit_dxil'):
            _library.rp_toon_set_osl_jit_dxil(None, 0, c.c_uint64(0))
        cmds.warning("ReaPencil OSL JIT → GPU VM: " + str(exc))
        return None


def sync(force=False, progress_cb=None):
    global _preview_cpu, _subgraph_cache, DEFAULT_TEX_RES
    if force or not _drag_nodes or not rtx_enabled() or _geom_dirty or _all_sgs_dirty:
        return _sync_scene(force, progress_cb=progress_cb)
    # Isolate temporary CPU results from the full-quality cache. GPU inputs
    # remain at native resolution. Decoded source images stay in _file_raw_cache.
    previous, resolution = _subgraph_cache, DEFAULT_TEX_RES
    _preview_slots.clear()
    _subgraph_cache = previous.source_view()
    _preview_cpu, DEFAULT_TEX_RES = True, 256
    try:
        return _sync_scene(False, progress_cb=progress_cb)
    finally:
        _preview_slots.clear()
        _preview_cpu, DEFAULT_TEX_RES = False, resolution
        _subgraph_cache = previous


def _edited_material_signature(previous, updates):
    """Advance a committed parameter edit without losing the membership index."""
    if previous is None:
        return None
    slots = list(previous[1])
    for name, index, spec in updates:
        if index < 0 or index >= len(slots) or slots[index][0] != name:
            return None
        slots[index] = (name, slots[index][1], _spec_sig(spec))
    return previous[0], tuple(slots), previous[2]


def _target_changes(previous, current):
    """Return slot deltas only when every surviving shape keeps its materials."""
    if not previous or previous[0] != current[0] or len(previous[1]) != len(current[1]):
        return None
    changes = []
    added, removed = set(), set()
    for index, (before, after) in enumerate(zip(previous[1], current[1])):
        sg, targets, spec = after
        if (sg != before[0] or spec != before[2] or bool(targets) != bool(before[1])
                or _sg_to_bucket_idx.get(sg) != index):
            return None
        if before[1] == targets:
            continue
        if sg in _vertex_ramp_targets:
            return None
        old_rows, new_rows = set(before[1]), set(targets)
        if len(old_rows) != len(before[1]) or len(new_rows) != len(targets):
            return None
        extra = tuple(row for row in targets if row not in old_rows)
        drop = {row.partition('.f[')[0] for row in old_rows - new_rows}
        if not extra and not drop:
            return None
        added.update(row.partition('.f[')[0] for row in extra)
        removed.update(drop)
        changes.append((index, sg, extra, tuple(sorted(drop))))
    # Full-to-partial assignments, material migration and changing just a
    # single face of a retained mesh all need the complete assignment pass.
    if not added.isdisjoint(removed):
        return None
    for existing, forbidden in ((previous, added), (current, removed)):
        if forbidden and any(row.partition('.f[')[0] in forbidden
                             for _, rows, _ in existing[1] for row in rows):
            return None
    return changes


def _whole_material_edit(previous, current, extracted):
    """Prove that only one complete shape changed material, possibly on Undo."""
    if (not previous or previous[0] != current[0] or previous[2] != current[2]
            or not len(previous[1]) <= len(current[1]) <= len(previous[1]) + 1):
        return None
    empty = ('tombstone',)
    added, removed, reset = [], [], []
    for index, (sg, targets, spec) in enumerate(current[1]):
        if index < len(previous[1]):
            old_sg, old, old_spec = previous[1][index]
            if sg != old_sg or _sg_to_bucket_idx.get(sg) != index:
                return None
        else:
            if sg in _sg_to_bucket_idx:
                return None
            old, old_spec = (), empty
        if old == targets and old_spec == spec:
            continue
        if sg in _vertex_ramp_targets:
            return None
        if old_spec != spec:
            # A new or retired untextured PBR slot never shifts OSL
            # bindings or requires per-mesh vertex fields to be rebuilt.
            if not ((old_spec == empty and not old and targets) or
                    (spec == empty and not targets and old)):
                return None
            material = dict(spec if targets else old_spec)
            if (material.get('toon_mode') != 2 or 'osl_sig' in material or
                    material.get('highlight_tex_id', -1) >= 0 or
                    material.get('disp_tex_id', -1) >= 0):
                return None
            reset.append(index)
        elif not old or not targets:
            return None
        before, after = set(old), set(targets)
        if len(before) != len(old) or len(after) != len(targets) or before == after:
            return None
        added.extend((path, index) for path in after - before)
        removed.extend((path, index) for path in before - after)
        if len(added) > 1 or len(removed) > 1:
            return None
    if not added or (not removed and not reset) or extracted - {current[1][i][0] for i in reset}:
        return None
    path, target = added[0]
    if '.f[' in path or (removed and removed[0][0] != path) or path in current[0]:
        return None
    # A leftover component in an otherwise unchanged bucket would turn
    # this into a face edit. Only the full assignment pass can handle it.
    for scene, count in ((previous, len(removed)), (current, 1)):
        if sum(row.partition('.f[')[0] == path for _, rows, _ in scene[1] for row in rows) != count:
            return None
    return path, removed[0][1] if removed else None, target, reset


def _patch_whole_material(previous, current, extracted, specs, tombstone):
    plan = _whole_material_edit(previous, current, extracted)
    if not plan:
        return None
    path, source, target, reset = plan
    encoded = path.encode('utf-8')
    # Drop first: loadBucketTargets reuses the same native DAG key.
    if source is not None and not _library.rp_toon_patch_targets(
            source, previous[1][source][0].encode('utf-8'), b'', encoded):
        return None
    for index in reset:
        sg, targets, _ = current[1][index]
        spec = specs[sg] if targets else tombstone
        if spec.get('_osl_chain') is not None:
            return None
        if index >= len(previous[1]):
            if not _push_bucket_to_cpp(sg, spec, '__TOMBSTONE__'):
                return None
            _sg_to_bucket_idx[sg] = index
        else:
            if not _library.rp_toon_begin_material_update(index):
                return None
            try:
                if not _push_bucket_to_cpp(sg, spec, ''):
                    return None
            finally:
                _library.rp_toon_end_materials_only()
    if not _library.rp_toon_patch_targets(target, current[1][target][0].encode('utf-8'), encoded, b''):
        return None
    return path


def _sync_proxy_members(signature):
    global _last_proxy_sig, _last_proxy_sync_time
    if signature != _last_proxy_sig:
        from . import rtx_proxy_loader
        rtx_proxy_loader.sync_proxies_to_cpp(_library, signature=signature)
        _last_proxy_sig = signature
        _last_proxy_sync_time = cmds.currentTime(q=True)


def _panel_needs_members():
    if _live_owner is None:
        return True
    # Live has its own object IDs. An active Preview panel still needs
    # its DAG index, even when Live captured the initial material slots.
    from . import preview_renderers
    try:
        return preview_renderers.any_override_active()
    except RuntimeError:
        # A panel can be destroyed while Maya is changing workspaces.
        return False


def _index_members(signature, changed=None):
    global _members_waiting_for_panel
    supported = (signature is not None and _library is not None
                 and hasattr(_library, 'rp_toon_filter_proxy_paths'))
    _members_waiting_for_panel = supported and not _panel_needs_members()
    if not supported or _members_waiting_for_panel:
        _preview_members.clear()
        return
    _preview_members.bind(signature, om, changed)


def _apply_membership(events):
    global _dirty, _geom_dirty, _proxy_members_dirty, _last_proxy_sig
    global _last_cpp_sync_sig, _last_proxy_sync_time
    if (not events[0] or not _panel_needs_members() or _sky_dirty or _all_sgs_dirty or _dirty_sgs
            or not _scene_extras_synced or not _last_cpp_sync_sig or _last_proxy_sig is None
            or _library is None or not hasattr(_library, 'rp_toon_filter_proxy_paths')
            or not hasattr(_library, 'rp_toon_patch_members')
            or _last_cpp_sync_sig[2] != _last_proxy_sig):
        return False
    consumed = len(_pending_sg_handles)
    candidate = _preview_members.plan(events, _last_cpp_sync_sig, _vertex_ramp_targets,
                                      _sg_to_bucket_idx, cmds.objExists)
    if not candidate:
        return False
    absent, edits, signature, mesh_delta, mixed_delta = candidate
    changed = absent ^ _preview_members.absent
    detached = events[0].assignment_plan(
        _preview_members.detached, (key for key in events[0] if _preview_members.owners[key][1] in changed))
    if detached is None:
        return False
    if signature is not _last_cpp_sync_sig:
        if _proxy_members_dirty and signature[2] == _last_proxy_sig:
            return False
        if _geom_dirty and not edits:
            return False
    if signature[2] != _last_proxy_sig:
        paths = '\n'.join(r[0] for r in signature[2])
        if not _library.rp_toon_filter_proxy_paths(paths.encode('utf8')):
            return False
        _last_proxy_sig = signature[2]
        _last_proxy_sync_time = cmds.currentTime(q=True)
    if edits:
        # The validated index refers to the same complete shape, including
        # all of its face groups. Keep the original native components on Undo.
        added = {row.partition('.f[')[0] for _, _, extra, _ in edits for row in extra}
        removed = {path for _, _, _, drop in edits for path in drop}
        if not _library.rp_toon_patch_members('\n'.join(sorted(added)).encode('utf8'),
                                              '\n'.join(sorted(removed)).encode('utf8')):
            _reset_cpp_sync_sig()
            return False
        _library.rp_toon_end()
        for bucket in _last_summary.get('buckets', ()):
            idx = _sg_to_bucket_idx.get(bucket['shading_engine'])
            if idx is not None and 0 <= idx < len(signature[1]):
                bucket['targets'] = len(signature[1][idx][1])
        _last_summary['toon_meshes'] += mesh_delta
        _last_summary['mixed_face_meshes'] += mixed_delta
    if edits:
        owners = (key for key in events[0] if _preview_members.owners[key][1] in changed)
        _invalidate_patched_sets(events[0].patched_groups(owners))
    _preview_members.absent = absent
    _preview_members.detached = detached
    _last_cpp_sync_sig = signature
    _sync_pending_sg_snapshots(consumed)
    # Mesh and proxy masks can change without rebuilding geometry. Old
    # reconstruction history would otherwise paint the removed silhouette
    # into the first frame. A cancelled Delete/Undo keeps its history.
    if changed and hasattr(_library, 'rp_toon_rtx_reset'):
        _library.rp_toon_rtx_reset()
    _proxy_members_dirty = _geom_dirty = _dirty = False
    return True


def _sync_scene(force=False, progress_cb=None):
    """Scan scene shadingEngines and meshes, and upload aiToon buckets to reaPencilToon.mll."""
    global _dirty, _last_summary, _all_sgs_dirty, _in_sync_eval, _geom_dirty, _last_include_maya_std, _sync_acescg, _sky_dirty
    global _last_proxy_sig, _scene_extras_synced, _proxy_members_dirty, _last_cpp_sync_sig
    if _watchers_stale:
        _watch_toon_nodes()
    if not force and not _dirty:
        return _last_summary

    events = _preview_members.drain()
    if not force and _apply_membership(events):
        return _last_summary
    if (_proxy_members_dirty and not force and not _sky_dirty and not _all_sgs_dirty
            and not _dirty_sgs and not _geom_dirty and _scene_extras_synced
            and _last_cpp_sync_sig and _library is not None and _last_proxy_sig is not None
            and hasattr(_library, 'rp_toon_patch_targets')):
        from . import rtx_proxy_loader
        proxy_sig = rtx_proxy_loader.proxy_scene_signature()
        if not any(r[1] == 'instancer' for r in proxy_sig + _last_proxy_sig):
            _sync_proxy_members(proxy_sig)
            _last_cpp_sync_sig = (_last_cpp_sync_sig[0], _last_cpp_sync_sig[1], proxy_sig)
            _index_members(_last_cpp_sync_sig, {r[0] for r in proxy_sig})
            _proxy_members_dirty = _dirty = False
            return _last_summary
    # A simultaneous material/light edit must not consume a pending proxy
    # change on the scalar-only path. Resolve both in the assignment pass.
    if _proxy_members_dirty:
        _geom_dirty = True
        _proxy_members_dirty = False
    sky_was_dirty = _sky_dirty
    # ULTRA-FAST SKYDOME HDRI / LIGHT-TEX ONLY PATH (~2-15ms):
    # Adding/deleting Arnold lights or editing SkyDome HDRI reloads ONLY SkyDome IBL + light gobos
    # without touching scene meshes, buckets, or BLAS!
    if (not force and _sky_dirty and not _geom_dirty and not _all_sgs_dirty
            and _library is not None):
        _light_tex_nodes.clear()
        _sync_sky_dome_ibl()
        _sync_light_gobos()
        _sky_dirty = False
        if hasattr(_library, 'rp_toon_invalidate_lights'):
            _library.rp_toon_invalidate_lights()
        elif hasattr(_library, 'rp_toon_rtx_reset_samples'):
            _library.rp_toon_rtx_reset_samples()
        if not _dirty_sgs:
            _dirty = False
            return _last_summary
        sky_was_dirty = False
    _sky_dirty = False

    # Kick off DX12 + DXR PSO + DLSS-RR initialization on a background C++ thread immediately so it
    # overlaps with Python texture decoding and shader-graph extraction (~1.6s saved on initial switch!).
    if _library is not None and rtx_enabled() and hasattr(_library, 'rp_toon_preinit_rtx_async'):
        _library.rp_toon_preinit_rtx_async(None)
        _start_rtx_compile_monitor()

    # ULTRA-FAST MATERIAL-ONLY PATH (<0.3ms scalar / <2ms ramp Python + zero-stall C++):
    # When only shader parameters changed (no mesh/membership/layer edits), skip MItDag scan,
    # skip rp_toon_begin/end, and patch ONLY the dirty ShadingEngine bucket(s) in-place!
    if (not force and not _geom_dirty and not _all_sgs_dirty and _dirty_sgs
            and _library is not None
            and hasattr(_library, 'rp_toon_begin_material_update')
            and hasattr(_library, 'rp_toon_end_materials_only')):
        dirty_active = _dirty_sgs & _active_sgs
        if dirty_active and dirty_active.issubset(_sg_to_bucket_idx.keys()):
            _sync_eval_cache.clear()
            _sync_dep_cache.clear()
            _sync_udim_cache.clear()
            _in_sync_eval = True
            mat_ok = True
            updated_specs = []
            osl_fast_only = True
            try:
                full_sgs = set()
                _osl_ext_mod = None
                _osl_eval_memo = {}
                for sg in dirty_active:
                    uv1_set = _last_sg_uv1_nodes.get(sg)
                    uv1_key = tuple(sorted(uv1_set)) if uv1_set else ()
                    ck = (sg, _last_include_maya_std, uv1_key)
                    cached_spec = _sg_spec_cache.get(ck)
                    edited_for_sg = _channel_edits.get(sg)
                    base_mat_node = cached_spec.get('source_node') if cached_spec is not None else None
                    base_mat_edited = bool(base_mat_node and edited_for_sg and base_mat_node in edited_for_sg)
                    if (cached_spec is not None
                            and cached_spec.get('_osl_chain') is not None
                            and not base_mat_edited
                            and sg not in _dirty_sgs_has_conn
                            and sg not in _dirty_sgs_has_file):
                        if _osl_ext_mod is None:
                            from . import osl_scene_extract as _osl_ext_mod
                        if _osl_ext_mod.fast_patch_osl_chain(cached_spec['_osl_chain'], eval_memo=_osl_eval_memo):
                            chain = cached_spec['_osl_chain']
                            cached_spec['osl_sig'] = chain['signature']
                            if cached_spec.get('toon_mode') == 2 and not _drag_nodes:
                                try:
                                    pbr = _osl_ext_mod.evaluate_pbr_channels(chain, _OSL_GI_FALLBACK_CACHE)
                                    if any(cached_spec.get(k) != v for k, v in pbr.items()):
                                        cached_spec.update(pbr)
                                        osl_fast_only = False
                                except (KeyError, TypeError, ValueError, ArithmeticError):
                                    full_sgs.add(sg)
                                    osl_fast_only = False
                                    continue
                            updated_specs.append((sg, _sg_to_bucket_idx[sg], cached_spec))
                            continue
                    osl_fast_only = False
                    if (cached_spec is not None and cached_spec.get('_osl_chain') is None
                            and sg not in _dirty_sgs_has_file and (
                            _patch_graph_inputs(sg, cached_spec)
                            or _patch_material_channels(sg, cached_spec, uv1_set)
                            or (sg not in _dirty_sgs_full and not cached_spec.get('_channels')
                                and _patch_pbr_scalar_spec(cached_spec)))):
                        if sg in _dirty_sgs_has_conn:
                            _register_sg_upstream(sg)
                        updated_specs.append((sg, _sg_to_bucket_idx[sg], cached_spec))
                    else:
                        full_sgs.add(sg)
                if full_sgs:
                    osl_fast_only = False
                    file_sgs = full_sgs & _dirty_sgs_has_file
                    warm = not file_sgs or _predecode_scene_textures(file_sgs)
                    _preblend_layered_textures(full_sgs, warm=warm)
                    for sg in full_sgs:
                        uv1_set = _last_sg_uv1_nodes.get(sg)
                        uv1_key = tuple(sorted(uv1_set)) if uv1_set else ()
                        spec = extract_shading_engine(sg, uv1_nodes=uv1_set, include_maya_standard=_last_include_maya_std)
                        if spec is None:
                            mat_ok = False
                            break
                        _sg_spec_cache[(sg, _last_include_maya_std, uv1_key)] = spec
                        if sg in _dirty_sgs_has_conn:
                            _register_sg_upstream(sg)
                        updated_specs.append((sg, _sg_to_bucket_idx[sg], spec))
            finally:
                _in_sync_eval = False
                _sync_preblend_nodes.clear()
                _sync_eval_cache.clear()
                _sync_dep_cache.clear()
                _sync_udim_cache.clear()
            if mat_ok and updated_specs:
                # If any dirty SG involves OSL (or scene currently has OSL bindings), re-assign
                # _osl_binding_idx and upload fresh OSL buffers before pushing buckets to C++!
                has_osl_touch = _osl_scene_has_bindings or any(
                    sp.get('_osl_chain') is not None for _, _, sp in updated_specs
                )
                shifted = []
                if has_osl_touch:
                    shifted = _sync_osl_bindings_to_cpp(_sg_order, _active_bucket_specs())
                    if osl_fast_only and not shifted:
                        # Pure OSL parameter/probe/overlay drag: GPU OSL params already uploaded
                        # directly via rp_toon_set_osl_data with ZERO material-buffer stall!
                        _dirty_sgs.difference_update(dirty_active)
                        for sg in dirty_active:
                            _channel_edits.pop(sg, None)
                            _edited_plugs.pop(sg, None)
                        _dirty_sgs_full.difference_update(dirty_active)
                        _dirty_sgs_has_file.difference_update(dirty_active)
                        _dirty_sgs_has_conn.difference_update(dirty_active)
                        _dirty = False
                        return _last_summary
                    pushed_sgs = {sg for sg, _, _ in updated_specs}
                    for s_sg, s_sp in shifted:
                        if s_sg not in pushed_sgs and s_sg in _sg_to_bucket_idx:
                            updated_specs.append((s_sg, _sg_to_bucket_idx[s_sg], s_sp))
                            pushed_sgs.add(s_sg)
                all_pushed = True
                for sg, b_idx, spec in updated_specs:
                    if not _library.rp_toon_begin_material_update(int(b_idx)):
                        all_pushed = False
                        break
                    if not _push_bucket_to_cpp(sg, spec, ''):
                        all_pushed = False
                        break
                if all_pushed:
                    _library.rp_toon_end_materials_only()
                    _last_cpp_sync_sig = _edited_material_signature(_last_cpp_sync_sig, updated_specs)
                    _dirty_sgs.difference_update(dirty_active)
                    for sg in dirty_active:
                        _channel_edits.pop(sg, None)
                        _edited_plugs.pop(sg, None)
                    _dirty_sgs_full.difference_update(dirty_active)
                    _dirty_sgs_has_file.difference_update(dirty_active)
                    _dirty_sgs_has_conn.difference_update(dirty_active)
                    _dirty = False
                    return _last_summary

    consumed_sg_events = len(_pending_sg_handles)
    # Scan scene meshes first (native C++ MItDag + face-range scanner when available, ~20-40x faster than Python!)
    mesh_records = []
    native_mesh_records = None
    used_sgs = set()
    sg_uv1_nodes = {}
    has_uv_choosers = False
    try:
        has_uv_choosers = bool(cmds.ls(type='uvChooser'))
    except Exception:
        has_uv_choosers = True
    if _library is not None and hasattr(_library, 'rp_toon_scan_scene_meshes'):
        try:
            raw_scan = _library.rp_toon_scan_scene_meshes()
            if raw_scan is not None:
                native_mesh_records = []
                scan_text = raw_scan.decode('utf-8', errors='replace')
                for line in scan_text.splitlines():
                    if not line:
                        continue
                    parts = line.split('\t')
                    kind = parts[0]
                    fp_name = parts[1]
                    uv1_idx = int(parts[3])
                    if kind == 'S':
                        sgn = parts[4]
                        used_sgs.add(sgn)
                        native_mesh_records.append(('S', fp_name, sgn, None, False))
                        mesh_sgs_for_uv = (sgn,)
                    elif kind == 'N':
                        native_mesh_records.append(('N', fp_name, None, None, True))
                        mesh_sgs_for_uv = ()
                    else:
                        has_unassigned = (parts[4] == '1')
                        slot_entries = []
                        mesh_sgs_for_uv = []
                        for tok in parts[5:]:
                            sep = tok.find('|')
                            if sep < 0:
                                continue
                            sgn = tok[:sep]
                            rng = tok[sep + 1:]
                            used_sgs.add(sgn)
                            mesh_sgs_for_uv.append(sgn)
                            slot_entries.append((sgn, rng))
                        native_mesh_records.append(('M', fp_name, None, slot_entries, has_unassigned))
                    if has_uv_choosers and uv1_idx >= 0 and mesh_sgs_for_uv:
                        uv_cache_key = (fp_name, uv1_idx)
                        cached_links = _mesh_uv1_cache.get(uv_cache_key)
                        if cached_links is None:
                            try:
                                links_list = cmds.uvLink(uvSet=f'{fp_name}.uvSet[{uv1_idx}].uvSetName', q=True) or []
                            except Exception:
                                links_list = []
                            cached_links = tuple(links_list)
                            _mesh_uv1_cache[uv_cache_key] = cached_links
                        if cached_links:
                            for sgn in mesh_sgs_for_uv:
                                sg_uv1_nodes.setdefault(sgn, set()).update(cached_links)
        except Exception:
            native_mesh_records = None
            used_sgs.clear()
            sg_uv1_nodes.clear()

    if native_mesh_records is None:
        from .mesh_surface import connected_shaders
        it = om.MItDag(om.MItDag.kDepthFirst, om.MFn.kMesh)
        while not it.isDone():
            try:
                path = it.getPath()
                if not om.MFnDagNode(path).isIntermediateObject:
                    fn = om.MFnMesh(path)
                    n_poly = fn.numPolygons
                    if n_poly > 0:
                        engines, face_sg_ids = connected_shaders(path, fn, need_face_ids=True)
                        sg_names = [om.MFnDependencyNode(e).name() for e in engines]
                        used_sgs.update(sg_names)
                        fp_name = path.fullPathName()
                        mesh_records.append((fp_name, n_poly, sg_names, face_sg_ids))
                        # Record uvLink texture nodes bound to the 2nd non-empty UV set (uv1) for dual-UV shaders!
                        uv_names = fn.getUVSetNames() if has_uv_choosers else []
                        if len(uv_names) > 1:
                            uv_cache_key = (fp_name, tuple(uv_names))
                            cached_links = _mesh_uv1_cache.get(uv_cache_key)
                            if cached_links is None:
                                links_list = []
                                non_empty = []
                                for ui, un in enumerate(uv_names):
                                    try:
                                        if fn.numUVs(un) > 0:
                                            non_empty.append((ui, un))
                                    except Exception:
                                        pass
                                if len(non_empty) >= 2:
                                    uv1_idx = non_empty[1][0]
                                    try:
                                        links_list = cmds.uvLink(uvSet=f'{fp_name}.uvSet[{uv1_idx}].uvSetName', q=True) or []
                                    except Exception:
                                        links_list = []
                                cached_links = tuple(links_list)
                                _mesh_uv1_cache[uv_cache_key] = cached_links
                            if cached_links:
                                for sgn in sg_names:
                                    sg_uv1_nodes.setdefault(sgn, set()).update(cached_links)
            except Exception:
                pass
            it.next()

    # Enable Maya standard shaders (lambert/blinn/phong/surfaceShader) in the PBR/RTX path whenever
    # the scene uses Arnold lights (aiAreaLight/aiSkyDomeLight/etc.) or aiStandardSurface/standardSurface,
    # so indoor/mixed scenes receive full Arnold area-light GI instead of falling back to unlit VP2.
    include_maya_std = False
    try:
        if cmds.ls(type=['aiAreaLight', 'aiSkyDomeLight', 'aiMeshLight', 'aiPhotometricLight', 'aiStandardSurface', 'standardSurface', 'aiOslShader', 'aiStandIn', 'instancer']):
            include_maya_std = True
    except Exception:
        pass
    _last_include_maya_std = include_maya_std
    _last_sg_uv1_nodes.clear()
    _last_sg_uv1_nodes.update(sg_uv1_nodes)

    # Incremental ShadingEngine extraction: only decode/preblend/extract SGs that are new or dirty!
    if force or _all_sgs_dirty:
        sgs_to_extract = set(used_sgs)
    else:
        sgs_to_extract = set()
        for sg in used_sgs:
            uv1_key = tuple(sorted(sg_uv1_nodes.get(sg, ())))
            if sg in _dirty_sgs or (sg, include_maya_std, uv1_key) not in _sg_spec_cache:
                sgs_to_extract.add(sg)

    _sync_eval_cache.clear()
    _sync_dep_cache.clear()
    _sync_stat_cache.clear()
    _sync_udim_cache.clear()
    _sync_acescg = None
    _sync_acescg = _is_acescg_workspace()
    _in_sync_eval = True
    try:
        if sgs_to_extract:
            if progress_cb is not None:
                progress_cb('textures', 0, len(sgs_to_extract))
            warm = _predecode_scene_textures(sgs_to_extract)
            if progress_cb is not None:
                progress_cb('layered', 0, len(sgs_to_extract))
            _preblend_layered_textures(sgs_to_extract, warm=warm)

        sg_specs = {}
        total_sgs = len(used_sgs)
        for sg_idx, sg in enumerate(used_sgs, 1):
            if progress_cb is not None and (sg_idx == 1 or sg_idx == total_sgs or (sg_idx % 4) == 0):
                progress_cb('materials', sg_idx, total_sgs)
            uv1_set = sg_uv1_nodes.get(sg)
            uv1_key = tuple(sorted(uv1_set)) if uv1_set else ()
            ck = (sg, include_maya_std, uv1_key)
            if sg not in sgs_to_extract and ck in _sg_spec_cache:
                spec = _sg_spec_cache[ck]
            else:
                spec = extract_shading_engine(sg, uv1_nodes=uv1_set, include_maya_standard=include_maya_std)
                _sg_spec_cache[ck] = spec
                _register_sg_upstream(sg)
            if spec is not None:
                sg_specs[sg] = spec
    finally:
        _in_sync_eval = False
        _sync_preblend_nodes.clear()
        _sync_eval_cache.clear()
        _sync_dep_cache.clear()
        _sync_stat_cache.clear()
        _sync_udim_cache.clear()
        _sync_acescg = None
    _active_sgs.clear()
    _active_sgs.update(used_sgs)
    # Missing groups cannot be extracted. Leaving one permanently dirty
    # would disable every subsequent Delete and Undo membership patch.
    _forget_deleted_groups(_dirty_sgs_has_conn & (_dirty_sgs - used_sgs))
    _dirty_sgs.difference_update(sgs_to_extract)
    for sg in sgs_to_extract:
        _channel_edits.pop(sg, None)
        _edited_plugs.pop(sg, None)
    _dirty_sgs_full.difference_update(sgs_to_extract)
    _dirty_sgs_has_file.difference_update(sgs_to_extract)
    _dirty_sgs_has_conn.difference_update(sgs_to_extract)
    _all_sgs_dirty = False
    _geom_dirty = False

    bucket_targets = {sg: [] for sg in sg_specs}
    non_toon_meshes = []
    toon_mesh_count = 0
    mixed_mesh_count = 0

    if native_mesh_records is not None:
        for kind, mesh_name, single_sg, slot_entries, has_unassigned in native_mesh_records:
            if kind == 'S':
                if single_sg in sg_specs:
                    toon_mesh_count += 1
                    bucket_targets[single_sg].append(mesh_name)
                else:
                    non_toon_meshes.append(mesh_name)
            elif kind == 'N':
                non_toon_meshes.append(mesh_name)
            else:
                any_toon = False
                any_non_toon = has_unassigned
                for sgn, rng_str in slot_entries:
                    if sgn in sg_specs:
                        any_toon = True
                        if rng_str == '*':
                            bucket_targets[sgn].append(mesh_name)
                        else:
                            mixed_mesh_count += 1
                            bt = bucket_targets[sgn]
                            for seg in rng_str.split(','):
                                bt.append(f'{mesh_name}.f[{seg}]')
                    else:
                        any_non_toon = True
                if any_toon:
                    toon_mesh_count += 1
                    if any_non_toon:
                        non_toon_meshes.append(mesh_name)
                else:
                    non_toon_meshes.append(mesh_name)
    else:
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

    # Preserve stable bucket slot ordering across syncs (including empty tombstone slots for SGs
    # that temporarily lost all meshes after shader reassignment!) so existing bucket indices 0..N-1
    # NEVER shift — keeping single-mesh shader assignment at patches=1 with zero multi-shader retirement!
    active_sg_set = {sg for sg in sg_specs if bucket_targets.get(sg)}
    if force:
        ordered_sgs = [sg for sg in _sg_order if sg in active_sg_set]
    else:
        ordered_sgs = list(_sg_order)
    seen_ordered = set(ordered_sgs)
    for sg in sorted(active_sg_set):
        if sg not in seen_ordered:
            ordered_sgs.append(sg)
            seen_ordered.add(sg)
    _sg_order[:] = ordered_sgs
    _tombstone_spec = dict(
        toon_mode=2, base_weight=0.0, base_color=(0.5, 0.5, 0.5), indirect_diffuse=0.0,
        shadow_color=(0.0, 0.0, 0.0), shadow_mix=0.0, shadow_invert=0,
        spec_weight=0.0, spec_color=(1.0, 1.0, 1.0), spec_roughness=0.5,
        highlight_mix=0.0, rim_weight=0.0, rim_color=(1.0, 1.0, 1.0), rim_width=0.2, rim_tint=0.0,
        emission_weight=0.0, emission_color=(0.0, 0.0, 0.0), clamp_output=0,
        base_tex_id=-1, shadow_tex_id=-1, base_ramp_id=-1, spec_ramp_id=-1,
        source_kind='tombstone', source_node='',
    )
    try:
        from . import rtx_proxy_loader as _rpl_sig
        proxy_sig = _rpl_sig.proxy_scene_signature()
    except Exception:
        # A failed enumeration is different from a scene with no proxies.
        # Keep the normal loader available for a fresh scan.
        proxy_sig = None
    cur_cpp_sig = (
        tuple(non_toon_meshes),
        tuple((sg, tuple(bucket_targets.get(sg) or ()), _spec_sig(sg_specs[sg]) if sg in sg_specs else ('tombstone',)) for sg in ordered_sgs),
        proxy_sig,
    )
    if (not force and not sky_was_dirty and _library is not None and proxy_sig is not None
            and cur_cpp_sig == _last_cpp_sync_sig):
        _sync_pending_sg_snapshots(consumed_sg_events)
        _dirty = False
        return _last_summary

    # Membership-only changes keep the same OSL bindings and triangle material
    # indices. Re-evaluating an unrelated vertex ramp also retires its BLAS.
    if (not force and not sky_was_dirty and not sgs_to_extract and _scene_extras_synced
            and _library is not None and hasattr(_library, 'rp_toon_patch_targets')
            and _last_cpp_sync_sig and _last_proxy_sig is not None and proxy_sig is not None
            and not any(r[1] == 'instancer' for r in proxy_sig + _last_proxy_sig)):
        changes = _target_changes(_last_cpp_sync_sig, cur_cpp_sig)
        if changes is not None:
            _sync_proxy_members(proxy_sig)
            if all(_library.rp_toon_patch_targets(i, sg.encode('utf-8'), '\n'.join(extra).encode('utf-8'),
                                                  '\n'.join(drop).encode('utf-8'))
                   for i, sg, extra, drop in changes):
                if changes:
                    _library.rp_toon_end()
                    for bucket in _last_summary.get('buckets', ()):
                        bucket['targets'] = len(bucket_targets.get(bucket['shading_engine'], ()))
                    _last_summary.update(toon_meshes=toon_mesh_count, mixed_face_meshes=mixed_mesh_count)
                _last_cpp_sync_sig = cur_cpp_sig
                _index_members(cur_cpp_sig, {row.partition('.f[')[0] for _, _, extra, _ in changes for row in extra})
                _sync_pending_sg_snapshots(consumed_sg_events)
                _dirty = False
                return _last_summary
            # A failed slot check is still pending, rebuild all slots below.

    reassigned = None
    if (not force and not sky_was_dirty and _scene_extras_synced and _last_cpp_sync_sig
            and proxy_sig is not None and proxy_sig == _last_proxy_sig
            and not any(row[1] == 'instancer' for row in proxy_sig)
            and _library is not None and hasattr(_library, 'rp_toon_patch_targets')
            and hasattr(_library, 'rp_toon_begin_material_update')
            and hasattr(_library, 'rp_toon_end_materials_only')):
        reassigned = _patch_whole_material(_last_cpp_sync_sig, cur_cpp_sig, sgs_to_extract,
                                           sg_specs, _tombstone_spec)
    if not reassigned:
        _sg_to_bucket_idx.clear()
        _vertex_ramp_targets.clear()

    active_buckets = []
    if _library is not None and not reassigned:
        # Pack and upload general GPU OSL VM bytecode / params / probes / stages / bindings for active SGs
        _sync_osl_bindings_to_cpp(ordered_sgs, sg_specs, bucket_targets=bucket_targets)
        _library.rp_toon_begin()
        _library.rp_toon_set_non_toon('\n'.join(non_toon_meshes).encode('utf-8'))

    bucket_slot_idx = 0
    for sg in ordered_sgs:
        targets = bucket_targets.get(sg) or []
        spec = sg_specs.get(sg)
        if not targets or spec is None:
            if _library is not None and not reassigned:
                if _push_bucket_to_cpp(sg, _tombstone_spec, '__TOMBSTONE__'):
                    _sg_to_bucket_idx[sg] = bucket_slot_idx
                    bucket_slot_idx += 1
            continue
        if _library is not None and not reassigned:
            if not _push_bucket_to_cpp(sg, spec, '\n'.join(targets)):
                continue
            _sg_to_bucket_idx[sg] = bucket_slot_idx
            bucket_slot_idx += 1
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

    has_pbr = any(int(sp['toon_mode']) == 2 for sp in sg_specs.values())
    proxy_count = 0
    if _library is not None:
        global _last_proxy_sync_time
        if force or _last_proxy_sig is None or proxy_sig != _last_proxy_sig:
            try:
                from . import rtx_proxy_loader
                proxy_count = int(rtx_proxy_loader.sync_proxies_to_cpp(_library))
                _last_proxy_sync_time = cmds.currentTime(q=True)
                _last_proxy_sig = proxy_sig
            except Exception as _exc:
                try:
                    om.MGlobal.displayWarning(f'ReaPencil proxy sync warning: {_exc}')
                except Exception:
                    pass
                proxy_count = 0
        if force or sky_was_dirty or not _scene_extras_synced:
            _light_tex_nodes.clear()
            has_instancers = bool(cmds.ls(type='instancer'))
            if has_pbr or proxy_count > 0 or has_instancers:
                _sync_sky_dome_ibl()
            _sync_light_gobos()
            _sync_arnold_imagers()
            _scene_extras_synced = True
        _library.rp_toon_end()
        _last_cpp_sync_sig = cur_cpp_sig if proxy_sig is not None and _last_proxy_sig == proxy_sig else None
        _index_members(_last_cpp_sync_sig, {reassigned} if reassigned else None)

    _sync_pending_sg_snapshots(consumed_sg_events)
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


def _scene_has_reapencil_lines():
    try:
        from . import line_graph, maya_scene
        # A surface stroke can render only through a Line returned by
        # list_lines(). Searching every scene plug for orphan bindings is
        # expensive on edits and cannot add an owner to an empty graph.
        return bool(line_graph.list_lines() or maya_scene._tagged('lineSet', 'objectSet'))
    except Exception:
        pass
    return False


def on_setup(destination):
    """Per-frame hook called from C++ PreviewToonOverride::setup()."""
    global _pending_helper
    from . import viewport, preview_renderers, preview_settings

    # A material-only drag does not change the line helper, alpha groups or
    # scene membership. Recheck them normally on release and structural edits.
    if (_library is not None and _drag_nodes and _dirty and _dirty_sgs
            and not (_geom_dirty or _all_sgs_dirty or _sky_dirty or _pending_helper
                     or _dirty_sgs_has_conn & _active_sgs)):
        sync()
        if not _dirty:
            _library.rp_toon_set_python_dirty(0)
        return

    lines_want = preview_settings.lines_enabled() and _scene_has_reapencil_lines()
    live = viewport._gpu_scene if lines_want else None
    alpha_active = bool(live and any(m.get('_gpu_alpha', {}).get('groups') for m in live.scene['meshes']))
    if _library is not None:
        _library.rp_toon_set_alpha_mode(int(alpha_active))
        if _dirty:
            sync()
        if _members_waiting_for_panel and not _dirty:
            # Live opened in ordinary VP2, then this panel enabled Preview.
            # Bind only the latest committed scene, never its pending edits.
            _index_members(_last_cpp_sync_sig)

    helper_ready = viewport.helper_ready()
    if lines_want and not _pending_helper and not helper_ready:
        _pending_helper = True

        def create():
            global _pending_helper
            try:
                if preview_renderers.allowed(destination) and preview_settings.lines_enabled() and _scene_has_reapencil_lines():
                    viewport.enable(_from_renderer=True)
            finally:
                _pending_helper = False
                if _library is not None:
                    _library.rp_toon_set_python_dirty(1)

        utils.executeDeferred(create)
    elif _library is not None and not _dirty:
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
            pbr_lights=int(_library.rp_toon_pbr_light_count()) if hasattr(_library, 'rp_toon_pbr_light_count') else 0,
            last_error=_library.rp_toon_last_error().decode('utf-8', errors='replace'),
        )
    return info
