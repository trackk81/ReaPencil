# -*- coding: utf-8 -*-
"""Brush Studio Sets • scene persistence, reversible shading assignments and import."""
from pathlib import Path
import importlib.util
import re
from uuid import uuid4
from collections import defaultdict
from maya import cmds as c
from maya.api import OpenMaya as om


def _module(name):
    spec = importlib.util.spec_from_file_location('_brush_sets_' + name,
        str(Path(__file__).resolve().with_name(name+'.py')))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


graph = _module('setgraph')
source = _module('setsource')
outline = _module('outline')
unified = _module('unified')
brush = graph.brush
hatch = graph.hatch
FLAGS = ('BrushEnabled', 'HatchEnabled', 'ShadowEnabled', 'HighlightEnabled')


def edit(fn, *args, **kwargs):
    """One user action, one undo. Do not undo prior work on validation errors."""
    if not c.undoInfo(q=True, state=True):
        raise RuntimeError('Maya 실행 취소를 먼저 켜 주세요.')
    if not c.pluginInfo('mtoa', query=True, loaded=True):
        c.loadPlugin('mtoa', quiet=True)
    # Partial imports manage their own retry boundary. Never nest undo chunks.
    if fn is add_partial:
        return fn(*args, **kwargs)
    token = 'BrushSets_' + uuid4().hex[:12]
    selected = c.ls(selection=True, long=True) or []
    c.undoInfo(openChunk=True, chunkName=token)
    try:
        try:
            result = fn(*args, **kwargs)
            if selected != (c.ls(selection=True, long=True) or []):
                keep = c.ls(selected, long=True) if selected else []
                if keep:
                    c.select(keep, replace=True, noExpand=True)
                else:
                    c.select(clear=True)
            return result
        finally:
            c.undoInfo(closeChunk=True)
    except Exception:
        if c.undoInfo(q=True, undoName=True) == token:
            c.undo()
        raise


def _ref(node, attr, target):
    c.addAttr(node, ln=attr, at='message')
    c.connectAttr(target+'.message', node+'.'+attr)


def _get(node, attr):
    plug = node+'.'+attr
    if not c.objExists(plug):
        return None
    return (c.listConnections(plug, source=True, destination=False) or [None])[0]


def is_virtual_studio(studio):
    return isinstance(studio, tuple) and len(studio) == 2 and studio[0] == '__orphan__'


def _namespace_of(node):
    short = str(node).rsplit('|', 1)[-1]
    return short.rsplit(':', 1)[0] if ':' in short else ''


def _real_studios():
    found = c.ls('*.bsStudioOrder', objectsOnly=True, long=True, recursive=True, type='network') or []
    return sorted(found, key=lambda st: (c.getAttr(st + '.bsStudioOrder'), st))


def _studio_owned_sets(st):
    if not st or not c.objExists(st + '.bsSets'):
        return []
    raw = c.listConnections(st + '.bsSets', source=True, destination=False, type='objectSet') or []
    valid = []
    seen = set()
    for s in raw:
        long_names = c.ls(s, long=True) or [s]
        sn = long_names[0]
        if sn not in seen and c.objExists(sn + '.bsSetOrder') and _get(sn, 'bsControl'):
            seen.add(sn)
            valid.append(sn)
    return sorted(valid, key=lambda s: (c.getAttr(s + '.bsSetOrder'), s))


def studios():
    """Return all top-level Brush Studio containers (including referenced ones) plus any orphan legacy groups."""
    real = _real_studios()
    owned = set()
    for st in real:
        owned.update(_studio_owned_sets(st))
    orphans = [s for s in sets() if s not in owned]
    virtual = []
    if orphans:
        seen_ns = []
        for s in orphans:
            ns = _namespace_of(s)
            if ns not in seen_ns:
                seen_ns.append(ns)
        for ns in seen_ns:
            virtual.append(('__orphan__', ns))
    return real + virtual


def studio_of(s):
    if not s or not c.objExists(s):
        return None
    for st in _real_studios():
        if s in _studio_owned_sets(st):
            return st
    return ('__orphan__', _namespace_of(s))


def studio_title(studio):
    if is_virtual_studio(studio):
        ns = studio[1]
        return f'{ns}:기존 셋' if ns else '기존 셋'
    if not studio or not c.objExists(studio):
        return ''
    base = c.getAttr(studio + '.bsStudioTitle') if c.objExists(studio + '.bsStudioTitle') else ''
    base = (base or str(studio).rsplit('|', 1)[-1].rsplit(':', 1)[-1]).strip()
    ns = _namespace_of(studio)
    if ns and not base.startswith(ns + ':'):
        return f'{ns}:{base}'
    return base


def unique_studio(prefix='brushstudio'):
    existing = {studio_title(st) for st in _real_studios()}
    i = 1
    while f'{prefix}{i:02d}' in existing:
        i += 1
    return f'{prefix}{i:02d}'


def _studio_node_name(text, exclude=None):
    text = text.strip()
    if not text:
        raise ValueError('브러쉬 스튜디오 이름을 입력해 주세요.')
    if any(studio_title(st) == text and st != exclude for st in _real_studios()):
        raise ValueError('같은 이름의 브러쉬 스튜디오가 있습니다.')
    return text if re.fullmatch('[A-Za-z_][A-Za-z_0-9]*', text) else 'BS_Studio'


def create_studio(name=None):
    label_text = (name or unique_studio('brushstudio')).strip()
    node_name = _studio_node_name(label_text)
    real = _real_studios()
    order = max((c.getAttr(st + '.bsStudioOrder') for st in real), default=-1) + 1
    st = c.createNode('network', name=node_name, skipSelect=True)
    c.addAttr(st, ln='bsStudioOrder', at='long', dv=order)
    brush.info(st, 'bsStudioTitle', label_text)
    c.addAttr(st, ln='bsStudioDisabled', at='bool', dv=False, hidden=True)
    c.addAttr(st, ln='bsSets', at='message', multi=True, indexMatters=False)
    return st


