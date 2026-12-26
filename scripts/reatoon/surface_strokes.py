"""Pure numeric surface-stroke evaluation and normal CPU-line submission."""
import hashlib
import numpy as np

def _short_edges(p, tolerance):
    delta = p[1:] - p[:-1]
    return np.flatnonzero(np.einsum('ij,ij->i', delta, delta) <= tolerance*tolerance)


def preview_samples(points):
    """Filter VP2 noise only. Compare against the last retained sample, even in clusters."""
    p = np.asarray(points, float)
    lo, hi = p.min(axis=0), p.max(axis=0)
    extent = max(abs(lo).max(), abs(hi).max())
    tolerance = max(1e-8, float((hi-lo).max())*1e-5, float(extent)*np.finfo(np.float32).eps*8)
    short = _short_edges(p, tolerance)
    if not len(short):
        return np.arange(len(p), dtype=np.int64)
    keep = np.ones(len(p), dtype=bool)
    last = -1
    for edge in short:
        if edge <= last:
            continue
        # Only the runs touching a skipped sample depend on earlier choices.
        j = edge + 1
        while j < len(p)-1 and np.linalg.norm(p[j]-p[edge]) <= tolerance:
            keep[j] = False
            j += 1
        last = j-1
    ids = np.flatnonzero(keep)
    if len(ids)>2 and np.linalg.norm(p[-1]-p[ids[-2]]) <= tolerance:
        ids[-2] = ids[-1]
        ids = ids[:-1]
    return ids


def neighbor_points(points):
    """Vectorized joins with the original search for effectively coincident samples."""
    p = np.asarray(points, float)
    epsilon = max(1e-8, float(np.max(np.abs(p)))*np.finfo(np.float32).eps*8)
    index = np.arange(len(p))
    before = np.maximum(index-1, 0)
    after = np.minimum(index+1, len(p)-1)
    for edge in _short_edges(p, epsilon):
        i = edge + 1
        j = edge
        while j>0 and np.linalg.norm(p[i]-p[j])<=epsilon:
            j -= 1
        before[i] = j
        j = i
        while j<len(p)-1 and np.linalg.norm(p[edge]-p[j])<=epsilon:
            j += 1
        after[edge] = j
    return p[np.column_stack((before[:-1], after[1:]))]


def preview_geometry(stroke, cache=False):
    # During a gesture the saved lines are resubmitted alongside the new
    # stroke on every move. Reuse their joins only for the same point array.
    p = stroke['points']
    old = stroke.get('_preview_geometry')
    if cache and old is not None and old[0] is p:
        return old[1], old[2]
    keep = preview_samples(p)
    pairs = np.column_stack((keep[:-1], keep[1:]))
    neighbors = neighbor_points(p[keep])
    if cache:
        stroke['_preview_geometry'] = (p, pairs, neighbors)
    else:
        stroke.pop('_preview_geometry', None)
    return pairs, neighbors


def topology_key(triangles):
    try:
        a=np.asarray(triangles,np.int64);counts=np.full(len(a),a.shape[1],np.int64);flat=a.ravel()
    except ValueError:
        counts=np.asarray([len(f) for f in triangles],np.int64);flat=np.asarray([v for f in triangles for v in f],np.int64)
    return hashlib.sha256(counts.tobytes()+flat.tobytes()).hexdigest()

def valid_binding(record, vertex_count):
    try:
        ids = np.asarray(record['ids'])
        weights = np.asarray(record['weights'], dtype=np.float64)
        return (ids.dtype.kind in 'iu' and ids.ndim == 2 and ids.shape[1] == 3
                and len(ids) >= 2 and ids.shape == weights.shape
                and ids.min() >= 0 and ids.max() < vertex_count
                and np.isfinite(weights).all() and weights.min() >= -1e-7
                and np.allclose(weights.sum(axis=1), 1.))
    except (ValueError, TypeError, OverflowError, KeyError):
        return False


def evaluate(vertices, ids, weights):
    # Keep the original triangle order, precision and pressure domain.
    triangles = np.asarray(vertices, np.float64)[ids]
    points = np.sum(triangles * weights[:, :, None], axis=1)
    normals = np.cross(triangles[:, 1]-triangles[:, 0], triangles[:, 2]-triangles[:, 0])
    normals /= np.maximum(np.linalg.norm(normals, axis=1)[:, None], 1e-30)
    return points, normals


def prepare_bindings(mesh):
    # Only viewport records own this cache. The scene loader replaces them on
    # edits or undo; transient pen feedback is never part of the saved batch.
    strokes = mesh['_surface_strokes']
    ids = np.concatenate([np.asarray(s['ids'], np.int64) for s in strokes])
    weights = np.concatenate([np.asarray(s['weights'], np.float64) for s in strokes])
    stops = np.cumsum([len(s['ids']) for s in strokes]).tolist()
    # Replace the copy's JSON lists with immutable views. No second copy of
    # the input is retained and edits to a binding invalidate the batch.
    anchors = []
    start = 0
    for stroke, stop in zip(strokes, stops):
        stroke['ids'] = ids[start:stop]
        stroke['weights'] = weights[start:stop]
        stroke['ids'].flags.writeable = stroke['weights'].flags.writeable = False
        anchors.append((stroke['ids'], stroke['weights']))
        start = stop
    mesh['_surface_batch'] = (anchors, ids, weights, stops)


