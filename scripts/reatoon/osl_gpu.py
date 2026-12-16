"""Translate connected OSL ports to bounded RTX surface programs.

The material graph is read on Maya's main thread. Unsupported expressions
are reported, leaving the authored graph intact.
"""
from collections import defaultdict
from contextlib import contextmanager
import math
import os

import numpy as np
from maya import cmds
from . import osl_compiler as compiler, osl_preview as preview, osl_source, procedural_gpu
from . import toon_viewport as tv

_OPTION = 'reaPencilOslGpu'
_HATCH = '498f833c09e8d2c5e32474eef0116d679bdc27d43c50f5f05c9b90ae93980eb4'
_HATCH_CAST = 'd5cf8d8a048bf17d53639bbd13eb194708d7e1203b92bf8100d68ab7fd9adced'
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
    """Seed the shared program. Each render bucket binds its own DAG path."""
    sg, om = tv._compiling_sg, tv.om
    if not sg:
        raise ValueError('No object assigned')
    key = ('osl-object-template', sg)
    if tv._in_sync_eval and key in tv._sync_eval_cache:
        return tv._sync_eval_cache[key]
    members = om.MFnSet(om.MSelectionList().add(sg).getDependNode(0)).getMembers(False)
    if not members.length():
        raise ValueError('No object assigned')
    path = members.getComponent(0)[0]
    if not path.node().hasFn(om.MFn.kMesh):
        raise ValueError('Non-mesh assignment')
    matrices = tv._object_matrix(path)
    if tv._in_sync_eval:
        tv._sync_eval_cache[key] = matrices
    return matrices


def _texture(src, plug, uv1_nodes):
    if src in (uv1_nodes or ()) or plug not in ('outColor', 'outColorR', 'outColorG', 'outColorB', 'outAlpha'):
        raise ValueError('Unsupported texture coordinates')
    if plug == 'outAlpha' and tv._get_bool(src, 'alphaIsLuminance'):
        raise ValueError('Needs alpha conversion')
    tint, idx = tv._resolve_source_color_and_tex(src, 'outColor')
    if tuple(tint) != _WHITE or not 0 <= idx < 1 << 24:
        raise ValueError('No direct texture')
    return compiler.Texture(idx, {'outColorR':0, 'outColorG':1, 'outColorB':2, 'outAlpha':3}.get(plug))


def _image(raw):
    """Bind a literal OSL image for UV evaluation by the ray shader."""
    path = osl_source.resolve_path(raw)
    ext = os.path.splitext(path)[1].lower()
    if ext not in ('.exr','.hdr','.tx','.tif','.tiff','.png','.jpg','.jpeg','.bmp','.tga'):
        raise ValueError('Unknown or missing OSL image')
    stat = os.stat(path)
    # texture() returns the stored channels. A shader may explicitly apply
    # a subsequent colour transform. Don't bake a UV grid or apply a view.
    pixels = tv._read_image_path_rgba(path, 'Raw', tv._is_acescg_workspace())
    if pixels is None:
        raise ValueError('OSL image decode failed')
    return tv._upload_texture_array(pixels, ('osl-image', path, stat.st_mtime_ns, stat.st_size))


def _known_shader(node):
    """Share code identity and port metadata for duplicates in this sync only."""
    if not tv._in_sync_eval or tv._om_type(node) != 'aiOslShader':
        return None
    node_key = ('osl-specialization-node', node)
    cached = tv._sync_eval_cache.get(node_key)
    if cached is not None:
        return cached[0]
    code = preview._code(node)
    if not code:
        return None
    key = ('osl-specialization', code)
    cached = tv._sync_eval_cache.get(key)
    if cached is None:
        signature = preview._fingerprint(code)
        source = None
        if signature in (_BRUSH, _HATCH, _HATCH_CAST):
            source = preview._source(node, None, code=code)
        cached = ((signature, source), None)
        tv._sync_eval_cache[key] = cached
    tv._sync_eval_cache[node_key] = cached
    return cached[0]


def _gpu_source(node, port):
    known = _known_shader(node)
    if known and known[1]:
        return osl_source.select_output(node, known[1], port), known[0]
    source = osl_source.gpu_source(preview._source(node, port))
    return source, preview._fingerprint(source.code)