def rename_studio(studio, name):
    if is_virtual_studio(studio):
        raise ValueError('기존 셋 그룹 이름은 변경할 수 없습니다.')
    if c.referenceQuery(studio, isNodeReferenced=True):
        raise ValueError('레퍼런스된 브러쉬 스튜디오는 이름을 변경할 수 없습니다.')
    node_name = _studio_node_name(name, studio)
    if studio_title(studio) == name.strip():
        return studio
    if not c.objExists(node_name):
        studio = c.rename(studio, node_name)
    c.setAttr(studio + '.bsStudioTitle', name.strip(), type='string')
    return studio


def move_studio(studio, step):
    if is_virtual_studio(studio):
        return studio
    items = _real_studios()
    if studio not in items:
        return studio
    index = items.index(studio)
    other = index + step
    if 0 <= other < len(items):
        items.insert(other, items.pop(index))
        for i, item in enumerate(items):
            if c.getAttr(item + '.bsStudioOrder') != i and c.getAttr(item + '.bsStudioOrder', settable=True):
                c.setAttr(item + '.bsStudioOrder', i)
    return studio


def delete_studio(studio):
    if is_virtual_studio(studio):
        for s in list(sets(studio)):
            delete(s)
        return
    if not studio or not c.objExists(studio):
        return
    if c.referenceQuery(studio, isNodeReferenced=True):
        raise ValueError('레퍼런스된 브러쉬 스튜디오는 삭제할 수 없습니다.')
    for s in list(sets(studio)):
        delete(s)
    if c.objExists(studio):
        c.delete(studio)


def is_studio_enabled(studio):
    if is_virtual_studio(studio):
        items = sets(studio)
        return any(is_set_enabled(s) for s in items) if items else True
    if not studio or not c.objExists(studio):
        return False
    plug = studio + '.bsStudioDisabled'
    return not (c.objExists(plug) and bool(c.getAttr(plug)))


def clear_studio_disabled(studio):
    if not studio or is_virtual_studio(studio) or not c.objExists(studio):
        return
    plug = studio + '.bsStudioDisabled'
    if c.objExists(plug) and c.getAttr(plug) and c.getAttr(plug, settable=True):
        c.setAttr(plug, False)


def set_studio_enabled(studio, on=True):
    on = bool(on)
    for s in sets(studio):
        set_enabled(s, on)
    if not is_virtual_studio(studio) and studio and c.objExists(studio):
        plug = studio + '.bsStudioDisabled'
        if not c.objExists(plug):
            try:
                c.addAttr(studio, ln='bsStudioDisabled', at='bool', dv=False, hidden=True)
            except Exception:
                pass
        if c.objExists(plug) and c.getAttr(plug, settable=True):
            c.setAttr(plug, not on)
    return studio


def sets(studio=None):
    if studio is not None:
        if is_virtual_studio(studio):
            ns = studio[1]
            owned = set()
            for st in _real_studios():
                owned.update(_studio_owned_sets(st))
            return [s for s in sets() if s not in owned and _namespace_of(s) == ns]
        return _studio_owned_sets(studio)
    found = c.ls('*.bsSetOrder', objectsOnly=True, long=True, recursive=True, type='objectSet') or []
    return sorted((s for s in found if _get(s,'bsControl')),
                  key=lambda s: (c.getAttr(s+'.bsSetOrder'),s))


def ctrl(s):
    node = _get(s,'bsControl')
    if not node:
        raise ValueError('셋을 다시 선택해 주세요.')
    return node


def lights():
    return sorted({p.rsplit('|',1)[0] for p in c.ls(type='directionalLight',long=True) or []})


def title(s):
    return c.getAttr(s+'.bsTitle') or s


def _name(text, exclude=None, studio=None):
    text = text.strip()
    if not text:
        raise ValueError('셋 이름을 입력해 주세요.')
    scope = sets(studio) if studio is not None else sets()
    if any(title(s)==text and s!=exclude for s in scope):
        raise ValueError('같은 이름의 셋이 있습니다.')
    return text if re.fullmatch('[A-Za-z_][A-Za-z_0-9]*',text) else 'BS_set'


def unique(text, studio=None):
    scope = sets(studio) if studio is not None else sets()
    names = {title(s) for s in scope}
    if text not in names:
        return text
    i = 2
    while text+'_'+str(i) in names:
        i += 1
    return text+'_'+str(i)


def create(name='main_set', light=None, studio=None):
    scope = sets(studio) if studio is not None else sets()
    order = max((c.getAttr(s+'.bsSetOrder') for s in scope),default=-1)+1
    s = c.sets(name=_name(name, studio=studio), empty=True)
    c.addAttr(s, ln='bsSetOrder', at='long', dv=order)
    brush.info(s,'bsTitle',name.strip())
    n = c.createNode('network',name=s+'_Settings',skipSelect=True)
    _ref(s,'bsControl',n)
    c.addAttr(n,ln='bsLayers',at='message',multi=True,indexMatters=False)
    graph.setup(n)
    if not light:
        available = lights()
        light = next((p for p in available if p.lower().endswith('key')),None)
        if not light and available:
            light = available[0]
    if light:
        graph.bind(n,light)
    if studio is not None and not is_virtual_studio(studio) and c.objExists(studio + '.bsSets'):
        c.connectAttr(s + '.message', studio + '.bsSets', nextAvailable=True)
    return s


