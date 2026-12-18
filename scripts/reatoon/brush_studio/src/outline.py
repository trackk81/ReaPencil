"""Set-local, full-frame Arnold silhouette ink. No Maya render callbacks."""
from pathlib import Path
import os
from uuid import uuid4
from maya import cmds as c

ROOT=Path(__file__).resolve().parent.parent
TYPE='aiImagerBrushOutline'
CONTROLS={
    'OutlineWidth':(1.45,0.,12.),
    'OutlineOffset':(2.,0.,32.),
    'OutlineOpacity':(.92,0.,1.),
    'OutlineSpacing':(2.8,0.,12.),
    'OutlineWobble':(1.2,0.,12.),
    'OutlineBreaks':(.28,0.,1.),
    'OutlineSeed':(17,0,999),
}
PORTS=dict(OutlineWidth='thickness',OutlineOffset='gap',OutlineOpacity='opacity',
           OutlineSpacing='spacing',OutlineWobble='wobble',OutlineBreaks='breaks',
           OutlineSeed='seed',OutlineColor='ink',OutlinePasses='strokes',OutlineBoil='cadence')
STYLES={
    'Clean': (1.65, 1.5, .97, 2.8, 0., 0., 0),
    'Double': (1.55, 1.8, .92, 3.3, 1.65, .26, 1),
    'Sketch': (1.42, 1.5, .94, 2.5, 3.15, .52, 3),
}

def register():
    if TYPE in c.allNodeTypes():
        return
    dll=ROOT/'bin'/'BSOutline.dll'
    bridge=ROOT/'bridge'/'BSOutlineBoot.dll'
    if not (dll.is_file() and bridge.is_file()):
        raise RuntimeError('Brush Studio의 bin 및 bridge 폴더를 실행 파일과 함께 두세요.')
    path=dll.parent.as_posix()
    prev=os.environ.get('ARNOLD_PLUGIN_PATH','')
    if path not in prev.split(os.pathsep):
        os.environ['ARNOLD_PLUGIN_PATH']=path+(os.pathsep+prev if prev else '')
    if not c.pluginInfo('mtoa',q=True,loaded=True):
        c.loadPlugin('mtoa',quiet=True)
    if TYPE not in c.allNodeTypes():
        c.arnoldPlugins(loadExtension=bridge.as_posix())
    if TYPE not in c.allNodeTypes():
        raise RuntimeError('Arnold 바깥선 플러그인 등록 실패. Maya 2025와 MtoA 버전을 확인하세요.')


def setup(g,n):
    register()
    if not c.objExists('defaultArnoldRenderOptions.imagers'):
        from mtoa.core import createOptions
        createOptions()
    b=g.brush
    c.addAttr(n,ln='OutlineEnabled',at='bool',dv=False,keyable=True)
    for key,(v,lo,hi) in CONTROLS.items():
        c.addAttr(n,ln=key,at='long' if key=='OutlineSeed' else 'double',
                  dv=v,min=lo,max=hi,keyable=True)
    c.addAttr(n,ln='OutlinePasses',at='enum',enumName='One:Two:Three:Four:Five',dv=1,keyable=True)
    c.addAttr(n,ln='OutlineBoil',at='enum',enumName='Still:On ones:On twos:On threes',dv=0,keyable=True)
    g._vector(n,'OutlineColor',(.012,.009,.021))
    obj=g._save(n,'Outline',b._bind(n,c.createNode(TYPE,name='BS_OuterInk',skipSelect=True)))
    c.setAttr(obj+'.mask','bs_ink_'+uuid4().hex[:16],type='string')
    for key,field in PORTS.items():
        b.link(n+'.'+key,obj+'.'+field)
    gate=b._utility(n,'multDoubleLinear','BS_OutlineGate')
    b.link(n+'.HatchEnabled',gate+'.input1')
    b.link(n+'.OutlineEnabled',gate+'.input2')
    b.link(gate+'.output',obj+'.enable')
    # A frame-valued DG signal, with no script jobs or expressions.
    b.link('time1.outTime',obj+'.clocktime')
    clock=b.source(obj+'.clocktime').split('.')[0]
    if c.nodeType(clock) in ('timeToUnitConversion','unitConversion'):
        b._bind(n,clock)
    stack='defaultArnoldRenderOptions.imagers'
    idx=max(c.getAttr(stack,multiIndices=True) or [-1])+1
    b.link(obj+'.message',stack+'[%d]'%idx)


def wrap(g,n,owner,sg):
    b=g.brush
    obj=g._lookup(n,'Outline')
    if not obj or not c.objExists(obj+'.mask'):
        raise RuntimeError('바깥선 이미저를 찾지 못했습니다. BrushStudio_Sets.py 실행 후 씬을 다시 여세요.')
    if g._lookup(owner,'OutlineWriter'):
        return
    nodes=set(b.owned(owner))
    for slot in ('aiSurfaceShader','surfaceShader'):
        plug=sg+'.'+slot
        base=b.source(plug) if c.objExists(plug) else ''
        if base and base.split('.')[0] in nodes and c.nodeType(base.split('.')[0])=='aiMixShader':
            break
    else:
        raise RuntimeError('셋의 셰이더 출력을 확인하세요. '+sg)
    wr=g._save(owner,'OutlineWriter',b._utility(owner,'aiWriteFloat','BS_OutlineMatte'))
    c.setAttr(wr+'.aovName',c.getAttr(obj+'.mask'),type='string')
    c.setAttr(wr+'.input',1.)
    if c.objExists(wr+'.blendOpacity'):
        c.setAttr(wr+'.blendOpacity',True)
    # MtoA 5.4 exports blend_opacity via the shorter Maya name "blend".
    if not c.objExists(wr+'.blend'):
        c.addAttr(wr,ln='blend',at='bool',dv=True,hidden=True)
    c.setAttr(wr+'.blend',True)
    b.link(base,wr+'.beauty')
    b.link(wr+'.outColor',plug)


def preset(n,name):
    keys=('OutlineWidth','OutlineOffset','OutlineOpacity','OutlineSpacing',
          'OutlineWobble','OutlineBreaks','OutlinePasses')
    for field,val in zip(keys,STYLES[name]):
        c.setAttr(n+'.'+field,val)