class _MayaInputs:
    """Link the renderer's existing material interpreter to one OSL program.

    The expression compiler eliminates unused inputs before this builds any
    Maya subgraphs. Links in nested OSL nodes share the same source table.
    """
    def __init__(self, uv1_nodes):
        self.uv1_nodes = uv1_nodes
        self.sources = {}
        self.plugs = []
        self.compiled = {}

    def bind(self, src, plug, kind):
        if kind not in ('float', 'int', 'color', 'vector', 'normal', 'point'):
            raise ValueError('Non-numeric graph input ' + src + '.' + plug)
        key = (src, plug)
        if key not in self.sources:
            self.sources[key] = len(self.plugs)
            self.plugs.append(key)
        index = self.sources[key]
        return compiler.GraphInput(index, kind in ('float', 'int'))

    def reads(self, index):
        # Reloading an input under register pressure reuses its encoded rows.
        # No cached shading results, textures or per-pixel slot arrays.
        if index not in self.compiled:
            src, plug = self.plugs[index]
            if isinstance(plug, tuple):
                rows = procedural_gpu.component_rows(tv, src, plug, self.uv1_nodes)
            else:
                rows = tv._gpu_chain(src, plug, 0, self.uv1_nodes)
            if not rows:
                raise ValueError('Unsupported GPU input %s.%s (%s)' % (src, plug, tv._om_type(src)))
            # Only a self-contained procedural block can be replaced without
            # rebuilding arithmetic, matrix slots or nested stack dependencies.
            flags = rows[0][6]
            if (tv._osl_input_blocks is not None and flags >> 24 == 32
                    and len(rows) == 1 + ((flags >> 12) & 255)
                    and tv._om_type(src) in procedural_gpu.TEXTURES and tv._om_type(src) != 'file'):
                tv._osl_input_blocks[id(rows[0])] = (rows[0], src, plug)
            self.compiled[index] = tuple(rows)
        return self.compiled[index]

    def capture(self, index, destinations):
        # The destinations are physical arithmetic registers, NOT input IDs.
        # Group a source's base, Dx and Dy into a single replayable subgraph.
        flags = (37 << 24) | destinations.get(0, 1 << 20)
        if 1 in destinations:
            flags |= 16 | (destinations[1] << 12)
        if 2 in destinations:
            flags |= 32 | (destinations[2] << 16)
        if flags & 48:
            yield _layer(_IDENTITY, 36 << 24)
        yield from self.reads(index)
        yield _layer(_IDENTITY, flags)


def _plain_image(src, nt, plug, uv1_nodes, brush, name):
    """Retain the compact texture instruction for a single direct UV0 read."""
    if src in (uv1_nodes or ()) or (plug == 'outAlpha' and tv._get_bool(src, 'alphaIsLuminance')):
        return False
    if brush and (name not in ('Pigment', 'Mask', 'ObjectMap') or plug != 'outColor'):
        return False
    return nt == 'aiImage' or not (tv._source_node(src, 'uvCoord')[0]
                                  or tv._file_rgb_adjustment(src) or tv._get_bool(src, 'invert'))