def rename(s,name,studio=None):
    label = _name(name,s,studio=studio)
    if title(s)==name.strip():
        return s
    if not c.objExists(label):
        s = c.rename(s,label)
    c.setAttr(s+'.bsTitle',name.strip(),type='string')
    return s


def move(s,step,studio=None):
    items = sets(studio) if studio is not None else sets()
    index = items.index(s)
    other = index+step
    if 0<=other<len(items):
        items.insert(other,items.pop(index))
        for i,item in enumerate(items):
            if c.getAttr(item+'.bsSetOrder')!=i:
                c.setAttr(item+'.bsSetOrder',i)
    return s


def shapes(nodes):
    if not nodes:
        return []
    # Canonical full shape names, including transforms containing child meshes.
    return sorted(set(c.ls(nodes,dag=True,long=True,noIntermediate=True,type='mesh') or []))


def selection():
    return shapes(c.ls(sl=True,objectsOnly=True,long=True) or [])


def _sg_surface_shader(sg):
    for attr in ('aiSurfaceShader', 'surfaceShader'):
        plug = sg + '.' + attr
        if c.objExists(plug):
            src = brush.source(plug)
            if src:
                return src.split('.', 1)[0]
    return None


def _sg_meshes(sg):
    raw = c.sets(sg, query=True) or []
    if not raw:
        return []
    # Strip component face ranges (e.g. mesh.f[0:12]) to get their parent mesh shapes.
    owners = list(dict.fromkeys(str(item).split('.', 1)[0] for item in raw))
    return shapes(owners)


def _canonical_sg(sg):
    """Map a Brush Studio wrapped SG back to its original clean SG when grouping shaders."""
    owner = _get(sg, 'bsBinding')
    if owner:
        orig = _get(owner, 'bsSource')
        if orig and c.objExists(orig):
            return orig
    return sg


def _mat_binding_owner(sg):
    return _get(sg, 'bsMatBinding')


def _is_material_layer(owner):
    return bool(owner and c.objExists(owner + '.bsIsMaterial') and c.getAttr(owner + '.bsIsMaterial'))


def material_layers(s):
    """Return Material-column binding owners attached to set `s`."""
    return [o for o in _layers(ctrl(s)) if _is_material_layer(o)]


def materials(s):
    """Return list of dicts for each Material bound directly to set `s`."""
    out = []
    for owner in material_layers(s):
        sg = _get(owner, 'bsSG')
        orig = _get(owner, 'bsOrigShader')
        if not sg or not c.objExists(sg):
            continue
        sh_name = orig if (orig and c.objExists(orig)) else sg
        sh_type = c.nodeType(sh_name) if c.objExists(sh_name) else ''
        out.append({
            'owner': owner,
            'sg': sg,
            'shader': sh_name,
            'type': sh_type,
            'count': len(_sg_meshes(sg)),
        })
    return out


def material_clashes(s, sg_list):
    """Find other sets whose Materials column already wraps any SG in `sg_list`."""
    wanted = set(sg_list or ())
    if not wanted:
        return {}
    found = {}
    for other in sets():
        if other == s:
            continue
        overlap = [entry['sg'] for entry in materials(other) if entry['sg'] in wanted]
        if overlap:
            found[other] = overlap
    return found


def add_materials(s, targets, transfer=False):
    """Bind shaders or shadingEngines directly to set `s` (in-place SG wrap, zero mesh reassignment)."""
    n = ctrl(s)
    target_sgs = []
    seen_sg = set()
    for t in (targets or ()):
        if not t or not c.objExists(t):
            continue
        nt = c.nodeType(t)
        if nt == 'shadingEngine':
            sgs = [t]
        else:
            sgs = list(dict.fromkeys(c.listConnections(t, s=False, d=True, type='shadingEngine') or []))
            # Also find any SG currently wrapped by a Material binding whose bsOrigShader is `t`
            t_short = t.split('|')[-1]
            for sg in c.ls(type='shadingEngine') or []:
                mo = _mat_binding_owner(sg)
                if mo and _get(mo, 'bsOrigShader') == t_short and sg not in sgs:
                    sgs.append(sg)
        for sg in sgs:
            canon = _canonical_sg(sg)
            if canon == 'initialParticleSE' or _get(canon, 'bsBinding'):
                continue
            if canon not in seen_sg:
                seen_sg.add(canon)
                target_sgs.append(canon)
    if not target_sgs:
        raise ValueError('추가할 셰이더 또는 셰이딩 그룹을 찾지 못했습니다.')

    existing_sgs = {entry['sg'] for entry in materials(s)}
    wanted = [sg for sg in target_sgs if sg not in existing_sgs]
    if not wanted:
        return dict(set=s, added=[], skipped=target_sgs, failed=[])

    for other, overlap in material_clashes(s, wanted).items():
        if not transfer:
            raise ValueError(title(other) + '에 이미 등록된 재질입니다.')
        remove_materials(other, overlap)

    added, failed = [], []
    for sg in wanted:
        try:
            info = source.inspect(sg)
            orig_shader = info['material']
            slot = info['slot']
            owner = c.createNode('network', name='BS_MatBinding', skipSelect=True)
            c.connectAttr(owner + '.message', n + '.bsLayers', nextAvailable=True)
            c.addAttr(owner, ln='bsIsMaterial', at='bool', dv=True, hidden=True)
            brush.info(owner, 'bsOrigSlot', slot)
            _ref(owner, 'bsSG', sg)
            _ref(owner, 'bsSource', sg)
            _ref(owner, 'bsOrigShader', orig_shader)
            if not c.objExists(sg + '.bsMatBinding'):
                c.addAttr(sg, ln='bsMatBinding', at='message', hidden=True)
            c.connectAttr(owner + '.message', sg + '.bsMatBinding', force=True)

            label = 'BS_Mat_' + re.sub('[^A-Za-z0-9_]', '_', orig_shader.split('|')[-1])
            mat = source.clone(info, label, owner=owner)
            _ref(owner, 'bsMat', mat)
            graph.build(n, mat, sg, slot, owner, unlit=info.get('unlit', False))
            if c.objExists(n + '.PencilEnabled'):
                graph.add_pencil(n, owner)
                if c.objExists(n + '.PencilUnified'):
                    unified.register()
                    unified.wrap(graph, n, owner)
            if c.objExists(n + '.HighlightEnabled'):
                graph.add_highlight(n, owner, mat, sg)
            if c.objExists(n + '.OutlineEnabled'):
                outline.wrap(graph, n, owner, sg)
            added.append(sg)
        except (ValueError, RuntimeError, TypeError) as exc:
            failed.append(dict(sg=sg, reason=str(exc).strip()))
    return dict(set=s, added=added, skipped=[sg for sg in target_sgs if sg in existing_sgs], failed=failed)


