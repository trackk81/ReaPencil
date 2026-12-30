// Standalone Windows C++17 test. Pass an empty scratch directory as argv[1].
#define NOMINMAX
#include "live_packet.h"
#include "proxy_vertices.h"
#include <cassert>
#include <iostream>

using namespace live;
using namespace reatoon_rtx;

static void roundTrip(const Path& dir) {
    RtxSceneUpload scene;
    scene.materials.resize(1);
    scene.materials[0].oslBindingIdx=0;
    std::vector<float> sky;
    Look src,dst;
    auto& o=src.osl;
    o.instructions.push_back({1,256,0,0});
    o.constants={.5f,.25f,.75f,0};
    o.params.resize(4*64);
    o.params[32]=.25f;
    o.probes.resize(1);
    o.stages.resize(1);
    o.stages[0].flags=0xabcd0101;
    o.stages[0].instrCount=1;
    o.stages[0].probeCount=1;
    o.bindings.push_back({0,1,2,0});
    o.world.resize(24);
    o.inv.resize(24);
    o.world[15]=12.5f;
    o.inv[15]=-12.5f;
    src.sync(dir,0,scene,0,0,&sky);
    RtxSceneUpload read;
    dst.sync(dir,0,read);
    assert(read.materials[0].oslBindingIdx==0);
    assert(dst.osl.stages.at(0).flags==0x101);
    assert(dst.osl.instructions.at(0).a==256);
    assert(dst.osl.bindings.at(0).stageCount==1);
    assert(dst.osl.params==o.params && dst.osl.constants==o.constants);
    assert(dst.osl.world==o.world && dst.osl.inv==o.inv);
    // A previous generation ends immediately after routing. No data or
    // transform may leak from the prior OSL look.
    src.osl=OslLook{};
    scene.materials[0].oslBindingIdx=-1;
    src.sync(dir,1,scene,0,0,&sky);
    dst.sync(dir,1,read);
    assert(dst.osl.bindings.empty()&&dst.osl.inv.empty());
    assert(read.materials[0].oslBindingIdx==-1);
    const auto path=dir/"look0";
    std::filesystem::resize_file(path,std::filesystem::file_size(path)-4);
    bool rejected=false;
    try{dst.sync(dir,0,read);}catch(const std::runtime_error&){rejected=true;}
    assert(rejected);
}

static void wrongSlot(const Path& dir) {
    Stream out(dir/"badBinding",false);
    OslLook x;
    x.bindings.push_back({0,2,0,0});
    bool rejected=false;
    try{x.sync(out);}catch(const std::runtime_error&){rejected=true;}
    assert(rejected);
}

static void mappedTexture(const Path& dir) {
    RtxSceneUpload u;
    Look producer,reader;
    std::vector<float> sky;
    std::vector<uint16_t> data(256*256*4,0x3800);
    auto& tex=u.textures.emplace_back();
    tex.width=tex.height=256;
    tex.revision=17;
    tex.rgba16f=data.data();
    assert(!mapHalfTexture(dir,0,tex));
    producer.sync(dir,21,u,0,0,&sky);
    auto first=mapHalfTexture(dir,0,tex);
    assert(first&&first.get()[33]==0x3800);
    RtxSceneUpload loaded;
    reader.sync(dir,21,loaded);
    assert(loaded.textures[0].rgba16f[33]==0x3800);
    data[33]=0x3c00;
    assert(!mapHalfTexture(dir,0,tex));
    tex.revision=18;
    producer.sync(dir,22,u,0,0,&sky);
    reader.sync(dir,22,loaded);
    auto second=mapHalfTexture(dir,0,tex);
    assert(first.get()[33]==0x3800);
    assert(second&&second.get()[33]==0x3c00);
    assert(loaded.textures[0].rgba16f[33]==0x3c00);
    tex.revision=0;
    assert(!mapHalfTexture(dir,0,tex));
}