def _bindings(node, source, uv1_nodes, brush=False, inputs=None, stack=(), *, uniform=False, graph=None):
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
        if uniform and nt in ('file', 'aiImage'):
            # Symbolic only. Reaching this instruction rejects a uniform
            # evaluation; an unrelated UV output never decodes the file.
            params[name] = compiler.Texture(0, 0 if kind == 'float' else None)
        elif nt in ('file', 'aiImage') and _plain_image(src, nt, plug, uv1_nodes, brush, name):
            params[name] = _texture(src, plug, uv1_nodes)
        elif osl_source.is_osl_type(nt) and not brush:
            linked = osl_source.gpu_source(preview._source(src, plug))
            bindings = _bindings(src, linked, uv1_nodes, False, inputs, (*stack, node),
                                 uniform=uniform, graph=graph)
            params[name] = compiler.Link(linked.code, bindings, linked.output, linked.channel)
        elif (brush and name in ('EdgeMap', 'CavityMap', 'Contact')
              and nt in preview._UTILITIES and plug == 'outColor'):
            key = ('osl-brush-utility', src)
            cached = tv._sync_eval_cache.get(key) if tv._in_sync_eval else None
            if cached is None:
                cached = (preview._utility(src, nt), None)
                if tv._in_sync_eval:
                    tv._sync_eval_cache[key] = cached
            params[name] = cached[0]
        elif src and not tv._uniform_mix_driver(src, plug):
            if uniform:
                params[name] = compiler.GraphInput(0, kind in ('float', 'int'))
            else:
                params[name] = graph.bind(src, plug, kind)
        elif kind in ('color', 'vector', 'point', 'normal'):
            # listConnections on the parent misses MtoA's RGB/XYZ child plugs.
            parent = None if src else tv._om_find_plug(node, attr)
            children = [parent.child(i) for i in range(3)] if (
                parent is not None and parent.isCompound and parent.numChildren() == 3) else ()
            if any(child.isDestination for child in children):
                fields = tuple(child.partialName(useLongNames=True) for child in children)
                params[name] = compiler.GraphInput(0) if uniform else graph.bind(node, fields, kind)
            else:
                params[name] = tv._get_rgb(node, attr)
        elif kind in ('float', 'int'):
            if brush:
                field = tv._om_dep(node).findPlug(attr, False)
                params[name] = field.asFloat() if kind == 'float' else field.asInt()
            else:
                params[name] = cmds.getAttr(node+'.'+attr)
        elif kind == 'string':
            field = node+'.'+attr
            params[name] = (cmds.getAttr(field, asString=True)
                            if cmds.getAttr(field, type=True) == 'enum' else cmds.getAttr(field))
        else:
            raise ValueError('Non-numeric shader input')
    return params


def _program(node, source, outputs, uv1_nodes):
    graph = _MayaInputs(uv1_nodes)
    bindings = _bindings(node, source, uv1_nodes, graph=graph)
    ops = compiler.compile_shader(source.code, bindings, outputs, texture_lookup=_image)
    if not ops:
        raise ValueError('Empty GPU program')
    # Split only at graph reads or the physical block size. Register lifetime
    # spans the whole program; all material stores remain in the last block.
    layers = []
    pc = 0
    while pc < len(ops):
        start = pc
        if ops[pc][0] == 98:
            index = int(ops[pc][5])
            destinations = {}
            while pc < len(ops) and ops[pc][0] == 98 and ops[pc][5] == index:
                destinations[int(ops[pc][6])] = ops[pc][1]
                pc += 1
            layers.extend(graph.capture(index, destinations))
        else:
            while pc < len(ops) and ops[pc][0] != 98 and pc - start < 128:
                pc += 1
            # Avoid splitting the final output stores across a block boundary.
            if pc < len(ops) and ops[pc][0] >= 100:
                while pc > start and ops[pc-1][0] >= 100:
                    pc -= 1
            layers.extend(_numeric_block(node, ops[start:pc]))
    return layers


def _numeric_block(node, ops):
    """Emit up to 128 ordinary OSL instructions with their own matrix header."""
    obj = any(60 <= row[0] <= 65 for row in ops)
    inv, forward = _matrices(node) if obj else (_IDENTITY, None)
    layers = []
    derivatives = any(90 <= row[0] <= 97 for row in ops)
    layers.append(_layer(inv, (30 << 24) | (len(ops) << 8) | (int(derivatives) << 1) | int(obj)))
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


def uniform(node, source):
    """Resolve constants and controller-only channels without creating maps."""
    source = osl_source.gpu_source(source)
    bindings = _bindings(node, source, None, uniform=True)
    return compiler.uniform_value(source.code, bindings, source.output, source.channel)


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


