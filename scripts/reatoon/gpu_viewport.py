"""Maya adapter for GPU geometry. Does not change the CPU render adapter."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import os
import time
import numpy as np
from maya import cmds, OpenMaya as om1
from maya.api import OpenMaya as om
from . import maya_scene
from .gpu_geometry import GPUScene


_DRIVEN_XFORM_PLUGS = (
    'translate', 'translateX', 'translateY', 'translateZ',
    'rotate', 'rotateX', 'rotateY', 'rotateZ',
    'scale', 'scaleX', 'scaleY', 'scaleZ',
    'offsetParentMatrix',
)
_DRIVEN_VIS_PLUGS = ('visibility', 'lodVisibility', 'overrideVisibility')


def _is_uniform_scale(m3):
    """True if 3x3 linear matrix is orthogonal with uniform scale (preserves dihedral angles)."""
    r0 = m3[0]; r1 = m3[1]; r2 = m3[2]
    l0 = float(r0[0]*r0[0] + r0[1]*r0[1] + r0[2]*r0[2])
    if l0 < 1e-12:
        return False
    l1 = float(r1[0]*r1[0] + r1[1]*r1[1] + r1[2]*r1[2])
    l2 = float(r2[0]*r2[0] + r2[1]*r2[1] + r2[2]*r2[2])
    tol = 1e-4 * l0
    if abs(l1 - l0) > tol or abs(l2 - l0) > tol:
        return False
    if abs(float(r0[0]*r1[0] + r0[1]*r1[1] + r0[2]*r1[2])) > tol:
        return False
    if abs(float(r0[0]*r2[0] + r0[1]*r2[1] + r0[2]*r2[2])) > tol:
        return False
    if abs(float(r1[0]*r2[0] + r1[1]*r2[1] + r1[2]*r2[2])) > tol:
        return False
    return True


def _node_driven_flags(node, cache):
    """Cached (xform_driven, vis_driven) check for a DAG ancestor node."""
    key = om.MObjectHandle(node).hashCode()
    res = cache.get(key)
    if res is not None:
        return res
    xform_driven = False
    vis_driven = False
    try:
        dep = om.MFnDependencyNode(node)
        if node.hasFn(om.MFn.kJoint):
            xform_driven = True
        elif node.hasFn(om.MFn.kTransform):
            for pname in _DRIVEN_XFORM_PLUGS:
                try:
                    if dep.findPlug(pname, False).isDestination:
                        xform_driven = True
                        break
                except RuntimeError:
                    pass
        for pname in _DRIVEN_VIS_PLUGS:
            try:
                if dep.findPlug(pname, False).isDestination:
                    vis_driven = True
                    break
            except RuntimeError:
                pass
    except RuntimeError:
        xform_driven = True
        vis_driven = True
    res = (xform_driven, vis_driven)
    cache[key] = res
    return res


def _raw_local(fn):
    """Copy Maya-owned float/double storage before the mesh owner can expire."""
    try:
        address=int(fn.getRawDoublePoints());scalar=ctypes.c_double
    except RuntimeError:
        address=int(fn.getRawPoints());scalar=ctypes.c_float
    if not address:
        raise RuntimeError('Maya returned a null mesh point buffer')
    return np.ctypeslib.as_array((scalar*(fn.numVertices()*3)).from_address(address)).reshape(-1,3).copy()


def _deformation_inputs(dep):
    """A Maya shape may animate individual point components without an inMesh connection."""
    try:
        if dep.findPlug('inMesh',False).isDestination:
            return True,False
        points=dep.findPlug('pnts',False)
        if points.isDestination:
            return True,True
        for i in range(points.numConnectedElements()):
            element=points.connectionByPhysicalIndex(i)
            if element.isDestination or any(element.child(k).isDestination for k in range(element.numChildren())):
                return True,True
    except RuntimeError:
        return True,False
    return False,False


def _world_points(local, matrix):
    # Match MPoint * MMatrix in the native exporter. BLAS can fuse these
    # products and make an unchanged vertex fail the exact deformation check.
    world = np.einsum('ij,jk->ik', local, matrix[:3,:3], dtype=np.float64, optimize=False)
    world += matrix[3,:3]
    return world


def _raw_world(fn, path):
    return _world_points(_raw_local(fn), np.asarray(path.inclusiveMatrix(), np.float64).reshape(4,4))


def _smooth_input(fn,path,fast_fn=None):
    """Exact evaluated base geometry, transform, crease and subdivision state.

    Reading the base mesh still evaluates animation/deformers every time. Only
    the redundant subdivision of unchanged inputs is skipped.
    """
    points=_raw_local(fn)
    matrix=np.asarray(path.inclusiveMatrix(),np.float64).reshape(4,4)
    options=om1.MMeshSmoothOptions();fn.getSmoothMeshDisplayOptions(options)
    values=tuple(getattr(options,name)() for name in (
        'divisions','subdivisionType','boundaryRule','keepBorderEdge','keepHardEdge',
        'propEdgeHardness','smoothness','openSubdivCreaseMethod',
        'openSubdivFaceVaryingBoundary','openSubdivSmoothTriangles','openSubdivVertexBoundary'))
    creases=[]
    if fast_fn is not None:
        # A geometry connection may replace the polygon layout while keeping
        # the same counts and control points. That also changes subdivision.
        polygon_counts, polygon_vertices = fast_fn.getVertices()
        creases.extend((np.asarray(polygon_counts,np.int32).tobytes(),
                        np.asarray(polygon_vertices,np.int32).tobytes()))
        for getter in (fast_fn.getCreaseEdges,fast_fn.getCreaseVertices):
            try:
                ids,weights=getter()
                creases.extend((np.asarray(ids,dtype=np.uint32).tobytes(),np.asarray(weights,dtype=np.float64).tobytes()))
            except RuntimeError:creases.extend((b'',b''))
    else:
        for getter in (fn.getCreaseEdges,fn.getCreaseVertices):
            ids=om1.MUintArray();weights=om1.MDoubleArray()
            try:getter(ids,weights)
            except RuntimeError:pass # Maya uses kFailure for an absent crease array.
            creases.extend((tuple(ids),tuple(weights)))
    return points,matrix,(values,*creases)


def _smooth_local_points(fn,divisions):
    """Evaluate the same viewport subdivision, then copy its native point array.

    The detached data owner stays alive through the copy. No scene node,
    subdivision option, or precision threshold is changed.
    """
    options=om1.MMeshSmoothOptions()
    fn.getSmoothMeshDisplayOptions(options)
    options.setDivisions(divisions);options.setSmoothUVs(False)
    owner=om1.MFnMeshData().create()
    smooth=om1.MFnMesh(fn.generateSmoothMesh(owner,options))
    return _raw_local(smooth)


def _polygon_layout(faces):
    if isinstance(faces,np.ndarray) and faces.ndim==2:
        return np.full(len(faces),faces.shape[1],np.int32),faces.reshape(-1)
    if hasattr(faces,'flat_indices'):
        return faces.counts,faces.flat_indices
    return np.fromiter((len(f) for f in faces),np.int32,count=len(faces)),np.concatenate(faces)


class _NullRetainedGPU:
    """Zero-OpenCL, zero-VRAM placeholder when viewport intersections are OFF."""
    paged = False

    def __init__(self, meshes):
        self.meshes = meshes
        self.offsets = np.cumsum([0] + [len(m['vertices']) for m in meshes])
        self.triangle_count = sum(len(m['triangles']) for m in meshes)

    def update(self, vertices, changed_meshes=None):
        changed = range(len(self.meshes)) if changed_meshes is None else changed_meshes
        for index in changed:
            start, end = self.offsets[index:index + 2]
            self.meshes[index]['vertices'] = vertices[start:end]

    def release_device_memory(self):
        pass

    def close(self):
        pass

    def diagnostics(self):
        return dict(pages=0, active_pages=0, loaded_pages=0, resident_pages=0,
                    resident_gpu_bytes=0, peak_resident_gpu_bytes=0,
                    resident_full_pages=0, memory_budget_bytes=0,
                    page_loads=0, backing_bytes=0)


class LiveScene:
    def __init__(self, camera_path, settings, camera,retained=False,geometry_cache=None):
        started=time.perf_counter()
        self.retained=retained
        self.retriangulated_meshes=set()
        self._pending_triangle_uploads=set()
        from . import viewport_alpha, retained_viewport, retained_geometry
        self._topo_pool = None
        self._topo_futures = []
        mesh_ready_cb = None
        if retained:
            # Pipeline-overlap pure-NumPy topology + incidence prep on worker threads
            # while Maya's main thread runs revToonExportMesh for subsequent meshes.
            self._topo_pool = ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4))
            def _on_mesh_ready(m):
                if '_gpu_topology' not in m and len(m.get('triangles', ())) > 0:
                    self._topo_futures.append(self._topo_pool.submit(retained_geometry.prepare_retained_topology, m))
            mesh_ready_cb = _on_mesh_ready
        try:
            self.scene = maya_scene.export_scene(camera_path.fullPathName(),settings,camera_override=camera,
                                                include_normals=False,geometry_purpose='viewport',
                                                include_materials=False,as_arrays=True,
                                                mesh_filter=None if retained else camera.get('_viewport_mesh_filter'),geometry_cache=geometry_cache,mesh_ready=mesh_ready_cb,alpha_configuration=viewport_alpha.configuration,alpha_transform=viewport_alpha.transform_mesh)
        except Exception:
            self.finish_topology_precompute()
            raise
        exported=time.perf_counter()
        self.mesh_names=frozenset(m['name'] for m in self.scene['meshes'])
        # Snapshot every visible non-intermediate mesh seen at build time so
        # empty/0-poly or fully-transparent meshes do not trigger false rebuilds
        # when other objects are hidden/unhidden.
        seen_vis=set(self.mesh_names)
        it_dag=om.MItDag(om.MItDag.kDepthFirst,om.MFn.kMesh)
        while not it_dag.isDone():
            d_path=it_dag.getPath()
            d_name=d_path.fullPathName()
            if d_name not in seen_vis:
                if not om.MFnDagNode(d_path).isIntermediateObject and d_path.isVisible():
                    seen_vis.add(d_name)
            it_dag.next()
        self.initially_visible_meshes=frozenset(seen_vis)
        self.empty=not self.scene['meshes']
        if retained and len(self.scene['meshes'])<=256:
            for mesh in self.scene['meshes']:mesh['_retain_topology']=True
        if self.empty:
            self.gpu=None
            return
        if retained and not retained_viewport.viewport_intersections_enabled():
            self.gpu = _NullRetainedGPU(self.scene['meshes'])
        elif retained or sum(len(m['triangles']) for m in self.scene['meshes'])>3000000:
            from .gpu_paged import PagedGPUScene
            triangles=sum(len(m['triangles']) for m in self.scene['meshes'])
            # A medium scene fits one bounded page; avoid a second BVH query
            # and transfers for contacts crossing an arbitrary page boundary.
            target=1500000 if retained else 400000
            self.gpu=PagedGPUScene(self.scene['meshes'],page_triangle_target=target,retain_planes=retained)
        else:
            try:self.gpu = GPUScene(self.scene['meshes'])
            except ValueError as error:
                if not str(error).startswith(('GPU scene requires','GPU BVH allocation exceeds')):raise
                from .gpu_paged import PagedGPUScene
                self.gpu=PagedGPUScene(self.scene['meshes'])
        constructed=time.perf_counter()
        self.paths, self.functions = [], []
        self.counts = []
        self.topo_counts = []
        self.mesh_index_by_node = {}
        self.deleted_slots = set()
        self.node_handle_by_idx = []
        self.active_name_to_idx = {}
        self.smooth_levels=[]
        self.smooth_plugs=[]
        self.smooth_inputs=[]
        self.smooth_local=[]
        self.fast_functions=[]
        self.level_plugs=[]
        self.world_matrices=[]
        self.deformable=[]
        self.dynamic_indices=[]
        self.static_indices=[]
        self.dynamic_set=set()
        self.anim_vis_indices=[]
        self.retained_blocks=None
        self._gpu_vertices_stale_meshes=set()
        self._deferred_rigid_vertex_meshes=set()
        self.dirty_dependencies={}
        self.export_inputs=[]
        driven_cache={}
        for mesh in self.scene['meshes']:
            idx = len(self.paths)
            path = maya_scene._dag(mesh['name'])
            parent=om.MDagPath(path)
            xform_driven=False
            vis_driven=False
            while parent.length():
                p_node=parent.node()
                key=om.MObjectHandle(p_node).hashCode()
                self.dirty_dependencies.setdefault(key,set()).add(idx)
                xf_d, vs_d = _node_driven_flags(p_node, driven_cache)
                if xf_d: xform_driven = True
                if vs_d: vis_driven = True
                parent.pop()
            selection=om1.MSelectionList();selection.add(mesh['name'])
            old_path=om1.MDagPath();selection.getDagPath(0,old_path)
            fn=om1.MFnMesh(old_path)
            fn2=om.MFnMesh(path);self.fast_functions.append(fn2)
            dep=om.MFnDependencyNode(path.node())
            self.level_plugs.append((dep.findPlug('displaySmoothMesh',False),dep.findPlug('smoothLevel',False)))
            cur_mat=np.asarray(path.inclusiveMatrix(),np.float64).reshape(4,4)
            self.world_matrices.append(cur_mat)
            is_def,mesh['_animated_tweaks']=_deformation_inputs(dep)
            self.deformable.append(is_def)
            mesh['_world_matrix']=cur_mat
            mesh['_deformable']=is_def
            if is_def or xform_driven:
                self.dynamic_indices.append(idx)
                self.dynamic_set.add(idx)
            else:
                self.static_indices.append(idx)
            if vis_driven:
                self.anim_vis_indices.append(idx)
            self.mesh_index_by_node.setdefault(om.MObjectHandle(path.node()).hashCode(), idx)
            self.node_handle_by_idx.append(om.MObjectHandle(path.node()))
            self.active_name_to_idx[mesh['name']] = idx
            self.paths.append(path)
            self.functions.append(fn)
            nv, nf = fn.numVertices(), fn.numPolygons()
            self.counts.append((nv, nf))
            self.topo_counts.append((nv, nf, fn2.numEdges))
            self.smooth_levels.append(int(mesh.get('smooth_level',0)))
            # Defer outSmoothMesh plug verification until the first frame this deformable
            # smooth mesh actually updates, avoiding expensive DG evaluation at startup.
            plug='unprobed' if (self.smooth_levels[-1] and is_def) else None
            self.smooth_plugs.append(plug)
            sm_in=_smooth_input(fn,path,fn2) if (self.smooth_levels[-1] and is_def) else None
            self.smooth_inputs.append(sm_in)
            self.smooth_local.append(None)
            self.export_inputs.append(sm_in if sm_in is not None else (None if (self.smooth_levels[-1] or not is_def) else _raw_local(fn),cur_mat,None))
        self.positions = np.concatenate([np.asarray(m['vertices'],np.float64) for m in self.scene['meshes']])
        self.generation = -1
        self.cache_key = None
        self.groups = []
        self.report = {}
        self.style_passes=None
        self.style_key=None
        self.startup_report=dict(export_ms=(exported-started)*1000,
            gpu_scene_build_ms=(constructed-exported)*1000,
            live_binding_ms=(time.perf_counter()-constructed)*1000,
            construction_ms=(time.perf_counter()-started)*1000,
            cached_preview_meshes=sum(p is not None and p!='unprobed' for p in self.smooth_plugs),
            dynamic_mesh_count=len(self.dynamic_indices),
            static_mesh_count=len(self.static_indices))
        self.startup_report['reused_mesh_exports']=len(geometry_cache or {})
        from . import viewport
        viewport._geometry_dirty_objects.clear()
        viewport._geometry_dirty_all=False
        viewport._time_changed_only=False

    def mark_dynamic_node(self, node_hash):
        added = False
        for idx in self.dirty_dependencies.get(node_hash, ()):
            if idx in self.deleted_slots:
                continue
            if idx not in self.dynamic_set:
                self.dynamic_set.add(idx)
                self.dynamic_indices.append(idx)
                added = True
        if added:
            self.static_indices = [i for i in self.static_indices if i not in self.dynamic_set]
            self.retained_blocks = None

    def mark_deformable_node(self, node_hash):
        """Promote a static mesh to deformable in-place (preserves retained_blocks for rt_reuse!)
        when its local vertices are edited in Component Mode."""
        idx = self.mesh_index_by_node.get(node_hash)
        if idx is None or idx in self.deleted_slots or idx >= len(self.deformable):
            return
        if not self.deformable[idx]:
            self.deformable[idx] = True
            m = self.scene['meshes'][idx]
            m['_deformable'] = True
            m['_has_rigid_edge_template'] = False
            self._deferred_rigid_vertex_meshes.discard(idx)
            if idx not in self.dynamic_set:
                self.dynamic_set.add(idx)
                self.dynamic_indices.append(idx)
                self.static_indices = [i for i in self.static_indices if i != idx]

    def refresh_tweak_connections(self,node_hash):
        """Update each instance of a shape after a control-point input changes."""
        for i in self.dirty_dependencies.get(node_hash,()):
            if i in self.deleted_slots or self.node_handle_by_idx[i].hashCode()!=node_hash:
                continue
            mesh=self.scene['meshes'][i]
            is_def,tweaks=_deformation_inputs(om.MFnDependencyNode(self.paths[i].node()))
            if tweaks or mesh.get('_animated_tweaks'):
                mesh['_animated_tweaks']=tweaks
                mesh['_deformable']=self.deformable[i]=is_def
                mesh['_has_rigid_edge_template']=False
                self._deferred_rigid_vertex_meshes.discard(i)
                if is_def and i not in self.dynamic_set:
                    self.dynamic_set.add(i)
                    self.dynamic_indices.append(i)
                    self.static_indices=[idx for idx in self.static_indices if idx!=i]

    def apply_incremental_mesh_changes(self, camera_path, settings, camera):
        """Incrementally tombstone deleted meshes and append newly duplicated/created visible meshes
        without re-exporting or subdividing unchanged scene meshes."""
        if (self.empty or not (isinstance(self.gpu, _NullRetainedGPU) or hasattr(self.gpu, 'apply_incremental_meshes'))
                or self.scene.get('merge_groups') or self.retained_blocks is None):
            return None
        from . import viewport as vp, viewport_alpha, retained_geometry

        reexport_hashes = set(vp._incremental_reexport_hashes)
        vp._incremental_reexport_hashes.clear()
        removed_indices = []
        for i in range(len(self.paths)):
            if i in self.deleted_slots:
                continue
            p = self.paths[i]
            h = self.node_handle_by_idx[i] if i < len(self.node_handle_by_idx) else None
            alive = False
            if p is not None and h is not None and h.isValid() and h.isAlive():
                try:
                    if h.hashCode() in reexport_hashes:
                        alive = False
                    elif p.isValid() and p.fullPathName() == self.scene['meshes'][i]['name']:
                        if not om.MFnDagNode(p).isIntermediateObject and om.MFnMesh(p).numPolygons > 0:
                            alive = True
                except RuntimeError:
                    alive = False
            if not alive:
                removed_indices.append(i)

        if len(self.deleted_slots) + len(removed_indices) > 256:
            return None

        # Scan live DAG for newly added/unhidden visible meshes not currently active
        active_names = set(self.active_name_to_idx.keys())
        for i in removed_indices:
            active_names.discard(self.scene['meshes'][i]['name'])
        added_names = []
        it_dag = om.MItDag(om.MItDag.kDepthFirst, om.MFn.kMesh)
        while not it_dag.isDone():
            try:
                d_path = it_dag.getPath()
                d_node = d_path.node()
                if not vp._is_internal_preview_geom(d_node):
                    d_name = d_path.fullPathName()
                    if d_name not in active_names:
                        if not om.MFnDagNode(d_path).isIntermediateObject and d_path.isVisible():
                            if om.MFnMesh(d_path).numPolygons > 0:
                                added_names.append(d_name)
                                active_names.add(d_name)
            except RuntimeError:
                pass
            it_dag.next()

        if len(added_names) > 64:
            return None
        if not removed_indices and not added_names:
            return ('noop', [], [])

        # Export ONLY newly added meshes first (before mutating self, so fallback is clean!)
        new_meshes = []
        if added_names:
            try:
                sub_scene = maya_scene.export_scene(
                    camera_path.fullPathName(), settings, camera_override=camera,
                    include_normals=False, geometry_purpose='viewport',
                    include_materials=False, as_arrays=True,
                    mesh_filter=set(added_names),
                    alpha_configuration=viewport_alpha.configuration,
                    alpha_transform=viewport_alpha.transform_mesh,
                )
            except Exception:
                return None
            if sub_scene.get('merge_groups'):
                return None
            new_meshes = sub_scene.get('meshes') or []
            for m in new_meshes:
                if m.get('_gpu_alpha') or m.get('alpha_boundary') or m.get('_surface_strokes'):
                    return None
                if '_gpu_topology' not in m and len(m.get('triangles', ())) > 0:
                    retained_geometry.prepare_retained_topology(m)

        # Apply tombstones for removed meshes (preserving vertex offsets & existing mesh IDs!)
        for i in removed_indices:
            self.deleted_slots.add(i)
            m = self.scene['meshes'][i]
            old_name = m['name']
            m['_tombstone'] = True
            self.active_name_to_idx.pop(old_name, None)
            vp._scene_mesh_paths.discard(old_name)
            h = self.node_handle_by_idx[i] if i < len(self.node_handle_by_idx) else None
            if h is not None:
                try:
                    self.mesh_index_by_node.pop(h.hashCode(), None)
                except RuntimeError:
                    pass
            self.paths[i] = None
            self.functions[i] = None
            self.fast_functions[i] = None
            self.dynamic_set.discard(i)
            self._deferred_rigid_vertex_meshes.discard(i)
            self._gpu_vertices_stale_meshes.discard(i)
            if hasattr(self, '_total_triangles'):
                self._total_triangles = max(0, self._total_triangles - len(m.get('triangles', ())))
            # Release heavy cached topology/evaluated arrays from tombstoned meshes during modeling
            # (keep m['vertices'] view intact so self.gpu.offsets stays invariant).
            m.pop('_gpu_topology', None)
            m.pop('_native_evaluated', None)
            if 'faces' in m:
                m['faces'] = ()
            if 'triangles' in m:
                m['triangles'] = np.empty((0, 3), np.int32)
            if 'triangle_faces' in m:
                m['triangle_faces'] = np.empty(0, np.int32)
            if 'line_passes' in m:
                m['line_passes'] = []
            if 'selected_edges' in m:
                m['selected_edges'] = []

        # Append newly exported meshes at stable new indices
        added_indices = []
        if new_meshes:
            driven_cache = {}
            new_verts = []
            for mesh in new_meshes:
                idx = len(self.paths)
                path = maya_scene._dag(mesh['name'])
                parent = om.MDagPath(path)
                xform_driven = False
                vis_driven = False
                while parent.length():
                    p_node = parent.node()
                    key = om.MObjectHandle(p_node).hashCode()
                    self.dirty_dependencies.setdefault(key, set()).add(idx)
                    xf_d, vs_d = _node_driven_flags(p_node, driven_cache)
                    if xf_d:
                        xform_driven = True
                    if vs_d:
                        vis_driven = True
                    parent.pop()
                selection = om1.MSelectionList()
                selection.add(mesh['name'])
                old_path = om1.MDagPath()
                selection.getDagPath(0, old_path)
                fn = om1.MFnMesh(old_path)
                fn2 = om.MFnMesh(path)
                self.fast_functions.append(fn2)
                dep = om.MFnDependencyNode(path.node())
                self.level_plugs.append((dep.findPlug('displaySmoothMesh', False), dep.findPlug('smoothLevel', False)))
                cur_mat = np.asarray(path.inclusiveMatrix(), np.float64).reshape(4, 4)
                self.world_matrices.append(cur_mat)
                is_def,mesh['_animated_tweaks']=_deformation_inputs(dep)
                self.deformable.append(is_def)
                mesh['_world_matrix'] = cur_mat
                mesh['_deformable'] = is_def
                if is_def or xform_driven:
                    self.dynamic_indices.append(idx)
                    self.dynamic_set.add(idx)
                else:
                    self.static_indices.append(idx)
                if vis_driven:
                    self.anim_vis_indices.append(idx)
                node_h = om.MObjectHandle(path.node())
                self.mesh_index_by_node[node_h.hashCode()] = idx
                self.node_handle_by_idx.append(node_h)
                self.active_name_to_idx[mesh['name']] = idx
                self.paths.append(path)
                self.functions.append(fn)
                nv, nf = fn.numVertices(), fn.numPolygons()
                self.counts.append((nv, nf))
                self.topo_counts.append((nv, nf, fn2.numEdges))
                self.smooth_levels.append(int(mesh.get('smooth_level', 0)))
                plug = 'unprobed' if (self.smooth_levels[-1] and is_def) else None
                self.smooth_plugs.append(plug)
                sm_in = _smooth_input(fn, path, fn2) if (self.smooth_levels[-1] and is_def) else None
                self.smooth_inputs.append(sm_in)
                self.smooth_local.append(None)
                self.export_inputs.append(sm_in if sm_in is not None else (None if (self.smooth_levels[-1] or not is_def) else _raw_local(fn), cur_mat, None))
                self.scene['meshes'].append(mesh)
                new_verts.append(np.asarray(mesh['vertices'], np.float64))
                added_indices.append(idx)
                vp._scene_mesh_paths.add(mesh['name'])
                if hasattr(self, '_total_triangles'):
                    self._total_triangles += len(mesh.get('triangles', ()))
                if hasattr(self, '_smooth_mesh_count') and mesh.get('smooth_level', 0) > 0:
                    self._smooth_mesh_count += 1
            self.positions = np.concatenate([self.positions] + new_verts)
            # Append new block(s) IN-PLACE so id(self.retained_blocks) stays identical for rt_reuse!
            for b_start in range(0, len(added_indices), 8):
                self.retained_blocks.append(added_indices[b_start:b_start + 8])
        if isinstance(self.gpu, _NullRetainedGPU):
            self.gpu.meshes = self.scene['meshes']
            self.gpu.offsets = np.cumsum([0] + [len(m['vertices']) for m in self.scene['meshes']])
            self.gpu.triangle_count = sum(len(m['triangles']) for m in self.scene['meshes'] if not m.get('_tombstone'))
        elif hasattr(self.gpu, 'apply_incremental_meshes'):
            if not self.gpu.apply_incremental_meshes(removed_indices, added_indices):
                return None

        self.mesh_names = frozenset(self.active_name_to_idx.keys())
        self.initially_visible_meshes = (self.initially_visible_meshes - {self.scene['meshes'][i]['name'] for i in removed_indices}) | {self.scene['meshes'][i]['name'] for i in added_indices}
        self._mesh_name_tuple = None
        return ('appended' if added_indices else 'delete_only', removed_indices, added_indices)

    def sync_gpu_vertices(self):
        """Flush any deferred rigid vertex transforms and OpenCL BVH updates before intersections."""
        if self._deferred_rigid_vertex_meshes:
            for i in sorted(self._deferred_rigid_vertex_meshes):
                path = self.paths[i]; fn = self.functions[i]
                if path is None or fn is None:
                    continue
                cur_m = self.world_matrices[i]
                if self.smooth_levels[i]:
                    local = self.smooth_local[i]
                    if local is None:
                        fn.syncObject()
                        local = _smooth_local_points(fn, self.smooth_levels[i])
                        self.smooth_local[i] = local
                    world = _world_points(local, cur_m)
                else:
                    fn.syncObject()
                    world = _raw_world(fn, path)
                start, end = self.gpu.offsets[i:i + 2]
                if len(world) == end - start:
                    self.positions[start:end] = world
                    self.scene['meshes'][i]['vertices'] = self.positions[start:end]
                self._gpu_vertices_stale_meshes.add(i)
            self._deferred_rigid_vertex_meshes.clear()
        if self._gpu_vertices_stale_meshes:
            stale = sorted(self._gpu_vertices_stale_meshes)
            self._gpu_vertices_stale_meshes.clear()
            self._upload_vertices(stale)

    def _upload_vertices(self, changed):
        if self._pending_triangle_uploads and getattr(self.gpu,'retain_planes',False):
            self.gpu.update(self.positions,changed_meshes=changed,retriangulated_meshes=self._pending_triangle_uploads)
        else:
            self.gpu.update(self.positions,changed_meshes=changed)
        self._pending_triangle_uploads.clear()

    def _refresh_triangles(self,i,triangles,triangle_faces,polygon_layout):
        mesh=self.scene['meshes'][i]
        if triangles.shape!=np.shape(mesh['triangles']) or not np.array_equal(triangle_faces,mesh['triangle_faces']):
            raise ValueError('Mesh triangle-to-face layout changed; rebuild required')
        if np.array_equal(triangles,mesh['triangles']):
            return False
        counts,corners=polygon_layout()
        old_counts,old_corners=_polygon_layout(mesh['faces'])
        if not np.array_equal(counts,old_counts) or not np.array_equal(corners,old_corners):
            raise ValueError('Mesh polygon connectivity changed; rebuild required')
        if mesh.get('_gpu_alpha',{}).get('groups'):
            raise ValueError('Alpha contour triangle UVs changed; rebuild required')
        mesh['triangles']=np.ascontiguousarray(triangles,np.int32)
        mesh.pop('_gpu_topology',None)
        mesh.pop('_brush_map_uvs',None)
        mesh.pop('_preview_map_intersector',None)
        mesh['_has_rigid_edge_template']=False
        mesh['_live_retriangulated']=True
        self.retriangulated_meshes.add(i)
        self._pending_triangle_uploads.add(i)
        return True

    def _refresh_maya_triangles(self,i,fn):
        counts,ids=fn.getTriangles()
        triangles=np.asarray(ids,np.int32).reshape(-1,3)
        mesh=self.scene['meshes'][i]
        if mesh.get('alpha_boundary'):
            import hashlib
            if hashlib.sha256(triangles).digest()!=mesh['_alpha_binding'].get('source_triangulation'):
                raise ValueError('Alpha cutout source triangles changed; rebuild required')
            return False
        if np.array_equal(triangles,mesh['triangles']):
            return False
        faces=np.repeat(np.arange(len(counts),dtype=np.int32),np.asarray(counts,np.int32))
        return self._refresh_triangles(i,triangles,faces,fn.getVertices)

    def finish_topology_precompute(self):
        futures = getattr(self, '_topo_futures', None)
        pool = getattr(self, '_topo_pool', None)
        if futures:
            for f in futures:
                f.result()
            futures.clear()
        if pool is not None:
            pool.shutdown(wait=True)
            self._topo_pool = None

    def close(self):
        self.finish_topology_precompute()
        if self.gpu is not None:self.gpu.close()

    def smooth_rebuild_cache(self):
        """Reuse only unchanged native geometry after a smooth-setting edit.

        Called only for smooth-only invalidation; all other topology/material/
        edge changes use a full export. Exact evaluated base points, transform,
        smooth options and creases guard against concurrent animation edits.
        """
        cache={}
        for i,mesh in enumerate(self.scene['meshes']):
            if i in self.deleted_slots or self.paths[i] is None or '_native_evaluated' not in mesh or mesh.get('alpha_boundary') or mesh.get('_live_retriangulated'):continue
            fn=self.functions[i];path=self.paths[i];fn.syncObject()
            display,level=self.level_plugs[i]
            current_level=max(0,level.asInt()) if display.asInt() else 0
            if current_level!=self.smooth_levels[i] or (fn.numVertices(),fn.numPolygons())!=self.counts[i]:continue
            previous=self.export_inputs[i]
            if previous[0] is None:
                if not self.deformable[i]:
                    cur_m=np.asarray(path.inclusiveMatrix(),np.float64).reshape(4,4)
                    if np.array_equal(cur_m,self.world_matrices[i]):
                        cache[mesh['name']]=dict(geometry=mesh['_native_evaluated'],topology=mesh.get('_gpu_topology'))
                continue
            current=(_smooth_input(fn,path,self.fast_functions[i]) if current_level else
                     (_raw_local(fn),np.asarray(path.inclusiveMatrix(),np.float64).reshape(4,4),None))
            if current[2]==previous[2] and np.array_equal(current[0],previous[0]) and np.array_equal(current[1],previous[1]):
                cache[mesh['name']]=dict(geometry=mesh['_native_evaluated'],topology=mesh.get('_gpu_topology'))
        return cache

    def update(self, defer_gpu_sync=False):
        """Borrow raw doubles only while copying; never retain Maya-owned pointers."""
        changed = []
        self.retriangulated_meshes.clear()
        from . import viewport
        dirty_all=viewport._geometry_dirty_all
        viewport._geometry_dirty_all=False
        time_only=viewport._time_changed_only
        viewport._time_changed_only=False
        dirty=set(viewport._geometry_dirty_objects);viewport._geometry_dirty_objects.clear()
        explicit_dirty=set().union(*(self.dirty_dependencies.get(k,set()) for k in dirty)) if dirty else set()
        if dirty_all:
            indices=None
            iter_indices=range(len(self.paths))
        elif time_only:
            indices=self.dynamic_set | explicit_dirty
            if not indices:
                self.changed_meshes=[]
                return False
            iter_indices=sorted(indices)
        elif dirty:
            indices=explicit_dirty
            if not indices:
                self.changed_meshes=[]
                return False
            iter_indices=sorted(indices)
        else:
            indices=None
            iter_indices=range(len(self.paths))
        for i in iter_indices:
            path=self.paths[i];fn=self.functions[i];counts=self.counts[i]
            if path is None or fn is None:
                continue
            mesh_dict=self.scene['meshes'][i]
            cur_m=np.asarray(path.inclusiveMatrix(),np.float64).reshape(4,4)
            mat_same=np.array_equal(cur_m,self.world_matrices[i])
            is_def=self.deformable[i]
            # Fast path for rigid meshes during rig/timeline scan: unchanged matrix -> 0.008ms skip!
            # Never skip explicitly-dirty meshes (e.g. local vertex edits when dirty_all also fired!).
            if not is_def and mat_same and (i not in explicit_dirty) and (indices is None or time_only):
                continue
            # Ultra-fast path for rigid-animated meshes with cached local edge templates:
            # skip reading/transforming all vertices when intersections are deferred/off!
            shape_dirty=self.node_handle_by_idx[i].hashCode() in dirty
            if (defer_gpu_sync and not is_def and not mat_same and not shape_dirty
                    and mesh_dict.get('_has_rigid_edge_template')
                    and not mesh_dict.get('alpha_boundary')
                    and not mesh_dict.get('_surface_strokes')
                    and (not mesh_dict.get('_rigid_needs_uniform_scale') or _is_uniform_scale(cur_m[:3,:3]))):
                self.world_matrices[i]=cur_m
                mesh_dict['_world_matrix']=cur_m
                self._deferred_rigid_vertex_meshes.add(i)
                changed.append(i)
                continue
            # Fast affine-transform path for rigid smooth meshes (e.g. mech armor driven by constraints/joints)
            if not is_def and not mat_same and not shape_dirty and self.smooth_levels[i] and not mesh_dict.get('alpha_boundary'):
                local=self.smooth_local[i]
                if local is None:
                    fn.syncObject()
                    local=_smooth_local_points(fn,self.smooth_levels[i])
                    self.smooth_local[i]=local
                world=_world_points(local,cur_m)
                self.world_matrices[i]=cur_m
                mesh_dict['_world_matrix']=cur_m
                self._deferred_rigid_vertex_meshes.discard(i)
                if self.smooth_inputs[i] is not None:
                    self.smooth_inputs[i]=(self.smooth_inputs[i][0],cur_m,self.smooth_inputs[i][2])
                if mesh_dict.get('_surface_strokes'):
                    from .surface_strokes import update
                    update(mesh_dict,world)
                start,end=self.gpu.offsets[i:i+2]
                if len(world)==end-start and not np.array_equal(world,self.positions[start:end]):
                    self.positions[start:end]=world
                    changed.append(i)
                continue
            fn.syncObject()
            if (fn.numVertices(),fn.numPolygons())!=counts:
                raise ValueError('GPU topology changed; rebuild required')
            tri_changed=False
            if self.smooth_levels[i]:
                display,level=self.level_plugs[i]
                if (max(0,level.asInt()) if display.asInt() else 0)!=self.smooth_levels[i]:
                    raise ValueError('Smooth subdivision level changed; rebuild required')
                fn2=self.fast_functions[i];fn2.syncObject()
                current=_smooth_input(fn,path,fn2);previous=self.smooth_inputs[i]
                same_local=(previous is not None and current[2]==previous[2] and
                            np.array_equal(current[0],previous[0]))
                if same_local and np.array_equal(current[1],previous[1]):
                    self.world_matrices[i]=cur_m
                    mesh_dict['_world_matrix']=cur_m
                    continue
                world=None
                if same_local and not mesh_dict.get('alpha_boundary'):
                    # Subdivision is affine-invariant: rigid/affine transforms only
                    # need a matrix multiply on the cached subdivided local vertices.
                    local=self.smooth_local[i]
                    if local is None:
                        local=_smooth_local_points(fn,self.smooth_levels[i])
                        self.smooth_local[i]=local
                    world=_world_points(local,current[1])
                else:
                    self.smooth_local[i]=None
                if world is None and self.retained:
                    # outSmoothMesh can differ from the exporter's subdivision
                    # even when its polygon connectivity matches.
                    if '_native_evaluated' in mesh_dict:
                        from . import native_mesh
                        uniform=bool(mesh_dict['_native_evaluated'].get('uniform_style_provenance'))
                        exact=native_mesh.evaluate(path,self.smooth_levels[i],purpose='viewport',uniform=uniform,exporter_ready=True)
                        tri_changed=self._refresh_triangles(i,exact['triangles'],exact['triangle_faces'],
                                                            lambda:(exact['face_counts'],exact['face_indices']))
                    else:
                        from . import smooth_geometry
                        exact=smooth_geometry.evaluate(path,True,'viewport',need_edge_provenance=False,as_arrays=True)
                        tri_changed=self._refresh_maya_triangles(i,exact['fn'])
                    world=exact['world_points']
                if world is None:
                    plug=self.smooth_plugs[i]
                    if plug=='unprobed':
                        try:
                            candidate=om1.MFnDependencyNode(fn.object()).findPlug('outSmoothMesh',False)
                            p2=om.MFnDependencyNode(path.node()).findPlug('outSmoothMesh',False).asMObject()
                            fn_sm=om.MFnMesh(p2)
                            expected_verts=self.gpu.offsets[i+1]-self.gpu.offsets[i]
                            ok=(fn_sm.numVertices==expected_verts)
                            if ok:
                                # Compare polygon face topology rather than getTriangles(), because Maya
                                # dynamically flips internal quad triangulation diagonals as vertices deform.
                                topo=mesh_dict.get('_gpu_topology')
                                if topo is not None and 'face_counts' in topo and 'flat' in topo:
                                    fc2,fv2=fn_sm.getVertices()
                                    ok=(np.array_equal(np.asarray(fc2,np.int32),topo['face_counts'])
                                        and np.array_equal(np.asarray(fv2,np.int32),topo['flat']))
                                elif 'faces' in mesh_dict and len(mesh_dict['faces']):
                                    fc2,fv2=fn_sm.getVertices()
                                    faces=mesh_dict['faces']
                                    ok=(len(fc2)==len(faces)
                                        and np.array_equal(np.asarray(fc2,np.int32),
                                                           np.fromiter((len(f) for f in faces),np.int32,count=len(faces))))
                                else:
                                    _,tri2=fn_sm.getTriangles()
                                    ok=np.array_equal(np.asarray(tri2).reshape(-1,3),mesh_dict['triangles'])
                            plug=candidate if ok else None
                        except RuntimeError:
                            plug=None
                        self.smooth_plugs[i]=plug
                    if plug is not None:
                        owner=plug.asMObject()
                        world=_raw_world(om1.MFnMesh(owner),path)
                    else:
                        world=_world_points(_smooth_local_points(fn,self.smooth_levels[i]),cur_m)
                self.smooth_inputs[i]=current
                self.world_matrices[i]=cur_m
                mesh_dict['_world_matrix']=cur_m
            else:
                world=_raw_world(fn,path)
                self.world_matrices[i]=cur_m
                mesh_dict['_world_matrix']=cur_m
                if self.retained and (is_def or shape_dirty):
                    fn2=self.fast_functions[i]
                    fn2.syncObject()
                    tri_changed=self._refresh_maya_triangles(i,fn2)
            self._deferred_rigid_vertex_meshes.discard(i)
            if mesh_dict.get('_surface_strokes'):
                from .surface_strokes import update
                update(mesh_dict,world)
            if mesh_dict.get('alpha_boundary'):
                from .alpha_boundary import deform
                world=deform(mesh_dict,world)
            start,end=self.gpu.offsets[i:i+2]
            if len(world)!=end-start:
                raise ValueError('Smoothed GPU topology changed; rebuild required')
            if tri_changed or not np.array_equal(world,self.positions[start:end]):
                self.positions[start:end]=world
                if not is_def and mat_same:
                    # Local vertices of a static mesh were edited (Component Move/Sculpt/etc.):
                    # promote to deformable so retained_geometry drops its frozen rigid_template!
                    self.deformable[i]=True
                    mesh_dict['_deformable']=True
                    mesh_dict['_has_rigid_edge_template']=False
                    if i not in self.dynamic_set:
                        self.dynamic_set.add(i)
                        self.dynamic_indices.append(i)
                        self.static_indices=[si for si in self.static_indices if si!=i]
                topo = mesh_dict.get('_gpu_topology')
                if topo is not None:
                    topo.pop('retained_normals', None)
                changed.append(i)
        if changed:
            if defer_gpu_sync:
                for idx in changed:
                    if idx not in self._deferred_rigid_vertex_meshes:
                        start,end=self.gpu.offsets[idx:idx+2]
                        self.scene['meshes'][idx]['vertices']=self.positions[start:end]
                    self._gpu_vertices_stale_meshes.add(idx)
            else:
                if self._deferred_rigid_vertex_meshes or self._gpu_vertices_stale_meshes:
                    self._gpu_vertices_stale_meshes.update(changed)
                    self.sync_gpu_vertices()
                else:
                    self._upload_vertices(changed)
        self.changed_meshes=changed
        return bool(changed)

    def draw(self, camera, settings, generation, native=False):
        if self.empty:
            return [],dict(state='ready',backend='opencl_gpu',segments=0,submitted_segments=0,
                           mesh_count=0,triangles=0,reason='fully_transparent_alpha',geometry_generation=generation)
        started=time.perf_counter()
        from . import renderer,line_graph,viewport
        if viewport._gpu_graph_dirty:
            line_graph.refresh_scene(self.scene)
            viewport._gpu_graph_dirty=False
            self.style_passes=None
        if viewport._gpu_style_dirty:
            if self.style_passes is not None:
                table={target['node']:target['settings'] for line in line_graph.snapshot() for target in line['sets']}
                self.scene['line_sets']=table
                for item in self.style_passes:
                    if item.get('style_nodes') is None:
                        self.style_passes=None;break
                    item['styles']=[dict(settings,**table.get(n,{})) for n in item['style_nodes']]
                if self.style_passes is not None:
                    self.style_key=(json.dumps(table,sort_keys=True),json.dumps(settings,sort_keys=True))
            viewport._gpu_style_dirty=False
        if not any('line_passes' in m for m in self.scene['meshes']):
            self.scene['line_sets']={n:maya_scene._json_attr(n,'reaToonOverrides') for n in self.scene.get('line_sets',{})}
        style_key=(json.dumps(self.scene.get('line_sets',{}),sort_keys=True),json.dumps(settings,sort_keys=True))
        key=(generation,*style_key,json.dumps(camera,sort_keys=True),native)
        if self.cache_key==key:
            return self.groups,dict(self.report,draw_cache_hit=True,prepare_ms=(time.perf_counter()-started)*1000)
        if self.style_passes is None or self.style_key!=style_key:
            self.style_passes=renderer.line_style_passes(self.scene,settings)
            from . import preview_settings
            preview_settings.filter_passes(self.style_passes)
            for item in self.style_passes:
                if item['line']:
                    nodes=line_graph.list_sets(item['line'])
                    item['style_nodes']=[nodes[int(s['_order'])] for s in item['styles']]
            self.style_key=style_key
        passes=self.style_passes
        geometry_changed=False
        if generation!=self.generation:
            geometry_changed=self.update()
            self.generation=generation
        if getattr(self.gpu,'paged',False):
            if 'viewport_clip' in camera:
                camera['viewport_clip']['margin_pixels']=max(8.,max((float(s.get('line_width',1.5)) for p in passes for s in p['styles']),default=1.5)+4.)
            self.gpu.set_camera(camera)
        update_ms=(time.perf_counter()-started)*1000
        compute_ms=0.0
        pack_ms=0.0
        total=0
        submitted=0
        diagnostics=dict(backend='opencl_gpu',device=self.gpu.runtime.name,segments=0,passes=[])
        batches={}
        def add(points,owners,styles):
            pairs=points.reshape(-1,2,4)
            # Usually one style covers many meshes. Group styles before filtering
            # to avoid scanning the complete segment array once per mesh.
            style_owners={}
            for i,s in enumerate(styles):
                key=(tuple(s.get('line_color',[.04,.04,.07])),max(.25,round(float(s.get('line_width',1.5))*4)/4),
                     bool(s.get('hidden_lines')),tuple(s.get('hidden_color',[.5,.5,.6])),float(s.get('dash_length',0))>0,
                     float(s.get('distance_reduction',0)))
                style_owners.setdefault(key,[]).append(i)
            for key,indices in style_owners.items():
                chosen=pairs if len(indices)==len(styles) else pairs[np.isin(owners,indices)]
                if not len(chosen):continue
                reduction=key[-1]
                if reduction:
                    distances=np.linalg.norm(chosen[:,:,:3].mean(axis=1)-np.asarray(camera['position']),axis=1)
                    widths=np.maximum(.25,np.round(np.maximum(.1,key[1]/(1+reduction*distances))*4)/4)
                    for width in np.unique(widths):
                        k=(key[0],float(width),*key[2:5])
                        batches.setdefault(k,[]).append(chosen[widths==width].reshape(-1,4))
                else:
                    batches.setdefault(key[:5],[]).append(chosen.reshape(-1,4))
        groups=[]
        for item in passes:
            styles=item['styles']
            if not styles:continue
            compute_start=time.perf_counter()
            if getattr(self.gpu,'_live_style_pass',None) is not item:
                self.gpu.configure_face_styles(item['face_style_ids'],len(styles),item.get('selected_edges'))
                self.gpu._live_style_pass=item
            cross,cross_owners,info=self.gpu.intersections(styles,float(settings.get('intersection_tolerance',1e-7)))
            edge,edge_owners=self.gpu.edges(styles,camera,self.scene.get('merge_groups'),
                                          settings.get('width',640),settings.get('height',480))
            raw_count=(len(edge)+len(cross))//2
            from .gpu_visibility import filter_segments
            if 'viewport_clip' in camera:
                camera['viewport_clip']['margin_pixels']=max(8.,max(float(s.get('line_width',1.5)) for s in styles)+4.)
            # VP2 surface-depth bias leaks near-coplanar intersection strokes.
            # Silhouettes already follow its visible surface; only cross strokes
            # need the more expensive, strictly conservative shadow certificate.
            cross,cross_owners,visibility=filter_segments(self.gpu,cross,cross_owners,styles,camera)
            compute_ms+=(time.perf_counter()-compute_start)*1000
            pack_start=time.perf_counter()
            batches={}
            add(edge,edge_owners,styles)
            add(cross,cross_owners,styles)
            groups.extend((k,np.concatenate(values) if native else om.MPointArray(np.concatenate(values))) for k,values in batches.items())
            pack_ms+=(time.perf_counter()-pack_start)*1000
            total+=raw_count
            submitted+=len(edge_owners)+len(cross_owners)
            diagnostics['segments']+=info['segments']
            diagnostics['passes'].append(dict(info,line=item['line'],merge_groups=self.gpu.merge_diagnostics,
                                              visibility=visibility))
        self.groups=groups
        self.cache_key=key
        self.report=dict(state='ready',backend='opencl_gpu',device=self.gpu.runtime.name,native_transfer=native,
            startup=self.startup_report,
            evaluated_frame=float(cmds.currentTime(query=True)),
            mesh_count=len(self.scene['meshes']),triangles=self.gpu.triangle_count,
            smooth_mesh_count=sum(level>0 for level in self.smooth_levels),smooth_levels=self.smooth_levels,
            geometry_generation=generation,geometry_updated=geometry_changed,
            segments=total,submitted_segments=submitted,batches=len(self.groups),draw_cache_hit=False,
            geometry_update_ms=update_ms,gpu_compute_readback_ms=compute_ms,
            pack_ms=pack_ms,
            prepare_ms=(time.perf_counter()-started)*1000,
            intersection_diagnostics=diagnostics,
            warnings=['GPU viewport omits coplanar overlaps and point contacts. Collinear triangle segments are not merged.',
                      'Hidden strokes are an approximate x-ray underlay; taper/variation are CPU render only.'])
        if getattr(self.gpu,'paged',False):self.report['paging']=self.gpu.diagnostics()
        return self.groups,self.report
