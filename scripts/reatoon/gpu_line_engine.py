"""Shared GPU stroke preparation for Maya retained drawing and DXR Live.
No Maya imports at module scope: vector workers only see frozen arrays.
"""
import numpy as np


def resolve(scene, settings):
    from . import renderer
    return renderer.line_style_passes(scene, dict(settings, _cpu_brush_channels=True))


def brush_parameters(style):
    return (int(style.get('line_pattern', 0)), int(style.get('brush_preset', 0)),
            float(style.get('pattern_period', 20.)), float(style.get('pattern_amplitude', 3.)),
            float(style.get('brush_roughness', 1.)), float(style.get('brush_density', 1.)),
            float(style.get('brush_width_scale', 1.)))


def sample_map(node, cmds, interactive=False, compact=False):
    from . import direct_maps, brush_program
    tex = direct_maps.capture(node, cmds)
    pixels = brush_program.packet_pixels(tex)
    if pixels.ndim != 3 or pixels.shape[-1] != 3 or not pixels.size or not np.isfinite(pixels).all():
        raise ValueError('Invalid brush map: '+node)
    return dict(tex, pixels=pixels)


def geometry_key(style):
    """Only attributes that can affect candidates, routing or vertex layout."""
    out = dict(style)
    for key in ('line_color','line_width','width_depth_reduction','alpha_depth_reduction',
                'width_profile','alpha_profile','brush_roughness','brush_density'):
        out.pop(key, None)
    out['_preview_profile'] = bool(style.get('width_profile') or style.get('alpha_profile')
                                   or style.get('line_opacity',1.) != 1.)
    for key in ('feature_brushes','hidden_style'):
        if out.get(key):
            out[key] = ({k:geometry_key(v) for k,v in out[key].items()}
                        if key == 'feature_brushes' else geometry_key(out[key]))
    return out


def compact_pixels(pixels):
    """A repeated ramp axis has constant interpolation, including wrapped UVs."""
    if pixels.shape[1]>1 and np.array_equal(pixels, np.broadcast_to(pixels[:,:1],pixels.shape)):
        return np.ascontiguousarray(pixels[:,:1])
    if pixels.shape[0]>1 and np.array_equal(pixels, np.broadcast_to(pixels[:1],pixels.shape)):
        return pixels[:1]
    return pixels


