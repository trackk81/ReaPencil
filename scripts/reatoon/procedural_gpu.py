"""Direct Maya UV instructions for the Preview and Live RTX material graph.

Only authored inputs, control points and original image pixels cross the bridge.
A variable-size op 32 header is followed by op 33 parameter records. Each
record uses the existing world projection ABI. See shaders/procedural.hlsli.
"""
import math

from . import direct_settings

TEXTURES = {'ramp', 'noise', 'fractal', 'grid', 'checker', 'cloth', 'bulge', 'simplexNoise'}
CURVES = {'remapColor', 'remapHsv', 'remapValue', 'aiRampRgb', 'aiRampFloat'}
BRANCHES = {'multiplyDivide', 'blendColors', 'gammaCorrect', 'luminance', 'layeredTexture',
            'addDoubleLinear', 'multDoubleLinear', 'condition', 'setRange', 'reverse'}
WORLD = {'aiNoise', 'aiCellNoise', 'aiAmbientOcclusion', 'aiCurvature', 'samplerInfo', 'aiFacingRatio'}
SUPPORTED = TEXTURES | CURVES | BRANCHES | WORLD | {'file', 'projection', 'aiDot'}
_BLACK = (0., 0., 0.)
_WHITE = (1., 1., 1.)
_GRAY = (.5, .5, .5)
_STACK_DEPTH = 4  # RPGraphStack in procedural.hlsli
_FACING_SIGNAL = 2048 | 1  # Op 9 without a LUT, also valid for shadow rays.


def _dynamic(tv, child):
    if not child:
        return False
    kind = tv._om_type(child)
    return kind not in ('transform','network','joint','time','unitConversion') and not kind.startswith('animCurve')


def _row(params=(), flags=33 << 24, color=_WHITE, alpha=1., tex=-1):
    if len(params) > 16 or not all(math.isfinite(x) for x in params):
        raise ValueError('invalid procedural parameters')
    return tuple(float(x) for x in params)+(0.,)*(16-len(params)), tuple(color), float(alpha), tex, -1, -1, flags, 0.


def _placement(tv, node):
    p, _ = tv._source_node(node, 'uvCoord')
    if p and tv._om_type(p) != 'place2dTexture':
        raise ValueError('custom UV input')
    ru, rv, ou, ov, rot, frame, wu, wv = tv._get_place2d_params(node)
    rot, frame = math.radians(rot), math.radians(frame)
    flags = int(wu) | (int(wv)<<1)
    if p:
        for bit, name in enumerate(('mirrorU','mirrorV','stagger'), 2):
            flags |= int(tv._get_bool(p, name, False)) << bit
    def f(key, default=0.):
        return tv._get_float(p,key,default) if p else default
    return _row((ru,rv,ou,ov, math.cos(frame),math.sin(frame),math.cos(rot),math.sin(rot),
                 f('translateFrameU'),f('translateFrameV'),f('coverageU',1.),f('coverageV',1.),
                 flags,f('noiseU'),f('noiseV')))


def _projected_placement(matrix, placement):
    """Fold an unbounded affine place2d before wrapping a planar ramp.

    rpPlaceUv first tiles ordinary mesh UVs. Projected UVs must instead
    repeat and rotate continuously in world space, then tile at the end.
    Mirror, stagger, noise and clipped frames still need rpPlaceUv.
    """
    p = placement[0]
    if p[10:15] != (1., 1., 3., 0., 0.):
        return matrix, placement
    if p[:10] == (1., 1., 0., 0., 1., 0., 1., 0., 0., 0.):
        return matrix, placement
    ru, rv, ou, ov, cf, sf, cr, sr, tx, ty = p[:10]
    # Op 38 converts [-1,1] to [0,1] after this matrix. Double the
    # centered translation here so the rotation pivot remains at UV .5.
    du = ru * (1. - 2. * tx) + 2. * ou - 1.
    dv = rv * (1. - 2. * ty) + 2. * ov - 1.
    out = list(matrix)
    for i in range(0, 16, 4):
        x, y, _, w = matrix[i:i+4]
        u = ru * (cf*x - sf*y) + w*du
        v = rv * (sf*x + cf*y) + w*dv
        out[i:i+2] = (cr*u - sr*v, sr*u + cr*v)
    return out, _row((1., 1., 0., 0., 1., 0., 1., 0., 0., 0., 1., 1., 3.))


