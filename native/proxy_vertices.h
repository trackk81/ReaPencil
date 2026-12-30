#pragma once
#include "rtx_engine.h"
#include <algorithm>
#include <cstring>

namespace reatoon_rtx {
inline RtxVertex packProxyCorner(const float* in) {
    RtxVertex v;
    std::memcpy(v.pos,in,3*sizeof(float));
    v.setNormal(in[3],in[4],in[5]);
    std::memcpy(v.uv,in+6,2*sizeof(float));
    v.setUv1(in[8],in[9]);
    return v;
}

// A faceted stand-in can contain a separate vertex per polygon corner.
// Reuse only bit-identical packed corners. Never weld UV/normal seams or
// change triangle order, material ids or the secondary UV field address.
// Collisions merely miss a potential match. The table has a fixed size.
struct ProxyCornerCache {
    struct Entry { RtxVertex v; uint32_t indexPlusOne; };
    std::vector<Entry> table;
    ProxyCornerCache():table(1u<<16){}
    uint32_t insert(const RtxVertex& v,uint32_t& count) {
        uint32_t xyz[3];
        std::memcpy(xyz,v.pos,sizeof xyz);
        const uint32_t key = (xyz[0]*73856093u) ^ (xyz[1]*19349663u) ^
                             (xyz[2]*83492791u) ^ (v.octNormal*2654435761u);
        auto& e=table[key>>16];
        if(e.indexPlusOne && std::memcmp(&e.v,&v,sizeof v)==0)
            return e.indexPlusOne-1;
        e.v=v;
        e.indexPlusOne=++count;
        return count-1;
    }
};

// Estimate savings in short runs scattered across an asset. For assets
// that are already indexed, avoid reserving an extra uint32 per vertex.
inline bool hasRepeatedCorners(const float* src,size_t n) {
    constexpr size_t run=4096, tests=8;
    if(n<(1u<<18))return false;
    ProxyCornerCache sample;
    uint32_t count=0;
    for(size_t j=0;j<tests;++j){
        size_t start=j*(n-run)/(tests-1);
        for(size_t i=0;i<run;++i)
            sample.insert(packProxyCorner(src+10*(start+i)),count);
    }
    return count<=run*tests*7/8;
}

inline bool packProxyGeometry(RtxGeometryGroup& dst,const float* src,size_t n) {
    if(!src || !n || n>UINT32_MAX)return false;
    for(auto* indices:{&dst.opaqueIndices,&dst.nonOpaqueIndices})
        for(auto id:*indices)if(id>=n)return false;
    if(!hasRepeatedCorners(src,n)){
        dst.vertices.resize(n);
        for(size_t i=0;i<n;++i)dst.vertices[i]=packProxyCorner(src+i*10);
        return true;
    }
    // Allocate the exact final size instead of retaining n vertices and
    // making a second multi-GB vector to shrink the result.
    std::vector<uint32_t> remap(n);
    ProxyCornerCache recent;
    uint32_t count=0;
    for(size_t i=0;i<n;++i)
        remap[i]=recent.insert(packProxyCorner(src+i*10),count);
    dst.vertices.resize(count);
    uint32_t write=0;
    for(size_t i=0;i<n;++i){
        if(remap[i]==write)dst.vertices[write++]=packProxyCorner(src+i*10);
    }
    for(auto* indices:{&dst.opaqueIndices,&dst.nonOpaqueIndices})
        for(auto& id:*indices)id=remap[id];
    return write==count;
}
}
