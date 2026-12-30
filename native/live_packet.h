#pragma once
#include "rtx_engine.h"
#include <filesystem>
#include <cstring>
#include <fstream>
#include <type_traits>
#include <stdexcept>
#include <unordered_map>
#include <windows.h>

namespace live {
using namespace reatoon_rtx;
using Path=std::filesystem::path;
// Maya can append shading groups while a viewer snapshot is live. Relative
// proxy triangle indices refer to the block after the Maya materials. Keep
// that first proxy index fixed, including when an added SG is undone.
struct MaterialSlots {
    static constexpr size_t maxNew = 128;
    static constexpr size_t packedLimit = 0xffff; // leave the invalid index free
    size_t original = 0;
    size_t extraStart = 0;

    void begin(size_t count, size_t boundedExtras = 0) {
        original = extraStart = count;
        if (boundedExtras && count <= packedLimit &&
            boundedExtras <= packedLimit - count) {
            const size_t free = packedLimit - count - boundedExtras;
            extraStart += free < maxNew ? free : maxNew;
        }
    }
    bool fits(size_t count, bool hasExtras) const {
        if (count < original || count - original > maxNew) return false;
        if (hasExtras && count > extraStart) return false;
        return count == original || count <= packedLimit;
    }
    template<class T> void pad(std::vector<T>& values) const {
        if (values.size() < extraStart) values.resize(extraStart);
    }
};
struct HardEdge {float a[3];uint32_t info;float b[3];uint32_t second;};
static_assert(sizeof(HardEdge)==32);
// One read-only mapping can back many large arrays in both processes. The
// handle closes immediately; shared views keep the file alive until the last
// user releases it, even if Maya retires this generation in the meantime.
struct PacketMapping {
    std::shared_ptr<const uint8_t> bytes;
    uint64_t length=0;
    explicit PacketMapping(const Path& path,uint64_t threshold){
        HANDLE h=CreateFileW(path.c_str(),GENERIC_READ,FILE_SHARE_READ|FILE_SHARE_DELETE|FILE_SHARE_WRITE,
                             nullptr,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr);
        if(h==INVALID_HANDLE_VALUE)return;
        LARGE_INTEGER n{};
        HANDLE section=nullptr;
        if(GetFileSizeEx(h,&n)&&n.QuadPart>=0&&uint64_t(n.QuadPart)>=threshold){
            length=uint64_t(n.QuadPart);
            section=CreateFileMappingW(h,nullptr,PAGE_READONLY,0,0,nullptr);
        }
        CloseHandle(h);
        if(!section)return;
        const auto* view=static_cast<const uint8_t*>(MapViewOfFile(section,FILE_MAP_READ,0,0,0));
        CloseHandle(section);
        if(view)bytes={view,[](const uint8_t* p){UnmapViewOfFile(p);}};
    }
    template<class T> RtxInputSpan<T> slice(uint64_t at,uint64_t n) const {
        static_assert(std::is_trivially_copyable_v<T>);
        if(!bytes||at%alignof(T)||at>length||n>(length-at)/sizeof(T))
            throw std::runtime_error("Invalid mapped Live packet");
        return {reinterpret_cast<const T*>(bytes.get()+at),size_t(n)};
    }
};

struct Stream {
    bool reading;
    uint32_t version=0x52505604;
    std::fstream file;
    Path filename;
    Stream(Path p,bool read):reading(read),filename(p) {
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
    bool hasTail(){return file.rdbuf()->sgetc()!=std::char_traits<char>::eof();}
    template<class T> void bounded(std::vector<T>& values,uint64_t limit) {
        static_assert(std::is_trivially_copyable_v<T>);
        uint64_t n=values.size();
        pod(n);
        if(n>limit)throw std::runtime_error("Live array limit exceeded");
        if(reading){
            const auto pos=uint64_t(file.tellg());
            const auto length=std::filesystem::file_size(filename);
            if(pos>length||n>(length-pos)/sizeof(T))throw std::runtime_error("Truncated Live array");
            values.resize(size_t(n));
        }
        bytes(values.data(),size_t(n)*sizeof(T));
    }
    void group(RtxGeometryGroup& g) {
        vec(g.vertices);vec(g.opaqueIndices);vec(g.opaqueTriMats);
        vec(g.nonOpaqueIndices);vec(g.nonOpaqueTriMats);
    }
    struct Region { uint64_t offset=0,count=0; };
    struct Source {
        Region vertices,opaque,transparent;
        RtxGeometryGroup::Snapshot bind(const PacketMapping& file) const {
            return {file.bytes,file.slice<RtxVertex>(vertices.offset,vertices.count),
                    file.slice<uint32_t>(opaque.offset,opaque.count),
                    file.slice<uint32_t>(transparent.offset,transparent.count)};
        }
    };
    std::unordered_map<const RtxGeometryGroup*,Source> written;
    template<class T>
    Region source(RtxInputSpan<T> src) {
        uint64_t n=src.size();
        pod(n);
        if(n>(1ull<<33)/sizeof(T))throw std::runtime_error("Bad geometry size");
        if(reading){
            uint64_t offset=uint64_t(file.tellg());
            file.seekg(std::streamoff(n*sizeof(T)),std::ios::cur);
            return {offset,n};
        }
        uint64_t offset=uint64_t(file.tellp());
        if(n)file.write(reinterpret_cast<const char*>(src.data()),std::streamsize(n*sizeof(T)));
        return {offset,n};
    }
    void staticGroup(RtxGeometryGroup& g,const PacketMapping* mapping,bool proxy=false){
        if(reading&&!mapping){group(g);return;}
        Source src;
        src.vertices=source(g.sourceVertices());
        src.opaque=source(g.sourceIndices(true));
        vec(g.opaqueTriMats);
        src.transparent=source(g.sourceIndices(false));
        vec(g.nonOpaqueTriMats);
        if(reading)g.useSnapshot(src.bind(*mapping));
        else if(proxy)written.emplace(&g,src);
    }
    template<class AssetMap> void shareProxies(AssetMap& assets){
        if(written.empty())return;
        PacketMapping mapping(filename,64ull<<20);
        if(!mapping.bytes)return;
        for(auto& item:assets){
            auto& group=item.second.geom;
            auto it=written.find(&group);
            if(it!=written.end())group.useSnapshot(it->second.bind(mapping));
        }
    }
    void base(RtxSceneUpload& u) {
        std::unique_ptr<PacketMapping> mapping;
        if(reading){
            mapping=std::make_unique<PacketMapping>(filename,64ull<<20);
            if(!mapping->bytes)mapping.reset();
        }
        staticGroup(u.groupBoth,mapping.get());
        staticGroup(u.groupShadowOnly,mapping.get());
        staticGroup(u.groupPrimaryOnly,mapping.get());
        group(u.dynGroupBoth);group(u.dynGroupShadowOnly);group(u.dynGroupPrimaryOnly);
        uint64_t n=u.instanceMeshes.size();pod(n);
        if(n>1000000)throw std::runtime_error("Bad instance count");
        if(reading)u.instanceMeshes.resize(n);
        for(auto& m:u.instanceMeshes) {
            auto offset=m.extGeom?m.extMatBase:0u;pod(offset);
            staticGroup(m.extGeom?const_cast<RtxGeometryGroup&>(*m.extGeom):m.geom,mapping.get(),m.extGeom!=nullptr);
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
// Keep the common GPU interpreter inputs with the exact material revision.
// A JIT program belongs to the producer's process and is never loaded from disk.
struct OslPose {
    uint32_t id=0;
    float inv[12]{},world[12]{};
};
struct OslLook {
    std::vector<RtxOslInstr> instructions;
    std::vector<float> constants,params;
    std::vector<RtxOslProbe> probes;
    std::vector<RtxOslStage> stages;
    std::vector<RtxOslBinding> bindings;
    std::vector<float> inv,world;
    void sync(Stream& io){
        constexpr uint32_t signature=0x314c534fu; // OSL1
        uint32_t marker=signature;
        io.pod(marker);
        if(marker!=signature)throw std::runtime_error("Unknown Live OSL data");
        io.bounded(instructions,1ull<<24);
        io.bounded(constants,1ull<<26);
        io.bounded(params,1ull<<26);
        io.bounded(probes,1ull<<20);
        io.bounded(stages,1ull<<20);
        io.bounded(bindings,65536u);
        io.bounded(inv,32768u*12u);
        io.bounded(world,32768u*12u);
        if(constants.size()%4||params.size()%4||inv.size()!=world.size()||world.size()%12)
            throw std::runtime_error("Bad Live OSL layout");
        for(const auto& b:bindings)
            if(uint64_t(b.stageStart)+b.stageCount>stages.size()||
               ((b.flags&2u)&&b.pad>=b.stageCount))
                throw std::runtime_error("Bad Live OSL binding");
        for(auto& s:stages){
            if(uint64_t(s.instrStart)+s.instrCount>instructions.size()||
               uint64_t(s.probeStart)+s.probeCount>probes.size()||
               s.constStart>constants.size()/4||uint64_t(s.paramStart)+64>params.size()/4)
                throw std::runtime_error("Bad Live OSL stage");
            if(io.reading)s.flags&=65535u;
        }
    }
    void upload(RtxEngine& engine)const{
        engine.uploadOslData(instructions.data(),uint32_t(instructions.size()),
            constants.data(),uint32_t(constants.size()/4),params.data(),uint32_t(params.size()/4),
            probes.data(),uint32_t(probes.size()),stages.data(),uint32_t(stages.size()),
            bindings.data(),uint32_t(bindings.size()));
        if(!bindings.empty()&&!world.empty())
            engine.uploadObjectTransforms(inv.data(),world.data(),uint32_t(world.size()/12));
    }
};
inline Path texturePath(const Path& dir,size_t index,uint64_t revision) {
    return dir/("tex"+std::to_string(index)+"_"+std::to_string(revision));
}
// The producer can read the immutable texture file it just wrote, too.
// Without this view, the largest textures remain committed twice in Maya
// and the graphics driver for the lifetime of a Live session.
inline std::shared_ptr<const uint16_t> mapHalfTexture(
        const Path& dir,size_t index,const RtxTextureUpload& src) {
    if(!src.rgba16f||!src.revision||src.width<=0||src.height<=1||
       src.width>32768||src.height>32768)return {};
    const uint64_t length=uint64_t(src.width)*src.height*4*sizeof(uint16_t);
    if(length<(256u<<10))return {};
    const auto header=sizeof(uint32_t);
    PacketMapping m(texturePath(dir,index,src.revision),length+header);
    if(!m.bytes||m.length!=length+header)return {};
    // Retain the current pixels on a missing/stale file, even for equal sizes.
    if(std::memcmp(m.bytes.get()+header,src.rgba16f,size_t(length)))return {};
    return {m.bytes,reinterpret_cast<const uint16_t*>(m.bytes.get()+header)};
}
struct Look {
    OslLook osl;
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
    std::vector<std::shared_ptr<const uint8_t>> mapped;
    std::vector<size_t> sizes;
    void sync(Path dir,int revision,RtxSceneUpload& u,int sw=0,int sh=0,std::vector<float>* sky=nullptr) {
        auto target=dir/("look"+std::to_string(revision));
        bool read=sky==nullptr;
        Stream io(read?target:dir/"next",read);
        io.pod(params);io.vec(layers);io.vec(sets);io.vec(tiles);io.vec(toon);
        io.vec(lights);io.vec(blockers);io.vec(mesh);io.vec(masks);io.vec(u.materials);
        uint32_t n=uint32_t(u.textures.size());io.pod(n);
        if(n>100000)throw std::runtime_error("Bad texture count");
        if(read){u.textures.resize(n);data.resize(n);mapped.resize(n);sizes.resize(n);}
        revisions.resize(n,UINT64_MAX);
        for(size_t i=0;i<n;++i) {
            auto& t=u.textures[i];
            uint32_t b=t.rgba16f?2:t.rgba32f?4:t.rgba8?1:0;
            io.pod(t.width);io.pod(t.height);io.pod(t.revision);io.pod(b);
            if(t.width<0||t.height<0||t.width>32768||t.height>32768||b>4||b==3)
                throw std::runtime_error("Bad texture");
            size_t len=size_t(t.width)*t.height*4*b;
            if(len && (revisions[i]!=t.revision||!t.revision)) {
                Stream tex(texturePath(dir,i,t.revision?t.revision:revision),read);
                if(read){
                    mapped[i].reset();
                    if(len>=256u*1024u){
                        PacketMapping m(tex.filename,len+sizeof(tex.version));
                        if(m.bytes)mapped[i]=std::shared_ptr<const uint8_t>(m.bytes,m.bytes.get()+sizeof(tex.version));
                    }
                    if(mapped[i])std::vector<uint8_t>().swap(data[i]);
                    else {data[i].resize(len);tex.bytes(data[i].data(),len);}
                    sizes[i]=len;
                }else tex.bytes(b==2?(void*)t.rgba16f:b==4?(void*)t.rgba32f:(void*)t.rgba8,len);
                tex.file.close();
            }
            revisions[i]=t.revision;
            if(read) {
                if(len>sizes[i])throw std::runtime_error("Texture revision mismatch");
                auto pixels=mapped[i]?mapped[i].get():data[i].data();
                t.isFloat=b>1;t.rgba8=b==1?pixels:nullptr;
                t.rgba16f=b==2?reinterpret_cast<const uint16_t*>(pixels):nullptr;
                t.rgba32f=b==4?reinterpret_cast<const float*>(pixels):nullptr;
            }
        }
        io.pod(sw);io.pod(sh);width=sw;height=sh;
        io.vec(read?pixels:*sky);
        // Optional tail preserves older cached looks.
        if (!read || io.file.rdbuf()->sgetc()!=std::char_traits<char>::eof())io.pod(imager);
        else imager={};
        if (!read || io.file.rdbuf()->sgetc()!=std::char_traits<char>::eof())io.vec(routing);
        else routing.clear();
        if(read&&!io.hasTail())osl=OslLook{};
        else if(read||!osl.bindings.empty())osl.sync(io);
        if(read && (sw<0||sh<0||uint64_t(sw)*sh*4>pixels.size()))throw std::runtime_error("Bad sky");
        io.file.close();
        if(!read)std::filesystem::rename(dir/"next",target);
    }
    int width=0,height=0;
    std::vector<float> pixels;
};
inline Path framePath(Path dir,int f){return dir/("frame"+std::to_string(f));}
}
