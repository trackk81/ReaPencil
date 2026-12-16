"""Small parameter blocks for retained GL and DX12 vector line brushes.

Each RGB record is a parameter, ramp knot, or original source file pixel.
No records contain a rasterization of a procedure. Pixel-exact lines use
the same graph via direct_maps on CPU.
"""
import numpy as np

TAG = -36135.
_OPS = {'ramp': 1, 'checker': 2, 'file': 3, 'grid': 4, 'bulge': 5}


def _triple(v):
    if isinstance(v, dict):
        raise ValueError('Connected brush inputs require the full CPU line pass')
    a = np.asarray(v, dtype=np.float32).reshape(-1)
    if len(a) == 1:
        return [a[0]] * 3
    if len(a) < 3:
        raise ValueError('Expected RGB brush field')
    return list(a[:3])


def supported(texture):
    if 'graph' not in texture:
        return 'pixels' in texture
    graph = texture['graph']
    root = graph['nodes'][graph['root']]
    if len(graph['nodes']) != 1 or root['op'] not in _OPS:
        return False
    if root['op'] == 'file':
        h,w = root['pixels'].shape[:2]
        return h*w+9 <= 1024*1024
    return root['op'] != 'ramp' or 0 < len(root['entries']) <= 256


def encode(graph):
    node = graph['nodes'][graph['root']]
    op = node['op']
    if op not in _OPS or len(graph['nodes']) != 1:
        raise ValueError('Nested brush nodes use the full CPU line pass')
    a, inputs = node['attrs'], node['inputs']
    place = node.get('placement') or {}
    flags = sum(1 << i for i,k in enumerate(('mirrorU','mirrorV','wrapU','wrapV','stagger'))
                if place.get(k, k in ('wrapU','wrapV')))
    payload = [
        [TAG, _OPS[op], float(bool(a.get('invert')))],
        _triple(inputs.get('colorGain', 1)), _triple(inputs.get('colorOffset', 0)),
        [*place.get('repeatUV',(1,1)), flags], [*place.get('offset',(0,0)), 0],
        [*place.get('coverage',(1,1)), np.deg2rad(place.get('rotateFrame',0.))],
        [*place.get('translateFrame',(0,0)), np.deg2rad(place.get('rotateUV',0.))],
        _triple(inputs.get('defaultColor', .5)),
    ]
    pixels = None
    if op == 'ramp':
        stops = node['entries']
        if not stops or len(stops)>256:
            raise ValueError('Ramp knot count requires the full CPU line pass')
        if a['type'] == 7:
            stops = (list(stops) + [(0., 0.)]*4)[:4]
        payload[7] = [a.get('uWave', 0.), a.get('vWave', 0.), 0.]
        payload.append([a['type'],a['interpolation'],len(stops)])
        for t, col in stops:
            payload.extend(([float(t),0,0], _triple(col)))
    elif op in ('checker','grid','bulge'):
        scale = np.asarray(place.get('repeatUV',(1.,1.))) / np.maximum(place.get('coverage',(1.,1.)), 1e-8)
        width = np.max(np.abs(scale)) * .005208 if a.get('uvFilter') and place else 0.
        width = max(width * a.get('filter',1.) + a.get('filterOffset',0.), 1e-8)
        payload[7] = [a.get('uWidth', 0.),a.get('vWidth', 0.),0.]
        payload.append([a.get('contrast',1.),width,0.])
        if op == 'checker':
            payload.extend((_triple(inputs['color1']),_triple(inputs['color2'])))
        elif op == 'grid':
            payload.extend((_triple(inputs['lineColor']),_triple(inputs['fillerColor'])))
    else:
        pixels = np.asarray(node['pixels'], np.float32)
        h,w = pixels.shape[:2]
        payload.append([w,h,0])
    data = np.asarray(payload, dtype='<f4')
    if pixels is not None:
        data = np.concatenate((data,pixels[:,:,:3].reshape(-1,3)))
    # Native GL brush slots are at most 1024 x 1024. Keep small programs
    # compact and reserve a single header word for the direct evaluator.
    width = min(1024, len(data))
    height = (len(data)+width-1)//width
    if height > 1024:
        raise ValueError('Large source file uses full CPU line evaluation')
    if width*height != len(data):
        data = np.pad(data, ((0,width*height-len(data)),(0,0)))
    return data.reshape(height,width,3)


def packet_pixels(texture):
    if 'graph' in texture:
        return encode(texture['graph'])
    if texture.get('sampling') == 'maya-points':
        raise ValueError('Maya procedural map uses direct CPU line evaluation')
    return np.ascontiguousarray(texture['pixels'], dtype='<f4')
