// MSVC /EHsc /std:c++17 /I native tests/native_live_packet.cpp
#include "live_packet.h"
#include <cassert>
#include <chrono>
#include <iostream>

int main() {
    using namespace live;
    const auto dir=std::filesystem::temp_directory_path()/
        ("ReaPacketTest_"+std::to_string(std::chrono::steady_clock::now().time_since_epoch().count()));
    if(!std::filesystem::create_directory(dir))return 1;
    const auto path=dir/"base";
    RtxSceneUpload original;
    auto& g=original.groupBoth;
    g.vertices.resize(3);
    g.vertices[2].pos[0]=3.75f;
    g.opaqueIndices={0,1,2};
    g.opaqueTriMats={5};
    original.dynGroupShadowOnly=g;
    original.instanceMeshes.emplace_back();
    original.instanceMeshes[0].extGeom=&g;
    original.instanceMeshes[0].extMatBase=11;
    Stream(path,false).base(original);

    // Supply a memory span with the same lifetime contract as the file mapping.
    size_t size=std::filesystem::file_size(path);
    auto owner=std::make_shared<std::vector<uint8_t>>(size);
    std::ifstream(path,std::ios::binary).read(reinterpret_cast<char*>(owner->data()),size);
    std::weak_ptr<std::vector<uint8_t>> lifetime=owner;
    RtxSceneUpload read;
    {
        Stream reader(path,true);
        reader.mapping=std::shared_ptr<const uint8_t>(owner,owner->data());
        reader.mappedSize=size;
        reader.base(read);
        assert(reader.borrowedBytes==6*sizeof(RtxVertex));
    }
    auto& a=read.groupBoth;
    auto& b=read.instanceMeshes[0].geom;
    assert(a.vertices.empty() && a.vertexCount()==3 && b.vertexCount()==3);
    assert(a.vertexData()[2].pos[0]==3.75f && b.opaqueTriMats[0]==16);
    assert(!read.dynGroupShadowOnly.mapped && read.dynGroupShadowOnly.vertices.size()==3);
    bool rejected=false;
    try {
        Stream bad(path,true);
        bad.mapping=std::shared_ptr<const uint8_t>(owner,owner->data());
        bad.mappedSize=14;
        RtxSceneUpload tmp;
        bad.base(tmp);
    } catch(const std::runtime_error&) { rejected=true; }
    assert(rejected);
    owner.reset();
    a.makeVerticesWritable();
    a.vertices[2].pos[0]=8;
    assert(!lifetime.expired() && b.vertexData()[2].pos[0]==3.75f);
    Stream(dir/"edit",false).base(read);
    b.makeVerticesWritable();
    assert(lifetime.expired() && b.vertices.size()==3);
    RtxSceneUpload restored;
    Stream(dir/"edit",true).base(restored);
    assert(restored.groupBoth.vertices[2].pos[0]==8);
    assert(restored.instanceMeshes[0].geom.vertices[2].pos[0]==3.75f);
    std::filesystem::remove(dir/"edit");
    std::filesystem::remove(path);
    std::filesystem::remove(dir);
    std::cout<<"PASS mapped vertex spans, edit isolation, truncation and lifetime\n";
}
