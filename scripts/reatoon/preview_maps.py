"""Retained line maps. Upload changed parameters and source images to GL.

Direct map programs evaluate at the stroke UV, including during navigation.
"""
import ctypes as c
from itertools import count
import numpy as np
from maya import cmds
from maya.api import OpenMaya as om
from . import maya_brush_maps as maps, brush_map_geometry as geo

_lib=None
_textures={}
_uploads=count(1)
_file_watch=maps.FileWatch()
_file_timer=None
_callbacks=[]
_dirty=set()
_refine_pending=set()
_refine_now=set()
_refine_timer=None
_texture_refresh_pending=False
_watch_key=None
_sampling=False
_warnings=set()
stats=dict(samples=0,uploads=0,uv_exports=0)


def reset_scene():
    global _watch_key,_refine_timer,_texture_refresh_pending,_file_timer
    for cb in _callbacks:
        try:om.MMessage.removeCallback(cb)
        except RuntimeError:pass
    _callbacks.clear();_watch_key=None;_dirty.clear();_textures.clear();_refine_pending.clear();_refine_now.clear();_warnings.clear()
    _file_watch.reset([],cmds)
    if _file_timer is not None:
        try:_file_timer.stop()
        except RuntimeError:pass
        _file_timer=None
    _texture_refresh_pending=False
    if _refine_timer is not None:
        try:_refine_timer.stop()
        except RuntimeError:pass
        _refine_timer=None


def bind(lib):
    global _lib
    reset_scene()
    _lib=lib if hasattr(lib,'rt_style_maps') else None
    if _lib:
        lib.rt_style_maps.argtypes=[c.c_uint,c.c_int,c.c_int,c.c_float,c.c_float,c.c_int]
        lib.rt_map_texture.argtypes=[c.c_uint,c.c_void_p,c.c_uint,c.c_uint,c.c_uint]
        lib.rt_map_uv.argtypes=[c.c_void_p,c.c_uint]
        lib.rt_map_uv_vertices.argtypes=[c.c_void_p,c.c_uint]
        lib.rt_map_dash.argtypes=[c.c_uint,c.c_float,c.c_float]


def warn(error):
    text=str(error)
    if text not in _warnings:
        _warnings.add(text);cmds.warning('ReaPencil preview map: '+text)


def configured(styles):
    return any(s.get('brush_maps') for s in geo.iter_styles(styles))


def has_specifics(styles):
    return any(s.get('feature_brushes') for s in geo.iter_styles(styles))


def needs_routing(styles):
    return configured(styles) or has_specifics(styles)


def _schedule_refine():
    global _refine_timer
    if cmds.about(batch=True) or not _refine_pending:
        return
    try:
        from PySide6 import QtCore
    except Exception:
        return
    if _refine_timer is None:
        _refine_timer=QtCore.QTimer()
        _refine_timer.setSingleShot(True)
        def _run_refine():
            if not _refine_pending:
                return
            _refine_now.update(_refine_pending)
            _dirty.update(_refine_pending)
            _refine_pending.clear()
            _request_texture_redraw()
        _refine_timer.timeout.connect(_run_refine)
    _refine_timer.start(150)


def _request_texture_redraw():
    global _texture_refresh_pending
    from . import viewport, retained_viewport
    retained_viewport.mark_dirty()
    if _texture_refresh_pending or viewport._exiting or cmds.about(batch=True):
        return
    from maya import utils
    _texture_refresh_pending=True
    def redraw():
        global _texture_refresh_pending
        _texture_refresh_pending=False
        if viewport._exiting or not viewport._registered:
            return
        retained_viewport.mark_dirty()
        nodes=viewport.helper_nodes()
        if any(cmds.getAttr(n+'.linePreviewEnabled') for n in nodes):
            cmds.refresh(force=True)
    utils.executeDeferred(redraw)


