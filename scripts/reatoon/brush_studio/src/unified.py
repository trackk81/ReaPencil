"""Brush Studio 1.8. Install only on request; never change light/shape flags."""
import os
from pathlib import Path
from maya import cmds as c

ROOT = Path(__file__).resolve().parent.parent
TYPE = 'aiBrushUnifiedShadow'


def register():
    if TYPE in c.allNodeTypes():
        return
    dll = ROOT / 'bin' / 'BSUnifiedShadow.dll'
    bridge = ROOT / 'bridge' / 'BSUnifiedShadowBoot.dll'
    if not (dll.is_file() and bridge.is_file()):
        raise RuntimeError('그림자 경계 통합에는 Brush Studio 1.8의 bin, bridge 폴더가 필요합니다.')
    path = dll.parent.as_posix()
    prev = os.environ.get('ARNOLD_PLUGIN_PATH', '')
    if os.path.normcase(path) not in [os.path.normcase(p) for p in prev.split(os.pathsep)]:
        os.environ['ARNOLD_PLUGIN_PATH'] = path + (os.pathsep + prev if prev else '')
    if not c.pluginInfo('mtoa', q=True, loaded=True):
        c.loadPlugin('mtoa', quiet=True)
    if TYPE not in c.allNodeTypes():
        c.arnoldPlugins(loadExtension=bridge.as_posix())
    if TYPE not in c.allNodeTypes():
        raise RuntimeError('그림자 경계 통합 셰이더 등록 실패. Maya 2025와 MtoA 버전을 확인하세요.')


def _shared(g, n):
    """One normalized edge per set, independent of pigment opacity and line angle."""
    b = g.brush
    edge = g._lookup(n, 'UnifiedEdge')
    if edge:
        return edge, g._lookup(n, 'UnifiedStrokes')
    old = g._lookup(n, 'PencilMask')
    cast = g._lookup(n, 'Cast')
    if not old or not cast:
        raise ValueError('셋의 연필 또는 빗금 노드를 찾지 못했습니다.')
    # Older 1.7 scenes embed the original OSL. Keep it unmodified for comparison.
    edge = b._bind(n, g.hatch.compile_node(n, 'BS_UnifiedEdge', 'BrushPencil.osl'))
    g._save(n, 'UnifiedEdge', edge)
    c.setAttr(edge+'.SingleBoundary', 1)
    c.setAttr(edge+'.PencilInkDensity', 1.)
    for attr in [*g.PENCIL, 'PencilSpace', 'HatchDirection']:
        if attr not in ('PencilInkDensity', 'PencilEdgeSpread'):
            b.link(n+'.'+attr, edge+'.'+attr)
    for key in g.KEYS:
        b.link(n+'.Cast'+key, edge+'.'+key)
    for attr in ('Lip','Blocked'):
        b.link(b.source(old+'.'+attr), edge+'.'+attr)
    # Shrink the cone as Amount goes to zero. Crossfading a sharp mask
    # with a broad one would bring the straight line back at half strength.
    width = b._utility(n,'multDoubleLinear','BS_UnifiedSpread')
    b.link(n+'.PencilEdgeSpread', width+'.input1')
    b.link(n+'.PencilAmount', width+'.input2')
    def cone(plug, name):
        src = b.source(plug).split('.')[0]
        if not src or c.nodeType(src) != 'aiAmbientOcclusion':
            raise ValueError('그림자 차폐 연결을 확인하세요. '+plug)
        node = b._utility(n, 'aiAmbientOcclusion', name)
        for key in ('black', 'white'):
            c.setAttr(node+'.'+key, *c.getAttr(src+'.'+key)[0], type='float3')
        for key in ('nearClip', 'falloff', 'samples'):
            c.setAttr(node+'.'+key, c.getAttr(src+'.'+key))
        for key in ('normalCamera', 'farClip'):
            b.link(b.source(src+'.'+key), node+'.'+key)
        b.link(width+'.output', node+'.spread')
        return node+'.outColor'
    b.link(cone(old+'.Penumbra','BS_UnifiedFeather'),edge+'.Penumbra')
    # Strokes are computed across the whole receiver. The native mix clips
    # both inks exactly once. Distance still varies cross-hatch pressure.
    strokes = b._bind(n, g.hatch.compile_node(n,'BS_UnifiedStrokes'))
    g._save(n,'UnifiedStrokes',strokes)
    g._lines(n, strokes, True)
    c.setAttr(strokes+'.Blocked', 1.,1.,1., type='float3')
    b.link(cone(cast+'.Proximity','BS_UnifiedProximity'), strokes+'.Proximity')
    for name in ('CastAmount','CastCross'):
        b.link(n+'.'+name, strokes+'.'+name)
    for key in g.KEYS:
        b.link(n+'.Cast'+key, strokes+'.'+key)
    return edge, strokes


def wrap(g, n, owner):
    if g._lookup(owner, 'UnifiedSurface'):
        return
    b = g.brush
    owned = set(b.owned(owner))
    def mix_source(plug):
        src = b.source(plug).split('.')[0]
        if src not in owned or c.nodeType(src) != 'aiMixShader':
            raise ValueError('기존 연필 셰이더 연결을 확인하세요. '+plug)
        return src
    dest = g._lookup(owner,'PencilSwitch')+'.shader2'
    style = mix_source(dest)
    fill = mix_source(style+'.shader1')
    over = mix_source(style+'.shader2')
    if not c.isConnected(n+'.PencilHatch',style+'.mix') or not c.isConnected(fill+'.outColor',over+'.shader1'):
        raise ValueError('기존 연필 셰이더의 사용자 연결을 유지했습니다. '+style)
    paint, pigment, ink = [b.source(p) for p in (fill+'.shader1',fill+'.shader2',over+'.shader2')]
    if not all((paint, pigment, ink)):
        raise ValueError('연필 색과 빗금 재질을 확인하세요. '+owner)
    edge, strokes = _shared(g, n)
    shader = g.hatch.shader(owner, TYPE, 'BS_UnifiedShadow')
    g._save(owner,'UnifiedSurface',shader)
    for src, port in [(style+'.outColor','legacy'),(paint,'paint'),(pigment,'fill'),(ink,'ink'),
                      (edge+'.Coverage','boundary'),(strokes+'.Coverage','strokes')]:
        b.link(src, shader+'.'+port)
    for name, port in [('PencilUnified','unified'),('PencilHatch','overlay'),
                       ('PencilInkDensity','density'),('PencilEnabled','pencil'),
                       ('ShadowEnabled','master'),('ShadowHatchInspect','inspect'),
                       ('CastKeyShadow','keyCast'),('CastKeyStrength','keyStrength'),
                       ('CastKeyVisible','keyVisible'),('CastKeyParentVisible','keyParent')]:
        b.link(n+'.'+name, shader+'.'+port)
    b.link(shader+'.outColor', dest)