static void proxySeams() {
    const size_t n=1u<<18;
    std::vector<float> raw(10*n);
    RtxGeometryGroup mesh;
    for(size_t k=0;k<n;++k){
        auto p=raw.data()+10*k;
        p[0]=float(k%17);
        p[1]=float(k%31);
        p[2]=-1.f;
        p[5]=1.f;
        p[6]=.25f;p[7]=.75f;
        p[8]=.5f;p[9]=1.f;
        mesh.opaqueIndices.push_back(uint32_t(k));
        mesh.nonOpaqueIndices.push_back(uint32_t(n-k-1));
    }
    // Same position, different normal, UV and secondary field address.
    raw[5]=-1.f;
    raw[16]=.375f;
    raw[28]=.0625f;
    raw[39]=2.f;
    mesh.opaqueIndices.push_back(0);
    mesh.opaqueIndices.push_back(1);
    mesh.nonOpaqueIndices.push_back(2);
    mesh.nonOpaqueIndices.push_back(3);
    const auto a=mesh.opaqueIndices,b=mesh.nonOpaqueIndices;
    assert(packProxyGeometry(mesh,raw.data(),n));
    assert(mesh.vertices.size()<n/4);
    auto verify=[&](const auto& original,const auto& ids){
        assert(original.size()==ids.size());
        for(size_t i=0;i<ids.size();++i){
            auto expected=packProxyCorner(raw.data()+10*original[i]);
            assert(std::memcmp(&expected,&mesh.vertices.at(ids[i]),sizeof(expected))==0);
        }
    };
    verify(a,mesh.opaqueIndices);
    verify(b,mesh.nonOpaqueIndices);
    RtxGeometryGroup probeMesh;
    probeMesh.opaqueIndices={0,1,2};
    assert(packProxyGeometry(probeMesh,raw.data(),3));
    assert(probeMesh.vertices.size()==3);
    probeMesh.opaqueIndices[1]=3;
    assert(!packProxyGeometry(probeMesh,raw.data(),3));
}

static void mappedGeometry(const Path& dir) {
    struct Asset { RtxGeometryGroup geom; };
    std::unordered_map<int,Asset> sources;
    auto& src=sources[1].geom;
    src.vertices.resize(2500000);
    src.vertices.back().pos[0]=17.5f;
    src.opaqueIndices={0,1,2499999};
    src.opaqueTriMats={2};
    RtxSceneUpload u;
    auto& mesh=u.instanceMeshes.emplace_back();
    mesh.extGeom=&src;
    mesh.extMatBase=5;
    {
        Stream out(dir/"base",false);
        out.base(u);
        out.file.close();
        out.shareProxies(sources);
    }
    assert(src.vertices.empty()&&src.opaqueIndices.empty());
    assert(src.sourceVertices()[2499999].pos[0]==17.5f);
    RtxSceneUpload read;
    Stream(dir/"base",true).base(read);
    auto& g=read.instanceMeshes.at(0).geom;
    assert(g.vertices.empty()&&g.snapshot.owner);
    assert(g.sourceIndices(true)[2]==2499999);
    assert(g.opaqueTriMats[0]==7&&src.opaqueTriMats[0]==2);
    g.materialize();
    assert(!g.snapshot.owner&&g.opaqueIndices.size()==3);
    g.vertices.back().pos[0]=-3.f;
    assert(src.sourceVertices()[2499999].pos[0]==17.5f);
}
static void stableMaterialSlots() {
    MaterialSlots layout;
    layout.begin(3,4);
    const size_t first=layout.extraStart;
    assert(first==131);
    const std::vector<int> extra={10,20,30,40};
    for (size_t count : {3u,4u,5u,3u,131u}) {
        std::vector<int> materials(count,17);
        assert(layout.fits(count,true));
        layout.pad(materials);
        assert(materials.size()==first && materials[count-1]==17);
        if (count<first) assert(materials[count]==0);
        materials.insert(materials.end(),extra.begin(),extra.end());
        assert(materials[first]==10 && materials[first+3]==40);
    }
    assert(!layout.fits(2,true) && !layout.fits(first+1,true));
    layout.begin(3);
    assert(layout.extraStart==3 && !layout.fits(4,true));
    assert(layout.fits(131,false) && !layout.fits(132,false));
    layout.begin(65530,4);
    assert(layout.extraStart==65531 && layout.fits(65531,true) && !layout.fits(65532,true));
    layout.begin(65534,50);
    assert(layout.extraStart==65534 && !layout.fits(65535,true));
    assert(!layout.fits(65536,false));
}
int wmain(int argc,wchar_t** argv) {
    if(argc!=2 || !std::filesystem::is_directory(argv[1]) || !std::filesystem::is_empty(argv[1]))return 2;
    stableMaterialSlots();
    roundTrip(argv[1]);
    wrongSlot(argv[1]);
    mappedTexture(argv[1]);
    mappedGeometry(argv[1]);
    proxySeams();
    std::cout<<"Live OSL round trip, EOF reset, truncation, range checks, stable material slots, shared geometry, mapped textures and corner identity passed.\n";
    return 0;
}