def _invalidate(identity,topology_changed=False):
    global _watch_key
    if _sampling:return
    if topology_changed:
        _watch_key=None
    _dirty.add(identity)
    _refine_pending.discard(identity)
    _refine_now.discard(identity)
    from . import viewport, retained_viewport
    if retained_viewport._mode=='retained' and retained_viewport._passes is not None and not topology_changed:
        _request_texture_redraw()
    else:
        viewport.request_refresh(style_changed=True)


def has_dirty():
    return bool(_dirty)


def refresh_dirty(passes):
    if not _dirty or not _lib or not passes:
        return False
    if _watch_key is None:
        watch([s for p in passes for s in p['styles']])
    updated=False
    for item in passes:
        offset=item.get('retained_style_offset',-1)
        if offset<0:
            continue
        for i,style in enumerate(item['styles']):
            bmaps=style.get('brush_maps')
            if bmaps and any(maps.active(d) for d in bmaps.values()):
                set_style(offset+i,style,interactive=True)
                updated=True
    _dirty.clear()
    _refine_now.clear()
    return updated


def _poll_files():
    from . import viewport,retained_viewport
    if viewport._exiting or not viewport._registered or retained_viewport._mode!='retained':
        return
    for identity in _file_watch.poll(cmds):
        _invalidate(identity)


def watch(styles):
    """Observe only upstream map nodes, not unrelated scene shader edits."""
    global _watch_key,_file_timer
    descriptors={d.get('uuid') or d.get('node'):d for s in geo.iter_styles(styles)
                 for d in s.get('brush_maps',{}).values() if maps.active(d)}
    key=frozenset(descriptors)
    if key==_watch_key:return
    for cb in _callbacks:
        try:om.MMessage.removeCallback(cb)
        except RuntimeError:pass
    _callbacks.clear();_watch_key=key
    _file_watch.reset({'brush_maps':descriptors},cmds)
    if _file_watch.roots and not cmds.about(batch=True):
        if _file_timer is None:
            from PySide6 import QtCore
            _file_timer=QtCore.QTimer()
            _file_timer.timeout.connect(_poll_files)
        _file_timer.start(500)
    elif _file_timer is not None:
        _file_timer.stop()
    active=set()
    for d in descriptors.values():
        try:
            node=maps.resolve_node(d,cmds);identity=(cmds.ls(node,uuid=True) or [node])[0]
            active.add(identity)
            for dependency in maps.sources(node,cmds):
                sel=om.MSelectionList();sel.add(dependency);obj=sel.getDependNode(0)
                _callbacks.append(om.MNodeMessage.addNodeDirtyCallback(obj,lambda *_,ident=identity:_invalidate(ident,False)))
                def changed(msg,*_,ident=identity):
                    if msg & (om.MNodeMessage.kConnectionMade|om.MNodeMessage.kConnectionBroken):
                        _invalidate(ident,True)
                    elif msg & (om.MNodeMessage.kAttributeSet|om.MNodeMessage.kAttributeArrayAdded|
                                om.MNodeMessage.kAttributeArrayRemoved):
                        _invalidate(ident,False)
                _callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj,changed))
        except (ValueError,RuntimeError) as e:warn(e)
    # A detached graph can be edited while its callbacks are gone. Release
    # its slot now, and force a full sample when it is attached again.
    for identity in set(_textures)-active:
        del _textures[identity]
    for pending in (_dirty,_refine_now,_refine_pending):
        pending.intersection_update(active)


