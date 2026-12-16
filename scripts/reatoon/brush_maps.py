"""UV colour/size maps on CPU strokes, with bounded raster-space sampling.

Textures are frozen on Maya's main thread; this module never calls Maya. Map
work is opt-in and uses the existing native depth-tested coverage rasterizer.
"""
import ctypes as c
import numpy as np

BATCH_SIZE = 65536


def active(style):
    return any(m.get('enabled', True) and float(m.get('amount', 1.)) > 0.
               for m in style.get('brush_maps', {}).values())


def varying_width(style):
    return any(float(style.get(k, 0.)) != 0. for k in ('distance_reduction', 'width_variation', 'taper'))


def sample(texture, uv):
    if texture.get('sampling') in ('direct', 'maya-points'):
        from . import direct_maps
        return direct_maps.sample(texture, uv)
    pixels = np.asarray(texture['pixels'], np.float32)
    if pixels.ndim != 3 or pixels.shape[2] != 3 or not pixels.size:
        raise ValueError('Brush map must contain finite RGB samples')
    uv = np.asarray(uv, np.float64)
    if not np.isfinite(uv).all():
        raise ValueError('Non-finite brush UVs must use the unmapped brush')
    # Maya samples are at texel centres, bottom row first (v increases upwards).
    # Clamp/wrap out-of-tile UVs smoothly instead of aborting the whole render.
    h, w = pixels.shape[:2]
    repeat = texture.get('repeat', True)
    q = (uv % 1. if repeat else np.clip(uv, 0., 1.))*[w, h]-.5
    low = np.floor(q).astype(np.int64); f = q-low
    x, y = low.T
    def fetch(xx, yy):
        return pixels[yy % h, xx % w] if repeat else pixels[np.clip(yy, 0, h-1), np.clip(xx, 0, w-1)]
    return ((fetch(x,y)*(1-f[:,0,None])+fetch(x+1,y)*f[:,0,None])*(1-f[:,1,None])
            +(fetch(x,y+1)*(1-f[:,0,None])+fetch(x+1,y+1)*f[:,0,None])*f[:,1,None])


def coordinates(packed, camera):
    """Assign profiles before splitting; map samples must not restart a curve."""
    if not any(s.get('width_profile') or s.get('alpha_profile') for s in packed.styles()):
        for p in packed.parts:
            p.setdefault('profile_u', np.tile([0., 1.], (p['count'],1)))
        return
    from .cpu_brush import library
    world = np.ascontiguousarray(np.concatenate([p['points'] for p in packed.parts]), np.float64)
    points = np.ascontiguousarray((world-camera['eye'])@camera['basis'].T)
    n=len(world); keys=np.empty((n,4),np.int64); vertices=np.full((n,2),-1,np.int64)
    angles=np.empty((n,3)); u=np.empty((n,2)); styles={}; lines={}; start=0
    for p in packed.parts:
        end=start+p['count']; s=p['settings']; sl=slice(start,end)
        keys[sl,0]=p['mesh_index']; keys[sl,1]=styles.setdefault(id(s),len(styles))
        keys[sl,2]=lines.setdefault(p.get('line'),len(lines)); keys[sl,3]=p['flags']
        if 'vertex_ids' in p: vertices[sl]=p['vertex_ids']
        angles[sl]=[s.get('profile_direction',-30.),s.get('profile_split_angle',0.),s.get('profile_loop_direction',0)]
        start=end
    lib=library(); fn=lib.rp_profile_coordinates
    fn.argtypes=[c.c_void_p]*5+[c.c_int64]+[c.c_int]*3+[c.c_double]*2+[c.c_void_p]; fn.restype=c.c_int
    status=fn(points.ctypes.data,world.ctypes.data,keys.ctypes.data,vertices.ctypes.data,angles.ctypes.data,n,camera['width'],camera['height'],int(camera['ortho']),camera['span'],camera['focal'],u.ctypes.data)
    if status: raise RuntimeError('Brush-map profile coordinates failed')
    start=0
    for p in packed.parts:
        p.setdefault('profile_u',u[start:start+p['count']]); start+=p['count']


