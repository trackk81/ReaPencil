"""Memory-bounded, spatially paged GPU viewport for large Maya scenes.

No geometry decimation or segment cap: pages retain whole-mesh adjacency,
cross-page triangle pairs use the same predicates, and visibility queries visit
every relevant page. Evicted static GPU arrays are backed by private temp files.
The CPU final renderer does not import this module.
"""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import time
import numpy as np
from .gpu_geometry import GPUScene, SOURCE, morton_order, prepare_intersections_arrays
from .gpu_paged_kernels import SOURCE as PAGE_SOURCE
from .opencl_runtime import Runtime, Buffer


def clip_mask(runtime,points_buffer,count,camera):
    clip=camera.get('viewport_clip')
    if not count or clip is None:return np.ones(count,bool)
    matrix=runtime.buffer(np.asarray(clip['matrix'],np.float64))
    flags=runtime.buffer(np.full(count,-1,np.int32))
    try:
        margin=float(clip.get('margin_pixels',8))
        runtime.run('rt_clip_segments',count,points_buffer,matrix,flags,count,
            2*margin/max(1,clip['width']),2*margin/max(1,clip['height']),local_size=64)
        return runtime.read(flags,count,np.int32)!=-5
    finally:matrix.close();flags.close()


def clipped_edges(gpu,count,camera):
    r=gpu.runtime;indices=np.flatnonzero(clip_mask(r,gpu.edge_output,count,camera)).astype(np.int32)
    if len(indices)==count:
        return r.read(gpu.edge_output,(count*2,4)),r.read(gpu.edge_output_owners,count,np.int32),r.read(gpu.edge_output_meta,(count,2),np.int32)
    buffers=[r.buffer(indices),r.buffer(len(indices)*64),r.buffer(len(indices)*4),r.buffer(len(indices)*8)]
    try:
        r.run('page_gather_edges',len(indices),gpu.edge_output,gpu.edge_output_owners,gpu.edge_output_meta,*buffers,len(indices),local_size=64)
        return r.read(buffers[1],(len(indices)*2,4)),r.read(buffers[2],len(indices),np.int32),r.read(buffers[3],(len(indices),2),np.int32)
    finally:
        for b in buffers:b.close()


def visible_bounds(bounds, camera):
    """Conservative whole-box frustum rejection, including wide-line margin."""
    bounds=np.asarray(bounds,np.float64)
    clip=camera.get('viewport_clip')
    if clip is None:return np.ones(len(bounds),bool)
    matrix=np.asarray(clip['matrix'],np.float64).reshape(4,4)
    margin=float(clip.get('margin_pixels',8))
    visible=np.ones(len(bounds),bool)
    center=(bounds[:,0]+bounds[:,1])*.5;radius=(bounds[:,1]-bounds[:,0])*.5
    w=matrix[:,3]
    for axis,dimension in ((0,'width'),(1,'height')):
        m=2*margin/max(1,clip[dimension])
        for sign in (-1,1):
            plane=w+sign*matrix[:,axis]
            maximum=center@plane[:3]+plane[3]+radius@np.abs(plane[:3])
            wmax=np.abs(center@w[:3]+w[3])+radius@np.abs(w[:3])
            error=128*np.finfo(float).eps*(np.abs(center)@np.abs(plane[:3])+abs(plane[3])+radius@np.abs(plane[:3]))+1e-9
            visible &= maximum >= -m*wmax-error
    return visible


def ray_box_candidates(points, eye, bounds):
    """A blocker of a whole stroke must intersect its midpoint sightline."""
    delta=points[:,:,:3].mean(axis=1)-eye
    low=np.zeros(len(delta));high=np.ones(len(delta))
    for axis in range(3):
        d=delta[:,axis];parallel=np.abs(d)<1e-30
        valid=(eye[axis]>=bounds[0,axis])&(eye[axis]<=bounds[1,axis])
        high[parallel & ~valid]=-1
        safe=np.where(parallel,1.,d)
        a=(bounds[0,axis]-eye[axis])/safe;b=(bounds[1,axis]-eye[axis])/safe
        low=np.maximum(low,np.where(parallel,-np.inf,np.minimum(a,b)))
        high=np.minimum(high,np.where(parallel,np.inf,np.maximum(a,b)))
    return low<=high+1e-12


