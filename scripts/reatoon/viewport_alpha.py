"""Automatic opacity boundaries for viewport exports; never writes scene data."""
import os
import json,hashlib
from collections import OrderedDict
import numpy as np
from pathlib import Path
from maya import cmds
from maya.api import OpenMaya as om
from . import alpha_boundary as alpha
OPTION='reaPencilPreviewAutoAlpha'
RESOLUTION='reaPencilPreviewAlphaResolution'
DEFAULT_RESOLUTION=2048
MAX_EXTRA_CUTOUT_TRIANGLES=50_000
_warnings=set()
_discoveries=0
_configurations=0
_failures=OrderedDict()
_attempts=0
_failure_hits=0

def _signature(mesh,path,evaluated,config):
    """Failed export identity; UV/texture/topology edits must be retryable.

    Called only for a previously failed mesh or when remembering a new failure.
    World points are included because not all validation errors are UV-only.
    No scene mutation, native cache, or per-frame hashing of healthy meshes.
    """
    fn,owner=alpha._texture_fn(path,evaluated)
    digest=hashlib.sha256(json.dumps(config,sort_keys=True).encode('utf8'))
    for values in (mesh['vertices'],mesh['triangles'],mesh['triangle_faces'],
                   mesh['material_ids'],fn.getUVs(),*fn.getAssignedUVs()):
        a=np.ascontiguousarray(values)
        digest.update(str((a.shape,a.dtype.str)).encode('ascii'));digest.update(a.tobytes())
    for source in config['sources'].values():
        try:
            stat=os.stat(os.path.abspath(os.path.expandvars(source['path'])))
            digest.update(str((stat.st_size,stat.st_mtime_ns)).encode('ascii'))
        except OSError as error:digest.update(str(error).encode('utf8'))
    digest.update(str(evaluated['level']).encode('ascii'))
    return digest.digest()

def transform_mesh(mesh,path,evaluated,config):
    """Transactional viewport-only alpha with bounded invalid-input caching.

    Failed cutouts retain their whole evaluated surface, explicitly reported.
    CPU exports keep their strict alpha_boundary.transform_mesh contract.
    """
    global _attempts,_failure_hits
    from . import viewport_alpha_gpu
    key=om.MFnDependencyNode(path.node()).uuid().asString()
    previous=_failures.get(key)
    signature=None
    if previous is not None:
        try:signature=_signature(mesh,path,evaluated,config)
        except (ValueError,RuntimeError,OSError):signature=None
        if signature==previous[0]:
            _failure_hits+=1;_failures.move_to_end(key)
            mesh['viewport_alpha_fallback']=previous[1]
            return mesh
        del _failures[key]
    if config.get('_gpu_alpha') and viewport_alpha_gpu.enabled():
        try:return viewport_alpha_gpu.prepare(mesh,path,evaluated,config)
        except (ValueError,RuntimeError,OSError) as error:_warn(mesh['name']+': '+str(error))
    # transform_mesh changes nested line-pass dictionaries only after clipping.
    # Keep even a late validation failure from partially changing live metadata.
    candidate=dict(mesh)
    if 'line_passes' in mesh:candidate['line_passes']=[dict(p) for p in mesh['line_passes']]
    _attempts+=1
    try:
        alpha.transform_mesh(candidate,path,evaluated,config,_cell_cache={},
                             _triangle_budget=len(mesh['triangles'])+MAX_EXTRA_CUTOUT_TRIANGLES)
    except (ValueError,RuntimeError,OSError) as error:
        message=mesh['name']+': alpha boundary unavailable; preview uses the original surface. '+str(error)
        try:signature=_signature(mesh,path,evaluated,config)
        except (ValueError,RuntimeError,OSError):signature=None
        if signature is not None:_failures[key]=(signature,message)
        while len(_failures)>128:_failures.popitem(last=False)
        mesh['viewport_alpha_fallback']=message;_warn(message)
    else:
        # Cut vertices carry barycentric weights in the original Maya triangles.
        # Rebuild their bindings if a deformed quad chooses a different diagonal.
        candidate['_alpha_binding']['source_triangulation']=hashlib.sha256(np.ascontiguousarray(mesh['triangles'],np.int32)).digest()
        mesh.clear();mesh.update(candidate)
    return mesh

def enabled():return bool(cmds.optionVar(q=OPTION)) if cmds.optionVar(exists=OPTION) else True

def resolution():
    value=int(cmds.optionVar(q=RESOLUTION)) if cmds.optionVar(exists=RESOLUTION) else DEFAULT_RESOLUTION
    return max(16,min(4096,value))

def _warn(error):
    text=str(error)
    if text not in _warnings:
        if len(_warnings)>256:_warnings.clear()
        _warnings.add(text);om.MGlobal.displayWarning('ReaPencil automatic viewport alpha: '+text)