def _piece_batches(part, camera, ss, textures):
    """Clip to the raster then sample at half-output-pixel intervals."""
    from .renderer import _project
    s=part['settings']; maps={k:v for k,v in s.get('brush_maps',{}).items()
                             if v.get('enabled',True) and v.get('amount',1)>0}
    for m in maps.values():
        if m.get('texture_id') not in textures:
            raise ValueError('Brush map texture was not evaluated: '+m.get('node',''))
        if m.get('uv_set','') not in part.get('map_uvs',{}):
            raise ValueError('Brush map UVs unavailable on '+part.get('mesh','mesh'))
    reduction=max(0.,float(s.get('distance_reduction',0.)))
    variation=np.clip(float(s.get('width_variation',0.)),0.,.95)
    taper=np.clip(float(s.get('taper',0.)),0.,1.)
    dash=float(s.get('dash_length',0.))*ss
    modulate=varying_width(s)
    style=dict(s,dash_length=0.,distance_reduction=0.,width_variation=0.,taper=0.) if modulate or dash else s
    world=part['points']; pc=(world-camera['eye'])@camera['basis'].T
    xy=_project(pc,camera); delta=xy[:,1]-xy[:,0]
    lo=np.zeros(len(world)); hi=np.ones(len(world))
    depth_curve=s.get('width_depth_reduction')
    scale=max(1.,*depth_curve[2:]) if depth_curve else 1.
    margin=float(s['line_width'])*(1+variation)*scale*ss/2+2
    for axis,extent in enumerate((camera['width'],camera['height'])):
        a=xy[:,0,axis]; d=delta[:,axis]; parallel=np.abs(d)<1e-15
        safe=np.where(parallel,1.,d)
        t0=(-margin-a)/safe; t1=(extent+margin-a)/safe
        lo=np.maximum(lo,np.where(parallel,0.,np.minimum(t0,t1)))
        hi=np.minimum(hi,np.where(parallel,1.,np.maximum(t0,t1)))
        hi=np.where(parallel & ((a < -margin)|(a>extent+margin)), -1., hi)
    ids = np.flatnonzero(hi > lo)
    if not len(ids):
        return
    # A stamp can emit thousands of short lanes. Retain the stroke order and
    # half-pixel sample locations, but evaluate many lanes per texture lookup.
    valid = {channel: np.isfinite(part['map_uvs'][m.get('uv_set', '')][ids]).all(axis=(1, 2))
             for channel, m in maps.items()}
    lengths = np.linalg.norm(delta[ids], axis=1)
    counts = np.maximum(1, np.ceil(lengths * (hi[ids] - lo[ids]) * 2. / ss).astype(np.int64))
    if not (dash > 0 or modulate):
        counts = np.where(np.logical_or.reduce(list(valid.values())) if valid else False, counts, 1)
    ends = np.cumsum(counts)
    if variation:
        edges = part['edge_ids'][ids] if 'edge_ids' in part else ids
        seed = int(s.get('seed', 0)) + int(part['mesh_index']) * 1000003
        phases = np.array([np.random.default_rng(seed + int(e)).uniform(0., 2*np.pi) for e in edges])
    for first in range(0, int(ends[-1]), BATCH_SIZE):
        steps = np.arange(first, min(first + BATCH_SIZE, ends[-1]), dtype=np.int64)
        lane = np.searchsorted(ends, steps, side='right')
        source = ids[lane]
        count = counts[lane]
        steps -= ends[lane] - count
        t = lo[source, None] + (hi[source] - lo[source])[:, None] * (
            steps[:, None] + np.array([0., 1.])) / count[:, None]
        z0, z1 = pc[source, :, 2].T
        mid = (t[:, 0] + t[:, 1]) * .5
        r, rmid = t, mid
        if not camera['ortho']:
            r = (t / z1[:, None]) / ((1 - t) / z0[:, None] + t / z1[:, None])
            rmid = (mid / z1) / ((1 - mid) / z0 + mid / z1)
        points = world[source, 0, None] + r[:, :, None] * (
            world[source, 1] - world[source, 0])[:, None, :]
        item = dict(part, settings=style, points=points, count=len(steps),
                    flags=np.asarray(part['flags'][source], np.uint16))
        item['map_caps'] = np.asarray(np.where(steps > 0, 4, 0) | np.where(steps < count - 1, 8, 0), np.uint8)
        for key in ('vertex_ids', 'map_uvs', 'edge_ids'):
            item.pop(key, None)
        u = part['profile_u'][source]
        item['profile_u'] = u[:, :1] + t * (u[:, 1:] - u[:, :1])
        for channel, m in maps.items():
            keep = valid[channel][lane]
            if not keep.any():
                continue
            uv = part['map_uvs'][m.get('uv_set', '')][source[keep]]
            pos = uv[:, 0] + rmid[keep, None] * (uv[:, 1] - uv[:, 0])
            rgb = np.clip(sample(textures[m['texture_id']], pos), 0., 1.)
            amount = float(m.get('amount', 1.))
            if channel == 'color':
                color = np.asarray(s['line_color'], float)
                values = np.broadcast_to(color, (len(steps), 3)).copy()
                values[keep] = color * (1 - amount) + rgb * amount
                item['mapped_colors'] = values
            elif channel == 'width':
                values = np.full(len(steps), float(s['line_width']))
                values[keep] *= (1 - amount) + amount * rgb.mean(axis=1)
                item['mapped_widths'] = values
        if modulate:
            z = z0 + rmid * (z1 - z0)
            width = item.get('mapped_widths', float(s['line_width'])) / (1. + reduction * z)
            if variation:
                width *= 1. + variation * np.sin(mid * np.pi * 6. + phases[lane])
            if taper:
                width *= np.maximum(.05, 1. - taper * np.abs(2. * mid - 1.))
            item['mapped_widths'] = width
        # Native dashes start over at each segment. Split at the original phase.
        if dash > 0:
            gap = float(s.get('dash_gap', -1.)) * ss
            if gap < 0:
                gap = dash
            if gap > 0:
                keep = np.remainder(mid * lengths[lane], dash + gap) < dash
                item['flags'] = np.where(keep, item['flags'], 0).astype(np.uint16)
        yield item