# Brush inputs target named fields. Multiple sources can write independent
# lanes of the same field group; no source index is stored in those lanes.
_BRUSH_FIELDS = (
    ('Pigment', 'Mask', 'ObjectMap', 'InputNormal', 'CavityTint'),
    ('EdgeMap', 'CavityMap', 'Contact'),
    ('InputRoughness', 'InputMetalness', 'PaintedLight', 'SunYaw'),
    ('SunHeight', 'Edges', 'Cavities'),
    ('Amount', 'BrushSize', 'Aspect', 'Rotation'),
    ('DirectionJitter', 'Seed', 'Dryness', 'Feather'),
    ('NormalPaint', 'NormalRadius', 'PlaneJitter', 'ColourJitter'),
    ('Temperature', 'RoughnessPaint', 'MetalPaint', 'MapMix'),
    ('TopTint', 'Wash'), ('BottomTint', 'WashCentre'),
    ('LightTint', 'WashSpan'), ('EdgeTint', 'WashAngle'))


def _brush_reads(graph, dynamic):
    """Route each source once to every brush field that consumes it.

    Registers 0..4 hold RGB vectors, 5 holds mask luminances, 6..11 are
    scalar quads, 12..15 pair RGB tints with one scalar in the fourth lane.
    The optional descriptor holds lane masks, never packed source indices.
    """
    consumers = defaultdict(list)
    masks = [0] * 16
    for group, fields in enumerate(_BRUSH_FIELDS):
        for pos, name in enumerate(fields):
            if name not in dynamic:
                continue
            reg = pos if group == 0 else group + 4
            if group == 0:
                mask = 7
            elif group >= 8:
                mask = 7 if pos == 0 else 8
            else:
                mask = 1 << pos
            masks[reg] |= mask
            consumers[dynamic[name].index].append(reg | (mask << 12))
    layers = []
    for source, writes in consumers.items():
        layers.extend(graph.reads(source))
        for i, write in enumerate(writes):
            more = 32 if i + 1 < len(writes) else 0
            layers.append(_layer(_IDENTITY, (37 << 24) | 64 | more | write))
    return layers, masks


def _brush(node, source, outputs, uv1_nodes):
    # Only enable the specialization for the exact shader and port contract.
    # A modified shader, or a different normal chain, uses the general path.
    beauty = {0: ('Paint', None), 1: ('FinishMetalness', None),
              2: ('FinishRoughness', None), 4: ('BrushNormal', None)}
    display = {5: ('DisplayColour', None)}
    if outputs != beauty and outputs != display:
        raise ValueError('Different brush wiring')
    graph = _MayaInputs(uv1_nodes)
    p = _bindings(node, source, uv1_nodes, brush=True, graph=graph)
    dynamic = {k: v for k, v in p.items() if isinstance(v, compiler.GraphInput)}
    if dynamic and dynamic.keys() - set().union(*_BRUSH_FIELDS):
        raise ValueError('Spatial brush switch requires uniform selection')
    layers, masks = _brush_reads(graph, dynamic) if dynamic else ([], None)
    for name, value in dynamic.items():
        p[name] = 0. if value.scalar else _WHITE
    inspect = int(p['Inspect']) if outputs == display else 0
    if outputs == display and not 1 <= inspect <= 5:
        raise ValueError('Unsupported brush inspection mode')
    flags = (31 << 24) | inspect | (int(p['NormalRadius'] <= .0001) << 3) | (int(bool(dynamic)) << 4)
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
    controls = tuple(p[k] for group in _BRUSH_FIELDS[4:8] for k in group)
    palette = (*p['TopTint'], p['Wash'], *p['BottomTint'], p['WashCentre'],
               *p['LightTint'], p['WashSpan'], *p['EdgeTint'], p['WashAngle'])
    surface = (p['InputRoughness'], p['InputMetalness'], p['PaintedLight'], p['SunYaw'],
               p['SunHeight'], p['Edges'], p['Cavities'], 0.,
               *p['InputNormal'], 0., *p['ObjectMap'], 0.)
    layers += [_layer(inv, flags, p['Pigment'], textures.get('Pigment', -1)),
            _layer(controls, color=p['Mask'], tex=textures.get('Mask', -1),
                   aux=textures.get('ObjectMap', -1)),
            _layer(palette, color=p['CavityTint']), _layer(surface),
            _layer((*edge, *cavity, *contact, a, b, c, 0.))]
    if masks is not None:
        layers.append(_layer(masks, 33 << 24))
    return layers


