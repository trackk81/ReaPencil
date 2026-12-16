"""Translate connected OSL ports to bounded RTX surface programs.

The material graph is read on Maya's main thread. Unknown nodes and unsupported
expressions stay on the ordinary Arnold path, without changing scene wiring.
"""
from collections import defaultdict
from contextlib import contextmanager
import math

import numpy as np
from maya import cmds
from . import osl_compiler as compiler, osl_preview as preview, osl_source
from . import toon_viewport as tv

_OPTION = 'reaPencilOslGpu'
_BRUSH = 'cf756f86b1ec6c5f815e6a7554d878651adfa253e6e4027d7c0dd20df6d68158'
_IDENTITY = (1.,0.,0.,0., 0.,1.,0.,0., 0.,0.,1.,0., 0.,0.,0.,1.)
_WHITE = (1., 1., 1.)
_CHANNELS = {'baseColor': 0, 'metalness': 1, 'specularRoughness': 2, 'specular': 3,
             'normalCamera': 4, 'emissionColor': 5, 'specularColor': 6}
_suspended = False


def target(attr):
    return _CHANNELS.get(attr)


def enabled():
    return not cmds.optionVar(exists=_OPTION) or bool(cmds.optionVar(q=_OPTION))


def configure(state):
    cmds.optionVar(intValue=(_OPTION, int(state)))
    preview.rebuild()


@contextmanager
def fallback():
    global _suspended
    previous, _suspended = _suspended, True
    try:
        yield
    finally:
        _suspended = previous


def available():
    return (not _suspended and tv.rtx_enabled() and
            hasattr(tv._library, 'rp_toon_set_last_bucket_rtx_proj_extras') and enabled())


def _layer(matrix, flags=0, color=_WHITE, tex=-1, aux=-1):
    if len(matrix) != 16 or not all(math.isfinite(v) and abs(v) <= 3.4e38 for v in (*matrix, *color)):
        raise ValueError('Invalid OSL parameters')
    return (tuple(matrix), tuple(color), 1., tex, aux, -1, flags, 0.)


def _matrices(node):
    """World-space meshes in RTX need the Maya transform for object-space OSL."""
    sg, om = tv._compiling_sg, tv.om
    if not sg:
        raise ValueError('No object assigned')
    members = om.MFnSet(om.MSelectionList().add(sg).getDependNode(0)).getMembers(False)
    if not 0 < members.length() <= 128:
        raise ValueError('Ambiguous material transform')
    transform = None
    for i in range(members.length()):
        path = members.getComponent(i)[0]
        if not path.node().hasFn(om.MFn.kMesh):
            raise ValueError('Non-mesh assignment')
        current = path.inclusiveMatrix()
        if transform is not None and current != transform:
            raise ValueError('Multiple object spaces on one material')
        transform = current
    if transform.isSingular():
        raise ValueError('Degenerate object space')
    if not cmds.about(batch=True):
        preview._watch_mesh((node, 'gpu-object', sg, None), None, False)
    return tuple(transform.inverse()), tuple(transform)


def _texture(src, plug, uv1_nodes):
    if src in (uv1_nodes or ()) or plug not in ('outColor', 'outColorR', 'outColorG', 'outColorB', 'outAlpha'):
        raise ValueError('Unsupported texture coordinates')
    if plug == 'outAlpha' and tv._get_bool(src, 'alphaIsLuminance'):
        raise ValueError('Needs alpha conversion')
    tint, idx = tv._resolve_source_color_and_tex(src, 'outColor')
    if tuple(tint) != _WHITE or not 0 <= idx < 1 << 24:
        raise ValueError('No direct texture')
    return compiler.Texture(idx, {'outColorR':0, 'outColorG':1, 'outColorB':2, 'outAlpha':3}.get(plug))


def _bindings(node, source, uv1_nodes, brush=False, inputs=None, stack=()):
    # Retain fan-out identity: a linked shader can supply several named ports.
    if inputs is None:
        inputs = {}
    if node in stack or len(stack) >= 8 or len(inputs) >= 32:
        raise ValueError('Cyclic or oversized OSL graph')
    if node in inputs:
        return inputs[node]
    params = {}
    inputs[node] = params
    for name, kind in source.inputs.items():
        attr = source.input_plug(name)
        src, plug = tv._source_node(node, attr)
        nt = tv._om_type(src) if src else ''
        if nt in ('file', 'aiImage'):
            params[name] = _texture(src, plug, uv1_nodes)
        elif nt == 'aiOslShader' and not brush:
            linked = preview._source(src, plug)
            if not linked.code:
                raise ValueError('External OSL program')
            bindings = _bindings(src, linked, uv1_nodes, False, inputs, (*stack, node))
            params[name] = compiler.Link(linked.code, bindings, linked.output, linked.channel)
        elif brush and nt in preview._UTILITIES and plug == 'outColor':
            params[name] = preview._utility(src, nt)
        elif src and nt not in ('joint', 'network', 'transform', 'time', 'unitConversion',
                                'multDoubleLinear', 'addDoubleLinear') and not nt.startswith('animCurve'):
            raise ValueError('Requires Arnold shading graph')
        elif kind in ('color', 'vector'):
            # Child connections might contain independent per-pixel graphs.
            if not src and cmds.listConnections(node+'.'+attr, s=True, d=False):
                raise ValueError('Compound connections')
            params[name] = tv._get_rgb(node, attr)
        elif kind in ('float', 'int'):
            params[name] = cmds.getAttr(node+'.'+attr)
        else:
            raise ValueError('Non-numeric shader input')
    return params


