// Build with MSVC /EHsc /std:c++17 /I native tests/native_proxy_mesh.cpp
#include "proxy_mesh.h"
#include <cassert>
#include <iostream>

int main() {
    using namespace reatoon_rtx;
    const float world[]{2,0,0,0, 0,3,0,0, 0,0,1,0, 5,6,7,1};
    const float normalMatrix[]{.5f,0,0, 0,1.f/3,0, 0,0,1};
    const float pos[]{0,0,0, 1,0,0, 1,1,0, 0,1,0, -1,0,0};
    const float normal[]{0,0,1, 0,0,1, 1,0,1};
    const float uv[]{0,0, 1,0, 1,1, 0,1, -.5f,.25f};
    const uint32_t sides[]{4,3}, vids[]{0,1,2,3, 0,3,4};
    uint32_t nids[]{0,0,0,0, 1,1,1}, uids[]{0,1,2,3, 0,3,4};
    const uint8_t slots[]{1,0}, transparent[]{0,1};
    const uint32_t mat[]{4,5};
    reatoon_proxy::Mesh m{2,7,5,3,5,2,sides,vids,nids,uids,pos,normal,uv,world,normalMatrix,slots,mat,transparent};
    RtxGeometryGroup g;
    assert(reatoon_proxy::append(g,m));
    assert(g.vertices.size()==5);
    assert(g.vertices[2].pos[0]==7 && g.vertices[2].pos[1]==9 && g.vertices[2].pos[2]==7);
    assert(g.vertices[4].uv1Half2==packHalf2(-.5f,.25f));
    assert(g.opaqueIndices==std::vector<uint32_t>({0,3,4}));
    assert(g.nonOpaqueIndices==std::vector<uint32_t>({0,1,2,0,2,3}));
    assert(g.opaqueTriMats==std::vector<uint32_t>({4}));
    assert(g.nonOpaqueTriMats==std::vector<uint32_t>({5,5}));
    nids[4]=2; uids[5]=4;
    assert(reatoon_proxy::append(g,m));
    assert(g.vertices.size()==12);
    assert(g.opaqueIndices[3]==9 && g.opaqueIndices[4]==10);
    assert(g.vertices[9].octNormal==packOctNormal(.5f,0,1));
    assert(g.vertices[10].uv[0]==-.5f);
    m.normals=0; m.uvs=0; m.slotIds=nullptr;
    assert(reatoon_proxy::append(g,m));
    assert(g.vertices.size()==19 && g.vertices[12].octNormal==packOctNormal(0,0,1));
    m.corners=6;
    assert(!reatoon_proxy::append(g,m) && g.vertices.size()==19);
    std::cout<<"PASS native proxy welding, boundaries, transforms, slots and malformed topology\n";
}