def texture(descriptor,interactive=False):
    global _sampling
    if not maps.active(descriptor):return -1,0.
    try:
        node=maps.resolve_node(descriptor,cmds);identity=(cmds.ls(node,uuid=True) or [node])[0]
        entry=_textures.get(identity)
        if entry is None:
            if len(_textures)>=256:raise ValueError('At most 256 simultaneous preview brush maps are supported')
            used={item['id'] for item in _textures.values()}
            entry=_textures[identity]=dict(id=next(i for i in range(256) if i not in used),revision=0)
        if not entry['revision'] or identity in _dirty:
            _sampling=True
            try:
                use_fast=bool(interactive and entry['revision']>0 and identity not in _refine_now)
                from .gpu_line_engine import sample_map
                sampled=sample_map(node,cmds,use_fast)
                pixels=sampled['pixels']
                h,w=pixels.shape[:2]
                rgba=np.ones((h,w,4),np.float32)
                rgba[:,:,:3]=pixels;stats['samples']+=1
                # Native textures can outlive Maya scene changes and reuse IDs.
                entry['revision']=next(_uploads)
                _lib.rt_map_texture(entry['id'],rgba.ctypes.data,w,h,entry['revision'])
                stats['uploads']+=1;entry.pop('error',None)
                if sampled.get('approximate'):
                    _refine_pending.add(identity)
                    _schedule_refine()
                else:
                    _refine_pending.discard(identity)
            except (ValueError,RuntimeError) as e:
                entry['error']=str(e);entry['revision']+=1
            finally:_sampling=False;_dirty.discard(identity);_refine_now.discard(identity)
        if entry.get('error'):raise ValueError(entry['error'])
        return entry['id'],float(descriptor.get('amount',1.))
    except (ValueError,RuntimeError) as e:warn(e);return -1,0.


def set_style(style_id,style,interactive=False):
    if not _lib:return
    values=[texture(style.get('brush_maps',{}).get(k),interactive=interactive) for k in ('color','width')]
    # Mode 2 has no facing gate, but keeps the mapped shader layout allocated
    # while a broken texture is repaired. Stale texels are never reused.
    facing=int(style.get('_map_facing',0)) or (2 if geo.active(style) or style.get('dash_length') else 0)
    _lib.rt_style_maps(style_id,values[0][0],values[1][0],values[0][1],values[1][1],facing)
    dash=float(style.get('dash_length',0.));gap=float(style.get('dash_gap',-1.))
    _lib.rt_map_dash(style_id,dash,gap if gap>=0 else dash)


def expand_passes(passes,scene,settings):
    """Resolve specific brushes with exactly the CPU channel defaults/scaling."""
    if not needs_routing([s for p in passes for s in p['styles']]):return
    from . import gpu_line_engine
    resolved=gpu_line_engine.resolve(scene,settings)
    for item,source in zip(passes,resolved):
        base=list(item['styles']);item['_map_routes']={}
        for owner,raw in enumerate(source['styles'][:len(base)]):
            if '_brush_channels' not in raw:continue
            channel=raw['_brush_channels'][0];routes={}
            for name in ('outline','open','intersection','hard','material','selected','mesh_crease','crease','wireframe'):
                brush=channel['brushes'].get(name,channel['brushes'].get('outline') if name=='open' else None) or channel['settings']
                for facing in ((1,) if name=='outline' else ((-1,) if name not in ('open','intersection') else (0,))):
                    child=dict(brush,_map_facing=facing,_map_child=True)
                    child.pop('_brush_channels',None)
                    routes[name]=len(item['styles']);item['styles'].append(child)
                    if owner<len(item['style_nodes']):item['style_nodes'].append(item['style_nodes'][owner])
            item['_map_routes'][owner]=routes
    for item in passes:
        for target,style in enumerate(list(item['styles'])):
            if geo.active(style):unmapped_style(item,target)
    watch([s for p in passes for s in p['styles']])


def ensure_uv(mesh,style):
    wanted=geo.uv_sets(style)
    if not wanted:return
    if all(k in mesh.get('_brush_map_uvs',{}) for k in wanted):return
    from . import maya_scene
    previous=mesh.get('_brush_map_uvs',{})
    geo.export_uv_sets(mesh,maya_scene._dag(mesh['name']),dict(level=mesh.get('smooth_level',0),purpose='viewport'),style)
    mesh['_brush_map_uvs']={**previous,**mesh['_brush_map_uvs']};stats['uv_exports']+=1


def pack_uv(uvs,style,count):
    values=np.zeros((count,2,4),np.float32)
    for channel,start in (('color',0),('width',2)):
        descriptor=style.get('brush_maps',{}).get(channel)
        if not maps.active(descriptor):continue
        uv=uvs[descriptor.get('uv_set','')]
        if not np.isfinite(uv).all():
            raise ValueError('Brush maps require assigned UVs')
        values[:,:,start:start+2]=np.clip(uv, 0., 1.)
    return values