def remove_materials(s, sg_or_owners):
    """Unwrap Material bindings from set `s` and cleanly restore original shaders on each SG."""
    wanted = set(sg_or_owners or ())
    if not wanted:
        return s
    for owner in list(material_layers(s)):
        sg = _get(owner, 'bsSG')
        orig = _get(owner, 'bsOrigShader')
        if owner not in wanted and sg not in wanted and orig not in wanted:
            continue
        slot = c.getAttr(owner + '.bsOrigSlot') if c.objExists(owner + '.bsOrigSlot') else 'surfaceShader'
        if sg and c.objExists(sg) and orig and c.objExists(orig):
            plug = sg + '.' + slot
            if c.objExists(plug):
                brush.link(orig + '.outColor', plug)
        if sg and c.objExists(sg + '.bsMatBinding'):
            src = brush.source(sg + '.bsMatBinding')
            if src:
                try:
                    c.disconnectAttr(src, sg + '.bsMatBinding')
                except Exception:
                    pass
        nodes = [x for x in [_get(owner, 'bsMat'), *_owned(owner), owner] if x and c.objExists(x)]
        if nodes:
            c.delete(list(dict.fromkeys(nodes)))
    return s


def material_member_meshes(s):
    """All mesh shapes currently affected by Material bindings in set `s`."""
    meshes = set()
    for entry in materials(s):
        if c.objExists(entry['sg']):
            meshes.update(_sg_meshes(entry['sg']))
    return sorted(meshes)


def scene_shaders(current_set=None):
    """List surface shaders in the scene that are assigned to at least one mesh.

    Groups Brush Studio wrapped SGs back under their original shader so users can
    bind a shader directly into the Materials column in one click.
    """
    bound_sgs = {entry['sg'] for entry in materials(current_set)} if current_set else set()
    grouped = {}
    for sg in c.ls(type='shadingEngine') or []:
        if sg == 'initialParticleSE':
            continue
        ms = _sg_meshes(sg)
        if not ms:
            continue
        canon_sg = _canonical_sg(sg)
        mo = _mat_binding_owner(canon_sg)
        if mo:
            shader = _get(mo, 'bsOrigShader') or canon_sg
        else:
            shader = _sg_surface_shader(canon_sg) or canon_sg
        if not shader or not c.objExists(shader):
            continue
        nt = c.nodeType(shader)
        entry = grouped.get(shader)
        if entry is None:
            entry = {'shader': shader, 'type': nt, 'sgs': set(), 'canon_sgs': set(), 'meshes': set()}
            grouped[shader] = entry
        entry['sgs'].add(sg)
        entry['canon_sgs'].add(canon_sg)
        entry['meshes'].update(ms)
    items = []
    for entry in grouped.values():
        ms = sorted(entry['meshes'])
        csgs = sorted(entry['canon_sgs'])
        items.append({
            'shader': entry['shader'],
            'type': entry['type'],
            'sgs': csgs,
            'meshes': ms,
            'count': len(ms),
            'in_set': sum(1 for g in csgs if g in bound_sgs),
        })
    items.sort(key=lambda r: (r['shader'] in ('lambert1', 'standardSurface1', 'initialShadingGroup'), -r['count'], r['shader'].lower()))
    return items


def shaders_of_meshes(mesh_paths):
    """Return canonical shader names assigned to the given mesh paths."""
    found = []
    seen = set()
    for mp in shapes(mesh_paths):
        for sg in c.listConnections(mp, s=False, d=True, type='shadingEngine') or []:
            canon_sg = _canonical_sg(sg)
            mo = _mat_binding_owner(canon_sg)
            sh = (_get(mo, 'bsOrigShader') if mo else _sg_surface_shader(canon_sg)) or canon_sg
            if sh and sh not in seen:
                seen.add(sh)
                found.append(sh)
    return found


def selected_shader_nodes():
    """Return shader / shadingEngine nodes directly selected in Maya (Hypershade / Outliner)."""
    sel = c.ls(sl=True, long=True) or []
    found = []
    for node in sel:
        if not c.objExists(node):
            continue
        nt = c.nodeType(node)
        if nt == 'shadingEngine':
            if node != 'initialParticleSE':
                found.append(node)
            continue
        if nt in source._SUPPORTED or (c.listConnections(node, s=False, d=True, type='shadingEngine') or []):
            found.append(node)
    return list(dict.fromkeys(found))


