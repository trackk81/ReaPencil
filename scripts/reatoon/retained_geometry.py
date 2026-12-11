"""Camera-independent edge candidates for the retained GPU viewport.

Topology and static feature eligibility are prepared on geometry/style changes.
The draw shader evaluates front/back facing from current camera uniforms.
"""
import numpy as np
from .gpu_topology import prepare

FEATURES=('wireframe','open_edges','outline','crease','material_boundaries','hard_edges','selected_edges','crease_edges')
class UnsupportedRetained(ValueError):
    """Use the complete legacy GPU viewport for this topology or style."""


def _is_uniform_scale(m3):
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


def prepare_retained_topology(mesh):
    """Pure-NumPy (GIL-releasing) topology + triangle-edge incidence preparation."""
    p = mesh.get('_gpu_topology')
    if p is None:
        p = prepare(mesh)
        mesh['_gpu_topology'] = p
    if 'retained_incidence' not in p:
        num_edges = len(p['pairs']) + len(p['diagonal_pairs'])
        locations = p['outline_indices'].reshape(-1)
        counts = np.bincount(locations, minlength=num_edges).astype(np.int32)
        tri_ids = np.repeat(np.arange(len(p['triangles']), dtype=np.int32), 3)
        first_tri = np.full(num_edges, -1, np.int32)
        second_tri = np.full(num_edges, -1, np.int32)
        second_tri[locations] = tri_ids
        first_tri[locations[::-1]] = tri_ids[::-1]
        nm_tri = None
        if num_edges and int(counts.max()) > 2:
            nm_mask = counts[locations] > 2
            nm_loc = locations[nm_mask]
            nm_tid = tri_ids[nm_mask]
            nm_ord = np.argsort(nm_loc, kind='stable')
            nm_sorted_loc = nm_loc[nm_ord]
            nm_sorted_tid = nm_tid[nm_ord]
            nm_edges = np.flatnonzero(counts > 2)
            nm_starts = np.searchsorted(nm_sorted_loc, nm_edges)
            nm_ends = np.searchsorted(nm_sorted_loc, nm_edges, side='right')
            nm_tri = (nm_edges, nm_starts, nm_ends, nm_sorted_tid)
        p['retained_incidence'] = (counts, first_tri, second_tri, nm_tri)
    verts_obj = mesh.get('vertices')
    if verts_obj is not None:
        cached_n = p.get('retained_normals')
        if cached_n is None or cached_n[0] != id(verts_obj):
            counts, first_tri, second_tri, _ = p['retained_incidence']
            num_edges = len(counts)
            v = np.asarray(verts_obj, np.float64)
            tri = p['triangles']
            a = v[tri[:, 0]]
            normals = np.cross(v[tri[:, 1]] - a, v[tri[:, 2]] - a)
            nonmanifold = np.r_[p['counts'] > 2, np.zeros(len(p['diagonal_pairs']), bool)] | (counts > 2)
            raw_normals = normals.copy() if np.any(nonmanifold) else None
            origins = a if raw_normals is not None else None
            norm = np.linalg.norm(normals, axis=1)
            normals /= np.maximum(norm[:, None], 1e-30)
            plane0 = np.zeros((num_edges, 3), np.float64)
            plane1 = np.zeros((num_edges, 3), np.float64)
            present = counts > 0; plane0[present] = normals[first_tri[present]]
            present1 = counts > 1; plane1[present1] = normals[second_tri[present1]]
            dots = np.einsum('ij,ij->i', plane0, plane1)
            p['retained_normals'] = (id(verts_obj), plane0.astype(np.float32), plane1.astype(np.float32), dots, raw_normals, origins)
    return p