def _program(node, source, outputs, uv1_nodes):
    bindings = _bindings(node, source, uv1_nodes)
    ops = compiler.compile_shader(source.code, bindings, outputs)
    if not 0 < len(ops) <= 128:
        raise ValueError('OSL instruction limit')
    obj = any(60 <= row[0] <= 65 for row in ops)
    inv, forward = _matrices(node) if obj else (_IDENTITY, None)
    layers = [_layer(inv, (30 << 24) | (len(ops) << 8) | int(obj))]
    if obj:
        layers.append(_layer(forward))
    data = []
    for op, dst, a, b, c, x, y, z in ops:
        # 23 bits, exactly representable as a numeric float32.
        if not 0 < op < 128 or not all(0 <= r < 16 for r in (dst, a, b, c)):
            raise ValueError('Invalid GPU instruction')
        data.extend((op | dst << 7 | a << 11 | b << 15 | c << 19, x, y, z))
    data.extend([0.] * (-len(data) % 16))
    layers.extend(_layer(data[i:i+16]) for i in range(0, len(data), 16))
    return layers


def _mask(value, mode):
    if isinstance(value, dict):
        p = value['params']
        if mode < 2 and value['utility'] == 'curvature' and p['output'] == mode:
            return (p['radius'], p['bias'], p['multiply'], p['threshold']), 0.
        if mode == 2 and value['utility'] == 'ambient_occlusion':
            if tuple(p['white']) != _WHITE or any(p['black']):
                raise ValueError('Coloured occlusion')
            return (p['far_clip'] or 100., p['spread'], p['falloff'], p['invert_normals']), 1.
        raise ValueError('Unknown geometry mask')
    if isinstance(value, compiler.Texture):
        raise ValueError('Textured geometry mask')
    return (-1., 0., 0., 0.), sum(c*w for c,w in zip(value, (.2126,.7152,.0722)))


def _brush(node, source, outputs, uv1_nodes):
    # Only enable the specialization for the exact shader and port contract.
    # A modified shader, or a different normal chain, uses the general path.
    beauty = {0: ('Paint', None), 1: ('FinishMetalness', None),
              2: ('FinishRoughness', None), 4: ('BrushNormal', None)}
    display = {5: ('DisplayColour', None)}
    if outputs != beauty and outputs != display:
        raise ValueError('Different brush wiring')
    p = _bindings(node, source, uv1_nodes, brush=True)
    inspect = int(p['Inspect']) if outputs == display else 0
    if p['NormalRadius'] <= .0001 or (outputs == display and not 1 <= inspect <= 5):
        raise ValueError('Needs normal differentials or different output')
    textures = {}
    for name, value in p.items():
        if isinstance(value, compiler.Texture):
            if value.channel is not None or name not in ('Pigment', 'Mask', 'ObjectMap'):
                raise ValueError('Unsupported brush texture')
            textures[name], p[name] = value.index, _WHITE
        elif isinstance(value, dict) and name not in ('EdgeMap', 'CavityMap', 'Contact'):
            raise ValueError('Unsupported brush utility')
    edge, a = _mask(p['EdgeMap'], 0)
    cavity, b = _mask(p['CavityMap'], 1)
    contact, c = _mask(p['Contact'], 2)
    inv, _ = _matrices(node)
    controls = tuple(p[k] for k in ('Amount', 'BrushSize', 'Aspect', 'Rotation',
                     'DirectionJitter', 'Seed', 'Dryness', 'Feather', 'NormalPaint',
                     'NormalRadius', 'PlaneJitter', 'ColourJitter', 'Temperature',
                     'RoughnessPaint', 'MetalPaint', 'MapMix'))
    palette = (*p['TopTint'], p['Wash'], *p['BottomTint'], p['WashCentre'],
               *p['LightTint'], p['WashSpan'], *p['EdgeTint'], p['WashAngle'])
    surface = (p['InputRoughness'], p['InputMetalness'], p['PaintedLight'], p['SunYaw'],
               p['SunHeight'], p['Edges'], p['Cavities'], 0.,
               *p['InputNormal'], 0., *p['ObjectMap'], 0.)
    return [_layer(inv, (31 << 24) | inspect, p['Pigment'], textures.get('Pigment', -1)),
            _layer(controls, color=p['Mask'], tex=textures.get('Mask', -1),
                   aux=textures.get('ObjectMap', -1)),
            _layer(palette, color=p['CavityTint']), _layer(surface),
            _layer((*edge, *cavity, *contact, a, b, c, 0.))]