def selected_shader_meshes():
    """Backward-compatible helper returning `(shader_nodes, mesh_paths)` for selected shaders."""
    shader_nodes = selected_shader_nodes()
    if not shader_nodes:
        return [], []
    sgs = set()
    for node in shader_nodes:
        if c.nodeType(node) == 'shadingEngine':
            sgs.add(node)
        else:
            sgs.update(c.listConnections(node, s=False, d=True, type='shadingEngine') or [])
            short = node.split('|')[-1]
            for sg in c.ls(type='shadingEngine') or []:
                mo = _mat_binding_owner(sg)
                if mo and _get(mo, 'bsOrigShader') == short:
                    sgs.add(sg)
    meshes = set()
    for sg in sgs:
        meshes.update(_sg_meshes(sg))
    return shader_nodes, sorted(meshes)


def meshes_of_shaders(shader_names):
    """Collect all mesh shapes in the scene assigned to any shader in `shader_names`."""
    wanted = set(shader_names or ())
    if not wanted:
        return []
    meshes = set()
    for entry in scene_shaders():
        if entry['shader'] in wanted:
            meshes.update(entry['meshes'])
    return sorted(meshes)


def members(s):
    return shapes(c.sets(s,query=True) or [])


def _ranges(path,faces):
    start=last=faces[0]
    for f in faces[1:]:
        if f!=last+1:
            yield '%s.f[%d:%d]' % (path,start,last)
            start=f
        last=f
    yield '%s.f[%d:%d]' % (path,start,last)


def slots(path):
    dag = om.MSelectionList().add(path).getDagPath(0)
    engines, ids = om.MFnMesh(dag).getConnectedShaders(dag.instanceNumber())
    if not engines:
        raise ValueError('재질을 먼저 할당하세요. '+path)
    if len(engines)==1:
        return [(om.MFnDependencyNode(engines[0]).name(), [path])]
    groups=defaultdict(list)
    for i, idx in enumerate(ids):
        if idx<0:
            raise ValueError('재질이 없는 면이 있습니다. '+path)
        groups[idx].append(i)
    return [(om.MFnDependencyNode(engines[idx]).name(),list(_ranges(path,ff)))
            for idx,ff in groups.items()]


def _layers(n):
    return c.listConnections(n+'.bsLayers',s=True,d=False,type='network') or []


def _new_layer(n, original):
    info = source.inspect(original)
    owner = c.createNode('network',name='BS_Assignment',skipSelect=True)
    c.connectAttr(owner+'.message',n+'.bsLayers',nextAvailable=True)
    _ref(owner,'bsSource',original)
    label = 'BS_'+re.sub('[^A-Za-z0-9_]','_',info['material'].split('|')[-1])
    mat = source.clone(info,label,owner=owner)
    sg = c.sets(empty=True,renderable=True,noSurfaceShader=True,name=label+'SG')
    _ref(owner,'bsSG',sg)
    _ref(owner,'bsMat',mat)
    _ref(sg,'bsBinding',owner)
    slot = info['slot']
    for attr in ('surfaceShader','volumeShader','displacementShader','aiVolumeShader','aiDisplacementShader'):
        if attr==slot or not c.objExists(original+'.'+attr) or not c.objExists(sg+'.'+attr):
            continue
        src = brush.source(original+'.'+attr)
        if src:
            brush.link(src,sg+'.'+attr)
    brush.link(mat+'.outColor',sg+'.'+slot)
    graph.build(n,mat,sg,slot,owner,unlit=info.get('unlit',False))
    if c.objExists(n+'.PencilEnabled'):
        graph.add_pencil(n,owner)
        if c.objExists(n+'.PencilUnified'):
            unified.register()
            unified.wrap(graph,n,owner)
    if c.objExists(n+'.HighlightEnabled'):
        graph.add_highlight(n,owner,mat,sg)
    if c.objExists(n+'.OutlineEnabled'):
        outline.wrap(graph,n,owner,sg)
    return sg


def enable_pencil(s,on=True):
    """Pencil is a sublayer of Hatch Shadow. Its master remains independent."""
    n=ctrl(s)
    if not c.objExists(n+'.PencilEnabled'):
        if not on:
            return s
        unified.register()
        graph.pencil_setup(n)
        for owner in _layers(n):
            graph.add_pencil(n,owner)
        unify_pencil(s,True)
    c.setAttr(n+'.PencilEnabled',bool(on))
    return s


def unify_pencil(s,on=True):
    # Upgrading an existing 1.7 set is opt-in; opening the panel is read-only.
    n=ctrl(s)
    if not c.objExists(n+'.PencilEnabled'):
        if not on:
            return s
        return enable_pencil(s,True)
    if not c.objExists(n+'.PencilUnified'):
        if not on:
            return s
        unified.register()
        c.addAttr(n,ln='PencilUnified',at='bool',dv=False,keyable=True)
        for owner in _layers(n):
            unified.wrap(graph,n,owner)
    c.setAttr(n+'.PencilUnified',bool(on))
    return s


def pencil_preset(s,name):
    enable_pencil(s,True)
    graph.pencil_preset(ctrl(s),name)
    return s


def enable_outline(s,on=True):
    n=ctrl(s)
    if not c.objExists(n+'.OutlineEnabled'):
        if not on:
            return s
        outline.setup(graph,n)
        for owner,mat in by_setting(s):
            outline.wrap(graph,n,owner,_get(owner,'bsSG'))
    c.setAttr(n+'.OutlineEnabled',bool(on))
    return s


def outline_preset(s,name):
    enable_outline(s,True)
    outline.preset(ctrl(s),name)
    return s


def enable_highlight(s,on=True):
    """Install once per assignment within the same undo operation as the toggle."""
    n=ctrl(s)
    if not c.objExists(n+'.HighlightEnabled'):
        if not on:
            return s
        graph.high_setup(n)
        for owner,mat in by_setting(s):
            graph.add_highlight(n,owner,mat,_get(owner,'bsSG'))
    c.setAttr(n+'.HighlightEnabled',bool(on))
    return s


