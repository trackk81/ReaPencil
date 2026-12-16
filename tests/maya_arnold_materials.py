"""Run with mayapy to test Arnold shader plugs and GPU graph dispatch."""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
import maya.standalone
maya.standalone.initialize(name='python')
from maya import cmds
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import toon_viewport as vp


def compare_incremental():
    # Compare native bucket inputs and operation order against a cold compile.
    noise = cmds.createNode('aiNoise')
    second = cmds.createNode('aiNoise')
    cmds.setAttr(second+'.amplitude', .42)
    checks = 0
    for nt, fields in (
        ('aiStandardSurface', [('baseColor',1), ('metalness',3), ('specularRoughness',2),
                               ('specular',4), ('subsurfaceColor',5), ('coat',6),
                               ('emissionColor',7), ('transmissionColor',8),
                               ('specularColor',9), ('coatColor',10), ('coatRoughness',11)]),
        ('aiOpenPBRSurface', [('baseColor',1), ('baseMetalness',3), ('coatWeight',6)]),
        ('aiCarPaint', [('baseColor',1), ('specularRoughness',2), ('coat',6)]),
        ('aiToon', [('baseColor',0), ('specularColor',0)]),
        ('aiLambert', [('KdColor',1)]),
    ):
        shader = cmds.createNode(nt)
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(shader+'.outColor', sg+'.surfaceShader')
        if nt == 'aiStandardSurface':
            for name in ('subsurface','emission','transmission'):
                cmds.setAttr(shader+'.'+name,.5)
        vp._active_sgs.add(sg)
        vp._register_sg_upstream(sg)
        spec = vp.extract_shading_engine(sg)
        for name, dst in fields:
            attr = shader+'.'+name
            suffix = '.outColor' if cmds.getAttr(attr,type=True) in ('float3','double3') else '.outColorR'
            for node in (noise, second, None):
                vp._edited_plugs.pop(sg, None)
                vp._channel_edits.pop(sg, None)
                if node:
                    cmds.connectAttr(node+suffix, attr, force=True)
                else:
                    cmds.disconnectAttr(second+suffix, attr)
                assert vp._patch_material_channels(sg,spec,None), (nt,name,node)
                vp._register_sg_upstream(sg)
                ref = vp.extract_shading_engine(sg)
                assert vp._spec_sig(spec) == vp._spec_sig(ref), (nt,name,node,[k for k in ref if not k.startswith('_') and ref[k]!=spec[k]])
                assert spec.get('_graph_records') == ref.get('_graph_records')
                if node and dst:
                    assert any(((op[6]>>8)&7 | (op[6]>>4)&8)==dst for op in spec['rtx_proj_layers']), (nt,name,dst)
                checks += 1
        vp._active_sgs.remove(sg)
    print('PASS incremental comparisons', checks)


@patch.object(vp.direct_settings, 'allow_bake', lambda: False)
def check():
    cmds.loadPlugin('mtoa', quiet=True)
    vp.rtx_enabled = lambda: True
    vp._library = MagicMock()
    nodes = {}
    for nt in (*vp._ARNOLD_EXTRA, 'aiMatte'):
        if nt not in cmds.allNodeTypes():
            print('Unavailable:', nt)
            continue
        n = cmds.createNode(nt)
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(n+'.outColor', sg+'.surfaceShader')
        nodes[nt] = (n, sg)
        if nt in ('aiAxfShader','aiMaterialXShader'):
            assert vp.extract_shading_engine(sg) is None
            continue
        s = vp.extract_shading_engine(sg)
        assert s and s['source_kind'] == nt, (nt, s)
        assert vp._push_bucket_to_cpp(sg, s, '')
        print('OK', nt, s['base_color'], s['spec_weight'], s['pbr_scalar_opacity'])
    n, sg = nodes['aiOpenPBRSurface']
    for attr,val in [('baseWeight',.6),('baseMetalness',.8),('coatWeight',.2),('geometryOpacity',.4),
                     ('fuzzWeight',.45),('subsurfaceWeight',.15),('thinFilmThickness',.4),('thinFilmWeight',1.)]:
        cmds.setAttr(n+'.'+attr,val)
    s = vp.extract_shading_engine(sg)
    for k,v in [('base_weight',.6),('pbr_metalness',.8),('pbr_coat_weight',.2),('pbr_scalar_opacity',.4),
                ('pbr_sheen_weight',.45),('pbr_subsurface',.15),('pbr_thin_film_thickness',400.)]:
        assert abs(s[k]-v)<1e-4, (k,s[k],v)
    noise = cmds.createNode('aiNoise')
    cmds.connectAttr(noise+'.outColorR', n+'.baseMetalness')
    s = vp.extract_shading_engine(sg)
    # Direct mode emits the 3D signal first. Its raw RGB gradient performs
    # the final red swizzle and writes the result to baseMetalness.
    rows = s['rtx_proj_layers']
    assert [r[6] >> 24 for r in rows] == [9, 32] + [33]*6
    assert rows[0][6] & 32768 and rows[0][4] == -1
    flags = rows[1][6]
    assert flags & 127 == 10 and (flags>>20)&7 == 1 and (flags>>8)&7 == 3
    assert all(r[4] == -1 for r in rows)
    n, sg = nodes['aiLambert']
    cmds.setAttr(n+'.KdColor',.2,.3,.4,type='float3')
    s = vp.extract_shading_engine(sg)
    assert abs(s['base_color'][1]-.3)<1e-5 and s['spec_weight']==0
    for nt,op in [('aiShadowMatte',21),('aiWireframe',22),('aiTwoSided',23),('aiHair',24),
                  ('aiUtility',25),('aiStandardHair',26),('aiCarPaint',20)]:
        n,sg=nodes[nt]
        if nt=='aiCarPaint':
            cmds.setAttr(n+'.flakeDensity',.55)
        assert vp.extract_shading_engine(sg)['rtx_proj_layers'][-1][6]>>24==op, nt
    layer = cmds.createNode('aiLayerShader')
    cmds.setAttr(layer+'.enable2',True)
    cmds.setAttr(layer+'.mix2',.3)
    for i,nt in enumerate(('aiLambert','aiStandard'),1):
        cmds.connectAttr(nodes[nt][0]+'.outColor',layer+'.input%d'%i)
    merged = vp._extract_shader_node(layer)
    assert merged['source_kind']=='aiLayerShader'
    assert abs(merged['rtx_proj_layers'][-1][2]-.3) < 1e-5
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'test.mtlx'
        path.write_text('''<materialx version="1.38"><standard_surface name="paint">
          <input name="base_color" type="color3" value="0.9, 0.2, 0.1"/>
          <input name="specular_roughness" type="float" value="0.42"/>
          </standard_surface><surfacematerial name="body">
          <input name="surfaceshader" nodename="paint" type="surfaceshader"/>
          </surfacematerial></materialx>''')
        n, sg = nodes['aiMaterialXShader']
        cmds.setAttr(n+'.materialXFilePath',str(path),type='string')
        cmds.setAttr(n+'.materialName','body',type='string')
        spec = vp.extract_shading_engine(sg)
        assert spec['base_color'] == (.9,.2,.1) and spec['spec_roughness']==.42
    compare_incremental()
    print('PASS Arnold material checks')


try:
    check()
finally:
    vp._remove_callbacks(vp._node_callbacks)
    maya.standalone.uninitialize()