def edge_uv(mesh,data,style):
    if not geo.active(style):return None
    ensure_uv(mesh,style)
    from .gpu_topology import prepare
    top=prepare(mesh);ids=data['edge_ids'];n=len(top['pairs'])
    faces=np.minimum.reduceat(top['owners'],top['starts'])
    allfaces=np.r_[faces,top['diagonal_faces']][ids]
    pairs=np.concatenate((top['pairs'],top['diagonal_pairs']))[ids]
    queries=allfaces[:,None]*len(mesh['vertices'])+pairs
    uvs={}
    for name in geo.uv_sets(style):
        d=mesh['_brush_map_uvs'][name];uv,good=geo.lookup_uv(d['keys'],d['ids'],d['coordinates'],queries)
        if not good.all():raise ValueError('Missing brush map UVs on '+mesh['name'])
        uvs[name]=uv
    return pack_uv(uvs,style,len(ids))


def route_edges(item,mesh,data):
    """Partition static flags once; GPU resolves silhouette priority per view."""
    from .brush_channels import FEATURES,PRIORITY
    owners=data['owners']
    n_total=len(owners)
    if not n_total:
        return
    o_min=int(owners.min());o_max=int(owners.max())
    uniq_owners=(o_min,) if o_min==o_max else np.unique(owners)
    has_vids='vertex_ids' in data
    for owner in uniq_owners:
        oi=int(owner)
        full_owner=(len(uniq_owners)==1)
        selected=None if full_owner else np.flatnonzero(owners==owner)
        routes=item.get('_map_routes',{}).get(oi)
        groups=[]
        if not routes:
            groups=[(selected,oi,None)]
        else:
            base=item['styles'][oi]
            flags=data['static_flags'] if full_owner else data['static_flags'][selected]
            eligible=data['outline_eligible'] if full_owner else data['outline_eligible'][selected]
            any_bits=int(np.bitwise_or.reduce(flags)) if len(flags) else 0
            has_boundary=(any_bits&2)!=0
            boundary=((flags&2)!=0) if has_boundary else None
            if base.get('outline'):
                out_mask=(eligible & ~boundary) if has_boundary else eligible
                if full_owner and bool(out_mask.all()):
                    groups.append((None,routes['outline'],False))
                else:
                    sub_ids=np.flatnonzero(out_mask) if full_owner else selected[out_mask]
                    groups.append((sub_ids,routes['outline'],False))
            if base.get('open_edges') and has_boundary:
                sub_ids=np.flatnonzero(boundary) if full_owner else selected[boundary]
                groups.append((sub_ids,routes['open'],False))
            if any_bits & ~2:
                remaining=(~boundary) if has_boundary else None
                for name in PRIORITY:
                    if name in ('outline','open','intersection'):continue
                    bit=1<<FEATURES.index(name)
                    if not (any_bits & bit):continue
                    hit=(flags & bit)!=0
                    chosen=(remaining & hit) if remaining is not None else hit
                    if chosen.any():
                        sub_ids=np.flatnonzero(chosen) if full_owner else selected[chosen]
                        groups.append((sub_ids,routes[name],False))
                        if remaining is None:
                            remaining=~chosen
                        else:
                            remaining[chosen]=False
        for ids,target,dynamic in groups:
            if ids is not None and not len(ids):continue
            style=item['styles'][target]
            need_uv=geo.active(style)
            if ids is None:
                subset={
                    'points':data['points'],
                    'parameters':data['parameters'],
                    'static_flags':data['static_flags'],
                    'outline_eligible':data['outline_eligible'],
                    '_dynamic_zero':dynamic is False,
                    'dynamic':data['dynamic'] if dynamic is None else None,
                }
                if has_vids:subset['vertex_ids']=data['vertex_ids']
                if need_uv:subset['edge_ids']=data['edge_ids']
            else:
                subset={
                    'points':data['points'][ids],
                    'parameters':data['parameters'][ids],
                    'static_flags':data['static_flags'][ids],
                    'outline_eligible':data['outline_eligible'][ids],
                    '_dynamic_zero':dynamic is False,
                    'dynamic':data['dynamic'][ids] if dynamic is None else None,
                }
                if has_vids:subset['vertex_ids']=data['vertex_ids'][ids]
                if need_uv:subset['edge_ids']=data['edge_ids'][ids]
            try:uv=edge_uv(mesh,subset,style) if need_uv else None
            except (ValueError,RuntimeError) as e:
                warn(e);uv=None
                # Per-mesh invalid UVs must not paint an arbitrary texel.
                target=unmapped_style(item,target)
            yield subset,target,uv