class _Page:
    # Scratch/output buffers are completely overwritten before use. Keep only
    # reusable topology/geometry on disk, not large unused line/candidate arrays.
    scratch={'candidates','edge_output','edge_output_owners','edge_output_meta',
             'cross_output','cross_output_owners','cross_mesh_pairs','cross_sourceplanes','cross_source_tris','counter',
             'outline_counts','hint_pixels','hint_view','features','crease','modes','camera'}
    geometric={'vertices','lo','hi','triangle_normals','metrics','normals','centers','dirty_nodes','dirty_meshes'}
    styled={'face_styles','triangle_styles','selected_styles'}
    core={'vertices','triangles','owners','lo','hi','dirty_nodes'}

    def __init__(self, ids, meshes, directory, intersections_only=False):
        self.ids=np.asarray(ids,np.int32);self.meshes=[meshes[i] for i in ids]
        self.directory=directory;self.intersections_only=bool(intersections_only)
        self.gpu=None;self.frozen=None;self.style_key=None
        self.dirty=False;self.changed=set();self.backing_bytes=0
        self.geometry_version=0;self.backing_versions={}
        self._precomputed=None
        self.retriangulated=set()

    def freeze(self,keep_core=False):
        gpu=self.gpu
        if gpu is None or not gpu.buffers:return
        if getattr(gpu,'visibility_history',None) is not None:
            gpu.visibility_history[1].close();gpu.visibility_history=None
        names={id(value):name for name,value in vars(gpu).items() if isinstance(value,Buffer)}
        self.directory.mkdir(parents=True,exist_ok=True)
        entries={entry[0]:entry for entry in (self.frozen or [])}
        kept=[]
        for index,buffer in enumerate(gpu.buffers):
            name=names.get(id(buffer))
            if name is None:raise RuntimeError('Untracked GPU page buffer')
            path=self.directory/(name+'.bin')
            scratch=name in self.scratch
            version=(self.geometry_version if name in self.geometric else self.style_key if name in self.styled else 0)
            if not scratch and (not path.is_file() or self.backing_versions.get(name)!=version):
                # Memory-map the cache on demand; do not retain a second full
                # scene worth of topology in Python's heap.
                gpu.runtime.read(buffer,buffer.size,np.uint8).tofile(path)
                self.backing_versions[name]=version
            entries[name]=(name,buffer.size,None if scratch else path)
            if keep_core and name in self.core:kept.append(buffer)
            else:buffer.close()
        gpu.buffers[:]=kept;self.frozen=list(entries.values())
        gpu.hint_key=None
        self.backing_bytes=sum(size for _,size,path in self.frozen if path is not None)

    def thaw(self,runtime,mode='full',shared_scratch=None):
        full=mode=='full' or self.dirty
        if self.gpu is None:
            pre=self._precomputed;self._precomputed=None
            self.gpu=GPUScene(self.meshes,max_intersections=(262144 if (shared_scratch is not None or any(m.get("_retain_topology") for m in self.meshes)) else 32768),
                              runtime=runtime,intersections_only=self.intersections_only,shared_scratch=shared_scratch,precomputed=pre)
            self.gpu.clip_edges=True
            self.retriangulated.clear()  # The new page uses current triangle indices.
        elif self.frozen is not None:
            entries=self.frozen
            for name,size,path in entries:
                if not full and name not in self.core:continue
                if getattr(self.gpu,name).handle:continue
                if path is None:buffer=self.gpu.buf(size)
                else:
                    data=np.memmap(path,mode='r',dtype=np.uint8,shape=(size,))
                    try:buffer=self.gpu.buf(data)
                    finally:data._mmap.close()
                setattr(self.gpu,name,buffer)
            if full:self.frozen=None
        if self.dirty:
            if self.retriangulated:
                self.gpu.update_triangle_slots(self.retriangulated)
                self.backing_versions.pop('triangles',None)
                self.retriangulated.clear()
            changed_list=sorted(self.changed) or None
            verts=None if (changed_list is not None and len(changed_list)<len(self.meshes)) else np.concatenate([m['vertices'] for m in self.meshes])
            self.gpu.update(verts,changed_meshes=changed_list)
            self.changed.clear()
            self.geometry_version+=1
            self.dirty=False
        if mode=='core' and self.frozen is None:self.freeze(keep_core=True)
        return self.gpu


