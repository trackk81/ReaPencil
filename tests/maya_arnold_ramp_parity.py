"""Integration check: mayapy tests/maya_arnold_ramp_parity.py OUTPUT_DIR.

Renders independent Arnold references; no changes to a user's scene or prefs.
"""
import ctypes
import json
from pathlib import Path
import sys

import numpy as np
import maya.standalone
from maya import cmds
from maya.api import OpenMaya as om

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
OUT = Path(sys.argv[1]); OUT.mkdir(parents=True, exist_ok=True)


def read_exr(path):
    img = om.MImage(); img.readFromFile(str(path), om.MImage.kFloat)
    w, h = img.getSize()
    data = (ctypes.c_float * (w * h * 4)).from_address(int(img.floatPixels()))
    return np.ctypeslib.as_array(data).reshape(h, w, 4).copy()


def main():
    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    from reatoon import toon_viewport as tv
    tv.DEFAULT_TEX_RES = 64
    cmds.setAttr('defaultRenderGlobals.currentRenderer', 'arnold', type='string')
    cmds.setAttr('defaultArnoldRenderOptions.AA_samples', 3)
    cmds.setAttr('defaultArnoldRenderOptions.abortOnLicenseFail', False)
    cmds.setAttr('defaultArnoldDriver.aiTranslator', 'exr', type='string')
    cmds.setAttr('defaultArnoldDriver.halfPrecision', False)
    cmds.setAttr('defaultArnoldFilter.aiTranslator', 'box', type='string')
    cmds.setAttr('defaultArnoldFilter.width', 1)
    cmds.setAttr('defaultResolution.width', 64)
    cmds.setAttr('defaultResolution.height', 64)
    cmds.setAttr('defaultResolution.deviceAspectRatio', 1)
    plane = cmds.polyPlane(w=2, h=2, sx=1, sy=1, ax=(0, 0, 1))[0]
    cam, shape = cmds.camera()
    cmds.setAttr(cam+'.translateZ', 5)
    cmds.setAttr(shape+'.orthographic', 1)
    cmds.setAttr(shape+'.orthographicWidth', 2)
    mat = cmds.shadingNode('aiFlat', asShader=True)
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(mat+'.outColor', sg+'.surfaceShader')
    cmds.sets(plane, e=True, forceElement=sg)
    source = cmds.shadingNode('aiMultiply', asUtility=True)
    cmds.setAttr(source+'.input1', .8, .8, .8, type='double3')
    cmds.setAttr(source+'.input2', 1, 1, 1, type='double3')
    cases = [('custom', 0, (0,0), False, 1, 0, 1),
             ('u', 1, (0,0), False, 1, 0, 1),
             ('v', 2, (0,0), False, 1, 0, 1),
             ('udim_v_clamp', 2, (0,2), False, 1, 0, 1),
             ('udim_u_clamp', 1, (2,0), False, 1, 0, 1),
             ('udim_wrap_uvs', 2, (0,2), True, 1, 0, 1),
             ('udim_periodic', 2, (0,2), False, 0, 0, 1),
             ('udim_mirror', 2, (0,1), False, 2, 0, 1),
             ('offset', 2, (0,0), False, 1, .1, 2)]
    results = []
    tile_before = (0,0)
    for kind in ('aiRampRgb', 'aiRampFloat'):
        ramp = cmds.shadingNode(kind, asTexture=True)
        for i in cmds.getAttr(ramp+'.ramp', multiIndices=True) or []:
            cmds.removeMultiInstance(ramp+'.ramp[%d]'%i, b=True)
        for i, pos in enumerate((0,1)):
            cmds.setAttr(ramp+'.ramp[%d].ramp_Position'%i, pos)
            if kind == 'aiRampRgb':
                cmds.setAttr(ramp+'.ramp[%d].ramp_Color'%i, pos,pos,pos,type='double3')
            else:
                cmds.setAttr(ramp+'.ramp[%d].ramp_FloatValue'%i, pos)
            cmds.setAttr(ramp+'.ramp[%d].ramp_Interp'%i, 1)
        cmds.connectAttr(source+'.outColorR', ramp+'.input')
        output = 'outColorR' if kind == 'aiRampRgb' else 'outValue'
        for channel in 'RGB': cmds.connectAttr(ramp+'.'+output, mat+'.color'+channel, force=True)
        for label, mode, tile, wrap_uvs, wrap, offset, scale in cases:
            for key, val in dict(type=mode,wrapUvs=wrap_uvs,wrap=wrap,offset=offset,offsetScale=scale).items():
                cmds.setAttr(ramp+'.'+key,val)
            cmds.polyEditUV(plane+'.map[*]', uValue=tile[0]-tile_before[0], vValue=tile[1]-tile_before[1])
            tile_before = tile
            tv._active_udim_tile = tile
            tv._subgraph_cache.clear(); tv._sync_eval_cache.clear()
            cc, arr, _ = tv._evaluate_color_source(ramp, out_plug=output)
            preview = np.full((64,64),cc[0],dtype=np.float32) if arr is None else arr[...,0]
            prefix = OUT / (kind+'-'+label)
            cmds.setAttr('defaultRenderGlobals.imageFilePrefix', prefix.as_posix(), type='string')
            cmds.arnoldRender(seq='',w=64,h=64,cam=cam,srv=False)
            ref = read_exr(prefix.with_suffix('.exr'))[...,0]
            error = np.abs(preview[4:-4,4:-4]-ref[4:-4,4:-4])
            row = dict(kind=kind,case=label,mae=float(error.mean()),p99=float(np.quantile(error,.99)))
            results.append(row)
            print(json.dumps(row),flush=True)
    (OUT/'results.json').write_text(json.dumps(results,indent=2))
    assert all(r['mae'] < .005 and r['p99'] < .015 for r in results), results


if __name__ == '__main__':
    maya.standalone.initialize(name='python')
    try: main()
    finally: maya.standalone.uninitialize()
