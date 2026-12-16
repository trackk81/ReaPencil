"""mayapy -s -B tests/maya_procedural_gpu.py

Exercise Maya DG export with the real RTX material encoder. Native texture
uploads are intercepted so unexpected UV sampling or generated maps fail.
"""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def check():
    from maya import cmds
    from reatoon import toon_viewport as tv, direct_settings
    cmds.loadPlugin('mtoa',quiet=True)
    cmds.optionVar(intValue=('reaPencilAllowLegacyTextureBake',0))
    shader = cmds.createNode('aiStandardSurface')
    sg = cmds.sets(renderable=True,noSurfaceShader=True,empty=True)
    cmds.connectAttr(shader+'.outColor',sg+'.surfaceShader')
    def no_bake(*args,**kwargs):
        raise AssertionError('Unexpected texture generation: '+repr(args[:1]))
    def records(n, out='outColor'):
        if not cmds.isConnected(n+'.'+out,shader+'.baseColor'):
            cmds.connectAttr(n+'.'+out, shader+'.baseColor',force=True)
        spec = tv.extract_shading_engine(sg)
        assert spec and spec['base_tex_id']==-1, n
        layers = spec['rtx_proj_layers']
        assert any(p[6]>>24==32 for p in layers), (n,layers)
        assert all(p[4]==-1 for p in layers), n
        assert any((p[6]>>8)&7 ==1 for p in layers), n
        return layers

    with patch.object(tv, '_library', MagicMock()), patch.object(tv, 'rtx_enabled', return_value=True), \
         patch.object(tv,'_live_texture',side_effect=no_bake), patch.object(cmds,'colorAtPoint',side_effect=no_bake), \
         patch.object(tv,'_upload_texture_array',side_effect=no_bake), patch.object(tv,'_universal_sample_shading_node',side_effect=no_bake):
        place = cmds.createNode('place2dTexture')
        textures = {}
        for nt, attr in [('noise','amplitude'), ('fractal','ratio'), ('checker','contrast'),
                         ('cloth','uWave'), ('grid','uWidth'), ('ramp','colorEntryList[0].position')]:
            node = cmds.createNode(nt)
            textures[nt] = node
            if nt=='ramp':
                for i in range(3):
                    cmds.setAttr(node+'.colorEntryList[%s].position'%i,i*.5)
                    cmds.setAttr(node+'.colorEntryList[%s].color'%i,i*.5,0.,1-i*.5,type='double3')
            cmds.connectAttr(place+'.outUV',node+'.uvCoord')
            seq=records(node)
            assert len(seq)==(6 if nt=='ramp' else 3)
            cmds.setAttr(node+'.'+attr,.23)
            changed=records(node)
            assert changed!=seq, (node,attr)
            cmds.setAttr(place+'.repeatU',cmds.getAttr(place+'.repeatU')+.33)
            assert records(node)!=changed, 'placement ignored: '+node
            assert (tv._gpu_chain(node,'outAlpha',13,None)[0][6]>>20)&7 == 4
            print('GPU',nt,len(seq),flush=True)
        blend=cmds.createNode('blendColors')
        cmds.connectAttr(textures['checker']+'.outColor',blend+'.color1')
        cmds.connectAttr(textures['ramp']+'.outColor',blend+'.color2')
        cmds.connectAttr(textures['noise']+'.outAlpha',blend+'.blender')
        assert len(records(blend,'output'))==15
        for nt in ('remapColor','remapHsv','remapValue','gammaCorrect','luminance'):
            node=cmds.createNode(nt)
            attr='inputValue' if nt=='remapValue' else 'color' if nt.startswith('remap') else 'value'
            output='outAlpha' if attr=='inputValue' else 'outColor'
            cmds.connectAttr(textures['ramp']+'.'+output,node+'.'+attr)
            layers=tv._gpu_chain(node,'outValue' if nt in ('remapValue','luminance') else 'outColor',2,None)
            assert any((p[6]>>24)==32 for p in layers),nt
        layer=cmds.createNode('layeredTexture')
        for idx,nt in enumerate(('ramp','grid','cloth')):
            cmds.connectAttr(textures[nt]+'.outColor',layer+'.inputs[%d].color'%idx)
        cmds.connectAttr(textures['fractal']+'.outAlpha',layer+'.inputs[1].alpha')
        assert len(records(layer))>12
        cmds.optionVar(intValue=('reaPencilAllowLegacyTextureBake',1))
        assert len(records(layer))>12
        cmds.optionVar(intValue=('reaPencilAllowLegacyTextureBake',0))
        facing=cmds.createNode('samplerInfo')
        ramp=cmds.createNode('ramp')
        cmds.connectAttr(facing+'.facingRatio',ramp+'.vCoord')
        seq=records(ramp)
        assert seq[0][6] & 2048 and seq[0][6]>>24==9
        for nt in ('aiNoise','aiCellNoise','aiAmbientOcclusion','aiCurvature'):
            assert records(cmds.createNode(nt))[0][6]>>24==9, nt
        with patch.object(tv,'rtx_enabled',return_value=False):
            for node in (layer,ramp,textures['fractal']):
                assert tv._evaluate_color_source(node)[1] is None
        print('PASS direct UV graph, control edits, layered textures and swizzles',flush=True)


if __name__=='__main__':
    private = tempfile.mkdtemp(prefix='rp-uv-program-',dir=os.environ.get('RP_TEST_ROOT'))
    os.environ.update(MAYA_APP_DIR=private, MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1')
    from maya import standalone
    standalone.initialize(name='python')
    try:
        check()
    finally:
        standalone.uninitialize()