def mix_value(node, port):
    if (port == 'PreviewWeight' and available() and tv._om_type(node) == 'aiOslShader'
            and preview._fingerprint(preview._code(node)) == _BRUSH):
        return float(tv._get_float(node, 'Inspect') > 0)
    return None


def _connection(shader, attr, target):
    src, port = tv._source_node(shader, attr)
    if not src:
        return None, None
    nt = tv._om_type(src)
    if target == 4 and nt in preview._MULTIPLY and port == preview._MULTIPLY[nt]:
        for key in ('input1', 'input2'):
            upstream, plug = tv._source_node(src, key)
            if (upstream and tv._om_type(upstream) == 'aiOslShader'
                    and preview._multiplier(src, key) == _WHITE):
                return upstream, plug
    return (src, port) if nt == 'aiOslShader' else (None, None)


def material(shader, uv1_nodes=None, flat=None):
    """Collect each shader once, with all of its directly connected outputs."""
    if not available():
        return (), set()
    grouped = defaultdict(dict)
    for attr, target in ({flat: 5} if flat else _CHANNELS).items():
        node, port = _connection(shader, attr, target)
        if node:
            grouped[node][target] = port
    layers, handled = [], set()
    # All programs read the initial shading normal. The writer runs last.
    for node, links in sorted(grouped.items(), key=lambda item: 4 in item[1]):
        try:
            code = preview._code(node)
            if not code:
                continue
            key = preview._fingerprint(code)
            if key in (preview._PAINT, preview._LEAF):
                continue
            source = preview._source(node, next(iter(links.values())), code)
            outputs = {}
            for target, port in links.items():
                selected = osl_source.select_output(node, source, port)
                outputs[target] = selected.output, selected.channel
            build = _brush if key == _BRUSH else _program
            block = build(node, source, outputs, uv1_nodes)
        except (ValueError, KeyError, TypeError, RuntimeError, AttributeError, ArithmeticError, IndexError):
            continue
        layers.extend(block)
        handled.update(links)
    return tuple(layers), handled


def current_specs():
    return {sg: tv._sg_spec_cache.get((sg, tv._last_include_maya_std,
                                     tuple(sorted(tv._last_sg_uv1_nodes.get(sg, ())))))
            for sg in tv._active_sgs}


def _layers(spec):
    return (spec or {}).get('rtx_proj_layers') or ()


def _opcodes(spec):
    return {row[6] >> 24 for row in _layers(spec)}


def exceeds_budget(specs):
    # kMaxProjLayers in rtx_engine.cpp includes non-OSL projection layers.
    return (sum(len(_layers(spec)) for spec in specs.values()) > 512 and
            any(_opcodes(spec) & {30, 31} for spec in specs.values()))


def enforce_budget(specs, uv_sets, include_maya):
    """Never let the native buffer silently truncate a surface program."""
    count = sum(len(_layers(spec)) for spec in specs.values())
    if count <= 512:
        return
    candidates = sorted((len(_layers(s)), name) for name, s in specs.items()
                        if _opcodes(s) & {30, 31})
    for size, sg in reversed(candidates):
        if count <= 512:
            break
        uvs = uv_sets.get(sg)
        key = sg, include_maya, tuple(sorted(uvs or ()))
        with fallback():
            spec = tv.extract_shading_engine(sg, uv1_nodes=uvs, include_maya_standard=include_maya)
        tv._sg_spec_cache[key] = spec
        if spec is None:
            specs.pop(sg)
        else:
            specs[sg] = spec
        count += len(_layers(spec)) - size
        preview._notice(sg, 'RTX layer limit reached. Using the standard OSL preview path.')


def paths():
    from .i18n import tr
    groups = set()
    for node, consumers in tv._node_to_sgs.items():
        if consumers & tv._active_sgs and osl_source.is_osl_type(tv._om_type(node)):
            groups.update(consumers)
    labels = {28: 'GPU · Paint', 29: 'GPU · Leaf', 30: 'GPU · OSL', 31: 'GPU · BrushStudio'}
    report = {}
    for sg, spec in sorted(current_specs().items()):
        ops = _opcodes(spec)
        selected = [label for op, label in labels.items() if op in ops]
        if selected or sg in groups:
            report[sg] = ', '.join(selected) or tr('Expression / Arnold')
    return report


def show_paths():
    from .i18n import tr
    lines = ['%s    %s' % item for item in paths().items()]
    hint = ('GPU paths are shown per shading group. Other ports can also use expressions or Arnold.'
            if lines else 'No active OSL materials. Start the preview first.')
    name = 'reaPencilOslPaths'
    if cmds.window(name, exists=True):
        cmds.deleteUI(name, window=True)
    cmds.window(name, title=tr('OSL execution paths'), widthHeight=(540, 300))
    cmds.paneLayout()
    cmds.scrollField(text='\n'.join([tr(hint), '', *lines]), editable=False, wordWrap=True)
    cmds.showWindow(name)