def _combine_lanes(packed):
    """Join adjacent lanes of one brush without reordering coverage or UV seams."""
    from .packed_segments import PackedSegments
    if len(packed.parts) < 2:
        return packed
    result = PackedSegments()
    result.count = packed.count
    result.intersection_count = packed.intersection_count
    pending, size, previous = [], 0, None

    def flush():
        first = pending[0]
        if len(pending) == 1:
            result.parts.append(first)
            return
        joined = dict(first, count=size)
        for name in ('points', 'flags', 'profile_u', 'vertex_ids', 'edge_ids'):
            if name in first:
                joined[name] = np.concatenate([p[name] for p in pending])
        if 'map_uvs' in first:
            joined['map_uvs'] = {uv: np.concatenate([p['map_uvs'][uv] for p in pending])
                                 for uv in first['map_uvs']}
        result.parts.append(joined)

    for part in packed.parts:
        identity = (id(part['settings']), part['mesh_index'], part.get('mesh'), part.get('line'),
                    part.get('intersection'), tuple(part.get('map_uvs', {})), frozenset(part))
        # A legacy caller without stable edge IDs uses the local index as seed.
        separate = 'edge_ids' not in part and part['settings'].get('width_variation')
        if pending and (separate or identity != previous or size + part['count'] > BATCH_SIZE):
            flush()
            pending, size = [], 0
        previous = identity
        pending.append(part)
        size += part['count']
    if pending:
        flush()
    return result


def render(packed,camera,depth,planes,layer,ss,textures,visibility=None,
           group_image=None,mesh_groups=None,depth_range=None):
    from .cpu_brush import _clip_packed_depth, render_packed
    from .packed_segments import PackedSegments
    packed._flush()
    for texture in textures.values():
        if 'pixels' in texture and not np.isfinite(texture['pixels']).all():raise ValueError('Non-finite brush map pixels')
    if any('records' in p for p in packed.parts):
        raise ValueError('Brush maps require packed CPU strokes')
    # A path crossing the eye plane has no finite projected arc length. Clip
    # that batch before defining its curve domain; retain normal domains otherwise.
    if any(np.any((p['points']-camera['eye'])@camera['basis'][2]<=0) for p in packed.parts):
        packed=_clip_packed_depth(packed,camera,ss)
        if not len(packed):return dict(classified_edges=0,visible_segments=0,hidden_segments=0,merge_suppressed_samples=0,map_samples=0,peak_map_batch=0)
    coordinates(packed,camera)
    clipped=_clip_packed_depth(_combine_lanes(packed),camera,ss)
    stats=dict(classified_edges=0,visible_segments=0,hidden_segments=0,
               merge_suppressed_samples=0,map_samples=0,peak_map_batch=0,
               segment_backend='native-cpu-uv-brush-maps')
    batch=PackedSegments()
    def flush():
        nonlocal batch
        if not len(batch):return
        result=render_packed(batch,camera,depth,planes,layer,ss,visibility,
                             union_coverage=True,group_image=group_image,
                             mesh_groups=mesh_groups,depth_range=depth_range)
        if result is None:raise ValueError('Expected depth-clipped, visibility-separated CPU brush samples')
        for key in ('classified_edges','visible_segments','hidden_segments','merge_suppressed_samples'):
            stats[key]+=result.get(key,0)
        stats['peak_map_batch']=max(stats['peak_map_batch'],len(batch));batch=PackedSegments()
    for part in clipped.parts:
        pieces=_piece_batches(part,camera,ss,textures)
        for item in pieces:
            if len(batch)+item['count']>BATCH_SIZE:flush()
            batch.parts.append(item);batch.count+=item['count']
            stats['map_samples']+=item['count']
    flush()
    return stats