def _ink_emission(shader):
    """BrushHatch creates two pure emitters. Don't fold other BSDFs into constants."""
    if not shader or tv._om_type(shader) != 'aiStandardSurface':
        raise ValueError('Expected BrushHatch ink or paper')
    if any(tv._get_float(shader, name) > .0001
           for name in ('base', 'specular', 'coat', 'transmission', 'subsurface')):
        raise ValueError('Non-emissive BrushHatch branch')
    driver, _ = tv._source_node(shader, 'emissionColor')
    if driver and tv._om_type(driver) not in ('transform', 'network', 'joint'):
        raise ValueError('Non-uniform ink colour')
    weight = tv._get_float(shader, 'emission')
    return tuple(weight * c for c in tv._get_rgb(shader, 'emissionColor'))


def _hatch_shadows(node, source):
    """Resolve the two directional AO masks used by BrushHatch 1.2."""
    def scalar(name):
        return tv._get_float(node, source.input_plug(name))

    mode = int(scalar('HatchMode'))
    if mode == 0:
        return 0, ()
    if mode not in (1, 2):
        raise ValueError('Unknown shadow mode')
    masks = []
    for name in ('Blocked', 'Proximity'):
        ao, channel = tv._source_node(node, source.input_plug(name))
        if (not ao or tv._om_type(ao) != 'aiAmbientOcclusion' or channel != 'outColor'
                or tv._get_rgb(ao, 'black') != _WHITE or any(tv._get_rgb(ao, 'white'))):
            raise ValueError('Expected directional BrushHatch occlusion')
        direction, _ = tv._source_node(ao, 'normalCamera')
        if (not direction or tv._om_type(direction) != 'aiMultiply'
                or tv._get_rgb(direction, 'input2') != _WHITE
                or tv._source_node(direction, 'input1') != tv._source_node(node, source.input_plug('HatchDirection'))):
            raise ValueError('Independent occlusion direction')
        masks.append(ao)
    blocked, near = masks
    active = all(scalar(k) > .5 for k in ('KeyShadow', 'KeyVisible', 'KeyParentVisible'))
    return mode, (scalar('CastAmount'), scalar('CastCross'), float(active and scalar('KeyStrength') > 0),
                  tv._get_float(blocked, 'spread'), tv._get_float(blocked, 'farClip'),
                  tv._get_float(near, 'farClip'), tv._get_float(blocked, 'nearClip'),
                  tv._get_float(near, 'falloff'), *(0.,) * 8)


def _hatch_normal(normal, spec):
    """Verify that the selected surface provides the hatch's painted normal."""
    if not normal[0]:
        return False
    shader = spec['source_node']
    if normal == tv._source_node(shader, 'normalCamera'):
        return True
    # Brush Studio Sets wires the normal relay even when selecting the
    # clean shader or an emission-only BrushStudio inspection surface.
    nt = tv._om_type(normal[0])
    if nt in preview._MULTIPLY and normal[1] == preview._MULTIPLY[nt]:
        for field in ('input1', 'input2'):
            paint, port = tv._source_node(normal[0], field)
            if (paint and port == 'BrushNormal' and tv._om_type(paint) == 'aiOslShader'
                    and preview._fingerprint(preview._code(paint)) == _BRUSH
                    and preview._multiplier(normal[0], field) == _WHITE):
                if tv._source_node(shader, 'emissionColor') == (paint, 'DisplayColour'):
                    return True
                if tv._get_float(paint, 'Amount', 1.) == 0.:
                    return False
    raise ValueError('Independent painted normal')