def _curve(tv, node, name, connected):
    """Sorted control points. Per-segment interpolation is carried in alpha."""
    entries = []
    for i in tv.cmds.getAttr(node+'.'+name, multiIndices=True) or []:
        key = '%s[%d].' % (name, i)
        if name == 'colorEntryList':
            position, attr, mode = key+'position', key+'color', tv._get_float(node,'interpolation',1)
            rgb = True
        else:
            prefix = key+name+'_'
            rgb = name == 'color' or (name == 'ramp' and tv._om_type(node) == 'aiRampRgb')
            position = prefix+'Position'
            attr = prefix+('Color' if rgb else 'FloatValue')
            mode = tv._get_float(node,prefix+'Interp',1)
        src, _ = tv._source_node(node,attr)
        slot = 0
        if _dynamic(tv,src):
            # Store a slot on the knot itself, not its sorted array index. A
            # position edit can change the order without changing the links.
            source = (attr, not rgb)
            connected.append(source)
            slot = len(connected)
            col = _BLACK
        else:
            col = tv._get_rgb(node,attr,_BLACK) if rgb else (tv._get_float(node,attr,0.),)*3
        entries.append(_row((tv._get_float(node,position,0.), *col),flags=(33<<24)|slot,alpha=mode))
    if name == 'colorEntryList' and tv._get_float(node,'type',0.) == 7:
        return (entries + [_row()]*4)[:4]
    return sorted(entries,key=lambda row:row[0][0])


def _swizzle(port):
    ports = {'outColorR':1, 'outColorG':2, 'outColorB':3, 'outAlpha':4, 'outTransparency':6,
             'outputX':1, 'outputY':2, 'outputZ':3, 'outputR':1, 'outputG':2, 'outputB':3,
             'outValueX':1, 'outValueY':2, 'outValueZ':3}
    if port in ('outColor','output','outValue','outLuminance','facingRatio','flippedNormal',''):
        return 0
    if port not in ports:
        raise ValueError('output '+port)
    return ports[port]


def component_rows(tv, node, fields, uv1_nodes, depth=0, stack=0):
    """Assemble independent color/vector channels, preserving unlinked values."""
    sources = [tv._source_node(node, field) for field in fields]
    linked = {i for i, (src, port) in enumerate(sources)
              if src and not tv._uniform_mix_driver(src, port)}
    if not linked:
        return [_row(flags=8 << 24, color=tuple(tv._get_float(node, field) for field in fields))]
    shared = len(set(sources)) == 1
    level = stack + int(not shared)
    if level > _STACK_DEPTH:
        raise ValueError('arithmetic stack limit')
    rgb = tuple(0. if i in linked else tv._get_float(node, field) for i, field in enumerate(fields))
    rows = [_row(flags=8 << 24, color=rgb)]
    for i in sorted(linked):
        src, port = sources[i]
        child = tv._gpu_chain(src, port, 0, uv1_nodes, depth + 1, level)
        if not child:
            raise ValueError('unsupported input ' + node + '.' + fields[i])
        if shared:
            return child  # A scalar output already occupies all three lanes.
        rows += [_row(flags=14 << 24), *child, _row((i,), flags=(32 << 24) | 27)]
    return rows


def compile_node(tv,node,nt,plug,dst,uv1_nodes,depth,stack):
    """Return None to delegate existing graph operators and [] on failure."""
    if nt not in SUPPORTED:
        return None
    if nt == 'file':
        if tv._detect_udim_tiles(node):
            return None
        if not tv._source_node(node,'uvCoord')[0] and not tv._file_rgb_adjustment(node) and not tv._get_bool(node,'invert',False):
            return None
    try:
        return _compile(tv,node,nt,plug,dst,uv1_nodes,depth,stack)
    except (ValueError, TypeError, RuntimeError, ArithmeticError) as exc:
        if direct_settings.allow_bake():
            return None
        direct_settings.unsupported(node, 'Direct GPU graph: '+str(exc))
        return []