def pattern(n,key,index):
    if key not in ('HighPattern','HatchPattern','ShadowPattern') or not 0<=index<len(graph.PATTERNS):
        raise ValueError('패턴을 다시 선택하세요.')
    if not c.objExists(n+'.'+key):
        graph.install_patterns(n,_layers(n),key=='HighPattern')
    if index==2 and key!='HighPattern':
        amount=n+('.CrossAmount' if key=='HatchPattern' else '.ShadowCrossAmount')
        if c.getAttr(amount)<=0. and c.getAttr(amount,settable=True):
            c.setAttr(amount,.89)
    c.setAttr(n+'.'+key,index)


def brush_preset(n,name):
    """Apply a Brush Paint preset, lazily upgrading legacy sets when Impasto is used."""
    if name=='Impasto' or any(not c.objExists(n+'.'+k) for k in brush.IMPASTO_CONTROLS):
        graph.install_impasto(n,_layers(n))
    brush.preset(n,name)


def set_impasto_value(n,key,val):
    if key not in brush.IMPASTO_CONTROLS:
        raise ValueError('알 수 없는 임파스토 속성입니다: '+str(key))
    graph.install_impasto(n,_layers(n))
    c.setAttr(n+'.'+key,val)


def set_brush_space(n,index):
    graph.install_impasto(n,_layers(n))
    c.setAttr(n+'.BrushSpace',int(index))


def by_setting(s):
    return [(layer,_get(layer,'bsMat')) for layer in _layers(ctrl(s))]


def clashes(s, paths):
    wanted=set(shapes(paths))
    return {a:sorted(wanted.intersection(members(a))) for a in sets()
            if a!=s and wanted.intersection(members(a))}


def add(s, paths, transfer=False):
    n=ctrl(s)
    wanted=sorted(set(shapes(paths))-set(members(s)))
    if not wanted:
        return s
    for path in wanted:
        if len(c.ls(path,allPaths=True,long=True) or [])>1 or om.MSelectionList().add(path).getDagPath(0).isInstanced():
            raise ValueError('인스턴스를 독립 메시로 바꾼 후 추가해 주세요. '+path)
    for other,overlap in clashes(s,wanted).items():
        if not transfer:
            raise ValueError(title(other)+'에 이미 등록된 메시입니다.')
        remove(other,overlap)
    cache={_get(b,'bsSource'):_get(b,'bsSG') for b in _layers(n) if not _is_material_layer(b)}
    batch=defaultdict(list)
    for path in wanted:
        for group,parts in slots(path):
            if _get(group,'bsBinding'):
                raise ValueError('이미 다른 셋의 재질이 할당되어 있습니다. '+path)
            batch[group].extend(parts)
    for group,parts in batch.items():
        target=cache.get(group) or _new_layer(n,group)
        c.sets(parts,edit=True,forceElement=target)
    c.sets(wanted,edit=True,addElement=s)
    if not set(wanted)<=set(members(s)):
        raise RuntimeError('셋에 메시를 추가하지 못했습니다.')
    return s


class _Rejected(ValueError):
    """A recoverable failure with a known scope. Raised inside an undo chunk."""
    def __init__(self, paths, material, exc):
        self.paths = tuple(paths)
        self.material = material
        super().__init__(str(exc).strip())


def _material_name(sg):
    for attr in ('aiSurfaceShader', 'surfaceShader'):
        plug = sg + '.' + attr
        if c.objExists(plug):
            shader = brush.source(plug)
            if shader:
                return shader.split('.')[0]
    return sg


def _commit(s, n, plan, previous, cache, labels):
    # Resolve all materials before moving even one mesh. A failed material
    # rejects the whole multi-material mesh, never a subset of its faces.
    users = defaultdict(list)
    for path, groups in plan.items():
        for sg, _ in groups:
            users[sg].append(path)
    targets = dict(cache)
    for sg, paths in users.items():
        if sg not in targets:
            try:
                targets[sg] = _new_layer(n, sg)
            except (ValueError, RuntimeError, TypeError) as exc:
                raise _Rejected(paths, labels[sg], exc) from exc
    for path, groups in plan.items():
        material = ''
        try:
            for sg, parts in groups:
                material = labels[sg]
                c.sets(parts, edit=True, forceElement=targets[sg])
            # Verify actual face coverage, including Maya commands that only warn.
            if dict(slots(path)) != {targets[sg]: parts for sg, parts in groups}:
                raise ValueError('재질이 모든 면에 할당되지 않았습니다.')
            if path in previous:
                c.sets(path, edit=True, remove=previous[path])
            c.sets(path, edit=True, addElement=s)
        except (ValueError, RuntimeError, TypeError) as exc:
            raise _Rejected([path], material, exc) from exc
    missing = set(plan)-set(members(s))
    if missing:
        raise _Rejected(missing, '', '셋 멤버 등록에 실패했습니다.')
    for other in {previous[p] for p in plan if p in previous}:
        left = set(members(other)).intersection(plan)
        if left:
            raise _Rejected(left, '', '기존 셋에서 분리하지 못했습니다.')
        _release(ctrl(other))


