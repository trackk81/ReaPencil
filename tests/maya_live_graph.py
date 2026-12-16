"""Run with Maya 2025 mayapy. Uses real DG connections and records uploads without a viewport."""
import sys
from pathlib import Path
import maya.standalone
maya.standalone.initialize()
from maya import cmds
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import toon_viewport as vp
from unittest.mock import MagicMock, patch

@patch.object(vp.direct_settings, 'allow_bake', lambda: False)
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
    # The direct graph uses one resident image and sends control points with
    # the material. An HSV edit must update the changed knot, never a LUT.
    assert [x[6] >> 24 for x in first] == [8,32]+[33]*6, first
    assert first[1][6] & 127 == 11 and first[1][6] >> 8 & 7 == 1
    assert vp._library.rp_toon_set_texture.call_count == 1
    cmds.setAttr(hsv+'.value[1].value_FloatValue', 0.4)
    second = layers()
    assert first[:-1] == second[:-1] and first[-1] != second[-1]
    assert abs(second[-1][0][1]-.4) < 1e-6
    assert vp._library.rp_toon_set_texture.call_count == 1
    assert vp._library.rp_toon_set_texture.call_args.args[2:4] == (1024,512)
    assert vp._next_tex_id == 1
    assert vp._curve_snapshot(hsv, vp._curve_attrs['remapHsv'])
    remap = cmds.createNode('remapValue')
    cmds.connectAttr(f+'.outColorG', remap+'.inputValue')
    scalar = vp._gpu_chain(remap, 'outValue', 2, None)
    assert [x[6] >> 24 for x in scalar] == [8,32,33,33]
    assert scalar[0][6] >> 20 & 7 == 2 and scalar[1][6] >> 8 & 7 == 2
    assert scalar[1][6] & 127 == 8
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
    assert [x[6] >> 24 for x in spec['rtx_proj_layers']] == [8,32]+[33]*6+[1,8,32,33,33]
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
    graph_sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(shader+'.outColor', graph_sg+'.surfaceShader')
    vp._active_sgs.add(graph_sg)
    vp._register_sg_upstream(graph_sg)
    spec = vp.extract_shading_engine(graph_sg)
    seq = spec['rtx_proj_layers']
    assert [x[6] >> 24 for x in seq[-17:]] == [9,32]+[33]*6+[32,14,8,19,14,8,17,16,11]
    assert seq[-16][6] & 127 == 10 and seq[-9][6] & 127 == 7
    assert seq[-1][6] >> 8 & 7 == 4
    slots = vp._next_tex_id
    # Fixed-size corrections use the opcode patch. Variable-length curves
    # recompile the affected channel through the same path as viewport sync.
    def edit_channel(node, attr, value):
        vp._channel_edits[graph_sg] = {node}
        vp._edited_plugs.pop(graph_sg, None)
        cmds.setAttr(node+'.'+attr, value)
        assert vp._patch_material_channels(graph_sg, spec, None)
        ref = vp.extract_shading_engine(graph_sg)
        assert vp._spec_sig(spec) == vp._spec_sig(ref)
        assert spec['_graph_records'] == ref['_graph_records']
        assert vp._next_tex_id == slots
    edit_channel(noise, 'amplitude', .31)
    updated = spec['rtx_proj_layers']
    assert updated[-17][0] != seq[-17][0] and updated[-16:] == seq[-16:]
    assert all(x is y for x,y in zip(updated[:-17], seq[:-17]))
    edit_channel(arn, 'ramp[0].ramp_Position', .33)
    assert spec['rtx_proj_layers'] != updated
    seq = spec['rtx_proj_layers']
    vp._channel_edits[graph_sg] = {cc}
    cmds.setAttr(cc+'.gamma', .85)
    assert vp._patch_graph_inputs(graph_sg, spec)
    assert spec['rtx_proj_layers'][8] != seq[8]
    vp._channel_edits[graph_sg] = {cc}
    vp._dirty_sgs_has_conn.add(graph_sg)
    assert not vp._patch_graph_inputs(graph_sg, spec)
    vp._dirty_sgs_has_conn.discard(graph_sg)
    for axis in (1, 2):
        edit_channel(arn, 'type', axis)
        uv = vp._gpu_chain(arn, 'outColor', 1, None)
        assert [x[6] >> 24 for x in uv] == [32,33]
        assert uv[0][6] & 127 == 7 and uv[0][0][3] == axis
        assert not vp._patch_graph_inputs(graph_sg, spec)
    vp._active_sgs.discard(graph_sg)
    cmds.setAttr(arn+'.type', 0)
    ramp = cmds.createNode('ramp')
    cmds.setAttr(ramp+'.colorEntryList[0].position', .2)
    cmds.setAttr(remap+'.value[0].value_FloatValue', .3)
    ramp_flags = vp._gpu_chain(ramp, 'outColor', 1, None)[0][6]
    assert ramp_flags >> 24 == 32 and ramp_flags & 127 == 1
    assert vp._curve_snapshot(ramp, vp._curve_attrs['ramp'])
    assert vp._curve_snapshot(remap, vp._curve_attrs['remapValue'])
    blend = cmds.createNode('blendColors')
    cmds.connectAttr(f+'.outColor', blend+'.color1')
    direct = vp._gpu_chain(blend,'output',1,None)
    assert [x[6] >> 24 for x in direct] == [8,14,8,32] and direct[-1][6] & 127 == 12
    assert vp._next_tex_id == slots
    vp._geom_dirty = vp._all_sgs_dirty = False
    vp._drag_nodes.add(blend)
    real_sync = vp._sync_scene
    # Legacy tile sizing is relevant only to the optional compatibility path.
    with patch.object(vp.direct_settings, 'allow_bake', return_value=True):
        vp._sync_scene = lambda force: vp._evaluate_color_source(blend)[1].shape
        assert vp.sync() == (128,256,4)
        vp._finish_live_drag()
        assert vp.sync() == (512,1024,4)
        vp._sync_scene = real_sync
    # A file can feed an active shader and a disconnected editor branch.
    # Only changes on the consumer side of a live connection may invalidate it.
    shader = cmds.createNode('aiStandardSurface')
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(shader+'.outColor', sg+'.surfaceShader')
    cmds.connectAttr(f+'.outColor', shader+'.baseColor')
    vp._active_sgs.add(sg)
    vp._register_sg_upstream(sg)
    side = cmds.createNode('remapHsv')
    vp._watch_single_obj(vp._om_dep(side).object())
    with patch.object(vp, 'mark_dirty') as dirty, patch.object(vp, '_schedule_vp_refresh') as refresh:
        cmds.connectAttr(f+'.outColor', side+'.color')
        cmds.select(side, replace=True)
        cmds.setAttr(side+'.hue[0].hue_FloatValue', .23)
        dirty.assert_not_called()
        refresh.assert_not_called()
        assert sg not in vp._node_to_sgs.get(side, ())
        cmds.connectAttr(side+'.outColor', shader+'.baseColor', force=True)
        assert dirty.called and sg in vp._dirty_sgs_has_conn
        vp._register_sg_upstream(sg)
        dirty.reset_mock()
        cmds.setAttr(side+'.hue[0].hue_FloatValue', .61)
        assert dirty.called
        dirty.reset_mock()
        cmds.disconnectAttr(side+'.outColor', shader+'.baseColor')
        assert dirty.called
        cmds.connectAttr(f+'.outColor', shader+'.baseColor')
        vp._register_sg_upstream(sg)
        assert sg in vp._node_to_sgs[f] and sg not in vp._node_to_sgs.get(side, ())
        dirty.reset_mock()
        refresh.reset_mock()
        cmds.setAttr(side+'.hue[0].hue_FloatValue', .11)
        dirty.assert_not_called()
        refresh.assert_not_called()
    # Rewire a two-tile GPU input while a second channel and transmission
    # projection follow the base instructions. No tile may be decoded again.
    tiles = {(0, 0): 'test.1001.exr', (1, 0): 'test.1002.exr'}
    cs = vp._get_node_texture_path_and_cs(f)[1]
    placement = vp._get_place2d_params(f)
    cmds.connectAttr(f+'.outColorR', shader+'.specularRoughness')
    cmds.connectAttr(noise+'.outColorR', shader+'.transmission')
    with patch.object(vp, '_detect_udim_tiles', return_value=tiles), \
            patch.object(vp, '_in_sync_eval', True), \
            patch.object(vp, '_resolve_source_color_and_tex', side_effect=AssertionError('tile re-evaluation')):
        for tile, path in tiles.items():
            key = ('tex2d', ('file', path, cs, placement))
            vp._upload_texture_array(vp.np.ones((2, 2, 4), dtype='float32'), key)
        vp._library.rp_toon_set_udim_set.return_value = vp.UDIM_TEX_ID_BASE
        resident = vp._resident_file_texture(f)
        assert resident >= vp.UDIM_TEX_ID_BASE
        spec = vp.extract_shading_engine(sg)
        tail = spec['rtx_proj_layers'][1]
        trans = spec['pbr_trans_proj_local_idx']
        assert trans == 2
        transmission = spec['rtx_proj_layers'][trans]
        assert transmission[6] & 32768 and transmission[4] == -1
        # Parameter records count toward graph offsets, but only executable
        # instructions have reverse lookups in _graph_records.
        for node, count in ((side, 8), (hsv, 8), (None, 0), (f, 1)):
            vp._edited_plugs.pop(sg, None)
            vp._channel_edits.pop(sg, None)
            if node:
                cmds.connectAttr(node+'.outColor', shader+'.baseColor', force=True)
            else:
                cmds.disconnectAttr(hsv+'.outColor', shader+'.baseColor')
            assert vp._patch_material_channels(sg, spec, None)
            assert spec['rtx_proj_layers'][count] is tail
            records = dict(spec['_graph_records'])
            assert records[count][0] == f and records[count][2] == 'outColorR'
            assert spec['pbr_trans_proj_local_idx'] == count + trans - 1
            assert spec['rtx_proj_layers'][count + trans - 1] is transmission
            if count:
                assert spec['rtx_proj_layers'][0][3] == resident
                assert records[1 if count == 8 else 0][0] == node
        cmds.setAttr(shader+'.metalness', .5)
        assert vp._patch_material_channels(sg, spec, None)
        assert spec['pbr_metalness'] == .5
        # Both candidate opacity and shadow transmission share the resident UDIM.
        cmds.connectAttr(side+'.outColor', shader+'.opacity')
        cmds.connectAttr(hsv+'.outColorG', shader+'.transmission', force=True)
        rays = vp.extract_shading_engine(sg)
        layers = rays['rtx_proj_layers']
        for offset, target in ((rays['pbr_trans_proj_local_idx'], 12),
                               (rays['opacity_tex_id'] ^ 0x40000000, 13)):
            assert offset >= 0 and layers[offset][3] == resident
            flags = layers[offset+1][6]
            assert ((flags >> 8) & 7) | ((flags >> 4) & 8) == target
            if target == 12:
                assert ((flags >> 20) & 7) == 2
        cmds.disconnectAttr(side+'.outColor', shader+'.opacity')
        cmds.connectAttr(noise+'.outColorR', shader+'.transmission', force=True)
        tiles[(1, 0)] = 'other.1002.exr'
        assert vp._resident_file_texture(f) < 0
    vp._sync_dep_cache.clear()
    # Restoring an unchanged branch can reuse its output. Editing the source
    # while detached must invalidate that binding even without an active SG.
    # Force compatibility specifically for this CPU cache regression.
    with patch.object(vp.direct_settings, 'allow_bake', return_value=True), \
            patch.object(vp, '_gpu_chain', return_value=[]), patch.object(
            vp, '_opacity_channel', wraps=vp._opacity_channel) as opacity:
        cmds.connectAttr(side+'.outColor',shader+'.opacity')
        vp._register_sg_upstream(sg)
        spec = vp.extract_shading_engine(sg)
        assert spec['opacity_tex_id'] >= 0
        for changed in (False, True):
            cmds.disconnectAttr(side+'.outColor',shader+'.opacity')
            vp._edited_plugs[sg] = {(shader,'opacity')}
            vp._channel_edits[sg] = {shader}
            assert vp._patch_material_channels(sg,spec,None)
            vp._register_sg_upstream(sg)
            if changed:
                cmds.setAttr(side+'.hue[0].hue_FloatValue',.9)
            calls = opacity.call_count
            cmds.connectAttr(side+'.outColor',shader+'.opacity')
            assert vp._patch_material_channels(sg,spec,None)
            assert opacity.call_count == calls + int(changed)
            vp._register_sg_upstream(sg)
    vp._active_sgs.discard(sg)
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
    vol = cmds.createNode('aiStandardVolume')
    slots = vp._next_tex_id
    for kind in ('aiNoise', 'aiCellNoise'):
        field = cmds.createNode(kind)
        assert vp._extract_standard_volume(vol)['pbr_trans_proj_local_idx'] == -1
        cmds.connectAttr(field+'.outColorR', vol+'.density')
        mapped = vp._extract_standard_volume(vol)
        assert len(mapped['rtx_proj_layers']) == 1 and mapped['pbr_trans_proj_local_idx'] == 0
        row = mapped['rtx_proj_layers'][0]
        assert row[6] & 32768 and row[4] == -1 and vp._next_tex_id == slots
        assert row[0][9] == int(kind == 'aiCellNoise')
        cmds.setAttr(field+'.amplitude', .34)
        updated = vp._extract_standard_volume(vol)['rtx_proj_layers'][0]
        assert abs(updated[0][10]-.34) < 1e-6 and vp._next_tex_id == slots
        cmds.disconnectAttr(field+'.outColorR', vol+'.density')
        assert vp._extract_standard_volume(vol)['pbr_trans_proj_local_idx'] == -1
    from reatoon import preview_renderers as panels
    with patch.object(panels, '_override', object()), patch.object(panels, '_last_active_panel', None), \
            patch.object(cmds, 'getPanel', return_value=['a','b']) as listing, \
            patch.object(cmds, 'modelEditor', return_value=panels.NAME) as editor, \
            patch.object(panels, 'is_suspended', return_value=False) as suspended:
        assert panels.any_override_active() and panels.any_override_active()
        assert listing.call_count == 1 and editor.call_count == 2
        suspended.side_effect = lambda p: p == 'a'
        assert panels.any_override_active() and panels._last_active_panel == 'b'
        editor.side_effect = RuntimeError('closed')
        assert not panels.any_override_active() and panels._last_active_panel is None
    with patch.object(vp, '_last_proxy_sig', (('particles', 'instancer', ()),)), \
            patch.object(vp, '_last_proxy_sync_time', None), patch.object(vp, '_animated_sg_inputs', {}), \
            patch.object(vp, 'mark_dirty') as dirty, patch.object(cmds, 'play', return_value=True), \
            patch.object(cmds, 'allNodeTypes') as types, patch.object(cmds, 'ls') as nodes, \
            patch.object(panels, 'any_override_active', return_value=True):
        vp._on_time_changed()
        types.assert_not_called()
        nodes.assert_not_called()
        dirty.assert_not_called()
        vp._last_proxy_sig = (('cache', 'gpuCache', 'animation.abc'),)
        vp._on_time_changed()
        dirty.assert_called_once()
        vp._last_proxy_sync_time = None
        vp._last_proxy_sig = (('standin', 'aiStandIn', 'frame.ass'),)
        with patch.object(cmds, 'getAttr', return_value=True):
            vp._on_time_changed()
        assert dirty.call_count == 2
    print('PASS playback panel lookup, suspension and close')
    print('PASS volume density mapping')
    print('PASS live graphs, stable slots, light map edits and Qt mouse press/release')

try:
    check()
finally:
    vp._remove_callbacks(vp._node_callbacks)
    maya.standalone.uninitialize()