def _compile(tv,node,nt,plug,dst,uv1_nodes,depth,stack):
    port = (plug or '').split('.')[-1]
    # Maya permits an *input* plug to drive another node. remapHsv.colorR
    # must read the upstream red channel, before the HSV transform.
    passthrough = nt in ('remapHsv','remapColor') and port in ('color','colorR','colorG','colorB')
    point = nt == 'samplerInfo' and port.rstrip('XYZ') in ('pointWorld', 'pointObj')
    if point:
        space = port.rstrip('XYZ')
        sw = ('', 'X', 'Y', 'Z').index(port[len(space):])
        # Bit 1 requests a per-instance inverse matrix from osl_objects.
        signal = 262144 | (2 if space == 'pointObj' else 0)
        return [_row(tv._IDENTITY_MAT16, flags=(9<<24)|signal|(sw<<20)|((dst&7)<<8)|((dst&8)<<4))]
    sw = _swizzle('outC'+port[1:] if passthrough else port)
    uv = int(tv._subgraph_uses_uv1(node,uv1_nodes)) << 23
    destination = ((dst&7)<<8) | ((dst&8)<<4)
    def f(key, default=0.):
        return tv._get_float(node,key,default)
    def rgb(key, default=_BLACK):
        return tv._get_rgb(node,key,default)
    def flag(key):
        return int(tv._get_bool(node,key,False))
    def branch(attr, level=0, scalar=False, components=''):
        if stack+level>_STACK_DEPTH:
            raise ValueError('arithmetic stack limit')
        child, output = tv._source_node(node,attr)
        if _dynamic(tv,child):
            rows = tv._gpu_chain(child,output,0,uv1_nodes,depth+1,stack+level)
            if not rows:
                raise ValueError('unsupported input '+attr)
            return rows
        if components and not child:
            fields = tuple(attr + ch for ch in components)
            return component_rows(tv, node, fields, uv1_nodes, depth, stack + level)
        return [_row(flags=8<<24, color=(f(attr),)*3 if scalar else rgb(attr))]
    def block(kind, params=(), data=(), final=True, color=_GRAY, tex=-1, knots=0):
        if len(data)>255:
            raise ValueError('control point limit')
        flags = (32<<24) | uv | (len(data)<<12) | kind
        if final:
            flags |= (sw<<20) | destination
        if knots:
            flags |= 2048
        header = _row(params,flags,color,alpha=knots or 1.,tex=tex)
        if tv._graph_records is not None:
            tv._graph_records[id(header)] = (header,(node,nt,plug,32,flags))
        return [header,*data]
    def push():
        return [_row(flags=14<<24)]
    def knot_program(connected):
        # Emit slot 1 last so that it is always at the top of the stack.
        if stack+len(connected)>_STACK_DEPTH:
            raise ValueError('connected knot stack limit')
        rows = []
        for i,(attr,scalar) in enumerate(reversed(connected)):
            rows += branch(attr,i,scalar)+push()
        return rows

    if passthrough:
        return branch('color', components='RGB') + block(26)
    if nt=='reverse':
        return branch('input',components='XYZ')+[_row(flags=(2<<24)|(sw<<20)|destination)]
    if nt == 'aiDot':
        proc = tv._extract_world_proj_chain(node, out_plug=plug, parameters_only=True)
        if not proc or proc.get('dyn_flags') != 131072:
            raise ValueError('expected normal and direction')
        return [_row(proc['mat16'], flags=(9<<24)|131072|destination)]
    if nt == 'projection':
        if (f('projType') != 1 or not flag('wrap') or port not in ('outColor', 'outColorR', 'outColorG', 'outColorB')
                or rgb('colorGain',_WHITE) != _WHITE or rgb('colorOffset') != _BLACK
                or flag('invert')):
            raise ValueError('expected wrapped planar projection with default color balance')
        image, output = tv._source_node(node,'image')
        if not image or tv._om_type(image) not in TEXTURES or output != 'outColor':
            raise ValueError('expected procedural projection image')
        rows = branch('image')
        if rows[0][6] >> 24 != 32 or len(rows) != 1 + ((rows[0][6] >> 12) & 255):
            raise ValueError('expected one procedural texture')
        matrix = tv.cmds.getAttr(node+'.placementMatrix')
        if not matrix or len(matrix) != 16:
            raise ValueError('invalid placement matrix')
        header = rows[0]
        rows[0] = (*header[:6],header[6]|destination|(sw<<20),header[7])
        if tv._om_type(image) == 'ramp':
            matrix, rows[1] = _projected_placement(matrix, rows[1])
        return [_row(matrix,flags=38<<24)] + rows
    if nt in WORLD:
        if nt in ('samplerInfo','aiFacingRatio'):
            if nt=='samplerInfo' and port not in ('facingRatio','flippedNormal'):
                raise ValueError('unsupported samplerInfo output')
            if nt=='aiFacingRatio' and (flag('linear') or abs(f('bias',.5)-.5)>1.e-4 or abs(f('gain',.5)-.5)>1.e-4):
                raise ValueError('nonlinear facing ratio')
            signal = 65536 if port=='flippedNormal' else _FACING_SIGNAL
            if nt=='aiFacingRatio' and flag('invert'):
                signal |= 64
            return [_row(flags=(9<<24)|signal|destination)]
        proc = tv._extract_world_proj_chain(node,out_plug=plug,parameters_only=True)
        row = _row(proc['mat16'],flags=(9<<24)|proc['dyn_flags']|uv)
        low,high = proc.get('gradient',(_BLACK,_WHITE))
        knots = [_row((float(i),*color)) for ch in range(3) for i,color in enumerate((low,high))]
        return [row]+block(10,(0.,1.,0.,1.,2.,2.,2.),knots)
    if nt in ('gammaCorrect','luminance'):
        return branch('value') + block(15 if nt=='gammaCorrect' else 16, rgb('gamma',_WHITE))
    if nt in ('addDoubleLinear','multDoubleLinear'):
        rows = branch('input1',scalar=True) + push() + branch('input2',1,True)
        return rows + block(25 if nt=='addDoubleLinear' else 14,(1.,))
    if nt=='setRange':
        return branch('value') + block(23,(*rgb('oldMin'),0,*rgb('oldMax',_WHITE),0,
                                           *rgb('min'),0,*rgb('max',_WHITE),0))
    if nt=='condition':
        for attr in ('secondTerm','colorIfTrue','colorIfFalse'):
            src,_=tv._source_node(node,attr)
            if src and tv._om_type(src) not in ('transform','joint','network','unitConversion') and not tv._om_type(src).startswith('animCurve'):
                raise ValueError('textured condition '+attr)
        return branch('firstTerm',scalar=True) + block(24,(f('operation'),f('secondTerm'),0,0,
                                     *rgb('colorIfTrue'),0,*rgb('colorIfFalse',_WHITE)))
    if nt=='blendColors':
        rows = branch('color1') + push() + branch('color2',1)
        if tv._source_node(node,'blender')[0]:
            return rows + push() + branch('blender',2,True) + block(17)
        return rows + block(12,(f('blender',.5),))
    if nt=='multiplyDivide':
        def operand(attr, level):
            # Atlas masks often connect input1X and input2X, never input1/2.
            if port in ('outputX','outputY','outputZ') and not tv._source_node(node,attr)[0]:
                return branch(attr+port[-1],level,True)
            return branch(attr,level,components='XYZ')
        return operand('input1',0) + push() + operand('input2',1) + block(14,(f('operation',1),))
    if nt=='layeredTexture':
        ids = sorted((i for i in tv.cmds.getAttr(node+'.inputs',multiIndices=True) or []
                      if tv._get_bool(node,'inputs[%d].isVisible'%i,True)),reverse=True)
        if not ids:
            raise ValueError('empty layered texture')
        # Maya starts with transparent black. A constant color instruction
        # would initialize alpha to one and break In/Out and mask outputs.
        rows = block(22,final=False)
        for i in ids:
            attr = 'inputs[%d].'%i
            rows += push() + branch(attr+'color',1)
            blend = f(attr+'blendMode',1)
            alpha = attr+'alpha'
            if tv._source_node(node,alpha)[0]:
                rows += push() + branch(alpha,2,True) + block(18,(0.,blend),final=i==ids[-1])
            else:
                rows += block(13,(f(alpha,1),blend),final=i==ids[-1])
        return rows
    connected = []
    if nt in CURVES:
        if nt.startswith('aiRamp'):
            mode = f('type',0.)
            if mode not in (0.,1.,2.):
                raise ValueError('unsupported aiRamp UV mode')
            knots = _curve(tv,node,'ramp',connected)
            rows = knot_program(connected)
            if not mode:
                rows += branch('input',len(connected),scalar=True)
            params = (f('offset'),f('offsetScale',1.),f('wrap',1.),mode)
            return rows + block(7,params,knots,knots=len(connected))
        params = (f('inputMin'),f('inputMax',1.),f('outputMin'),f('outputMax',1.))
        if nt=='remapValue':
            col = port.startswith('outColor')
            knots = _curve(tv,node,'color' if col else 'value',connected)
            rows = knot_program(connected)+branch('inputValue',len(connected),scalar=True)
            return rows+block(9 if col else 8,params,knots,knots=len(connected))
        hsv = nt=='remapHsv'
        curves = [_curve(tv,node,key,connected) for key in (('hue','saturation','value') if hsv else ('red','green','blue'))]
        rows = knot_program(connected)+branch('color',len(connected),components='RGB')
        return rows+block(11 if hsv else 10,params+tuple(map(len,curves)),sum(curves,[]),knots=len(connected))

    facing = nt=='ramp' and tv._is_facing_ratio_ramp(node)
    if facing and f('type') not in (0,1):
        raise ValueError('unsupported facing ramp type')
    place = _row() if facing else _placement(tv,node)
    gap = rgb('gapColor') if nt=='cloth' else _BLACK
    mode = flag('invert') | (flag('alphaIsLuminance')<<1)
    controls = _row((*rgb('colorGain',_WHITE), f('alphaGain',1.), *rgb('colorOffset'), f('alphaOffset'), mode,*gap))
    data = [place,controls]
    tex = -1
    prefix = []
    if nt=='ramp':
        kind = 1
        params = (f('type'),f('interpolation',1.),f('uWave'),f('vWave'),f('noise'),f('noiseFreq',.5),int(facing),0,
                  f('hueNoise'),f('satNoise'),f('valNoise'),0,f('hueNoiseFreq',.5),f('satNoiseFreq',.5),f('valNoiseFreq',.5))
        data.extend(_curve(tv,node,'colorEntryList',connected))
        prefix = knot_program(connected)
        if facing:
            # Keep the ramp's color/alpha gain, inversion and interpolation.
            # A remapColor substitute would incorrectly force outAlpha to 1.
            prefix.append(_row(flags=(9<<24)|_FACING_SIGNAL))
    elif nt in ('checker','grid'):
        checker = nt=='checker'
        kind = 2 if checker else 3
        light, dark = ('color1','color2') if checker else ('lineColor','fillerColor')
        if any(tv._source_node(node,key)[0] for key in (light,dark)):
            kind += 17
            prefix = branch(light) + push() + branch(dark,1)
        width = f('filterOffset')
        if tv._source_node(node,'uvFilterSize')[0]:
            m = place[0]
            width += .005208*f('filter',1.)*max(abs(m[i])/max(m[i+10],1.e-8) for i in range(2))
        colors = (_WHITE,_BLACK) if prefix else (rgb(light,_WHITE),rgb(dark))
        params = (*colors[0],f('contrast',1.),*colors[1],0.,f('uWidth',.1),f('vWidth',.1),width)
    elif nt=='bulge':
        kind = 21
        params = (0.,)*8 + (f('uWidth'),f('vWidth'))
    elif nt=='cloth':
        kind = 4
        params = (*rgb('uColor',_WHITE),0.,*rgb('vColor',_GRAY),0.,f('uWidth',.75),f('vWidth',.75),
                  f('uWave'),f('vWave'),f('widthSpread'),f('brightSpread'),f('randomness'))
    elif nt=='simplexNoise':
        if f('noiseType') or (f('distortionRatio') and (f('distortionU') or f('distortionV'))):
            raise ValueError('unsupported simplex variant')
        # Kind 5 shares placement and gain with fractal. Positive a.w
        # identifies a simplex lattice and supplies the octave count.
        kind = 5
        params = (f('amplitude',1.), f('ratio',.5), 0., max(1,min(32,round(f('octaves',3.)))),
                  f('threshold'),f('frequencyRatio',2.),f('scale',1.),f('frequency',1.),
                  max(1.e-6,f('gamma',1.)))
    elif nt in ('fractal','noise'):
        kind = 5
        noise = nt=='noise'
        bits = 12|flag('inflection')|(128 if noise else 0)
        params = (f('amplitude',1.),f('ratio',.707),0.,0.,f('threshold'),f('frequencyRatio',2.),
                  f('levelMin'),f('depthMax',3.) if noise else f('levelMax',9.),
                  f('time') if noise or flag('animated') else 0.,bits,0.,f('frequency',8.),f('bias'))
    elif nt=='file':
        kind,params = 6,()
        path, cs, _ = tv._get_node_texture_path_and_cs(node)
        key = ('tex2d', ('file',tv._resolve_node_tile_path(node,path),cs,(1.,1.,0.,0.,0.,0.,True,True)))
        if key in tv._tex_cache:
            tex = tv._tex_cache[key][0]
        else:
            pixels = tv._read_file_texture_rgba(node)
            if pixels is None:
                raise ValueError('missing image')
            tex = tv._upload_texture_array(pixels,key)
    else:
        raise ValueError(nt)
    return prefix+block(kind,params,data,color=rgb('defaultColor',_GRAY),tex=tex,knots=len(connected))