def add_partial(s, paths, transfer=False):
    """Use one undoable commit for the accepted meshes. Retry only after rollback."""
    n = ctrl(s)
    requested = set(shapes(paths))
    existing = set(members(s))
    wanted = sorted(requested-existing)
    previous = {p: a for a, overlap in clashes(s, wanted).items() for p in overlap}
    old = {other: {_get(o,'bsSG'): _get(o,'bsSource') for o in _layers(ctrl(other)) if not _is_material_layer(o)}
           for other in set(previous.values())}
    cache = {_get(o,'bsSource'): _get(o,'bsSG') for o in _layers(n) if not _is_material_layer(o)}
    labels, invalid, plan, failed = {}, {}, {}, []
    for path in wanted:
        material = ''
        try:
            if om.MSelectionList().add(path).getDagPath(0).isInstanced():
                raise ValueError('인스턴스를 독립 메시로 바꾼 후 추가해 주세요.')
            other = previous.get(path)
            if other and not transfer:
                raise ValueError(title(other)+'에 이미 등록된 메시입니다.')
            groups = []
            for assigned, parts in slots(path):
                group = old.get(other, {}).get(assigned, assigned)
                if not group:
                    raise ValueError('이전 셰이딩 그룹이 삭제되었습니다.')
                if group not in labels:
                    labels[group] = _material_name(group)
                    if _get(group, 'bsBinding'):
                        invalid[group] = '이미 다른 셋의 재질이 할당되어 있습니다.'
                    elif group not in cache:
                        try:
                            source.inspect(group)
                        except (ValueError, RuntimeError, TypeError) as exc:
                            invalid[group] = str(exc).strip()
                material = labels[group]
                if group in invalid:
                    raise ValueError(invalid[group])
                groups.append((group, parts))
            if not groups:
                raise ValueError('할당된 재질이 없습니다.')
            plan[path] = groups
        except (ValueError, RuntimeError, TypeError) as exc:
            failed.append(dict(mesh=path, material=material, reason=str(exc).strip()))
    while plan:
        try:
            edit(_commit, s, n, plan, previous, cache, labels)
            break
        except _Rejected as exc:
            if not exc.paths:
                raise
            for path in exc.paths:
                plan.pop(path)
                failed.append(dict(mesh=path, material=exc.material, reason=str(exc)))
    return dict(set=s, added=list(plan), skipped=sorted(requested & existing),
                failed=sorted(failed, key=lambda r:r['mesh']))


def _owned(n):
    return list(dict.fromkeys(brush.owned(n))) if c.objExists(n+'.members') else []


def _release(n):
    for owner in _layers(n):
        if _is_material_layer(owner):
            continue
        sg=_get(owner,'bsSG')
        if sg and c.sets(sg,q=True):
            continue
        nodes=[x for x in [sg,_get(owner,'bsMat'),*_owned(owner),owner] if x and c.objExists(x)]
        c.delete(list(dict.fromkeys(nodes)))


def remove(s,paths):
    n=ctrl(s)
    wanted=sorted(set(shapes(paths)) & set(members(s)))
    if not wanted:
        return s
    old={_get(b,'bsSG'):_get(b,'bsSource') for b in _layers(n) if not _is_material_layer(b)}
    batch=defaultdict(list)
    for path in wanted:
        for group,parts in slots(path):
            if group not in old:  # respect a new external assignment
                continue
            if not old[group]:
                raise ValueError('이전 셰이딩 그룹이 삭제되어 복원할 수 없습니다. '+group)
            batch[old[group]].extend(parts)
    for group,parts in batch.items():
        c.sets(parts,edit=True,forceElement=group)
    c.sets(wanted,edit=True,remove=s)
    _release(n)
    return s


def delete(s):
    n=ctrl(s)
    remove(s,members(s))
    remove_materials(s,[o for o in material_layers(s)])
    _release(n)
    if _layers(n):
        raise ValueError('셋 밖에서 이 재질을 사용 중입니다. 해당 메시의 재질을 먼저 바꿔 주세요.')
    c.delete(_owned(n)+[n,s])


def _copy(src, dst, keys, prefix=''):
    if not src:
        return
    for k in keys:
        a=src+'.'+k
        b=dst+'.'+prefix+k
        if not c.objExists(a) or not c.objExists(b):
            continue
        v=c.getAttr(a)
        if isinstance(v,list):
            c.setAttr(b,*v[0],type=c.getAttr(b,type=True))
        else:
            c.setAttr(b,v)


def _legacy_style(n,info):
    paint,surf,cast = (info[k] for k in ('brush','hatch','shadow'))
    _copy(paint,n,[*brush.CONTROLS,'Inspect'])
    _copy(info['dabs'],n,['BottomTint','TopTint','LightTint','CavityTint','EdgeTint'])
    if paint:
        old=brush.owned(paint)
        if not any(c.nodeType(x)=='aiCurvature' for x in old):
            for attr in ('Edges','Cavities'):
                c.setAttr(n+'.'+attr,0)
        path=next((c.getAttr(x+'.filename') for x in old if c.objExists(x+'.brushMap')),None)
        if path and Path(path).is_file():
            graph.object_map(n,path)
            _copy(paint,n,['MapMix'])
    for node,prefix in [(surf,''),(cast,'Shadow')]:
        _copy(node,n,[*hatch.controls,'HatchSpace','HatchInspect','InkColor'],prefix)
        if node and info['lines']:
            c.setAttr(n+('.ShadowUnit' if prefix else '.HatchUnit'),c.getAttr(info['lines']+'.BrushUnit'))
    _copy(cast,n,[*hatch.shadow_controls,'CastEdge'])
    for field,node in zip(FLAGS,(paint,surf,cast)):
        c.setAttr(n+'.'+field,bool(node))