class PagedGPUScene:
    paged=True

    def __init__(self,meshes,page_triangle_target=400000,retain_planes=False):
        self.retain_planes=bool(retain_planes)
        extra=''
        if self.retain_planes:
            from .gpu_retained_kernels import SOURCE as extra
        self.meshes=meshes;self.runtime=r=Runtime();r.build(SOURCE+PAGE_SOURCE+extra)
        self.memory_budget=min(4*1024**3,int(r.global_memory_bytes*(.40 if self.retain_planes else .25)))
        self.resident_limit=int(self.memory_budget*(.85 if self.retain_planes else .80))
        self.offsets=np.cumsum([0]+[len(m['vertices']) for m in meshes])
        self.triangle_count=sum(len(m['triangles']) for m in meshes)
        self._temp=tempfile.TemporaryDirectory(prefix='ReaPencilGPUPage_')
        self._hint_buffers=(r.buffer(2048*2048*8),r.buffer(13*8)) if 'cl_khr_int64_extended_atomics' in r.extensions else ()
        if self.retain_planes:
            cap=262144;cand_cap=8000000;st_cap=max(64,len(meshes))
            self._shared_scratch=dict(
                capacity=cap,candidate_capacity=cand_cap,style_capacity=st_cap,
                cross_output=r.buffer(cap*64),cross_output_owners=r.buffer(cap*4),
                cross_mesh_pairs=r.buffer(cap*8),cross_sourceplanes=r.buffer(cap*32),
                cross_source_tris=r.buffer(cap*8),
                counter=r.buffer(np.zeros(1,np.int32)),candidates=r.buffer(cand_cap*8),
                modes=r.buffer(st_cap*8),
            )
        else:
            self._shared_scratch=None
        self._resident=OrderedDict();self.pages=[];self.cross_cache=None
        self.bounds=np.asarray([[np.min(m['vertices'],axis=0),np.max(m['vertices'],axis=0)] for m in meshes],np.float64)
        # Group nearby complete meshes. Splitting polygons would introduce false
        # open edges at page seams; complete adjacency is intentionally retained.
        target=max(1,min(int(page_triangle_target),self.memory_budget//(1800 if self.retain_planes else 3000)))
        order=morton_order(self.bounds.mean(axis=1))
        group=[];count=0
        for index in order:
            n=len(meshes[index]['triangles'])
            if group and count+n>target:
                self.pages.append(_Page(group,meshes,Path(self._temp.name)/str(len(self.pages)),intersections_only=self.retain_planes))
                group=[];count=0
            group.append(int(index));count+=n
        if group:self.pages.append(_Page(group,meshes,Path(self._temp.name)/str(len(self.pages)),intersections_only=self.retain_planes))
        self._update_bounds()
        self._face_styles=None;self._selected=None;self._style_count=0;self._style_version=0
        self._cross_by_page={};self._cross_between={}
        self._pass_caches=OrderedDict();self._pass_cache=None
        self._tombstones=set()
        self.camera={};self.active=np.arange(len(self.pages));self.last_edge_meta=None
        self.merge_diagnostics={};self.page_loads=0;self.peak_resident_bytes=0

    def _update_bounds(self):
        self.page_bounds=np.asarray([[self.bounds[p.ids,0].min(axis=0),self.bounds[p.ids,1].max(axis=0)] for p in self.pages])
        self.page_bounds[:,0]-=1e-7;self.page_bounds[:,1]+=1e-7

    def set_camera(self,camera):
        self.camera=camera
        active=np.flatnonzero(visible_bounds(self.page_bounds,camera))
        if not np.array_equal(active,self.active):self.cross_cache=None
        self.active=active

    def _bytes(self):
        shared=sum(b.size for b in self._shared_scratch.values() if isinstance(b,Buffer)) if self._shared_scratch else 0
        return sum(sum(b.size for b in p.gpu.buffers) for p in self.pages if p.gpu is not None)+sum(b.size for b in self._hint_buffers)+shared

    def _load(self,index,protect=(),mode='full'):
        page=self.pages[index]
        needs_load=(index not in self._resident or (mode=='full' and page.frozen is not None) or page.dirty)
        if needs_load:
            # Leave room for the incoming page and its scratch growth. Two
            # pages are pinned only during cross-page intersection queries.
            full=mode=='full' or page.dirty or page.gpu is None
            triangles=sum(len(m['triangles']) for m in page.meshes)
            if page.intersections_only and self._shared_scratch is not None:
                reserve=max(32*1024**2,triangles*170) if full else max(16*1024**2,triangles*130)
            else:
                reserve=max(192*1024**2,triangles*850) if full else max(16*1024**2,triangles*180)
            while self._resident and self._bytes()+reserve>self.resident_limit:
                eligible=[i for i in self._resident if i not in protect and i!=index]
                # Prefer discarding outline/intersection scratch while retaining
                # the compact BVH. Global occlusion then reuses resident cores.
                victim=next((i for i in eligible if self.pages[i].frozen is None),None)
                if victim is not None:
                    self.pages[victim].freeze(keep_core=True);continue
                victim=next(iter(eligible),None)
                if victim is None:break
                self.pages[victim].freeze();del self._resident[victim]
            page.thaw(self.runtime,mode=mode,shared_scratch=self._shared_scratch);self._resident[index]=None;self.page_loads+=1
        else:
            page.thaw(self.runtime,mode=mode,shared_scratch=self._shared_scratch);self._resident.move_to_end(index)
        self.peak_resident_bytes=max(self.peak_resident_bytes,self._bytes())
        if self._bytes()>self.memory_budget:
            raise RuntimeError('A GPU page exceeds the available device budget; reduce a single oversized mesh or its subdivision.')
        gpu=page.gpu
        if self._shared_scratch is not None:
            gpu.modes=self._shared_scratch['modes']
            gpu._style_capacity=self._shared_scratch['style_capacity']
        if self._hint_buffers:
            gpu.hint_pixels,gpu.hint_view=self._hint_buffers
            gpu.hint_key=None
        if mode=='full' and self._face_styles is not None and page.style_key!=self._style_version:
            gpu.configure_face_styles([self._face_styles[i] for i in page.ids],self._style_count,
                None if self._selected is None else [self._selected[i] for i in page.ids])
            page.style_key=self._style_version
        return gpu

    def configure_face_styles(self,face_style_ids,style_count,selected_edges=None):
        self._face_styles=face_style_ids;self._style_count=style_count;self._selected=selected_edges
        self._style_version+=1;self.cross_cache=None
        key=(id(face_style_ids),id(selected_edges),style_count)
        if key not in self._pass_caches:
            targeted=np.asarray([(i not in self._tombstones) and (np.any(v>=0) or (selected_edges is not None and any(len(p) for p in selected_edges[i].values())))
                                 for i,v in enumerate(face_style_ids)],bool)
            self._pass_caches[key]=dict(faces=face_style_ids,selected=selected_edges,within={},between={},dirty={},dirty_between={},key=None,
                edge_pages=np.asarray([np.any(targeted[p.ids]) for p in self.pages]))
        self._pass_caches.move_to_end(key)
        while len(self._pass_caches)>8:self._pass_caches.popitem(last=False)
        self._pass_cache=self._pass_caches[key]
        self._cross_by_page=self._pass_cache['within'];self._cross_between=self._pass_cache['between']
        self._cross_key=self._pass_cache['key']

    def apply_incremental_meshes(self, removed_indices, added_indices):
        """Incrementally tombstone deleted meshes and append a small new page for added meshes."""
        if not self.retain_planes:
            return False
        if removed_indices:
            self._tombstones.update(int(i) for i in removed_indices)
            self._style_version += 1
            rem_list = [int(i) for i in removed_indices]
            for cache in self._pass_caches.values():
                for k, prev in list(cache['within'].items()):
                    if prev is not None and len(prev) >= 4 and len(prev[1]):
                        keep = ~np.isin(prev[3][:, :, 3], rem_list).any(axis=1)
                        if not np.all(keep):
                            entry = (
                                prev[0].reshape(-1, 2, 4)[keep].reshape(-1, 4),
                                prev[1][keep],
                                prev[2],
                                prev[3][keep],
                            )
                            if len(prev) >= 5:
                                entry = (*entry, prev[4][keep])
                            cache['within'][k] = entry
                for pair, prev in list(cache['between'].items()):
                    if prev is not None and len(prev) >= 4 and len(prev[1]):
                        keep = ~np.isin(prev[3][:, :, 3], rem_list).any(axis=1)
                        if not np.all(keep):
                            entry = (
                                prev[0].reshape(-1, 2, 4)[keep].reshape(-1, 4),
                                prev[1][keep],
                                prev[2],
                                prev[3][keep],
                            )
                            if len(prev) >= 5:
                                entry = (*entry, prev[4][keep])
                            cache['between'][pair] = entry
                cache.pop('mode_masks', None)
        if added_indices:
            new_bounds = np.asarray(
                [[np.min(self.meshes[i]['vertices'], axis=0), np.max(self.meshes[i]['vertices'], axis=0)]
                 for i in added_indices],
                np.float64,
            )
            self.bounds = np.concatenate([self.bounds, new_bounds], axis=0)
            self.offsets = np.cumsum([0] + [len(m['vertices']) for m in self.meshes])
            new_page = _Page(
                [int(i) for i in added_indices],
                self.meshes,
                Path(self._temp.name) / str(len(self.pages)),
                intersections_only=self.retain_planes,
            )
            self.pages.append(new_page)
            self._update_bounds()
            self.active = np.arange(len(self.pages))
            for cache in self._pass_caches.values():
                cache.pop('mode_masks', None)
                if 'edge_pages' in cache:
                    cache['edge_pages'] = np.r_[cache['edge_pages'], True]
        self.triangle_count = sum(len(m['triangles']) for m in self.meshes if not m.get('_tombstone'))
        self.cross_cache = None
        return True

    def update(self,vertices,changed_meshes=None,retriangulated_meshes=()):
        changed=set(range(len(self.meshes)) if changed_meshes is None else changed_meshes)
        for index in changed:
            start,end=self.offsets[index:index+2];points=vertices[start:end]
            self.meshes[index]['vertices']=points
            self.bounds[index]=[points.min(axis=0),points.max(axis=0)]
        dirty=set()
        for i,page in enumerate(self.pages):
            if changed.intersection(page.ids):
                page.dirty=True;dirty.add(i);page.changed.update(j for j,k in enumerate(page.ids) if k in changed)
                if retriangulated_meshes:
                    local={j for j,k in enumerate(page.ids) if k in retriangulated_meshes}
                    if local:
                        page._precomputed=None
                        page.retriangulated.update(local)
        for cache in self._pass_caches.values():
            for k in list(cache['within']):
                if k in dirty:
                    if self.retain_planes:cache['dirty'].setdefault(k,set()).update(changed.intersection(self.pages[k].ids))
                    else:del cache['within'][k]
            for k in list(cache['between']):
                if dirty.intersection(k):
                    if self.retain_planes:
                        touched=changed.intersection(self.pages[k[0]].ids)|changed.intersection(self.pages[k[1]].ids)
                        cache.setdefault('dirty_between',{}).setdefault(k,set()).update(touched)
                    else:del cache['between'][k]
        self._update_bounds();self.cross_cache=None

    def _between_query(self,ai,bi,styles,tolerance,work_indices=None,exclude_b_gids=None):
        a=self._load(ai);b=self._load(bi,protect=(ai,));r=self.runtime
        modes=np.asarray([[s.get('intersections',False),s.get('self_intersections',False)] for s in styles],np.int32)
        r.write(a.modes,modes)
        results=[];owners=[];planes=[];sources=[];candidates=0
        if self.retain_planes and not hasattr(a,'cross_sourceplanes'):a.cross_sourceplanes=a.buf(a.capacity*32)
        if self.retain_planes and not hasattr(a,'cross_source_tris'):a.cross_source_tris=a.buf(a.capacity*8)
        wb=r.buffer(work_indices) if work_indices is not None else None
        try:
            pending=[(0,len(work_indices) if work_indices is not None else a.triangle_count)]
            while pending:
                first,count=pending.pop()
                if count<=0:continue
                r.write(a.counter,np.zeros(1,np.int32))
                if wb is not None:
                    r.run('page_candidates_indexed',count,a.lo,a.hi,b.lo,b.hi,a.triangle_styles,b.triangle_styles,a.modes,
                          a.candidates,a.counter,a.base,b.base,b.triangle_count,wb,first,count,a.candidate_capacity,float(tolerance),local_size=64)
                else:
                    r.run('page_candidates',count,a.lo,a.hi,b.lo,b.hi,a.triangle_styles,b.triangle_styles,a.modes,
                          a.candidates,a.counter,a.base,b.base,b.triangle_count,first,count,a.candidate_capacity,float(tolerance),local_size=64)
                n=int(r.read(a.counter,1,np.int32)[0])
                if n>a.candidate_capacity:
                    if count==1:raise RuntimeError('One triangle exceeds bounded GPU candidate storage')
                    half=count//2;pending.extend(((first,half),(first+half,count-half)));continue
                candidates+=n
                # At most one segment per candidate. Output in fixed-size slices,
                # so dense foliage cannot grow a giant output allocation.
                for start in range(0,n,a.capacity):
                    size=min(a.capacity,n-start)
                    pairs=a.candidates if self.retain_planes else r.buffer(r.read(a.candidates,(size,2),np.int32,offset=start*8))
                    try:
                        r.write(a.counter,np.zeros(1,np.int32))
                        r.run('retained_page_intersections' if self.retain_planes else 'page_intersections',size,a.vertices,a.triangles,a.owners,a.triangle_faces,a.lo,a.hi,
                              a.triangle_normals,a.metrics,a.modes,a.cross_output,a.cross_output_owners,a.cross_mesh_pairs,
                              a.counter,size,a.base,float(tolerance),a.capacity,pairs,a.triangle_styles,0,
                              b.vertices,b.triangles,b.owners,b.triangle_normals,b.metrics,b.triangle_styles,
                              *([a.cross_sourceplanes,a.cross_source_tris,start] if self.retain_planes else []),local_size=64)
                        found=int(r.read(a.counter,1,np.int32)[0])
                        if found:
                            pts=r.read(a.cross_output,(found*2,4))
                            own=r.read(a.cross_output_owners,found,np.int32)
                            if self.retain_planes:
                                payload=r.read(a.cross_sourceplanes,(found,2,4),np.float32)
                                payload[:,0,3]=self.pages[ai].ids[payload[:,0,3].astype(np.int32)]
                                payload[:,1,3]=self.pages[bi].ids[payload[:,1,3].astype(np.int32)]
                                raw_t=r.read(a.cross_source_tris,(found,2),np.int32)
                                src=np.empty((found,2,2),np.int32)
                                src[:,0,0]=self.pages[ai].ids[a._triangle_owners_cpu[raw_t[:,0]]]
                                src[:,0,1]=a._triangle_local_ids[raw_t[:,0]]
                                src[:,1,0]=self.pages[bi].ids[b._triangle_owners_cpu[raw_t[:,1]]]
                                src[:,1,1]=b._triangle_local_ids[raw_t[:,1]]
                                if exclude_b_gids:
                                    keep=~np.isin(payload[:,1,3],exclude_b_gids)
                                    if not np.all(keep):
                                        if not np.any(keep):continue
                                        pts=pts.reshape(-1,2,4)[keep].reshape(-1,4)
                                        own=own[keep];payload=payload[keep];src=src[keep]
                                planes.append(payload);sources.append(src)
                            results.append(pts);owners.append(own)
                    finally:
                        if not self.retain_planes:pairs.close()
        finally:
            if wb is not None:wb.close()
        return results,owners,planes,candidates,sources

    def _between(self,ai,bi,styles,tolerance,previous=None,changed=()):
        if self.retain_planes and previous is not None and changed:
            local_a=[idx for idx,gid in enumerate(self.pages[ai].ids) if gid in changed]
            local_b=[idx for idx,gid in enumerate(self.pages[bi].ids) if gid in changed]
            if not local_a and not local_b:
                return previous
            # Filter to only changed meshes whose AABB actually overlaps the other page.
            blo,bhi=self.page_bounds[bi]
            hit_a=[idx for idx in local_a
                   if np.all(self.bounds[self.pages[ai].ids[idx],0]<=bhi+tolerance)
                   and np.all(self.bounds[self.pages[ai].ids[idx],1]>=blo-tolerance)]
            alo,ahi=self.page_bounds[ai]
            hit_b=[idx for idx in local_b
                   if np.all(self.bounds[self.pages[bi].ids[idx],0]<=ahi+tolerance)
                   and np.all(self.bounds[self.pages[bi].ids[idx],1]>=alo-tolerance)]
            keep=~np.isin(previous[3][:,:,3],list(changed)).any(axis=1)
            results=[previous[0].reshape(-1,2,4)[keep].reshape(-1,4)] if np.any(keep) else []
            owners=[previous[1][keep]] if np.any(keep) else []
            planes=[previous[3][keep]] if np.any(keep) else []
            sources=[previous[4][keep]] if (np.any(keep) and len(previous)>=5) else []
            candidates=0
            if not hit_a and not hit_b:
                return (np.concatenate(results) if results else np.empty((0,4)),
                        np.concatenate(owners) if owners else np.empty(0,np.int32),
                        0,
                        np.concatenate(planes) if planes else np.empty((0,2,4),np.float32),
                        np.concatenate(sources) if sources else np.empty((0,2,2),np.int32))
            a_tris=sum(len(self.pages[ai].meshes[idx]['triangles']) for idx in hit_a)
            b_tris=sum(len(self.pages[bi].meshes[idx]['triangles']) for idx in hit_b)
            total_a=sum(len(m['triangles']) for m in self.pages[ai].meshes)
            if a_tris+b_tris<total_a*0.85:
                if hit_a:
                    a=self._load(ai)
                    work_a=np.concatenate([a._mesh_triangle_indices[idx] for idx in hit_a]).astype(np.int32)
                    ra,oa,pa,ca,sa=self._between_query(ai,bi,styles,tolerance,work_indices=work_a)
                    results.extend(ra);owners.extend(oa);planes.extend(pa);sources.extend(sa);candidates+=ca
                if hit_b:
                    b=self._load(bi)
                    work_b=np.concatenate([b._mesh_triangle_indices[idx] for idx in hit_b]).astype(np.int32)
                    excl=[int(self.pages[ai].ids[idx]) for idx in hit_a] if hit_a else None
                    rb,ob,pb,cb,sb=self._between_query(bi,ai,styles,tolerance,work_indices=work_b,exclude_b_gids=excl)
                    results.extend(rb);owners.extend(ob);planes.extend(pb);sources.extend(sb);candidates+=cb
                return (np.concatenate(results) if results else np.empty((0,4)),
                        np.concatenate(owners) if owners else np.empty(0,np.int32),
                        candidates,
                        np.concatenate(planes) if planes else np.empty((0,2,4),np.float32),
                        np.concatenate(sources) if sources else np.empty((0,2,2),np.int32))
        results,owners,planes,candidates,sources=self._between_query(ai,bi,styles,tolerance)
        # The shared output scratch was used for cross-page strokes. Local
        # intersections are retained as CPU cache only; no resident direct read.
        result=(np.concatenate(results) if results else np.empty((0,4)),
                np.concatenate(owners) if owners else np.empty(0,np.int32),candidates)
        if self.retain_planes:
            return (*result,
                    np.concatenate(planes) if planes else np.empty((0,2,4),np.float32),
                    np.concatenate(sources) if sources else np.empty((0,2,2),np.int32))
        return result

    def _within(self,index,styles,tolerance,previous=None,changed=()):
        a=self._load(index);r=self.runtime
        modes=np.asarray([[s.get('intersections',False),s.get('self_intersections',False)] for s in styles],np.int32)
        r.write(a.modes,modes);results=[];owners=[];planes=[];sources=[];candidates=0
        if self.retain_planes and not hasattr(a,'cross_sourceplanes'):a.cross_sourceplanes=a.buf(a.capacity*32)
        if self.retain_planes and not hasattr(a,'cross_source_tris'):a.cross_source_tris=a.buf(a.capacity*8)
        pending=[(0,a.triangle_count)]
        indexed=None
        if self.retain_planes and previous is not None and changed:
            local=[j for j,k in enumerate(self.pages[index].ids) if k in changed]
            work=np.concatenate([a._mesh_triangle_indices[j] for j in local]).astype(np.int32)
            if len(work)<a.triangle_count*.85:
                wb=r.buffer(work);flags=np.zeros(len(a.meshes),np.int32);flags[local]=1;cb=r.buffer(flags)
                try:
                    r.write(a.counter,np.zeros(1,np.int32))
                    r.run('candidates_indexed',len(work),a.triangles,a.owners,a.triangle_faces,a.lo,a.hi,a.modes,a.candidates,a.counter,a.triangle_count,a.base,float(tolerance),a.candidate_capacity,a.triangle_styles,wb,cb,len(work),local_size=64)
                    count=int(r.read(a.counter,1,np.int32)[0])
                finally:wb.close();cb.close()
                if count<=a.candidate_capacity:
                    indexed=count;pending=[(0,0)]
                    keep=~np.isin(previous[3][:,:,3],list(changed)).any(axis=1)
                    results.append(previous[0].reshape(-1,2,4)[keep].reshape(-1,4));owners.append(previous[1][keep]);planes.append(previous[3][keep])
                    if len(previous)>=5:sources.append(previous[4][keep])
        while pending:
            first,count=pending.pop()
            if indexed is None:
                r.write(a.counter,np.zeros(1,np.int32))
                r.run('page_local_candidates',count,a.triangles,a.owners,a.triangle_faces,a.lo,a.hi,a.modes,
                  a.candidates,a.counter,a.triangle_count,a.base,float(tolerance),a.candidate_capacity,a.triangle_styles,
                  first,count,local_size=64)
                n=int(r.read(a.counter,1,np.int32)[0])
            else:n=indexed
            if n>a.candidate_capacity:
                if count==1:raise RuntimeError('One triangle exceeds bounded GPU candidate storage')
                half=count//2;pending.extend(((first,half),(first+half,count-half)));continue
            candidates+=n
            p_ids=self.pages[index].ids
            for start in range(0,n,a.capacity):
                size=min(a.capacity,n-start)
                pairs=a.candidates if self.retain_planes else r.buffer(r.read(a.candidates,(size,2),np.int32,offset=start*8))
                try:
                    r.write(a.counter,np.zeros(1,np.int32))
                    r.run('retained_intersections' if self.retain_planes else 'intersections',size,a.vertices,a.triangles,a.owners,a.triangle_faces,a.lo,a.hi,
                          a.triangle_normals,a.metrics,a.modes,a.cross_output,a.cross_output_owners,a.cross_mesh_pairs,
                          a.counter,size,a.base,float(tolerance),a.capacity,pairs,a.triangle_styles,0,
                          *([a.cross_sourceplanes,a.cross_source_tris,start] if self.retain_planes else []),local_size=64)
                    found=int(r.read(a.counter,1,np.int32)[0])
                    if found:
                        results.append(r.read(a.cross_output,(found*2,4)));owners.append(r.read(a.cross_output_owners,found,np.int32))
                        if self.retain_planes:
                            payload=r.read(a.cross_sourceplanes,(found,2,4),np.float32)
                            payload[:,:,3]=p_ids[payload[:,:,3].astype(np.int32)]
                            planes.append(payload)
                            raw_t=r.read(a.cross_source_tris,(found,2),np.int32)
                            src=np.empty((found,2,2),np.int32)
                            src[:,0,0]=p_ids[a._triangle_owners_cpu[raw_t[:,0]]]
                            src[:,0,1]=a._triangle_local_ids[raw_t[:,0]]
                            src[:,1,0]=p_ids[a._triangle_owners_cpu[raw_t[:,1]]]
                            src[:,1,1]=a._triangle_local_ids[raw_t[:,1]]
                            sources.append(src)
                finally:
                    if not self.retain_planes:pairs.close()
        result=(np.concatenate(results) if results else np.empty((0,4)),
                np.concatenate(owners) if owners else np.empty(0,np.int32),candidates)
        if self.retain_planes:
            return (*result,
                    np.concatenate(planes) if planes else np.empty((0,2,4),np.float32),
                    np.concatenate(sources) if sources else np.empty((0,2,2),np.int32))
        return result

    def intersections(self,styles,tolerance=1e-7):
        key=(tuple((bool(s.get('intersections')),bool(s.get('self_intersections'))) for s in styles),float(tolerance))
        if key!=getattr(self,'_cross_key',None):
            self._cross_by_page.clear();self._cross_between.clear();self.cross_cache=None;self._cross_key=key
            if self._pass_cache is not None:
                self._pass_cache['key']=key
                self._pass_cache.get('dirty',{}).clear()
                self._pass_cache.get('dirty_between',{}).clear()
        if self.cross_cache is not None:return self.cross_cache
        start=time.perf_counter();points=[];owners=[];planes=[];sources=[];candidate_count=0;between_count=0
        if any(a or b for a,b in key[0]):
            def mask(column):
                modes=np.r_[np.asarray([m[column] for m in key[0]],bool),False]
                targeted=np.asarray([(i not in self._tombstones) and np.any(modes[values]) for i,values in enumerate(self._face_styles)],bool)
                return np.asarray([np.any(targeted[p.ids]) for p in self.pages])
            masks=self._pass_cache.get('mode_masks') if self._pass_cache else None
            if masks is None or masks[0]!=key[0]:
                masks=(key[0],mask(0),mask(1))
                if self._pass_cache is not None:self._pass_cache['mode_masks']=masks
            _,cross_pages,self_pages=masks
            if self.retain_planes:
                unbuilt=[int(i) for i in self.active if (cross_pages[i] or self_pages[i]) and self.pages[i].gpu is None and self.pages[i]._precomputed is None]
                if len(unbuilt)>=2:
                    workers=min(8,os.cpu_count() or 4,len(unbuilt))
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        pre_list=list(pool.map(lambda idx: prepare_intersections_arrays(self.pages[idx].meshes),unbuilt))
                    for idx,pre in zip(unbuilt,pre_list):
                        self.pages[idx]._precomputed=pre
            for i in self.active:
                if not cross_pages[i] and not self_pages[i]:continue
                dirty=self._pass_cache.get('dirty',{}).pop(i,set()) if self._pass_cache else set()
                if i not in self._cross_by_page or dirty:
                    self._cross_by_page[i]=self._within(i,styles,tolerance,self._cross_by_page.get(i),dirty)
                item=self._cross_by_page[i];p,o,n=item[:3];points.append(p);owners.append(o);candidate_count+=n
                if self.retain_planes:
                    planes.append(item[3])
                    if len(item)>=5:sources.append(item[4])
            if any(a for a,b in key[0]):
                page_alive=np.asarray([any(mid not in self._tombstones for mid in p.ids) for p in self.pages],bool)
                for offset,i in enumerate(self.active):
                    if not page_alive[i]:continue
                    lo,hi=self.page_bounds[i]
                    others=self.active[offset+1:]
                    overlap=page_alive[others]&np.all(self.page_bounds[others,0]<=hi+tolerance,axis=1)&np.all(self.page_bounds[others,1]>=lo-tolerance,axis=1)
                    for j in others[overlap]:
                        if not cross_pages[i] and not cross_pages[j]:continue
                        pair=(int(i),int(j))
                        dirty_b=self._pass_cache.get('dirty_between',{}).pop(pair,set()) if self._pass_cache else set()
                        if pair not in self._cross_between or dirty_b:
                            self._cross_between[pair]=self._between(i,j,styles,tolerance,self._cross_between.get(pair),dirty_b)
                        item=self._cross_between[pair];p,o,n=item[:3];points.append(p);owners.append(o);candidate_count+=n;between_count+=len(o)
                        if self.retain_planes:
                            planes.append(item[3])
                            if len(item)>=5:sources.append(item[4])
        p=np.concatenate(points) if points else np.empty((0,4))
        o=np.concatenate(owners) if owners else np.empty(0,np.int32)
        if self.retain_planes:
            self.cross_planes=np.concatenate(planes) if planes else np.empty((0,2,4),np.float32)
            self.cross_sources=np.concatenate(sources) if sources else np.empty((0,2,2),np.int32)
            if self._tombstones and len(o):
                tomb=list(self._tombstones)
                keep=~np.isin(self.cross_planes[:,:,3],tomb).any(axis=1)
                if not np.all(keep):
                    p=p.reshape(-1,2,4)[keep].reshape(-1,4)
                    o=o[keep]
                    self.cross_planes=self.cross_planes[keep]
                    if len(self.cross_sources)==len(keep):
                        self.cross_sources=self.cross_sources[keep]
        self.cross_cache=(p,o,dict(backend='opencl_gpu_paged',device=self.runtime.name,segments=len(o),triangles=self.triangle_count,
            candidate_pairs=candidate_count,cross_page_segments=between_count,pages=len(self.pages),active_pages=len(self.active),
            gpu_intersection_readback_ms=(time.perf_counter()-start)*1000))
        return self.cross_cache

    def edges(self,styles,camera,merge_groups=None,width=640,height=480):
        points=[];owners=[];metadata=[]
        for index in self.active:
            if self._pass_cache is not None and not self._pass_cache['edge_pages'][index]:continue
            page=self.pages[index];gpu=self._load(index)
            p,o=gpu.edges(styles,camera)
            points.append(p);owners.append(o)
            if merge_groups and len(o):
                meta=gpu.last_edge_meta.copy()
                meta[:,0]=page.ids[meta[:,0]];metadata.append(meta)
        p=np.concatenate(points) if points else np.empty((0,4))
        o=np.concatenate(owners) if owners else np.empty(0,np.int32)
        self.merge_diagnostics=dict(samples=0,suppressed_samples=0)
        if merge_groups and len(o):
            self.last_edge_meta=np.concatenate(metadata)
            from .gpu_merge import filter_outlines
            p,o,self.merge_diagnostics=filter_outlines(self,p,o,styles,camera,merge_groups,width,height)
        return p,o

    def filter_segments(self,points,owners,styles,camera,return_mask=False):
        from .gpu_visibility import certify
        started=time.perf_counter();pairs=np.asarray(points).reshape(-1,2,4)
        keep=np.ones(len(pairs),bool)
        allowed=np.asarray([not s.get('hidden_lines',False) for s in styles],bool)[owners]
        checked=0
        if camera.get('viewport_clip') is not None:
            # Cull once before all page queries, including hidden-line strokes.
            # This is geometric frustum clipping, never an occlusion shortcut.
            for begin in range(0,len(pairs),131072):
                chunk=pairs[begin:begin+131072];buffer=self.runtime.buffer(chunk)
                try:keep[begin:begin+len(chunk)]=clip_mask(self.runtime,buffer,len(chunk),camera)
                finally:buffer.close()
        frustum_culled=int((~keep).sum())
        blocker_pages=np.full(len(pairs),-1,np.int32);blocker_triangles=np.full(len(pairs),-1,np.int32)
        if camera.get('projection','perspective')=='perspective':
            eye=np.asarray(camera['position'])
            forward=np.asarray(camera['target'])-eye;forward=forward/np.linalg.norm(forward)
            camera_key=(eye.tobytes(),forward.tobytes(),float(camera.get('near',.1)))
            def query(i,ids,hints=None):
                nonlocal checked
                gpu=self._load(i,mode='core')
                for begin in range(0,len(ids),65536):
                    chunk=ids[begin:begin+65536]
                    if getattr(gpu,'visibility_history',None) is not None:
                        gpu.visibility_history[1].close();gpu.visibility_history=None
                    if hints is not None:
                        # A previous blocker is only a traversal hint. The GPU
                        # checks its current triangle against both new endpoints
                        # and the current camera before suppressing any stroke.
                        gpu.visibility_history=(len(chunk),self.runtime.buffer(hints[begin:begin+len(chunk)]))
                        gpu.visibility_history_camera=camera_key
                    else:gpu.visibility_history_camera=None
                    blockers=certify(gpu,pairs[chunk],camera)
                    hidden=blockers>=0;rejected=hidden|(blockers==-5)
                    keep[chunk[rejected]]=False
                    blocker_pages[chunk[hidden]]=i;blocker_triangles[chunk[hidden]]=blockers[hidden]
                    checked+=len(chunk)
            prior=None if self._pass_cache is None else self._pass_cache.get('visibility')
            if prior is not None and len(prior[0])==len(pairs):
                for i,group in prior[2].items():
                    if i not in self.active:continue
                    ids=group[keep[group]&allowed[group]]
                    if len(ids):query(i,ids,prior[1][ids])
            # Large enclosing geometry (e.g. a background dome) can certify
            # many strokes at once. Ordering affects work only, never validity.
            volume=np.prod(self.page_bounds[:,1]-self.page_bounds[:,0],axis=1)
            order=self.active[np.argsort(-volume[self.active],kind='stable')]
            for i in order:
                ids=np.flatnonzero(keep & allowed)
                if not len(ids):break
                candidate=ray_box_candidates(pairs[ids],eye,self.page_bounds[i]);ids=ids[candidate]
                if not len(ids):continue
                query(i,ids)
        if self._pass_cache is not None:
            groups={int(i):np.flatnonzero(blocker_pages==i) for i in np.unique(blocker_pages) if i>=0}
            self._pass_cache['visibility']=(blocker_pages,blocker_triangles,groups)
        result=(pairs[keep].reshape(-1,4),owners[keep],dict(backend='opencl_gpu_paged_shadow_certificate',
            input_segments=len(pairs),checked_segments=checked,rejected_segments=int((~keep).sum()),
            frustum_culled=frustum_culled,hidden_style_bypass=int((~allowed).sum()),seconds=time.perf_counter()-started))
        return (*result,keep) if return_mask else result

    def nearest_mesh(self,origins,directions,near,far):
        result=np.full(len(origins),-1,np.int32);distance=np.full(len(origins),far,np.float64);r=self.runtime
        for i in self.active:
            page=self.pages[i];gpu=self._load(i,mode='core')
            for start in range(0,len(origins),65536):
                end=min(len(origins),start+65536);n=end-start
                buffers=[r.buffer(origins[start:end]),r.buffer(directions[start:end]),r.buffer(n*4),r.buffer(n*8)]
                try:
                    r.run('page_nearest_mesh',n,gpu.vertices,gpu.triangles,gpu.owners,gpu.lo,gpu.hi,*buffers[:3],
                          gpu.base,n,float(near),float(far),buffers[3],local_size=64)
                    hit=r.read(buffers[2],n,np.int32);depth=r.read(buffers[3],n)
                    use=(hit>=0)&(depth<distance[start:end])
                    result[start:end][use]=page.ids[hit[use]];distance[start:end][use]=depth[use]
                finally:
                    for buffer in buffers:buffer.close()
        return result

    def diagnostics(self):
        return dict(pages=len(self.pages),active_pages=len(self.active),loaded_pages=sum(p.gpu is not None for p in self.pages),
            resident_pages=len(self._resident),resident_gpu_bytes=self._bytes(),peak_resident_gpu_bytes=self.peak_resident_bytes,
            resident_full_pages=sum(self.pages[i].frozen is None for i in self._resident),
            memory_budget_bytes=self.memory_budget,page_loads=self.page_loads,
            backing_bytes=sum(p.backing_bytes for p in self.pages))

    def release_device_memory(self):
        """Freeze all resident OpenCL pages to disk, reclaiming GPU VRAM while idle."""
        for index in list(self._resident):
            self.pages[index].freeze(keep_core=False)
        self._resident.clear()

    def close(self):
        for page in getattr(self,'pages',[]):
            if page.gpu is not None:page.gpu.close()
        for buffer in getattr(self,'_hint_buffers',()):buffer.close()
        if getattr(self,'_shared_scratch',None) is not None:
            for val in self._shared_scratch.values():
                if isinstance(val,Buffer):val.close()
            self._shared_scratch=None
        if hasattr(self,'runtime'):self.runtime.close()
        if hasattr(self,'_temp') and self._temp is not None:
            if Path is not None and tempfile is not None:
                directory=Path(self._temp.name).resolve()
                if directory.parent!=Path(tempfile.gettempdir()).resolve() or not directory.name.startswith('ReaPencilGPUPage_'):
                    raise RuntimeError('Refusing to remove an unexpected GPU cache directory')
                self._temp.cleanup()
            self._temp=None

    def __del__(self):self.close()
