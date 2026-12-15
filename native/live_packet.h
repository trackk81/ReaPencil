#pragma once
#include "rtx_engine.h"
#include <filesystem>
#include <fstream>
#include <type_traits>
#include <stdexcept>

namespace live {
using namespace reatoon_rtx;
using Path=std::filesystem::path;
struct HardEdge {float a[3];uint32_t info;float b[3];uint32_t second;};
static_assert(sizeof(HardEdge)==32);
struct Stream {
    bool reading;
    uint32_t version=0x52505604;
    std::fstream file;
    Stream(Path p,bool read):reading(read) {
        file.exceptions(std::ios::failbit|std::ios::badbit);
        file.open(p,std::ios::binary|(read?std::ios::in:std::ios::out|std::ios::trunc));

        pod(version);
        if(version!=0x52505602&&version!=0x52505604) throw std::runtime_error("Incompatible cache");
    }
    void bytes(void* p,size_t n) {
        if(!n)return;
        if(reading)file.read((char*)p,n);
        else file.write((char*)p,n);
    }
    template<class T> void pod(T& v) {
        static_assert(std::is_trivially_copyable_v<T>);
        bytes(&v,sizeof(v));
    }
    template<class V> void vec(V& v) {
        static_assert(std::is_trivially_copyable_v<typename V::value_type>);
        uint64_t n=v.size();pod(n);
        if(n>(1ull<<33)/sizeof(typename V::value_type))throw std::runtime_error("Bad vector size");
        if(reading)v.resize(size_t(n));
        bytes(v.data(),n*sizeof(typename V::value_type));
    }
    // Static groups may borrow the vertex array from a mapped base file.
    // Indices and material spans remain editable. The on-disk ABI is unchanged.
    std::shared_ptr<const uint8_t> mapping;
    size_t mappedSize=0;
    uint64_t borrowedBytes=0;
    void group(RtxGeometryGroup& g, bool fixed=false) {
        if(reading && fixed && mapping) {
            uint64_t count=0;pod(count);
            const auto offset=static_cast<size_t>(file.tellg());
            if(offset>mappedSize || count>(mappedSize-offset)/sizeof(RtxVertex) ||
               count>(1ull<<33)/sizeof(RtxVertex) || offset%alignof(RtxVertex))
                throw std::runtime_error("Invalid mapped vertex span");
            g.vertices.clear();g.mapped.reset();g.mappedCount=size_t(count);
            if(count){
                g.mapped=std::shared_ptr<const RtxVertex>(mapping,
                    reinterpret_cast<const RtxVertex*>(mapping.get()+offset));
                borrowedBytes+=count*sizeof(RtxVertex);
                file.seekg(std::streamoff(count*sizeof(RtxVertex)),std::ios::cur);
            }
        } else if(!reading && g.mapped) {
            uint64_t count=g.vertexCount();pod(count);
            file.write(reinterpret_cast<const char*>(g.vertexData()),count*sizeof(RtxVertex));
        } else {
            if(reading){g.mapped.reset();g.mappedCount=0;}
            vec(g.vertices);
        }
        vec(g.opaqueIndices);vec(g.opaqueTriMats);
        vec(g.nonOpaqueIndices);vec(g.nonOpaqueTriMats);
    }
    void base(RtxSceneUpload& u) {
        group(u.groupBoth,true);group(u.groupShadowOnly,true);group(u.groupPrimaryOnly,true);
        group(u.dynGroupBoth);group(u.dynGroupShadowOnly);group(u.dynGroupPrimaryOnly);
        uint64_t n=u.instanceMeshes.size();pod(n);
        if(n>1000000)throw std::runtime_error("Bad instance count");
        if(reading)u.instanceMeshes.resize(n);
        for(auto& m:u.instanceMeshes) {
            auto offset=m.extGeom?m.extMatBase:0u;pod(offset);
            group(m.extGeom?const_cast<RtxGeometryGroup&>(*m.extGeom):m.geom,true);
            if(reading && offset) {
                for(auto& i:m.geom.opaqueTriMats)i+=offset;
                for(auto& i:m.geom.nonOpaqueTriMats)i+=offset;
            }
        }
        vec(u.instances);
    }
};
struct Imager {
    float enabled=0,exposure=1,saturation=1,contrast=1,pivot=.18f;
    float lut[256*3]{};
};
struct Look {
    Imager imager{};
    std::vector<int32_t> routing;
    RtxFrameParams params{};
    std::vector<RtxWorldProjLayer> layers;
    std::vector<RtxUdimSet> sets;
    std::vector<int32_t> tiles;
    std::vector<RtxToonData> toon;
    std::vector<RtxLight> lights;
    std::vector<RtxLightBlocker> blockers;
    std::vector<RtxMeshLightTri> mesh;
    std::vector<uint32_t> masks;
    std::vector<uint64_t> revisions;
    std::vector<std::vector<uint8_t>> data;
    void sync(Path dir,int revision,RtxSceneUpload& u,int sw=0,int sh=0,std::vector<float>* sky=nullptr) {
        auto target=dir/("look"+std::to_string(revision));
        bool read=sky==nullptr;
        Stream io(read?target:dir/"next",read);
        io.pod(params);io.vec(layers);io.vec(sets);io.vec(tiles);io.vec(toon);
        io.vec(lights);io.vec(blockers);io.vec(mesh);io.vec(masks);io.vec(u.materials);
        uint32_t n=uint32_t(u.textures.size());io.pod(n);
        if(n>100000)throw std::runtime_error("Bad texture count");
        if(read){u.textures.resize(n);data.resize(n);}
        revisions.resize(n,UINT64_MAX);
        for(size_t i=0;i<n;++i) {
            auto& t=u.textures[i];
            uint32_t b=t.rgba16f?2:t.rgba32f?4:t.rgba8?1:0;
            io.pod(t.width);io.pod(t.height);io.pod(t.revision);io.pod(b);
            if(t.width<0||t.height<0||t.width>32768||t.height>32768||b>4||b==3)
                throw std::runtime_error("Bad texture");
            size_t len=size_t(t.width)*t.height*4*b;
            if(len && (revisions[i]!=t.revision||!t.revision)) {
                Stream tex(dir/("tex"+std::to_string(i)+"_"+std::to_string(t.revision?t.revision:revision)),read);
                if(read)data[i].resize(len);
                tex.bytes(read?(void*)data[i].data():b==2?(void*)t.rgba16f:b==4?(void*)t.rgba32f:(void*)t.rgba8,len);
                tex.file.close();
            }
            revisions[i]=t.revision;
            if(read) {
                if(len>data[i].size())throw std::runtime_error("Texture revision mismatch");
                t.isFloat=b>1;t.rgba8=b==1?data[i].data():nullptr;
                t.rgba16f=b==2?(uint16_t*)data[i].data():nullptr;
                t.rgba32f=b==4?(float*)data[i].data():nullptr;
            }
        }
        io.pod(sw);io.pod(sh);width=sw;height=sh;
        io.vec(read?pixels:*sky);
        // Optional tail preserves older cached looks.
        if (!read || io.file.rdbuf()->sgetc()!=std::char_traits<char>::eof())io.pod(imager);
        else imager={};
        if (!read || io.file.rdbuf()->sgetc()!=std::char_traits<char>::eof())io.vec(routing);
        else routing.clear();
        if(read && (sw<0||sh<0||uint64_t(sw)*sh*4>pixels.size()))throw std::runtime_error("Bad sky");
        io.file.close();
        if(!read)std::filesystem::rename(dir/"next",target);
    }
    int width=0,height=0;
    std::vector<float> pixels;
};
inline Path framePath(Path dir,int f){return dir/("frame"+std::to_string(f));}
}