def legacy():
    existing = {m for s in sets() for m in members(s)}
    found={}
    cache={}
    for path in c.ls(type='mesh',long=True,noIntermediate=True) or []:
        if path in existing:
            continue
        try:
            groups=slots(path)
            values=[]
            for sg,_ in groups:
                if sg not in cache:
                    cache[sg]=source.inspect(sg) if not _get(sg,'bsBinding') else None
                info=cache[sg]
                if info and any(info[k] for k in ('brush','hatch','shadow')):
                    values.append(info)
        except ValueError:
            continue
        if not values:
            continue
        info=values[0]
        key=tuple(info[k] for k in ('brush','hatch','shadow'))
        if len(values)!=len(groups) or any(tuple(i[k] for k in ('brush','hatch','shadow'))!=key for i in values):
            continue
        found.setdefault(key,(info,[]))[1].append(path)
    return list(found.values())


def convert(studio=None):
    groups=legacy()
    if not groups:
        raise ValueError('가져올 기존 효과가 없습니다. 왼쪽 + 버튼으로 셋을 만들 수 있습니다.')
    output=[]
    for info,paths in sorted(groups,key=lambda r: not bool(r[0]['brush'])):
        name = 'main_set' if info['brush'] else 'shadow_set' if info['shadow'] else 'hatch_set'
        s=create(unique(name,studio=studio),info['light'],studio=studio)
        _legacy_style(ctrl(s),info)
        add(s,paths)
        output.append(s)
    return output


def pigments(s):
    """Return the paint input, including read-only texture-driven pigment."""
    items = []
    for owner,mat in by_setting(s):
        for node in _owned(owner):
            if c.nodeType(node)=='aiOslShader' and c.objExists(node+'.Pigment'):
                items.append((mat or node, node+'.Pigment'))
    return sorted(items)


def bake(s,shape,folder,resolution=1024):
    from tempfile import mkdtemp
    if shape not in members(s) or not c.polyEvaluate(shape,uvcoord=True):
        raise ValueError('이 셋에서 UV가 있는 메시 하나를 선택하세요.')
    if c.getAttr('defaultRenderGlobals.currentRenderer')!='arnold':
        raise ValueError('렌더러를 Arnold로 변경하세요.')
    managed = {_get(o,'bsSG') for o in _layers(ctrl(s))}
    if not all(sg in managed for sg,_ in slots(shape)):
        raise ValueError('메시의 모든 면에 이 셋의 재질을 적용하세요.')
    n=ctrl(s)
    targets={'BrushEnabled':True,'HatchEnabled':False,'ShadowEnabled':False,'Inspect':1}
    if c.objExists(n+'.HighlightEnabled'):
        targets['HighlightEnabled']=False
    old={key:c.getAttr(n+'.'+key) for key in targets}
    for key in old:
        if not c.getAttr(n+'.'+key,settable=True) or brush.source(n+'.'+key):
            raise ValueError('잠금 또는 애니메이션 연결을 확인하세요. '+key)
    path=Path(mkdtemp(prefix='SetsNormal_',dir=str(folder)))
    sel=c.ls(sl=True,long=True) or []
    try:
        for key,value in targets.items():
            c.setAttr(n+'.'+key,value)
        c.select(shape,r=True)
        c.arnoldRenderToTexture(folder=path.as_posix(),resolution=resolution,aa_samples=2,
            extend_edges=True,filter='gaussian',filter_width=1.5,enable_aovs=False)
    finally:
        for key,value in old.items():
            c.setAttr(n+'.'+key,value)
        if sel:
            c.select(sel,replace=True,noExpand=True)
        else:
            c.select(clear=True)
    files=[p for p in path.rglob('*.exr') if p.stat().st_size]
    if len(files)!=1:
        raise RuntimeError('노멀 EXR 출력을 확인하세요. '+str(path))
    return files[0]


def unique_numbered(prefix='brushstudio'):
    """Generate a unique zero-padded set name like brushstudio01, brushstudio02, ..."""
    names = {title(s) for s in sets()}
    i = 1
    while f'{prefix}{i:02d}' in names:
        i += 1
    return f'{prefix}{i:02d}'


def is_set_enabled(s):
    """Return True unless the set was muted via the master checkbox in the list window."""
    if not s or not c.objExists(s):
        return False
    try:
        n = ctrl(s)
    except Exception:
        return False
    plug = n + '.bsSetDisabled'
    return not (c.objExists(plug) and bool(c.getAttr(plug)))


def clear_set_disabled(n):
    """Clear the muted flag when any effect switch is manually turned ON."""
    if n and c.objExists(n + '.bsSetDisabled') and c.getAttr(n + '.bsSetDisabled'):
        c.setAttr(n + '.bsSetDisabled', False)


def set_enabled(s, on=True):
    """Toggle a Brush Studio set ON/OFF while preserving its sub-effect switches."""
    n = ctrl(s)
    if not c.objExists(n + '.bsSetDisabled'):
        c.addAttr(n, ln='bsSetDisabled', at='bool', dv=False, hidden=True)
    if not c.objExists(n + '.bsSavedSwitches'):
        c.addAttr(n, ln='bsSavedSwitches', at='long', dv=0, hidden=True)
    on = bool(on)
    if not on:
        mask = 0
        for i, flag in enumerate(FLAGS):
            plug = n + '.' + flag
            if c.objExists(plug) and c.getAttr(plug):
                mask |= (1 << i)
                c.setAttr(plug, False)
        c.setAttr(n + '.bsSavedSwitches', mask)
        c.setAttr(n + '.bsSetDisabled', True)
    else:
        mask = int(c.getAttr(n + '.bsSavedSwitches')) if c.objExists(n + '.bsSavedSwitches') else 0
        c.setAttr(n + '.bsSetDisabled', False)
        for i, flag in enumerate(FLAGS):
            if mask & (1 << i):
                if flag == 'HighlightEnabled':
                    enable_highlight(s, True)
                elif c.objExists(n + '.' + flag):
                    c.setAttr(n + '.' + flag, True)
    return s