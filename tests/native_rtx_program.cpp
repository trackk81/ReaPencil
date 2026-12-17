#define NOMINMAX
#include "rtx_pipeline.h"
#include <cassert>
#include <iostream>
using namespace reatoon_rtx;
int main() {
    using P=PathProgram;
    PathFeatures f;
    RtxMaterial m{};
    m.opacityTexIdx=m.transProjLayer=-1;
    m.opacity=1;
    f.materials({m});
    f.layers(nullptr,0);
    const PathLighting fog{true}, sky{false,true}, mesh{false,false,true};
    RtxLight area{};
    area.type=3;
    assert(!PathLighting::from(false,0,{area}).mesh);
    area.type=4;
    assert(PathLighting::from(false,0,{area}).mesh);
    assert(PathLighting::from(false,0.001f,{}).sky);
    assert(f.select(false)==P::Surface && f.select(true)==P::Surface);
    assert(f.select(false,mesh)==P::Solid && f.select(true,mesh)==P::Alpha);
    assert(f.select(false,sky)==P::Uv);
    m.flags=512; f.materials({m});
    assert(f.select(true)==P::Alpha); // mesh slot and light table arrive separately
    m.flags=0; f.materials({m});
    RtxWorldProjLayer rows[5]{};
    for (unsigned op: {28,29,30,31,34,35,37}) {
        rows[0].flags=op<<24;
        f.layers(rows,1);
        assert(f.select(false)==P::Opaque && f.select(true)==P::AlphaOsl);
    }
    m.opacityTexIdx=0x60000000;
    m.projLayerCount=4;
    f.materials({m});
    assert(f.select(true)==P::Full);
    rows[0].flags=(9u<<24)|2049;
    rows[1].flags=(32u<<24)|(2u<<12)|0x580|1;
    rows[2].flags=rows[3].flags=33u<<24;
    f.layers(rows,4);
    assert(f.select(true)==P::Uv && f.select(true,mesh)==P::Ramp);
    // A layer edit alone can require the original interpreter.
    for(auto mode:{6,7,8}) {
        rows[1].worldToProjUv[0]=float(mode);
        f.layers(rows,4);assert(f.select(true)==P::Ramp);
    }
    rows[1].worldToProjUv[0]=0;
    for(auto invalid:{0u,(33u<<24)|1u,(33u<<24)|4u}) {
        rows[3].flags=invalid;
        f.layers(rows,4);assert(f.select(true)==P::Ramp);
    }
    rows[3].flags=33u<<24;
    f.layers(rows,4);assert(f.select(true)==P::Uv);
    m.sssWeight=1;f.materials({m});assert(f.select(true)==P::Ramp);
    rows[1].flags+=5; // image-driven opacity supports SSS, sky, thin film
    f.layers(rows,4);
    assert(f.select(true,sky)==P::Image && f.select(true,fog)==P::Ramp);
    m.flags=256;f.materials({m});assert(f.select(true)==P::Ramp);
    m.flags=0;m.sssWeight=0;f.materials({m});assert(f.select(true)==P::Uv);
    rows[1].flags+=5;
    f.layers(rows,4);
    assert(f.select(true)==P::Direct && f.select(true,fog)==P::Mapped);
    rows[1].flags-=5;
    f.layers(rows,3);
    assert(f.select(true)==P::Full);
    f.layers(rows,4);
    m.flags=128; f.materials({m});
    assert(f.select(true)==P::Uniform && f.select(true,sky)==P::Direct);
    assert(f.select(true,fog)==P::Mapped);
    m.opacityTexIdx=-1;m.transProjLayer=0;f.materials({m});
    assert(f.select(true)==P::Volume);
    m.flags=0; f.materials({m});
    assert(f.select(true)==P::Graph && f.select(true,mesh)==P::Direct);
    assert(f.select(true,fog)==P::Mapped);
    m.flags=256;f.materials({m});assert(f.select(true)==P::Direct);
    m.flags=0;
    m.thinFilmThickness=1;f.materials({m});assert(f.select(true)==P::Direct);
    m.thinFilmThickness=0;m.transDispersion=2;f.materials({m});assert(f.select(true)==P::Direct);
    m.transDispersion=0;
    m.sssWeight=0.5f;f.materials({m});assert(f.select(true)==P::Mapped);
    m.sssWeight=0;m.transScatter[1]=1;f.materials({m});assert(f.select(true)==P::Mapped);
    m.transScatter[1]=0;f.materials({m});assert(f.select(true)==P::Graph);
    for(auto flag:{0u,16384u,32768u,524288u, (9u<<24)|524288u}) {
        rows[0].flags=flag;f.layers(rows,4);assert(f.select(true)==P::Direct);
    }
    rows[0].flags=21u<<24;f.layers(rows,4);assert(f.select(true)==P::Mapped);
    rows[0].flags=30u<<24;f.layers(rows,4);
    assert(f.select(true)==P::Full);
    m.transProjLayer=-1;
    f.materials({m});
    assert(f.select(false)==P::Opaque);
    f.layers(nullptr,0);
    assert(f.select(false)==P::Surface);
    m.opacityTexIdx=0x40000000;m.projLayerStart=UINT32_MAX;f.materials({m});
    assert(f.select(true)==P::Full);
    // Projected ramp -> remapHsv, placed image alpha -> remapColor,
    // raw image alpha -> remapColor and a standard ramp in one scene.
    {
        std::vector<RtxMaterial> mats;
        std::vector<RtxWorldProjLayer> layers;
        auto append=[&](std::initializer_list<uint32_t> sequence) {
            RtxMaterial toon{};
            toon.flags=256;
            toon.opacityTexIdx=0x40000001;
            toon.transProjLayer=-1;
            toon.projLayerStart=uint32_t(layers.size());
            layers.emplace_back(); // preceding layer, not part of opacity
            for(uint32_t header:sequence) {
                layers.emplace_back().flags=header;
                if(header>>24==32)for(unsigned n=(header>>12)&255u;n;--n)
                    layers.emplace_back().flags=33u<<24;
            }
            toon.projLayerCount=uint32_t(layers.size())-toon.projLayerStart;
            mats.push_back(toon);
        };
        append({0x26000000,0x2000d001,0x2000658b});
        append({0x20402006,0x2000658a});
        append({0x08400001,0x2000658a});
        append({0x20003581});
        f.materials(mats);
        f.layers(layers.data(),layers.size());
        assert(!f.rampsOnly() && f.uvOpacity() && f.select(true)==P::Uv);
        assert(f.select(true,mesh)==P::Direct && f.select(true,fog)==P::Mapped);
        // Editing only a header or a single knot must reselect safely.
        auto reject=[&](size_t index,uint32_t flag) {
            auto original=layers[index].flags;
            layers[index].flags=flag;
            f.layers(layers.data(),layers.size());
            assert(f.select(true)==P::Direct);
            layers[index].flags=original;
        };
        reject(1,0x26000001); // unknown projection flags
        reject(2,0x2000d006); // projected file
        reject(3,0x21000001); // connected knot
        reject(16,0x2000658a); // remapColor in HSV slot
        reject(16,0x2000650b); // wrong destination
        reject(16,0x2000758b); // remap data crosses into next material
        reject(mats[1].projLayerStart+1,0x20002006); // not the alpha channel
        reject(mats[2].projLayerStart+1,0x08400801); // unexpected graph flags
        f.layers(layers.data(),layers.size());
        --mats[0].projLayerCount;
        f.materials(mats);assert(f.select(true)==P::Direct);
        ++mats[0].projLayerCount;
        f.materials(mats);assert(f.select(true)==P::Uv);
    }
    // Corrupt, short and stale cache entries must not be handed to a driver.
    namespace fs=std::filesystem;
    auto tmp=fs::temp_directory_path()/("rp-test-"+std::to_string(GetCurrentProcessId()));
    assert(fs::create_directory(tmp));
    pipeline::Cache c;c.dir=tmp;c.prefix="driver-a";
    pipeline::Bytes bytes={1,2,3,4};
    auto path=c.file(bytes,"solid");
    assert(!path.empty() && pipeline::Cache::read(path).empty());
    c.prefix="driver-b";
    assert(c.file(bytes,"solid")!=path);
    c.prefix="driver-a";
    assert(c.file({1,2,3,5},"solid")!=path);
    auto key=pipeline::digest(bytes.data(),bytes.size());
    {std::ofstream out(path,std::ios::binary);out.write((char*)key.data(),key.size());out.write((char*)bytes.data(),bytes.size());}
    assert(pipeline::Cache::read(path)==bytes);
    {std::ofstream out(path,std::ios::binary|std::ios::app);out.put('x');}
    assert(pipeline::Cache::read(path).empty());
    fs::remove(path);fs::remove(tmp);
    std::cout<<"program selection, edits and disk cache checks passed\n";
}