def unmapped_style(item,target):
    cache=item.setdefault('_unmapped_styles',{})
    if target not in cache:
        cache[target]=len(item['styles']);item['styles'].append(dict(item['styles'][target],brush_maps={}))
        item['style_nodes'].append(item['style_nodes'][target])
    return cache[target]


def closest_triangles(mesh,points):
    """Find evaluated owner triangles only when generated geometry changes."""
    cached=mesh.get('_preview_map_intersector')
    if cached is None or cached[0] is not mesh['vertices']:
        vertices=np.asarray(mesh['vertices']);tris=np.asarray(mesh['triangles'])
        owner=om.MFnMeshData().create();fn=om.MFnMesh()
        obj=fn.create(om.MPointArray(vertices.tolist()),[3]*len(tris),tris.ravel().tolist(),parent=owner)
        inter=om.MMeshIntersector();inter.create(obj)
        cached=mesh['_preview_map_intersector']=(mesh['vertices'],inter,owner)
    inter=cached[1];mid=np.asarray(points).mean(axis=1)
    return np.asarray([inter.getClosestPoint(om.MPoint(*p)).face for p in mid],np.int64)


def closest_uv(mesh,points,style):
    if not geo.active(style):return None
    ensure_uv(mesh,style)
    return pack_uv(geo.intersection_uv(mesh,points,closest_triangles(mesh,points),style),style,len(points))


def triangle_uv(mesh,indices,style):
    if not geo.active(style):return None
    ensure_uv(mesh,style);values=np.zeros((len(indices),3,4),np.float32)
    for channel,start in (('color',0),('width',2)):
        descriptor=style.get('brush_maps',{}).get(channel)
        if not maps.active(descriptor):continue
        d=mesh['_brush_map_uvs'][descriptor.get('uv_set','')];uv=d['triangle_uv'][indices]
        if not d['triangle_valid'][indices].all() or np.any(uv < -1e-6) or np.any(uv>1.+1e-6):raise ValueError('Alpha card brush maps require assigned UVs in the 0..1 tile')
        values[:,:,start:start+2]=uv
    return values


