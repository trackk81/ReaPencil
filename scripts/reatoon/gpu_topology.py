"""Bulk topology preparation; all animated geometric tests stay on the GPU."""
import numpy as np


def prepare(mesh):
    faces=mesh['faces']
    if isinstance(faces,np.ndarray) and faces.ndim==2:
        num_faces,k=faces.shape
        counts=np.full(num_faces,k,np.int64)
        flat=np.asarray(faces,np.int32).reshape(-1)
        uniform_k=k
    elif hasattr(faces,'flat_indices') and hasattr(faces,'counts'):
        counts=np.asarray(faces.counts,np.int64)
        flat=np.asarray(faces.flat_indices,np.int32)
        uniform_k=int(counts[0]) if len(counts) and np.all(counts==counts[0]) else 0
    else:
        counts=np.asarray([len(face) for face in faces],np.int64)
        try:flat=np.asarray(faces,np.int32).reshape(-1)
        except ValueError:flat=np.concatenate(faces).astype(np.int32)
        uniform_k=int(counts[0]) if len(counts) and np.all(counts==counts[0]) else 0
    if not len(counts) or np.any(counts<3):raise ValueError('GPU mesh requires polygon faces')
    starts=np.cumsum(counts)-counts
    if uniform_k:
        f2=flat.reshape(-1,uniform_k)
        nxt=np.roll(f2,-1,axis=1).reshape(-1)
    else:
        following=np.arange(len(flat))+1;following[np.cumsum(counts)-1]=starts
        nxt=flat[following]
    lower=np.minimum(flat,nxt);upper=np.maximum(flat,nxt)
    max_v=int(upper.max()) if len(upper) else 0
    use_u32=max_v<65536 and len(mesh.get('vertices',()))<65536
    if use_u32:
        codes=(lower.astype(np.uint32)<<np.uint32(16))|upper.astype(np.uint32)
    else:
        codes=(lower.astype(np.uint64)<<np.uint64(32))|upper.astype(np.uint64)
    order=np.argsort(codes,kind='stable');sorted_codes=codes[order]
    first=np.r_[0,np.flatnonzero(sorted_codes[1:]!=sorted_codes[:-1])+1]
    keys=sorted_codes[first];edge_counts=np.diff(np.r_[first,len(codes)])
    owners=np.repeat(np.arange(len(counts),dtype=np.int32),counts)[order]
    raw_mids=mesh.get('material_ids')
    if raw_mids is None:
        material=np.zeros(len(keys),bool)
    else:
        mids_arr=np.asarray(raw_mids,np.int32)
        if len(mids_arr) and int(mids_arr.min())==int(mids_arr.max()):
            material=np.zeros(len(keys),bool)
        else:
            material_ids=mids_arr[owners]
            material=np.minimum.reduceat(material_ids,first)!=np.maximum.reduceat(material_ids,first)
    def marked(name):
        entries=mesh.get(name,[])
        if not len(entries):return np.zeros(len(keys),bool)
        rows=np.sort(np.asarray(entries,np.uint32 if use_u32 else np.uint64).reshape(-1,2),axis=1)
        if use_u32:
            if len(rows) and int(rows.max())>=65536:
                keys64=(keys.astype(np.uint64)>>np.uint64(16))<<np.uint64(32)|(keys.astype(np.uint64)&np.uint64(0xffff))
                rows64=np.sort(np.asarray(entries,np.uint64).reshape(-1,2),axis=1)
                return np.isin(keys64,(rows64[:,0]<<np.uint64(32))|rows64[:,1])
            q=(rows[:,0]<<np.uint32(16))|rows[:,1]
        else:
            q=(rows[:,0]<<np.uint64(32))|rows[:,1]
        idx=np.searchsorted(keys,q)
        ok=idx<len(keys);ok[ok]=keys[idx[ok]]==q[ok]
        out=np.zeros(len(keys),bool);out[idx[ok]]=True
        return out
    if use_u32:
        pairs=np.column_stack((keys>>np.uint32(16),keys&np.uint32(0xffff))).astype(np.int32)
    else:
        pairs=np.column_stack((keys>>np.uint64(32),keys&np.uint64(0xffffffff))).astype(np.int32)
    triangles=mesh.get('triangles');triangle_faces=mesh.get('triangle_faces')
    if triangles is None:
        triangles=[];triangle_faces=[]
        for face_id,face in enumerate(faces):
            for corner in range(1,len(face)-1):
                triangles.append([face[0],face[corner],face[corner+1]]);triangle_faces.append(face_id)
    triangles=np.asarray(triangles,np.int32).reshape(-1,3)
    triangle_faces=np.asarray(triangle_faces,np.int32)
    n_tris=len(triangles)
    t0,t1,t2=triangles[:,0],triangles[:,1],triangles[:,2]
    key_dtype=np.uint32 if use_u32 else np.uint64
    shift=np.uint32(16) if use_u32 else np.uint64(32)
    mask=np.uint32(0xffff) if use_u32 else np.uint64(0xffffffff)
    ea=np.empty(n_tris*3,dtype=key_dtype)
    eb=np.empty(n_tris*3,dtype=key_dtype)
    ea[0::3]=t0;eb[0::3]=t1
    ea[1::3]=t1;eb[1::3]=t2
    ea[2::3]=t2;eb[2::3]=t0
    triangle_keys=(np.minimum(ea,eb)<<shift)|np.maximum(ea,eb)
    # Fast O(N) path for pure-quad meshes (e.g. subdivided smooth meshes): match
    # each triangle edge directly against its owning quad's 4 outer edges without
    # binary-searching 3*T triangle edges or sorting T diagonal half-edges.
    quad_fast=False
    if uniform_k==4 and n_tris==2*len(counts):
        face_arange=np.arange(len(counts),dtype=np.int32)
        if np.array_equal(triangle_faces[0::2],face_arange) and np.array_equal(triangle_faces[1::2],face_arange):
            edge_of_half=np.empty(len(codes),dtype=np.int32)
            edge_of_half[order]=np.repeat(np.arange(len(keys),dtype=np.int32),edge_counts)
            q_codes=codes.reshape(-1,4);q_edges=edge_of_half.reshape(-1,4)
            tk6=triangle_keys.reshape(-1,6)
            loc6=np.full((len(counts),6),-1,dtype=np.int32)
            for c in range(4):
                loc6=np.where(tk6==q_codes[:,c:c+1],q_edges[:,c:c+1],loc6)
            unmatched=loc6<0
            if np.all(unmatched.sum(axis=1)==2):
                d_idx=np.flatnonzero(unmatched.reshape(-1))
                d0=triangle_keys[d_idx[0::2]];d1=triangle_keys[d_idx[1::2]]
                if np.array_equal(d0,d1):
                    idx=np.searchsorted(keys,d0)
                    in_keys=idx<len(keys)
                    in_keys[in_keys]=keys[idx[in_keys]]==d0[in_keys]
                    keep=~in_keys
                    dkeys=d0[keep];dfaces=face_arange[keep]
                    diag_edge_ids=np.empty(len(counts),dtype=np.int32)
                    diag_edge_ids[in_keys]=idx[in_keys]
                    diag_edge_ids[keep]=len(keys)+np.arange(len(dkeys),dtype=np.int32)
                    locations=loc6.reshape(-1)
                    locations[d_idx]=np.repeat(diag_edge_ids,2)
                    if len(dkeys):
                        dpairs=np.column_stack((dkeys>>shift,dkeys&mask)).astype(np.int32)
                    else:
                        dpairs=np.empty((0,2),np.int32)
                    quad_fast=True
    if not quad_fast:
        locations=np.searchsorted(keys,triangle_keys)
        original=locations<len(keys)
        original[original]=keys[locations[original]]==triangle_keys[original]
        diagonal_indices=np.flatnonzero(~original)
        diagonal_faces=triangle_faces[diagonal_indices//3]
        diagonal_keys=triangle_keys[diagonal_indices]
        # Group a diagonal by both endpoints AND its polygon owner. Coincident
        # triangulations of distinct polygons must never cancel one another.
        if len(diagonal_keys):
            if use_u32:
                # Pack (diagonal_key: u32, diagonal_face: u32) into one u64 -> single radixsort!
                combined=(diagonal_keys.astype(np.uint64)<<np.uint64(32))|diagonal_faces.astype(np.uint64)
                diagonal_order=np.argsort(combined,kind='stable')
                cs=combined[diagonal_order]
                diff=np.r_[True,cs[1:]!=cs[:-1]]
                dfirst=np.flatnonzero(diff)
                groups=np.cumsum(diff)-1
                locations[diagonal_indices[diagonal_order]]=len(keys)+groups
                dkeys=diagonal_keys[diagonal_order][dfirst];dfaces=diagonal_faces[diagonal_order][dfirst]
                dpairs=np.column_stack((dkeys>>np.uint32(16),dkeys&np.uint32(0xffff))).astype(np.int32)
            else:
                diagonal_order=np.lexsort((diagonal_faces,diagonal_keys))
                dk=diagonal_keys[diagonal_order];df=diagonal_faces[diagonal_order]
                diff=np.r_[True,(dk[1:]!=dk[:-1])|(df[1:]!=df[:-1])]
                dfirst=np.flatnonzero(diff)
                groups=np.cumsum(diff)-1
                locations[diagonal_indices[diagonal_order]]=len(keys)+groups
                dkeys=dk[dfirst];dfaces=df[dfirst]
                dpairs=np.column_stack((dkeys>>np.uint64(32),dkeys&np.uint64(0xffffffff))).astype(np.int32)
        else:dpairs=np.empty((0,2),np.int32);dfaces=np.empty(0,np.int32)
    return dict(pairs=pairs,starts=first,counts=edge_counts,owners=owners,
                metadata=(material.astype(np.int32)*16+marked('hard_edges').astype(np.int32)*32
                          +marked('selected_edges').astype(np.int32)*64+marked('crease_edges').astype(np.int32)*128),
                flat=flat,face_starts=starts,face_counts=counts,triangles=triangles,
                triangle_faces=triangle_faces,outline_indices=locations.reshape(-1,3),
                diagonal_pairs=dpairs,diagonal_faces=dfaces)