def sources(shape, engines=None):
    global _discoveries
    _discoveries+=1
    return alpha.material_sources(shape, engines=engines)

def split_dependencies(shape, sg_cache=None):
    """Return (surface_shaders, opacity_upstream_nodes) for a mesh shape."""
    shaders_out=set()
    opacity_out=set()
    from .mesh_surface import mesh_function, connected_shaders
    path=om.MSelectionList().add(shape).getDagPath(0)
    fn=mesh_function(path)
    if fn is None:return shaders_out, opacity_out
    engines,_=connected_shaders(path, fn, need_face_ids=False)
    for engine in engines:
        sg_name=om.MFnDependencyNode(engine).name()
        if sg_cache is not None and sg_name in sg_cache:
            s_set, o_set = sg_cache[sg_name]
            shaders_out.update(s_set)
            opacity_out.update(o_set)
            continue
        s_set=set()
        o_set=set()
        shaders=cmds.listConnections(sg_name+'.surfaceShader',s=True,d=False) or []
        for shader in shaders:
            s_set.add(shader)
            for attr in ('opacity','transparency'):
                if not cmds.attributeQuery(attr,node=shader,exists=True):continue
                for root in cmds.listConnections(shader+'.'+attr,s=True,d=False) or []:
                    o_set.add(root);o_set.update(cmds.listHistory(root,pruneDagObjects=True) or [])
        if sg_cache is not None:
            sg_cache[sg_name]=(s_set, o_set)
        shaders_out.update(s_set)
        opacity_out.update(o_set)
    return shaders_out, opacity_out


def dependencies(shape, sg_cache=None):
    # Watch graphs once, not per camera frame. Include all shaders so adding
    # a new opacity connection to an initially opaque material is detected.
    s_set, o_set = split_dependencies(shape, sg_cache=sg_cache)
    return s_set | o_set

def configuration(shape, dependency_node=None, engines=None):
    global _configurations
    _configurations+=1
    # Explicit settings (including a disabled setting) keep their original meaning.
    if dependency_node is None:
        try:
            sel=om.MSelectionList();sel.add(shape)
            dependency_node=om.MFnDependencyNode(sel.getDependNode(0))
        except RuntimeError:
            dependency_node=None
    has_attr=(dependency_node.hasAttribute(alpha.ATTRIBUTE) if dependency_node is not None else
              cmds.attributeQuery(alpha.ATTRIBUTE,node=shape,exists=True))
    if has_attr:
        config=alpha.configuration(shape,dependency_node)
        if config:
            from . import viewport_alpha_gpu
            if viewport_alpha_gpu.enabled():config=dict(config,_gpu_alpha=True)
        return config
    if not enabled():return None
    try:
        found=sources(shape, engines=engines)
        if not found:return None
        # Skip Arnold aiToon/aiMatte decal/glass overlays (handled natively by ToonTransparentPass;
        # CPU marching-squares cutout slicing on smooth-lv2 dirt decals burns ~9s on startup).
        from .maya_scene import _dag
        from .mesh_surface import mesh_function, connected_shaders
        _engines = engines
        if _engines is None:
            _p=_dag(shape);_fn=mesh_function(_p)
            if _fn is not None:
                _engines,_=connected_shaders(_p, _fn, need_face_ids=False)
        if _engines is not None:
            filtered={}
            for k,v in found.items():
                idx=int(k)
                if 0<=idx<len(_engines):
                    sg_name=om.MFnDependencyNode(_engines[idx]).name()
                    ai_src=cmds.listConnections(sg_name+'.aiSurfaceShader',s=True,d=False) or []
                    if ai_src and cmds.nodeType(ai_src[0]) in ('aiMatte','aiToon','aiLayerRgba','aiLayerShader'):
                        continue
                filtered[k]=v
            found=filtered
        if not found:return None
        found={k:dict(v) for k,v in found.items()}
        for source in found.values():
            raw=os.path.expandvars(source['path'])
            if not os.path.isabs(raw):
                expanded=cmds.workspace(expandName=raw)
                if os.path.isfile(expanded):raw=expanded
            source['path']=raw
        config=dict(version=1,enabled=True,threshold=.5,resolution=resolution(),simplify=.25,sources=found)
        from . import viewport_alpha_gpu
        if viewport_alpha_gpu.enabled():
            config['_gpu_alpha']=True
        else:
            for source in found.values():alpha._cells(source,config)
        return config
    except (ValueError,OSError,RuntimeError) as error:
        _warn(error);return None

def diagnostics():return dict(configurations=_configurations,discoveries=_discoveries,warnings=sorted(_warnings),
                              transform_attempts=_attempts,failure_cache_hits=_failure_hits,cached_failures=len(_failures))