def light_pattern(tv, node, transform, rotation):
    """Encode a single light-space pattern using authored parameters only."""
    kind = tv._om_type(node)
    knots = []
    if kind == 'remapHsv':
        source, port = tv._source_node(node, 'color')
        if not source or tv._om_type(source) != 'simplexNoise' or port != 'outColor':
            return None
        # Simplex is grayscale. A zero saturation at zero makes hue immaterial.
        connected = []
        saturation = _curve(tv, node, 'saturation', connected)
        value = _curve(tv, node, 'value', connected)
        if (connected or not saturation or not value or saturation[0][0][:2] != (0.,0.)
                or any(row[2] != 1 for row in value)):
            return None
        lo, hi, out_lo, out_hi = (tv._get_float(node,k,v) for k,v in
            (('inputMin',0.),('inputMax',1.),('outputMin',0.),('outputMax',1.)))
        if hi <= lo:
            return None
        for row in value:
            x, y = row[0][:2]
            knots.append((lo+x*(hi-lo),) + (out_lo+y*(out_hi-out_lo),)*3)
        node, kind = source, 'simplexNoise'
    if kind not in ('ramp','simplexNoise'):
        return None
    rows = tv._gpu_chain(node,'outColor',0,None)
    if not rows or rows[0][6] >> 24 != 32 or rows[0][6] & 2048 or len(rows)<3:
        return None
    params, placement, correction = (r[0] for r in rows[:3])
    if kind == 'simplexNoise':
        data = [transform, (*rotation,len(knots),0.), (-1.,1.,0.,0.),
                params[4:8],params[:4],params[8:12],(*rows[0][1],1.)]
    else:
        if params[0] not in (0,1,2,3,4,5,7) or params[6] or len(rows)<4:
            return None
        knots = [row[0][:4] for row in rows[3:]]
        data = [transform, (*rotation,len(knots),correction[8]), params[:4],
                (*params[4:7], float(any(params[8:11]))),correction[:4],correction[4:8],
                (*rows[0][1],1.)]
    data.extend(placement[i:i+4] for i in range(0,16,4))
    data.extend(knots)
    if kind == 'ramp' and any(params[8:11]):
        data.extend((params[8:12], params[12:16]))
    return data


