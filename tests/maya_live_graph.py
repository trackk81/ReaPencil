"""Run with Maya 2025 mayapy. Uses real DG connections and records uploads without a viewport."""
import sys
from pathlib import Path
import maya.standalone
maya.standalone.initialize()
from maya import cmds
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import toon_viewport as vp
from unittest.mock import MagicMock

def check():
    cmds.loadPlugin('mtoa', quiet=True)
    vp.rtx_enabled = lambda: True
    vp._library = MagicMock()
    f = cmds.createNode('file')
    hsv = cmds.createNode('remapHsv')
    cmds.connectAttr(f+'.outColor', hsv+'.color')
    cmds.setAttr(f+'.fileTextureName', 'test.exr', type='string')
    vp._read_image_path_rgba = lambda *args: vp.np.ones((512,1024,4), dtype='float32')
    def layers():
        return vp._gpu_chain(hsv, 'outColor', 1, None)
    first = layers()
    assert [x[6] >> 24 for x in first] == [8,4], first
    assert vp._library.rp_toon_set_texture.call_count == 2
    cmds.setAttr(hsv+'.value[1].value_FloatValue', 0.4)
    second = layers()
    assert first == second
    assert vp._library.rp_toon_set_texture.call_count == 3
    assert vp._library.rp_toon_set_texture.call_args.args[2:4] == (512,1)
    assert vp._next_tex_id == 2
    assert vp._curve_snapshot(hsv, vp._curve_attrs['remapHsv'])
    remap = cmds.createNode('remapValue')
    cmds.connectAttr(f+'.outColorG', remap+'.inputValue')
    scalar = vp._gpu_chain(remap, 'outValue', 2, None)
    assert scalar[0][6] >> 20 & 7 == 2 and scalar[-1][6] >> 8 & 3 == 2
    for nt in ('fractal','noise'):
        proc = cmds.createNode(nt)
        before = vp._drag_snapshot(proc, nt)
        a = vp._gpu_chain(proc, 'outColor', 1, None)
        cmds.setAttr(proc+'.amplitude', .31)
        assert vp._drag_snapshot(proc, nt) != before
        b = vp._gpu_chain(proc, 'outColor', 1, None)
        assert a[0][0] != b[0][0] and a[0][4] == b[0][4]
    layer = cmds.createNode('layeredTexture')
    cmds.connectAttr(f+'.outColor', layer+'.inputs[5].color')
    cmds.setAttr(layer+'.inputs[1].color', .1, .2, .3, type='double3')
    before = vp._drag_snapshot(layer, 'layeredTexture')
    cmds.setAttr(layer+'.inputs[1].colorG', .8)
    after = vp._drag_snapshot(layer, 'layeredTexture')
    assert after != before
    cmds.setAttr(layer+'.inputs[1].alpha', .4)
    assert vp._drag_snapshot(layer, 'layeredTexture') != after
    shader = cmds.createNode('aiStandardSurface')
    cc = cmds.createNode('aiColorCorrect')
    cmds.connectAttr(hsv+'.outColor', cc+'.input')
    cmds.connectAttr(cc+'.outColor', shader+'.baseColor')
    cmds.connectAttr(remap+'.outValue', shader+'.specularRoughness')
    spec = vp._extract_standard_surface(shader)
    assert [x[6] >> 24 for x in spec['rtx_proj_layers']] == [8,4,1,8,6]
    arn = cmds.createNode('aiRampRgb')
    cmds.setAttr(arn+'.type', 0)
    noise = cmds.createNode('aiNoise')
    clamp = cmds.createNode('aiClamp')
    sub = cmds.createNode('aiSubtract')
    mul = cmds.createNode('aiMultiply')
    cmds.connectAttr(noise+'.outColorR', arn+'.input')
    cmds.connectAttr(arn+'.outColor', sub+'.input1')
    cmds.connectAttr(f+'.outColorR', mul+'.input1R')
    cmds.connectAttr(mul+'.outColor', sub+'.input2')
    cmds.connectAttr(sub+'.outColor', clamp+'.input')
    cmds.connectAttr(clamp+'.outColorR', shader+'.specular')
    spec = vp._extract_standard_surface(shader)
    seq = spec['rtx_proj_layers']
    assert [x[6] >> 24 for x in seq[-10:]] == [9,13,14,8,19,14,8,17,16,11]
    assert seq[-1][6] >> 8 & 7 == 4
    vp._channel_edits['sg'] = {noise}
    cmds.setAttr(noise+'.amplitude', .31)
    slots = vp._next_tex_id
    assert vp._patch_graph_inputs('sg', spec)
    updated = spec['rtx_proj_layers']
    assert updated[-10][0] != seq[-10][0] and updated[-9:] == seq[-9:]
    vp._channel_edits['sg'] = {arn}
    cmds.setAttr(arn+'.ramp[0].ramp_Position', .33)
    assert vp._patch_graph_inputs('sg', spec)
    assert vp._next_tex_id == slots
    vp._dirty_sgs_has_conn.add('sg')
    assert not vp._patch_graph_inputs('sg', spec)
    vp._dirty_sgs_has_conn.clear()
    for axis in (1, 2):
        cmds.setAttr(arn+'.type', axis)
        uv = vp._gpu_chain(arn, 'outColor', 1, None)
        assert len(uv) == 1 and uv[0][0][3] == axis
        assert not vp._patch_graph_inputs('sg', spec)
    cmds.setAttr(arn+'.type', 0)
    ramp = cmds.createNode('ramp')
    cmds.setAttr(ramp+'.colorEntryList[0].position', .2)
    cmds.setAttr(remap+'.value[0].value_FloatValue', .3)
    assert vp._gpu_chain(ramp, 'outColor', 1, None)[0][6] >> 24 == 10
    assert vp._curve_snapshot(ramp, vp._curve_attrs['ramp'])
    assert vp._curve_snapshot(remap, vp._curve_attrs['remapValue'])
    blend = cmds.createNode('blendColors')
    cmds.connectAttr(f+'.outColor', blend+'.color1')
    assert not vp._gpu_chain(blend,'output',1,None)
    vp._geom_dirty = vp._all_sgs_dirty = False
    vp._drag_nodes.add(blend)
    real_sync = vp._sync_scene
    vp._sync_scene = lambda force: vp._evaluate_color_source(blend)[1].shape
    assert vp.sync() == (128,256,4)
    vp._finish_live_drag()
    assert vp.sync() == (512,1024,4)
    vp._sync_scene = real_sync
    area = cmds.createNode('areaLight')
    vp._watch_single_obj(vp._om_dep(area).object())
    cmds.connectAttr(hsv+'.outColor', area+'.color')
    assert vp._sky_dirty
    vp._sync_light_gobos()
    assert f in vp._light_tex_nodes, (vp._light_tex_nodes, cmds.listHistory(hsv), vp._source_node(area,'color'),cmds.ls(type='areaLight'))
    vp._sky_dirty = False
    cmds.setAttr(f+'.fileTextureName','replacement.exr',type='string')
    assert vp._sky_dirty
    vp._sky_dirty = False
    cmds.disconnectAttr(hsv+'.outColor', area+'.color')
    assert vp._sky_dirty
    from PySide6 import QtWidgets, QtCore
    from unittest.mock import patch
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    vp._node_to_sgs[hsv] = {'testSG'}
    vp._active_sgs.add('testSG')
    vp._watch_single_obj(vp._om_dep(hsv).object())
    with patch.object(cmds, 'about', return_value=False):
        vp._install_live_drag()
    vp._drag_filter.eventFilter(app, QtCore.QEvent(QtCore.QEvent.MouseButtonPress))
    cmds.setAttr(hsv+'.value[1].value_FloatValue', .55)
    assert hsv in vp._drag_nodes and 'testSG' in vp._dirty_sgs_full
    vp._drag_filter.eventFilter(app, QtCore.QEvent(QtCore.QEvent.MouseButtonRelease))
    assert not vp._drag_nodes and not vp._drag_filter.timer.isActive()
    app.removeEventFilter(vp._drag_filter)
    print('PASS live graphs, stable slots, light map edits and Qt mouse press/release')

try:
    check()
finally:
    vp._remove_callbacks(vp._node_callbacks)
    maya.standalone.uninitialize()
