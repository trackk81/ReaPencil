#pragma once
#include "rtx_engine.h"

// One polymesh at a time. Arrays are borrowed only for the duration of append().
// All indices are local to this mesh, except the already resolved material IDs.
namespace reatoon_proxy {
struct Mesh {
    uint32_t faces, corners, points, normals, uvs, slots;
    const uint32_t *sides, *vids, *nids, *uids;
    const float *pos, *normal, *uv, *world, *normalMatrix;
    const uint8_t *slotIds;
    const uint32_t *materials;
    const uint8_t *transparent;
};

inline uint32_t unitNormal(float x, float y, float z) {
    // Oct encoding normalizes by the L1 norm. Avoid a separate sqrt and
    // normalized float3 buffer for every face vertex in the Arnold archive.
    return reatoon_rtx::packOctNormal(x, y, z);
}

inline bool append(reatoon_rtx::RtxGeometryGroup& g, const Mesh& m) {
    using namespace reatoon_rtx;
    if (!m.sides || !m.vids || !m.pos || !m.world || !m.points ||
        !m.materials || !m.transparent || !m.slots) return false;
    const bool normals = m.normals && m.normal && m.nids && m.normalMatrix;
    const bool uvs = m.uvs && m.uv && m.uids;
    uint64_t count=0;
    for (uint32_t f=0; f<m.faces; ++f) count+=m.sides[f];
    if (count!=m.corners || g.vertices.size()+count>UINT32_MAX) return false;

    // A position can have more than one normal/UV combination. Compare the
    // actual packed values, never just the position or Arnold normal index.
    // The linked lists are local to this mesh so unrelated objects never weld.
    const auto first=uint32_t(g.vertices.size());
    std::vector<uint32_t> head(normals ? m.points : 0, UINT32_MAX), next;
    if (normals) next.reserve(std::min(m.corners,m.points));
    std::vector<uint32_t> face;
    const float* w=m.world;
    uint32_t cursor=0;
    for (uint32_t f=0; f<m.faces; ++f) {
        const auto start=cursor;
        const auto n=m.sides[f];
        cursor+=n;
        if (n<3) continue;
        const auto slot=m.slotIds ? std::min<uint32_t>(m.slotIds[f],m.slots-1) : 0;
        auto& indices=m.transparent[slot] ? g.nonOpaqueIndices : g.opaqueIndices;
        auto& mats=m.transparent[slot] ? g.nonOpaqueTriMats : g.opaqueTriMats;
        face.resize(n);
        for (uint32_t k=0; k<n; ++k) {
            const uint32_t i=start+k;
            const auto id=std::min(m.vids[i],m.points-1);
            const auto p=m.pos+size_t(id)*3;
            RtxVertex v{};
            if (uvs) {
                const auto uv=m.uv+size_t(std::min(m.uids[i],m.uvs-1))*2;
                v.uv[0]=uv[0]; v.uv[1]=uv[1]; v.setUv1(uv[0],uv[1]);
            }
            if (normals) {
                const auto a=m.normal+size_t(std::min(m.nids[i],m.normals-1))*3;
                const auto b=m.normalMatrix;
                v.octNormal=unitNormal(a[0]*b[0]+a[1]*b[3]+a[2]*b[6],
                                       a[0]*b[1]+a[1]*b[4]+a[2]*b[7],
                                       a[0]*b[2]+a[1]*b[5]+a[2]*b[8]);
                auto match=head[id];
                while (match!=UINT32_MAX) {
                    const auto& old=g.vertices[match];
                    if (old.octNormal==v.octNormal && old.uv[0]==v.uv[0] && old.uv[1]==v.uv[1]) break;
                    match=next[match-first];
                }
                if (match!=UINT32_MAX) { face[k]=match; continue; }
                next.push_back(head[id]);
                head[id]=uint32_t(g.vertices.size());
            }
            for (int j=0;j<3;++j)
                v.pos[j]=p[0]*w[j]+p[1]*w[j+4]+p[2]*w[j+8]+w[j+12];
            face[k]=uint32_t(g.vertices.size());
            g.vertices.push_back(v);
        }
        for (uint32_t k=2; k<n; ++k) {
            if (!normals) {
                auto& a=g.vertices[face[0]];
                auto& b=g.vertices[face[k-1]];
                auto& c=g.vertices[face[k]];
                float u[3],v[3];
                for(int j=0;j<3;++j) {u[j]=b.pos[j]-a.pos[j];v[j]=c.pos[j]-a.pos[j];}
                a.octNormal=b.octNormal=c.octNormal=unitNormal(
                    u[1]*v[2]-u[2]*v[1],u[2]*v[0]-u[0]*v[2],u[0]*v[1]-u[1]*v[0]);
            }
            indices.push_back(face[0]);
            indices.push_back(face[k-1]);
            indices.push_back(face[k]);
            mats.push_back(m.materials[slot]);
        }
    }
    return true;
}
} // namespace reatoon_proxy