def update(mesh, vertices):
    strokes = mesh.get('_surface_strokes', ())
    batch = mesh.get('_surface_batch')
    if batch is not None:
        saved, ids, weights, stops = batch
        if len(strokes) == len(saved) and all(
                s['ids'] is pair[0] and s['weights'] is pair[1] for s,pair in zip(strokes, saved)):
            if len(ids) <= 65536:
                points, normals = evaluate(vertices, ids, weights)
            else:
                points = np.empty((len(ids), 3))
                normals = np.empty_like(points)
                for first in range(0, len(ids), 65536):
                    span = slice(first, first+65536)
                    points[span], normals[span] = evaluate(vertices, ids[span], weights[span])
            start = 0
            for stroke, stop in zip(strokes, stops):
                stroke.pop('_preview_geometry', None)
                stroke['points'] = points[start:stop]
                stroke['normals'] = normals[start:stop]
                start = stop
            return
        mesh.pop('_surface_batch', None)
    for stroke in strokes:
        stroke.pop('_preview_geometry', None)
        stroke['points'], stroke['normals'] = evaluate(
            vertices, np.asarray(stroke['ids'], np.int64), np.asarray(stroke['weights'], np.float64))


def for_pass(mesh,item):
    nodes = item.get('style_nodes', [])
    owners = {nodes[i]: i for i in reversed(range(len(nodes)))}
    return [(stroke, owners[key]) for stroke in mesh.get('_surface_strokes', [])
            if stroke['line']==item['line'] and (key := stroke.get('_brush_style',stroke['style'])) in owners]


def configure_passes(scene,passes,table,resolve):
    """Per-stroke pressure multiplies Line Set width, never changes its color.

    Frozen input arc coordinates keep pressure attached through camera motion
    and deformation. Uniform old/imported strokes retain the original path.
    """
    from .brush_profiles import evaluate_profile
    for mesh in scene.get('meshes',[]):
        for stroke in mesh.get('_surface_strokes',[]):
            stroke.pop('_brush_style',None)
            stroke.pop('_input_u',None)
            brush=stroke.get('brush',{})
            item=next((p for p in passes if p['line']==stroke['line']),None)
            if item is None:continue
            raw=dict(table.get(stroke['style'],{}));raw['_surface_stroke']=True
            scale=float(brush.get('width_scale',1.))
            if not np.isfinite(scale) or scale<0:continue
            raw['line_width']=float(raw.get('line_width',1.5))*scale
            shaped=brush.get('pressure') or brush.get('shape','uniform')!='uniform'
            if not shaped:
                key=stroke['style']+'#surface:'+str(scale)
                if key not in item['style_nodes']:item['styles'].append(resolve(raw));item['style_nodes'].append(key)
                stroke['_brush_style']=key
                if brush.get('preserve_domain') and len(brush.get('u',[]))==len(stroke['ids']):stroke['_input_u']=np.asarray(brush['u'],float)
                continue
            u=np.asarray(brush.get('u',[]),float);p=np.asarray(brush.get('pressure_values',[]),float)
            if len(u)!=len(stroke['ids']) or len(p)!=len(u) or len(u)<2 or not np.isfinite(u).all() or not np.isfinite(p).all():continue
            # Runtime profile format has256 control points. Preserve input
            # breakpoints where possible; quantify approximation when dense.
            x=np.unique(np.r_[np.linspace(0,1,128),u,.15,.85])
            if len(x)>256:x=np.linspace(0,1,256)
            def factor(t):
                value=np.ones_like(t)
                if brush.get('pressure'):
                    minimum=float(np.clip(brush.get('minimum',.1),0,1))
                    value*=minimum+(1-minimum)*np.clip(np.interp(t,u,p),0,1)
                shape=brush.get('shape','uniform')
                if shape=='taper':value*=np.interp(t,[0,.15,.85,1],[.05,1,1,.05])
                if shape=='wedge':value*=.05+.95*t
                return value
            base=raw.get('width_profile',[])
            y=factor(x)*evaluate_profile(base,x)
            raw.update(width_profile=[[0,float(t),float(v),float(t),float(v),float(t),float(v)] for t,v in zip(x,y)],pencil_profile_width=False)
            style=resolve(raw);key=stroke['node']+'#brush'
            item['styles'].append(style);item['style_nodes'].append(key);stroke['_brush_style']=key
            stroke['_input_u']=u
            probe=np.unique(np.r_[u,(u[:-1]+u[1:])*.5])
            stroke['_pressure_profile_error']=float(np.max(np.abs(np.interp(probe,x,y)-factor(probe)*evaluate_profile(base,probe))))

def append(scene,passes,segments):
    from .brush_channels import feature_styles
    for item in passes:
        for index,mesh in enumerate(scene['meshes']):
            offset=len(mesh['vertices'])
            for stroke,owner in for_pass(mesh,item):
                points=stroke['points'];pairs=np.column_stack((np.arange(len(points)-1),np.arange(1,len(points))))
                for style in feature_styles(item['styles'][owner],'selected'):
                    if hasattr(segments,'parts'):
                        segments._flush();part=dict(points=points[pairs],flags=np.full(len(pairs),64,np.uint16),settings=style,mesh=mesh['name'],mesh_index=index,line=item['line'],count=len(pairs),vertex_ids=pairs+offset)
                        if '_input_u' in stroke:part['profile_u']=stroke['_input_u'][pairs]
                        segments.parts.append(part);segments.count+=len(pairs)
                    else:
                        for a,b in pairs:
                            row=dict(a=points[a],b=points[b],features=['selected'],settings=style,mesh=mesh['name'],mesh_index=index,line=item['line'],_vertex_ids=(int(a+offset),int(b+offset)))
                            if '_input_u' in stroke:row['_profile_u']=stroke['_input_u'][[a,b]]
                            segments.append(row)
                offset+=len(points)