def hatch_mix(node, port, page, ink, extract):
    """Keep the original shaded BSDF under a spatial OSL coverage mask.

    Check the shader and connections, never the scene, controller or SG names.
    The paper switch is uniform but both diagnostic views use the painted normal.
    """
    if not available() or port not in ('Coverage', 'paramCoverage'):
        return None
    try:
        source, key = _gpu_source(node, port)
        if source.output != 'Coverage' or key not in (_HATCH, _HATCH_CAST):
            return None
        if tv._om_type(page) != 'aiMixShader' or tv._get_float(page, 'mode'):
            raise ValueError('Unsupported BrushHatch base mix')
        base, _ = tv._source_node(page, 'shader1')
        paper, _ = tv._source_node(page, 'shader2')
        switch, channel = tv._source_node(page, 'mix')
        if not base or tv._om_type(base) not in ('aiStandardSurface', 'aiMixShader'):
            raise ValueError('Unsupported BrushHatch substrate')
        if switch and (tv._om_type(switch) != 'condition' or channel != 'outColorR'):
            raise ValueError('Unsupported paper switch')
        show = tv._get_float(page, 'mix')
        if show not in (0., 1.):
            raise ValueError('Non-binary paper switch')
        emission, white = _ink_emission(ink), _ink_emission(paper)
        # The normal is evaluated by the substrate program. Only read the
        # uniform parameters, including the controller's bound light vector.
        attrs = ('HatchAmount', 'HatchSpacing', 'BrushUnit', 'HatchWidth',
                 'HatchAngle', 'CrossAngle', 'HatchStart', 'HatchSoftness',
                 'CrossStart', 'CrossAmount', 'HatchWobble', 'FollowNormal',
                 'RimWidth', 'HatchSpace', 'HatchInspect')
        params = []
        for name in (*attrs, 'HatchDirection'):
            plug = source.input_plug(name)
            driver, _ = tv._source_node(node, plug)
            if driver:
                nt = tv._om_type(driver)
                if nt not in ('transform', 'joint', 'network', 'unitConversion', 'vectorProduct') and not nt.startswith('animCurve'):
                    raise ValueError('Non-uniform ' + name)
            if name == 'HatchDirection':
                direction = tv._get_rgb(node, plug)
            else:
                params.append(tv._get_float(node, plug))
        space, inspect = map(int, params[-2:])
        extended = key == _HATCH_CAST
        mode, shadow = _hatch_shadows(node, source) if extended else (0, ())
        if not 0 <= space <= (3 if extended else 2) or not 0 <= inspect <= (4 if extended else 2):
            raise ValueError('Unknown BrushHatch mode')
        inv, _ = _matrices(node)
        # Resolve nested set switches first. One set can stack brush,
        # directional hatch and shadow hatch, each with its own diagnostic.
        spec = extract(base)
        if not spec or spec.get('source_kind') != 'aiStandardSurface':
            raise ValueError('Missing BrushHatch substrate')
        normal = tv._source_node(node, source.input_plug('PaintedNormal'))
        painted = _hatch_normal(normal, spec)
        flags = ((34 << 24) | space | (inspect << 2) | (int(show) << 5)
                 | (int(painted) << 6) | (mode << 7))
        # The intersection kernel checks the tail only. Carry a previous
        # layer's UV request through a non-UV shadow layer too.
        uv_tag = (35 << 24) if space == 2 or 35 in _opcodes(spec) else 0
        layers = (_layer(inv, flags, emission),
                  _layer((*direction, *params[:-2]), 0 if mode else uv_tag, white))
        if mode:
            layers += (_layer(shadow, uv_tag),)
        return dict(spec, rtx_proj_layers=tuple(_layers(spec)) + layers)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError, ArithmeticError, IndexError) as exc:
        if not preview.enabled():
            preview._notice(node, 'GPU OSL · ' + str(exc))
        return None


def mix_value(node, port):
    """Read an OSL endpoint only when it is independent of the shaded hit."""
    # Uniform arithmetic doesn't emit surface programs. It stays valid
    # inside a spatial blend, where fallback() suspends GPU output writes.
    if not enabled():
        return None
    try:
        source, key = _gpu_source(node, port)
        if key == _BRUSH and source.output == 'PreviewWeight':
            return float(tv._get_float(node, 'Inspect') > 0)
        if key in (_BRUSH, _HATCH, _HATCH_CAST):
            return None
        value = uniform(node, source)
        return None if value is None else float(value[0])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError, ArithmeticError, IndexError):
        return None