def light_program(tv, node, transform, rotation):
    """Negative knot count means a list of offset, alpha and blend mode triples."""
    if tv._om_type(node) != 'layeredTexture':
        return light_pattern(tv,node,transform,rotation)
    ids = sorted((i for i in tv.cmds.getAttr(node+'.inputs',multiIndices=True) or []
                  if tv._get_bool(node,'inputs[%d].isVisible'%i,True)),reverse=True)
    if not ids:
        return None
    data = [(0.,)*4, (0.,0.,-len(ids),0.)] + [None]*len(ids)
    for pos,i in enumerate(ids):
        key = 'inputs[%d].'%i
        child, port = tv._source_node(node,key+'color')
        if not child or port != 'outColor' or tv._source_node(node,key+'alpha')[0]:
            return None
        pattern = light_pattern(tv,child,transform,rotation)
        if not pattern:
            return None
        data[2+pos] = (len(data),tv._get_float(node,key+'alpha',1.),
                       tv._get_float(node,key+'blendMode',1.),0.)
        data.extend(pattern)
    return data


def unavailable(tv,node,nt):
    direct_settings.unsupported(node, 'No direct GPU evaluation for this %s connection. Using the authored fallback color.'%nt)
    color = tv._get_rgb(node,'defaultColor',_GRAY)
    return color, None, ('direct-unavailable',node,nt,color)