class VectorLayout:
    """Retain subranges, never Maya objects or the entire exported mesh scene."""
    def __init__(self):
        self.point_ranges = {}
        self.view_independent = False
        self.atlas = {}
        self.samples = {}
        self.ranges = []
        self.owners = {}
        self.packet = None

    def index(self, passes):
        for item in passes:
            for name, style in zip(item.get('style_nodes', ()), item['styles']):
                self.owners[id(style)] = (name, None)
                for ch in style.get('_brush_channels', ()):
                    self.owners[id(ch['settings'])] = (name, None)
                    for feature, child in ch['brushes'].items():
                        self.owners[id(child)] = (name, feature)

    def update(self, graph, dirty, cmds, styles=True, base=None):
        """Patch mapped RGB tiles and style ranges without extracting geometry."""
        if self.packet is None:
            return None
        data = self.packet
        from .renderer import DEFAULTS
        defaults = dict(DEFAULTS, **(base or {}))
        sets = {s['node']:dict(defaults, **s['settings']) for line in graph for s in line['sets']}
        if dirty:
            if not self.atlas or ('*' not in dirty and not dirty.issubset(self.atlas)):
                return None
            for identity,(offset,shape) in self.atlas.items():
                if identity not in dirty and '*' not in dirty:
                    continue
                nodes = cmds.ls(identity,long=True) or []
                if len(nodes) != 1:
                    return None
                try:
                    tex = sample_map(nodes[0], cmds, compact=1 in shape[:2])
                except ValueError:
                    return None  # topology changed; rebuild the map binding
                self.samples[identity] = tex
                tile = tex['pixels']
                if 'graph' not in tex and 1 in shape[:2] and tile.shape != shape:
                    tile = compact_pixels(tile)
                if tile.shape != shape:
                    return None
                pixels = tile.view(np.uint8).reshape(-1)
                data.view('<u4').reshape(-1)[offset//4-2:offset//4] = (int(tex.get('repeat',True)), int('graph' in tex))
                data.reshape(-1)[offset:offset+len(pixels)] = pixels
        if styles and self.ranges:
            if routing_key(graph, defaults) is None:
                return None
            mapped = data.nbytes % 48 == 16
            hdr = 16 if mapped else 0
            count = int(data.view('<u4')[1]) if mapped else data.nbytes//48
            records = np.frombuffer(data, '<f4', count=count*12, offset=hdr).reshape(-1,12)
            for lo,hi,owner,base_width,base_color in self.ranges:
                if not owner or owner[0] not in sets:
                    return None
                parent = sets[owner[0]]
                style = parent.get('feature_brushes',{}).get(owner[1],{})
                size = style.get('line_width', parent.get('line_width', base_width))
                color = style.get('line_color', parent.get('line_color', base_color))
                if not 0 < size <= 12:
                    return None
                records[lo:hi,7] = size
                rgb = np.rint(np.clip(color,0,1)*255).astype(int)
                words = records.view('<u4')[lo:hi,11]
                words[:] = (words & 0xff000000) | int(rgb[0]+256*rgb[1]+65536*rgb[2])
        return data


def routing_key(graph, base=None):
    """Safe uniform edits for normal-width, visible, solid brushes only."""
    def normalized(s):
        result = dict(s)
        if (s.get('relative_line_size') or s.get('brush_size_scale',1.) != 1.
                or any(s.get(k) for k in ('line_pattern','brush_preset','width_profile',
                                          'distance_reduction','hidden_lines','taper','width_depth_reduction'))
                or not 0 < s.get('line_width',1.5) <= 12):
            return None
        result.pop('line_color',None)
        result.pop('line_width',None)
        return result
    lines = []
    for line in graph:
        targets = []
        for target in line['sets']:
            s = normalized(dict(base or {}, **target['settings']))
            if s is None:
                return None
            if s.get('feature_brushes'):
                children = {k:normalized(v) for k,v in s['feature_brushes'].items()}
                if None in children.values():
                    return None
                s['feature_brushes'] = children
            targets.append(dict(target,settings=s))
        lines.append(dict(line, sets=targets))
    return repr(lines)


def _preset_data(packed, indices, camera, cursor):
    """Chain phase and stable noise knots. DXR generates each displaced segment."""
    import numpy as np
    from . import stroke_presets as presets
    from .preview_brush_batch import domains
    groups = {}
    start = 0
    for part in packed.parts:
        end = start + part['count']
        style = part['settings']
        if presets.active(style):
            groups.setdefault((part['mesh_index'], id(style)), []).append((part, start, end))
        start = end
    if not groups:
        return [], 0
    # Camera axes convert screen-space offsets into eye-relative positions.
    axes = np.zeros((3, 4), '<f4')
    axes[:, :3] = np.linalg.inv(camera['basis']).T
    axes[0, :3] /= camera['focal']
    axes[1, :3] /= -camera['focal']
    params = np.zeros((len(indices), 12), '<f4')
    tables = {}
    for group in groups.values():
        points = np.concatenate([p['points'] for p, _, _ in group])
        phase = domains(points, camera)
        base = 0
        for part, first, last in group:
            lo, hi = np.searchsorted(indices, (first, last))
            selected = phase[base + indices[lo:hi] - first]
            base += last - first
            if lo == hi:
                continue
            style = part['settings']
            tex = int(style.get('brush_preset', 0))
            pattern = int(style.get('line_pattern', 0))
            if tex > 3 or pattern > 6:
                raise ValueError('PNG brushes require Exact Pencil')
            dest = params[lo:hi]
            dest[:, :2] = selected
            dest[:, 2:9] = brush_parameters(style)
            dest[:, 11] = style.get("depth_bias", .002)
            if tex:
                tables[tex] = max(tables.get(tex, 0), min(131072, int(selected.max())+2))
    blocks = [axes, params]
    position = cursor + axes.nbytes + params.nbytes
    # Reuse the CPU hash at integer knots. A float32 sin hash would generate
    # different ink gaps. The shader interpolates and thresholds each lane.
    for tex, size in tables.items():
        lanes = (1, 7, 9, 5)[tex]
        seeds = [tex*97, tex*73] + [tex*17+i for i in range(lanes)] + [tex*41+i for i in range(lanes)]
        table = np.empty((len(seeds), size), '<f4')
        x = np.arange(size, dtype=float)
        for row, seed in zip(table, seeds):
            row[:] = np.mod(np.sin(x*127.1 + seed*311.7)*43758.5453, 1.)
        params.view('<u4')[params[:, 3] == tex, 9:11] = (position, size)
        blocks.append(table)
        position += table.nbytes
    # Store only depth-plane tiles near procedural strokes. A sampled lane can
    # lie on a different surface than its centreline at silhouettes.
    depth = camera.get('_preset_depth')
    if depth is not None:
        surface, planes, scale, xy = depth
        h, w = surface.shape
        tx, ty = (w+15)//16, (h+15)//16
        bounds = xy.reshape(-1, 2, 2)
        pattern = params[:, 2]
        # Max distance from the centreline in output pixels. Use only the
        # actual offset for this pattern, not the period of a straight brush.
        reach = np.where(pattern > 1, params[:, 5], 0.)
        reach = np.where(pattern == 5, np.hypot(reach, params[:, 4]*.275), reach)
        reach = np.where(pattern == 6, np.hypot(2*reach, params[:, 4]*.34), reach)
        reach += camera['_preset_width']*params[:, 8]*(.5+.115*params[:, 6])
        reach += 1./scale
        low = np.floor((bounds.min(1)-reach[:, None])*scale/16).astype(int)
        high = np.floor((bounds.max(1)+reach[:, None])*scale/16).astype(int)+1
        grid = np.zeros((ty+1, tx+1), np.int32)
        x0,y0 = np.clip(low,0,(tx,ty)).T
        x1,y1 = np.clip(high,0,(tx,ty)).T
        for y,x,sign in ((y0,x0,1),(y1,x1,1),(y1,x0,-1),(y0,x1,-1)):
            np.add.at(grid, (y,x), sign)
        coverage = grid.cumsum(0).cumsum(1)[:ty,:tx]
        yy,xx = np.nonzero(coverage)
        # Keep a bounded per-frame packet. Larger views use the DXR test.
        if len(yy) > 4608:
            dense = np.argpartition(coverage[yy,xx], -4608)[-4608:]
            yy, xx = yy[dense], xx[dense]
        if len(yy):
            y = np.minimum(yy[:,None,None]*16 + np.arange(16)[None,:,None], h-1)
            x = np.minimum(xx[:,None,None]*16 + np.arange(16), w-1)
            tiles = planes[y,x].astype('<f4')
            tiles[~np.isfinite(surface[y,x])] = 0
            lookup = np.zeros((ty, tx), '<u4')
            lookup[yy,xx] = position + lookup.nbytes + np.arange(len(yy))*3072
            axes.view('<u4')[:,3] = (position, tx, scale)
            blocks.extend([lookup, tiles])
            position += lookup.nbytes + tiles.nbytes
    return blocks, position


def _brush_packet(records, packed, textures, indices, clipping, camera, layout=None, world=False):
    """GPU packet layout: header, strokes, two UV bindings per stroke, RGB maps."""
    import numpy as np
    from . import brush_maps
    if not len(records):
        return records
    bindings = None
    offsets = {}
    atlas = []
    cursor = 16 + len(records)*96
    start = 0
    for part in packed.parts:
        end = start + part['count']
        lo, hi = np.searchsorted(indices, (start, end))
        style = part.get('settings', {})
        if layout is not None and lo < hi:
            owner = layout.owners.get(id(style))
            if owner and layout.ranges and layout.ranges[-1][1:3]==(lo,owner):
                first,_,_,width,color = layout.ranges[-1]
                layout.ranges[-1] = (first,hi,owner,width,color)
            else:
                layout.ranges.append((lo,hi,owner,style['line_width'],style['line_color']))
        if lo < hi:
            inverse_alpha = int(round((1 - np.clip(style.get('line_opacity', 1.), 0, 1))*255))
            records.view('<u4')[lo:hi, 11] |= np.uint32(inverse_alpha << 24)
        if lo < hi and brush_maps.active(style):
            if bindings is None:
                bindings = np.zeros_like(records)
            for key, base in (('width', 0), ('color', 6)):
                desc = style['brush_maps'].get(key)
                if not desc or not desc.get('enabled', True) or not desc.get('amount', 1):
                    continue
                tex_id = desc['texture_id']
                if tex_id not in offsets:
                    tex = textures[tex_id]
                    from .brush_program import packet_pixels
                    pixels = packet_pixels(tex)
                    if 'graph' not in tex and pixels.ndim==3 and pixels.size:
                        pixels = compact_pixels(pixels)
                    h, w, channels = pixels.shape
                    if channels != 3 or not w or not h or not np.isfinite(pixels).all():
                        raise ValueError('Invalid Live Viewer brush texture')
                    offsets[tex_id] = cursor
                    if layout is not None:
                        layout.atlas[tex_id] = (cursor + 16, pixels.shape)
                    header = np.array([w, h, int(tex.get('repeat', True)), int('graph' in tex)], dtype='<u4')
                    atlas.extend((header, pixels))
                    cursor += 16 + pixels.nbytes
                uv = part['map_uvs'][desc.get('uv_set', '')][indices[lo:hi] - start]
                valid = np.isfinite(uv).all(axis=(1, 2))
                clipped = uv[:, :1] + (uv[:, 1:] - uv[:, :1])*clipping[lo:hi, :, None]
                dest = bindings[lo:hi, base:base+6]
                # Missing face UVs use the base brush, but the CPU still takes
                # maximum coverage for this brush instead of accumulating caps.
                dest[~valid, 4] = -1.
                dest[valid, :4] = clipped[valid].reshape(-1, 4)
                dest[valid, 4] = desc.get('amount', 1.)
                dest.view('<u4')[valid, 5] = offsets[tex_id]
        start = end
    extra, end = _preset_data(packed, indices, camera, cursor)
    if bindings is None:
        if not extra and not world:
            return records
        bindings = np.zeros_like(records)
    preset_offset = cursor if extra else 0
    cursor = end or cursor
    if cursor > 512*1024*1024:
        raise ValueError('Brush packet exceeds 512 MiB')
    header = np.array([0x42525632 if world else 0x42525631, len(records), cursor, preset_offset], dtype='<u4')
    parts = [header, records, bindings, *atlas, *extra]
    return np.concatenate([p.view(np.uint8).ravel() for p in parts] + [np.zeros((16-cursor)%48, np.uint8)])


def _resident_faces(mesh, prepared, editable=False):
    """Build camera-independent triangle adjacency, including polygon diagonals."""
    import numpy as np
    tri = np.asarray(mesh['triangles'],np.int64).reshape(-1,3)
    faces = np.asarray(mesh['triangle_faces'],np.int64)
    pairs = np.asarray(prepared['pairs'],np.int64).reshape(-1,2)
    normals = np.zeros((len(pairs),4),'<f4')
    mask = np.zeros(len(pairs),bool)
    if not len(tri):
        return (mask,pairs[:0],faces[:0]),(normals,normals[:0])
    p = np.asarray(mesh['vertices'],float)[tri]
    n = np.cross(p[:,1]-p[:,0],p[:,2]-p[:,0])
    n /= np.maximum(np.abs(n).sum(1,keepdims=True),1e-30)
    octa = np.where(n[:,2:]<0,(1-np.abs(n[:,1::-1]))*np.where(n[:,:2]<0,-1,1),n[:,:2])
    edges = np.concatenate([tri[:,[0,1]],tri[:,[1,2]],tri[:,[2,0]]])
    edges.sort(axis=1)
    codes = (edges[:,0]<<32)|edges[:,1]
    order = codes.argsort(kind='stable')
    keys = codes[order]
    starts = np.r_[0,np.flatnonzero(keys[1:]!=keys[:-1])+1]
    ends = np.r_[starts[1:],len(keys)]-1
    valid = ends>starts
    a,b = order[starts[valid]],order[ends[valid]]
    original = (pairs[:,0]<<32)|pairs[:,1]
    ids = np.searchsorted(original,codes[a])
    match = ids<len(original)
    match[match] = original[ids[match]]==codes[a[match]]
    if editable:
        def third(index):
            row, corner = index%len(tri),index//len(tri)
            return tri[row,(corner+2)%3],tri[row,corner]>tri[row,(corner+1)%3]
        values = np.column_stack((*third(a),*third(b))).astype('<u4').view('<f4')
    else:
        values = np.column_stack((octa[a%len(tri)],octa[b%len(tri)])).astype('<f4')
    mask[ids[match]] = True
    normals[ids[match]] = values[match]
    diag = a[~match]
    return (mask,edges[diag],faces[diag%len(tri)]),(normals,values[~match])


def _resident_packet(scene,cfg,passes,camera,layout):
    import numpy as np
    from . import renderer
    meshes = scene['meshes']
    prepared = renderer.prepare_mesh_edges(meshes,cfg.get('edge_prepare_workers',1))
    editable = layout is not None and cfg.get('_edit_points',False)
    adjacency = [_resident_faces(m,p,editable) for m,p in zip(meshes,prepared)]
    packed = renderer.world_line_segments(scene,dict(cfg,_resident_edges=True),packed=True,
        prepared_edges=prepared,prepared_outlines=[a[0] for a in adjacency],style_passes=passes)['segments']
    points,widths,_,colors,only,enabled = packed.arrays()
    ids = np.flatnonzero((enabled!=0)&~only&(widths>0))
    if len(ids)>65535*64:
        raise ValueError('Resident stroke count exceeds dispatch capacity')
    records = np.zeros((len(ids),12),'<f4')
    records[:,0] = 10
    if editable:
        starts = np.cumsum([0]+[len(m['vertices']) for m in meshes])
        point_data = np.concatenate([np.asarray(m['vertices'],dtype='<f4').reshape(-1,3) for m in meshes])
        for i,m in enumerate(meshes):
            layout.point_ranges[m['name']] = (int(starts[i])*12,len(m['vertices']))
        refs = records.view('<u4')
    start = 0
    for part in packed.parts:
        end = start+part['count']
        lo,hi = np.searchsorted(ids,(start,end))
        selected = ids[lo:hi]-start
        if '_diagonal_ids' in part:
            idx = part['mesh_index']
            chosen = part['_diagonal_ids'][selected]
            records[lo:hi,:4] = adjacency[idx][1][1][chosen]
            if editable:
                pairs = adjacency[idx][0][1][chosen]
                inside = np.zeros(len(chosen),bool)
                use = ~inside
        elif '_edge_ids' in part:
            mask, normals = adjacency[part['mesh_index']]
            edges = part['_edge_ids'][selected]
            flags = part['flags'][selected]
            boundary = flags==4
            inside = mask[0][edges] & ~boundary & part['_channels']
            use = boundary | inside
            records[lo:hi,:4][use] = normals[0][edges[use]]
            if editable:
                idx = part['mesh_index']
                pairs = prepared[idx]['pairs'][edges]
            else:
                records[lo:hi,0][inside] += 4
        if editable and ('_edge_ids' in part or '_diagonal_ids' in part):
            row = refs[lo:hi]
            row[:,4] = (pairs[:,0]+starts[idx])*12
            row[:,8] = (pairs[:,1]+starts[idx])*12
            row[use,5] = (row[use,0]+starts[idx])*12
            row[use,6] = row[use,1]
            row[use,9] = (row[use,2]+starts[idx])*12
            row[use,10] = row[use,3]
            records[lo:hi,:4] = 0
            records[lo:hi,0] = np.where(inside,24,np.where(use,20,30))
        start=end
    plain = records[:,0]<20
    records[plain,4:7] = points[ids[plain],0]
    records[plain,8:11] = points[ids[plain],1]
    records[:,7] = widths[ids].clip(0,12)
    rgb = np.rint(colors[ids].clip(0,1)*255).astype(np.uint32)
    records.view('<u4')[:,11] = rgb[:,0] | (rgb[:,1]<<8) | (rgb[:,2]<<16)
    packet = _brush_packet(records,packed,scene.get('brush_map_textures',{}),ids,
                         np.broadcast_to([0.,1.],(len(ids),2)),camera,layout,world=True)
    if editable and len(ids):
        offset = packet.nbytes
        rows = np.frombuffer(packet,'<u4',count=12*len(ids),offset=16).reshape(-1,12)
        for col in (4,5,8,9):
            rows[~plain,col] += offset
        layout.point_ranges = {k:(a+offset,n) for k,(a,n) in layout.point_ranges.items()}
        data = point_data.view(np.uint8).ravel()
        if offset+data.size>512*1024**2:
            raise ValueError('Editable stroke data exceeds GPU budget')
        packet = np.concatenate([packet,data,np.zeros((-data.size)%48,np.uint8)])
        packet.view('<u4')[2] = offset+data.size
    return packet


def vector_packet(scene, settings, layout=None):
    """Project candidate edges only. DXR determines visibility and renders the strokes."""
    import numpy as np
    from . import renderer
    cfg = dict(renderer.DEFAULTS, **settings)
    cfg['_cpu_brush_channels'] = True
    camera = renderer._camera(scene['camera'], cfg['width'], cfg['height'])
    if camera['ortho']:
        raise ValueError('Vector DXR requires a perspective camera')
    # Conservatively discard whole occluded triangles before the intersection
    # search. Subpixel visibility is still decided by DXR, not by this bound.
    meshes = scene['meshes']
    masks = None
    passes = resolve(scene, cfg)
    for item in passes:
        for style in item['styles']:
            if not cfg.get('_preview_intersections',True):
                style['intersections']=style['self_intersections']=False
            if not cfg.get('_preview_profiles',True):
                style['width_profile']=style['alpha_profile']=[]
    if layout is not None:
        layout.index(passes)
    if cfg.get('_world_strokes'):
        if layout is not None:
            from .brush_map_geometry import iter_styles
            from .stroke_presets import active
            layout.view_independent = not any(s.get('relative_line_size') or active(s)
                for s in iter_styles([s for item in passes for s in item['styles']]))
        return _resident_packet(scene,cfg,passes,camera,layout)
    styles = [s for item in passes for s in item['styles']]
    from .brush_map_geometry import iter_styles
    from .stroke_presets import active
    has_presets = any(active(s) for s in iter_styles(styles))
    if meshes and styles and all('triangles' in mesh for mesh in meshes):
        from .cpu_depth import rasterize_mesh
        from .cpu_triangle_visibility import visibility_masks
        scale = 2 if (has_presets and cfg.get('supersample', 2) >= 2
                      and cfg['width'] * cfg['height'] <= 4096*2160//4) else 1
        w, h = cfg['width'] * scale, cfg['height'] * scale
        camera = renderer._camera(scene['camera'], w, h)
        surface = np.full((h,w), np.inf)
        planes = np.zeros((h,w,3))
        for mesh in meshes:
            verts = (np.asarray(mesh['vertices']) - camera['eye']) @ camera['basis'].T
            rasterize_mesh(verts, mesh['triangles'], camera, surface, planes, alpha=mesh.get('_cpu_alpha'))
        masks, _ = visibility_masks(meshes, camera, surface, planes,
                                    max(s['depth_bias'] for s in styles),
                                    1 + max(s['line_width'] for s in styles)*scale*.5,
                                    cfg['intersection_tolerance'])
        camera = renderer._camera(scene['camera'], cfg['width'], cfg['height'])
    edge_masks = masks
    if has_presets and any('_brush_channels' in s or s.get('brush_maps') for s in styles):
        edge_masks = None
    packed = renderer.world_line_segments(scene, cfg, packed=True, style_passes=passes,
                                           intersection_masks=masks, edge_visibility_masks=edge_masks)['segments']
    if not len(packed):
        return np.zeros((0, 12), dtype='<f4')
    preset_styles = [s for s in packed.styles() if active(s)]
    if preset_styles:
        from .cpu_brush import _clip_packed_depth
        packed = _clip_packed_depth(packed, camera, 1, brush_margin=True)
        if not len(packed):
            return np.zeros((0, 12), dtype='<f4')
    points, widths, _, colors, only, enabled = packed.arrays()
    xyz = points - camera['eye']
    local = xyz @ camera['basis'].T
    depth = local[:, :, 2]
    keep = (enabled != 0) & ~only & (widths > 0) & (depth.max(1) > camera['near']) & (depth.min(1) < camera['far'])
    xyz, local, depth = xyz[keep], local[keep], depth[keep]
    widths, colors = widths[keep], colors[keep]
    clipping = np.broadcast_to([0., 1.], depth.shape).copy()
    for k in (0, 1):
        z = depth[:, k]
        mask = (z < camera['near']) | (z > camera['far'])
        t = ((z[mask].clip(camera['near'], camera['far']) - z[mask]) /
             (depth[mask, 1-k] - z[mask]))[:, None]
        clipping[mask,k] += (clipping[mask,1-k] - clipping[mask,k])*t[:,0]
        for arr in (xyz, local):
            arr[mask,k] += (arr[mask,1-k] - arr[mask,k]) * t
    xy = renderer._project(local, camera)
    pad = widths[:, None] * .5 + 1 if layout is None else np.full((len(widths),1),7.)
    if preset_styles:
        pad += max(2*s.get('pattern_amplitude', 3.) + s.get('pattern_period', 20.) +
                   s['line_width']*s.get('brush_width_scale', 1.) for s in preset_styles)
    visible = ((xy.max(1) >= -pad) & (xy.min(1) <= (cfg['width'], cfg['height']) + pad)).all(1)
    records = np.empty((int(visible.sum()), 12), dtype='<f4')
    records[:, :4] = xy[visible].reshape(-1, 4)
    records[:, 4:7] = xyz[visible, 0]
    records[:, 7] = widths[visible].clip(0, 12)
    records[:, 8:11] = xyz[visible, 1]
    rgb = np.rint(colors[visible].clip(0,1)*255).astype(np.uint32)
    records.view('<u4')[:, 11] = rgb[:,0] | (rgb[:,1]<<8) | (rgb[:,2]<<16)
    if len(records) > 65535*64:
        raise ValueError('Line candidates exceed the GPU dispatch limit')
    if has_presets and masks is not None:
        camera['_preset_depth'] = (surface, planes, scale, records[:, :4])
        camera['_preset_width'] = records[:, 7]
    return _brush_packet(records, packed, scene.get('brush_map_textures', {}),
                         np.flatnonzero(keep)[visible], clipping[visible], camera, layout)