def cross_uv(item,scene,points,parameters,owners,sources=None):
    output=[]
    use_sources=(sources is not None and len(sources)==len(owners))
    for owner in np.unique(owners):
        ids=np.flatnonzero(owners==owner);target=item.get('_map_routes',{}).get(int(owner),{}).get('intersection',int(owner))
        style=item['styles'][target]
        if not geo.active(style):output.append((ids,target,None));continue
        # Match the actual incident polygon's line set, not an unrelated
        # polygon on the same mesh. Stable mesh order resolves shared owners.
        chosen=np.full(len(ids),-1,np.int32);triangles=np.zeros(len(ids),np.int64)
        if use_sources:
            src=sources[ids]
            swap=src[:,1,0]<src[:,0,0]
            m0=np.where(swap,src[:,1,0],src[:,0,0]);t0=np.where(swap,src[:,1,1],src[:,0,1])
            m1=np.where(swap,src[:,0,0],src[:,1,0]);t1=np.where(swap,src[:,0,1],src[:,1,1])
            for m_arr,t_arr in ((m0,t0),(m1,t1)):
                rem=np.flatnonzero(chosen<0)
                if not len(rem):break
                sub_m=m_arr[rem]
                for mesh_id in np.unique(sub_m):
                    mid=int(mesh_id)
                    face_styles=np.asarray(item['face_style_ids'][mid])
                    if not np.any(face_styles==owner):continue
                    rows=rem[sub_m==mid]
                    mesh=scene['meshes'][mid]
                    tids=t_arr[rows]
                    tf=mesh.get('triangle_faces')
                    faces=np.asarray(tf)[tids] if tf is not None else tids
                    match=face_styles[faces]==owner
                    if np.any(match):
                        chosen[rows[match]]=mid;triangles[rows[match]]=tids[match]
        else:
            mesh_ids=(parameters[ids,:,3]/2-1).astype(int)
            for mesh_id in np.unique(mesh_ids):
                face_styles=np.asarray(item['face_style_ids'][mesh_id])
                if not np.any(face_styles==owner):continue
                rows=np.flatnonzero(np.any(mesh_ids==mesh_id,axis=1) & (chosen<0))
                if not len(rows):continue
                mesh=scene['meshes'][mesh_id]
                try:
                    tids=closest_triangles(mesh,points[ids[rows]])
                    faces=np.asarray(mesh.get('triangle_faces',np.arange(len(mesh['triangles']))))[tids]
                    match=face_styles[faces]==owner
                    chosen[rows[match]]=mesh_id;triangles[rows[match]]=tids[match]
                except (ValueError,RuntimeError) as e:warn(e)
        for mesh_id in np.unique(chosen):
            rows=np.flatnonzero(chosen==mesh_id);sel=ids[rows];draw_target=target
            try:
                if mesh_id<0:raise ValueError('No matching intersection owner polygon for brush maps')
                mesh=scene['meshes'][mesh_id];ensure_uv(mesh,style)
                uv=pack_uv(geo.intersection_uv(mesh,points[sel],triangles[rows],style),style,len(sel))
            except (ValueError,RuntimeError) as e:warn(e);uv=None;draw_target=unmapped_style(item,target)
            output.append((sel,draw_target,uv))
    return output


def expand_presets(points,parameters,owners,styles,camera,vertices,flags,outline,uv,fixed,active):
    if camera is None or not any(active(styles[int(i)]) for i in np.unique(owners)):
        return points,parameters,owners,vertices,flags,outline,None,uv
    from .stroke_presets import expand,domains,variant_owner
    spans={}
    for owner in np.unique(owners):
        ids=np.flatnonzero(owners==owner)
        if active(styles[int(owner)]):spans.update(zip(ids,domains(points[ids],camera)))
    out=[];params=[];ids=[];bits=[];eligible=[];coords=[];mapped=[]
    for i,(ends,owner) in enumerate(zip(points,owners)):
        style=styles[int(owner)]
        chunks=expand(ends,style,camera,phase=spans[i]) if active(style) else [(ends[None],np.array([[0.,1.]]),False)]
        for pairs,t,thin in chunks:
            n=len(pairs);out.append(pairs);params.append(np.repeat(parameters[i:i+1],n,axis=0))
            ids.extend([variant_owner(style,int(owner),thin)]*n)
            bits.extend([int(flags[i]) if flags is not None else 0]*n);eligible.extend([bool(outline[i]) if outline is not None else False]*n)
            mapped.append(uv[i,0]+t[:,:,None]*(uv[i,1]-uv[i,0]))
            coords.append(t if fixed is None else fixed[i,0]+t*(fixed[i,1]-fixed[i,0]))
    n=len(ids)
    if not n:return np.empty((0,2,3)),np.empty((0,2,4)),np.empty(0,np.int32),None,None,None,None,np.empty((0,2,4))
    return np.concatenate(out),np.concatenate(params),np.asarray(ids,np.int32),np.arange(n*2).reshape(n,2),np.asarray(bits,np.int64),np.asarray(eligible,bool),np.concatenate(coords),np.concatenate(mapped)