def candidates(mesh,face_styles,styles,selected_edges=None,cache=None,defer_nonmanifold=False):
    if cache is not None:
        if 'rigid_template' in cache and 'evaluate_rigid' in cache:
            if not mesh.get('_deformable', True):
                data=cache['rigid_template']
                cur_m=mesh.get('_world_matrix')
                if cur_m is not None and (not data['needs_uniform_scale'] or _is_uniform_scale(cur_m[:3,:3])):
                    cache['evaluate_rigid'](mesh,data)
                    return data
            cache.pop('rigid_template',None)
            if mesh.get('_deformable', True):
                # The rigid template omitted flat silhouette-only edges. An edit may
                # fold or flatten them, so reselect from current geometry on each
                # update instead of switching to an all-edges deformation template.
                cache['reselect_edited_edges']=True
            mesh['_has_rigid_edge_template']=False
        if 'crease_template' in cache and 'evaluate_crease' in cache:
            data=cache['crease_template'];cache['evaluate_crease'](mesh,data)
            return data
        if 'evaluate' in cache and 'template' in cache:
            data=cache['template'];cache['evaluate'](mesh,data)
            return data
    p=(cache.get('topology') if cache is not None else None) or mesh.get('_gpu_topology')
    if p is None:
        p=prepare(mesh)
    if cache is not None and 'topology' not in cache:
        cache['topology']=p
    v=np.asarray(mesh['vertices'],np.float64)
    n=len(p['pairs']);pairs=np.concatenate((p['pairs'],p['diagonal_pairs']))
    num_edges=len(pairs)
    incidence=p.get('retained_incidence')
    if incidence is None:
        locations=p['outline_indices'].reshape(-1)
        counts=np.bincount(locations,minlength=num_edges).astype(np.int32)
        tri_ids=np.repeat(np.arange(len(p['triangles']),dtype=np.int32),3)
        first_tri=np.full(num_edges,-1,np.int32)
        second_tri=np.full(num_edges,-1,np.int32)
        second_tri[locations]=tri_ids
        first_tri[locations[::-1]]=tri_ids[::-1]
        nm_tri=None
        if num_edges and int(counts.max())>2:
            nm_mask=counts[locations]>2
            nm_loc=locations[nm_mask]
            nm_tid=tri_ids[nm_mask]
            nm_ord=np.argsort(nm_loc,kind='stable')
            nm_sorted_loc=nm_loc[nm_ord]
            nm_sorted_tid=nm_tid[nm_ord]
            nm_edges=np.flatnonzero(counts>2)
            nm_starts=np.searchsorted(nm_sorted_loc,nm_edges)
            nm_ends=np.searchsorted(nm_sorted_loc,nm_edges,side='right')
            nm_tri=(nm_edges,nm_starts,nm_ends,nm_sorted_tid)
        incidence=p['retained_incidence']=(counts,first_tri,second_tri,nm_tri)
    counts,first_tri,second_tri,nm_tri=incidence
    # Non-manifold adjacency is handled explicitly by the existing GPU path;
    # never silently treat an arbitrary number of incident faces as two faces.
    nonmanifold=np.r_[p['counts']>2,np.zeros(len(p['diagonal_pairs']),bool)]|(counts>2)
    if np.any(nonmanifold) and not defer_nonmanifold:
        raise UnsupportedRetained('Retained edge shader requires at most two incident triangles (polygon maximum %d, triangle maximum %d)'%(p['counts'].max(),counts.max()))
    tri=p['triangles']
    cached_n=p.get('retained_normals')
    if cached_n is not None and cached_n[0]==id(mesh['vertices']):
        _,plane0,plane1,pre_dots,raw_normals,a=cached_n
        if raw_normals is None and defer_nonmanifold and np.any(nonmanifold):
            a=v[tri[:,0]];raw_normals=np.cross(v[tri[:,1]]-a,v[tri[:,2]]-a)
    else:
        a=v[tri[:,0]];normals=np.cross(v[tri[:,1]]-a,v[tri[:,2]]-a)
        raw_normals=normals.copy() if defer_nonmanifold and np.any(nonmanifold) else None
        norm=np.linalg.norm(normals,axis=1);normals/=np.maximum(norm[:,None],1e-30)
        # Maya can omit degenerate source polygons from its triangulation. Their
        # incidence contributes no front-facing triangle, as in the OpenCL path.
        plane0=np.zeros((num_edges,3),np.float64);plane1=np.zeros((num_edges,3),np.float64)
        present=counts>0;plane0[present]=normals[first_tri[present]]
        present1=counts>1;plane1[present1]=normals[second_tri[present1]]
        pre_dots=None
    fs=np.asarray(face_styles,np.int32)
    if len(fs) and int(fs.min())==int(fs.max()):
        val=int(fs[0])
        own=np.full(n,val if val>=0 else 2147483647,np.int32)
    else:
        adjacent=fs[p['owners']];adjacent=np.where(adjacent<0,2147483647,adjacent)
        own=np.minimum.reduceat(adjacent,p['starts'])
    selected=np.full(n,-3 if selected_edges is None else -2,np.int32)
    if selected_edges:
        keys=(p['pairs'][:,0].astype(np.uint64)<<np.uint64(32))|p['pairs'][:,1].astype(np.uint64)
        for style,edges in selected_edges.items():
            if not len(edges):continue
            edges=np.sort(np.asarray(edges,np.uint64),axis=1)
            q=(edges[:,0]<<np.uint64(32))|edges[:,1];indices=np.searchsorted(keys,q)
            valid=indices<len(keys);valid[valid]=keys[indices[valid]]==q[valid];indices=indices[valid]
            selected[indices]=np.where(selected[indices]<0,style,np.minimum(selected[indices],style))
    own=np.minimum(own,np.where(selected>=0,selected,2147483647))
    own[own==2147483647]=-1
    owners=np.r_[own,fs[p['diagonal_faces']]]
    features=np.r_[np.array([sum(1<<i for i,k in enumerate(FEATURES) if s.get(k,False)) for s in styles],np.int32),0]
    enabled=features[owners]
    meta=(p['metadata']&~64)|np.where(selected==-3,p['metadata']&64,np.where(selected==own,64,0))
    static=np.zeros(num_edges,np.int32)
    static[:n]=(enabled[:n]&1)|np.where(p['counts']==1,enabled[:n]&2,0)|(meta&enabled[:n])
    has_crease_style=any(s.get('crease') for s in styles)
    wm=mesh.get('_world_matrix')
    rigid_scale_ok=(wm is not None and abs(float(np.linalg.det(wm[:3,:3])))>1e-12
                    and (not has_crease_style or _is_uniform_scale(wm[:3,:3])))
    want_rigid=(cache is not None and 'evaluate_rigid' in cache and not mesh.get('_deformable',True)
                and not np.any(nonmanifold) and not mesh.get('alpha_boundary') and not mesh.get('_surface_strokes')
                and rigid_scale_ok)
    # Direct point animation used rigid flat-edge pruning on a fresh export.
    # Re-evaluate that selection as its points move.
    use_deform_template=cache is not None and not (cache.get('reselect_edited_edges') or mesh.get('_animated_tweaks'))
    want_crease_tpl=(not want_rigid and use_deform_template and 'evaluate_crease' in cache
                     and not np.any(nonmanifold) and has_crease_style
                     and all(s.get('outline') for s in styles if s.get('crease')))
    static_base=static.copy() if want_crease_tpl else None
    if np.any(enabled[:n]&8) and not want_crease_tpl:
        fc=p['face_counts'];flat=p['flat']
        uniform_k=int(fc[0]) if len(fc) and len(flat)==len(fc)*int(fc[0]) and np.all(fc==fc[0]) else 0
        if uniform_k==4:
            q=flat.reshape(-1,4)
            # Exact Newell identity for quads: (v2-v0) x (v3-v1) == sum(v_i x v_{i+1})
            fn=np.cross(v[q[:,2]]-v[q[:,0]],v[q[:,3]]-v[q[:,1]])
        elif uniform_k==3:
            t=flat.reshape(-1,3)
            fn=np.cross(v[t[:,1]]-v[t[:,0]],v[t[:,2]]-v[t[:,0]])
        else:
            pv=v[flat];following=np.arange(len(pv))+1;following[np.cumsum(fc)-1]=p['face_starts']
            fn=np.add.reduceat(np.cross(pv,pv[following]),p['face_starts'])
        fn/=np.maximum(np.linalg.norm(fn,axis=1)[:,None],1e-30)
        if n and int(p['counts'].max())<=2:
            two=p['counts']==2
            minimum=np.ones(n,np.float64)
            s2=p['starts'][two]
            minimum[two]=np.einsum('ij,ij->i',fn[p['owners'][s2]],fn[p['owners'][s2+1]])
        else:
            first=fn[p['owners'][p['starts']]]
            dot=np.einsum('ij,ij->i',np.repeat(first,p['counts'],axis=0),fn[p['owners']])
            minimum=np.minimum.reduceat(dot,p['starts'])
        crease=np.r_[np.cos(np.radians([s.get('crease_angle',45.) for s in styles])),1.]
        angle_mask=(p['counts']>1)&(minimum<crease[own]-1e-8)
        if any(s.get('crease_angle_max',180.)<180. for s in styles):
            upper=np.r_[np.cos(np.radians([s.get('crease_angle_max',180.) for s in styles])),-1.]
            angle_mask &= minimum>=upper[own]-1e-8
        static[:n]|=np.where(angle_mask,enabled[:n]&8,0)
    dynamic=((enabled&4)!=0)&np.r_[p['counts']>1,np.ones(len(p['diagonal_pairs']),bool)]
    # Preserve the complete arbitrary-incidence silhouette rule, without making
    # one exceptional edge send the whole city through per-frame GPU readback.
    # Static features need no camera classification. Only dynamic exceptional
    # edges are deferred; each remains one stroke, never duplicated face pairs.
    deferred=None
    special=(owners>=0)&(static==0)&dynamic&nonmanifold&(counts>0)
    if defer_nonmanifold and np.any(special):
        ids=np.flatnonzero(special)
        nm_lookup={}
        if nm_tri is not None:
            nm_edges,nm_starts,nm_ends,nm_sorted_tid=nm_tri
            nm_lookup={int(e):(int(s),int(en)) for e,s,en in zip(nm_edges,nm_starts,nm_ends)}
        ranges=[]
        for i in ids:
            ii=int(i)
            if ii in nm_lookup:
                s,en=nm_lookup[ii];ranges.append(nm_sorted_tid[s:en])
            elif counts[ii]==1:
                ranges.append(np.array([first_tri[ii]],np.int32))
            else:
                ranges.append(np.array([first_tri[ii],second_tri[ii]],np.int32))
        sizes=np.array([len(r) for r in ranges],np.int32)
        rows=np.concatenate(ranges)
        deferred=dict(points=np.ascontiguousarray(v[pairs[ids]]),owners=owners[ids],
            normal0=plane0[ids],normal1=plane1[ids],normals=raw_normals[rows],origins=a[rows],
            starts=np.cumsum(sizes)-sizes,counts=sizes,
            polygon_counts=np.r_[p['counts'],np.full(len(p['diagonal_pairs']),2,np.int32)][ids],
            diagonal=ids>=n,edge_ids=ids)
    if defer_nonmanifold:dynamic[nonmanifold&(static==0)]=False
    if want_crease_tpl:
        keep=(owners>=0)&((static_base!=0)|dynamic)
        present=counts>0;present1=counts>1
        triangles=np.full((num_edges,6),-1,np.int32)
        triangles[present,:3]=tri[first_tri[present]]
        triangles[present1,3:]=tri[second_tri[present1]]
        poly_faces=np.full((num_edges,2),-1,np.int32)
        if n:
            two=p['counts']==2
            if np.any(two):
                s2=p['starts'][two]
                poly_faces[:n][two,0]=p['owners'][s2]
                poly_faces[:n][two,1]=p['owners'][s2+1]
        crease_elig=np.zeros(num_edges,np.uint8)
        if n:
            crease_elig[:n]=(((enabled[:n]&8)!=0)&(p['counts']==2)).astype(np.uint8)
        size=int(keep.sum())
        data=dict(
            points=np.empty((size,2,3),np.float64),
            parameters=np.zeros((size,2,4),np.float32),
            topology10=np.ascontiguousarray(np.c_[pairs,triangles,poly_faces][keep],np.int32),
            static_base=np.ascontiguousarray(static_base[keep],np.int32),
            crease_eligible=np.ascontiguousarray(crease_elig[keep],np.uint8),
            owners=np.ascontiguousarray(owners[keep],np.int32),
            cos_min=np.ascontiguousarray([np.cos(np.radians(s.get('crease_angle',45.)))-1e-8 for s in styles],np.float64),
            cos_max=np.ascontiguousarray([(np.cos(np.radians(s.get('crease_angle_max',180.)))-1e-8) if s.get('crease_angle_max',180.)<180. else -2.0 for s in styles],np.float64),
            face_starts=np.ascontiguousarray(p['face_starts'],np.int32),
            face_counts=np.ascontiguousarray(p['face_counts'],np.int32),
            face_flat=np.ascontiguousarray(p['flat'],np.int32),
            dynamic=np.empty(size,np.bool_),
            static_flags=np.empty(size,np.int32),
            outline_eligible=(counts[keep]>1),
            edge_ids=np.flatnonzero(keep),
            deferred=None)
        data['normal0']=data['parameters'][:,0,:3];data['normal1']=data['parameters'][:,1,:3]
        cache['crease_template']=data;cache['evaluate_crease'](mesh,data)
        return data
    if not want_rigid and use_deform_template and 'evaluate' in cache and not np.any(nonmanifold) and not has_crease_style:
        keep=(owners>=0)&((static!=0)|dynamic)
        present=counts>0;present1=counts>1
        triangles=np.full((num_edges,6),-1,np.int32)
        triangles[present,:3]=tri[first_tri[present]]
        triangles[present1,3:]=tri[second_tri[present1]]
        size=int(keep.sum())
        data=dict(points=np.empty((size,2,3),np.float64),parameters=np.zeros((size,2,4),np.float32),
            topology=np.ascontiguousarray(np.c_[pairs,triangles][keep],np.int32),owners=owners[keep],dynamic=(static[keep]==0),static_flags=static[keep],outline_eligible=(counts[keep]>1),edge_ids=np.flatnonzero(keep))
        data['normal0']=data['parameters'][:,0,:3];data['normal1']=data['parameters'][:,1,:3]
        cache['template']=data;cache['evaluate'](mesh,data)
        return data
    # Drop mathematically coplanar polygon edges (<0.01 deg) and nearly flat
    # internal quad-triangulation diagonals (<0.5 deg) from dynamic silhouette
    # candidates; static edges (hard/open/crease/material) are never pruned.
    if np.any(dynamic):
        dyn_ids = np.flatnonzero(dynamic)
        dots = pre_dots[dyn_ids] if pre_dots is not None else np.einsum('ij,ij->i', plane0[dyn_ids], plane1[dyn_ids])
        is_diag = dyn_ids >= n
        # 0.9999619 = cos(0.5 deg) for internal quad diagonals; 0.99999998 = cos(0.01 deg) for real edges
        flat = np.where(is_diag, dots >= 0.9999619, dots >= 0.99999998)
        dynamic[dyn_ids[flat]] = False
    keep=(owners>=0)&((static!=0)|dynamic)
    pts=np.ascontiguousarray(v[pairs[keep]],np.float64)
    n0=plane0[keep];n1=plane1[keep]
    own_k=owners[keep];dyn_k=(static[keep]==0);sf_k=static[keep];oe_k=(counts[keep]>1);eids_k=np.flatnonzero(keep)
    if want_rigid:
        mat=mesh['_world_matrix']
        m3=mat[:3,:3]
        det=float(np.linalg.det(m3))
        if abs(det)>1e-12 and (not has_crease_style or _is_uniform_scale(m3)):
            inv3=np.linalg.inv(m3)
            # Axis-wise contractions keep these three-component transforms out of
            # Maya NumPy's threaded GEMM when several meshes are processed together.
            local_pts=np.ascontiguousarray(np.einsum('...i,ij->...j', pts-mat[3,:3], inv3, optimize=False),np.float64)
            sign=-1.0 if det<0.0 else 1.0
            m3t=m3.T*sign
            ln0=np.einsum('ij,jk->ik', n0.astype(np.float64, copy=False), m3t, optimize=False)
            ln0_len=np.linalg.norm(ln0,axis=1,keepdims=True)
            ln0=np.where(ln0_len>1e-12,ln0/np.maximum(ln0_len,1e-30),0.0)
            ln1=np.einsum('ij,jk->ik', n1.astype(np.float64, copy=False), m3t, optimize=False)
            ln1_len=np.linalg.norm(ln1,axis=1,keepdims=True)
            ln1=np.where(ln1_len>1e-12,ln1/np.maximum(ln1_len,1e-30),0.0)
            size=len(own_k)
            local_params=np.zeros((size,2,4),np.float32)
            local_params[:,0,:3]=ln0;local_params[:,1,:3]=ln1
            params=np.zeros((size,2,4),np.float32)
            params[:,0,:3]=n0;params[:,1,:3]=n1
            data=dict(points=pts,parameters=params,local_points=local_pts,local_params=local_params,
                      owners=own_k,dynamic=dyn_k,static_flags=sf_k,outline_eligible=oe_k,edge_ids=eids_k,
                      deferred=None,needs_uniform_scale=has_crease_style)
            data['normal0']=params[:,0,:3];data['normal1']=params[:,1,:3]
            cache['rigid_template']=data
            mesh['_has_rigid_edge_template']=True
            mesh['_rigid_needs_uniform_scale']=has_crease_style
            return data
    return dict(points=pts,owners=own_k,normal0=n0,normal1=n1,dynamic=dyn_k,
                static_flags=sf_k,outline_eligible=oe_k,edge_ids=eids_k,deferred=deferred)


def deferred_camera_mask(data,camera):
    """Exact existing OpenCL front-count predicate for exceptional edges only."""
    eye=np.asarray(camera['position'],np.float64)
    if camera.get('projection')=='orthographic':
        direction=eye-np.asarray(camera['target'],np.float64)
        direction/=max(np.linalg.norm(direction),1e-30)
    else:direction=eye-data['origins']
    products=data['normals']*direction
    front=((products[:,0]+products[:,1])+products[:,2])>0
    total=np.add.reduceat(front.astype(np.int32),data['starts'])
    return np.where(data['diagonal'],total==1,(total>0)&(total<data['polygon_counts']))


def camera_mask(data,camera):
    """CPU oracle for shader tests; the interactive path uses GPU uniforms."""
    eye=np.asarray(camera['position'],np.float64)
    direction=(eye-np.asarray(camera['target']) if camera.get('projection')=='orthographic'
               else eye-data['points'][:,0])
    a=np.sum(data['normal0']*direction,axis=-1)>0
    b=np.sum(data['normal1']*direction,axis=-1)>0
    return ~data['dynamic']|(a!=b)