def _connection(shader, attr, target):
    src, port = tv._source_node(shader, attr)
    if not src:
        return None, None
    nt = tv._om_type(src)
    if target == 4 and nt in preview._MULTIPLY and port == preview._MULTIPLY[nt]:
        for key in ('input1', 'input2'):
            upstream, plug = tv._source_node(src, key)
            if (upstream and osl_source.is_osl_type(tv._om_type(upstream))
                    and preview._multiplier(src, key) == _WHITE):
                return upstream, plug
    return (src, port) if osl_source.is_osl_type(nt) else (None, None)


def material(shader, uv1_nodes=None, flat=None, *, aliases=None):
    """Collect each shader once, with all of its directly connected outputs."""
    if not available():
        return (), set()
    grouped = defaultdict(dict)
    for attr, target in ({flat: 5} if flat else _CHANNELS).items():
        # Use the same Maya plugs as the enclosing shader extractor while
        # retaining the standard output numbers in the renderer bytecode.
        node, port = _connection(shader, aliases.get(attr, attr) if aliases else attr, target)
        if node:
            grouped[node][target] = port
    layers, handled = [], set()
    # All programs read the initial shading normal. The writer runs last.
    for node, links in sorted(grouped.items(), key=lambda item: 4 in item[1]):
        try:
            source, key = _gpu_source(node, next(iter(links.values())))
            if key in (preview._PAINT, preview._LEAF):
                continue
            outputs = {}
            for target, port in links.items():
                selected = osl_source.select_output(node, source, port)
                outputs[target] = selected.output, selected.channel
            build = _brush if key == _BRUSH else _program
            block = build(node, source, outputs, uv1_nodes)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError, ArithmeticError, IndexError) as exc:
            if not preview.enabled():
                preview._notice(node, 'GPU OSL · ' + str(exc) + ' · ' + ', '.join(map(str, links.values())))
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


def _layer_limit():
    query = getattr(tv._library, 'rp_toon_rtx_max_proj_layers', None)
    limit = query() if query else None
    return limit if isinstance(limit, int) and limit > 0 else 512


def _layer_count(sg, spec, copies):
    return len(_layers(spec)) * (copies.get(sg, 1) if copies else 1)


def exceeds_budget(specs, copies=None):
    # Include non-OSL layers and renderer copies. Older bridges hold only 512.
    return (sum(_layer_count(sg, spec, copies) for sg, spec in specs.items()) > _layer_limit() and
            any(_opcodes(spec) & {30, 31, 34} for spec in specs.values()))


def enforce_budget(specs, uv_sets, include_maya, copies=None):
    """Never let the native buffer silently truncate a surface program."""
    count = sum(_layer_count(sg, spec, copies) for sg, spec in specs.items())
    limit = _layer_limit()
    if count <= limit:
        return
    candidates = sorted((_layer_count(name, s, copies), name) for name, s in specs.items()
                        if _opcodes(s) & {30, 31, 34})
    for size, sg in reversed(candidates):
        if count <= limit:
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
    labels = {28: 'GPU · Paint', 29: 'GPU · Leaf', 30: 'GPU · OSL', 31: 'GPU · BrushStudio',
              34: 'GPU · BrushHatch', 37: 'Maya → OSL'}
    report = {}
    for sg, spec in sorted(current_specs().items()):
        ops = _opcodes(spec)
        selected = [label for op, label in labels.items() if op in ops]
        if selected or sg in groups:
            report[sg] = ', '.join(selected) or tr('Expression / Arnold' if preview.enabled()
                else 'Direct GPU mode · unavailable outputs use material inputs')
    return report


def show_paths():
    from .i18n import tr
    lines = ['%s    %s' % item for item in paths().items()]
    hint = ('GPU paths are shown per shading group. Other ports can also use expressions or Arnold.'
            if preview.enabled() else 'OSL outputs not handled on GPU use material inputs in direct mode.')
    if not lines:
        hint = 'No active OSL materials. Start the preview first.'
    name = 'reaPencilOslPaths'
    if cmds.window(name, exists=True):
        cmds.deleteUI(name, window=True)
    cmds.window(name, title=tr('OSL execution paths'), widthHeight=(540, 300))
    cmds.paneLayout()
    cmds.scrollField(text='\n'.join([tr(hint), '', *lines]), editable=False, wordWrap=True)
    cmds.showWindow(name)
