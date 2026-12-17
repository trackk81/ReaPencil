#pragma once
#include "rtx_engine.h"
#include <utility>

namespace reatoon_rtx {

// Recompute from the committed material table AND layer flags. Either table
// may arrive first (VP2 and Live deliberately use opposite upload orders).
enum class PathProgram { Solid, Opaque, Alpha, AlphaOsl, Ramp, Volume, Direct, Mapped,
                         Surface, Uv, Image, Graph, Uniform, Full, Count };
inline const char* programName(PathProgram p) {
    switch (p) {
    case PathProgram::Surface: return "surface";
    case PathProgram::Uv: return "uv";
    case PathProgram::Image: return "image";
    case PathProgram::Graph: return "graph";
    case PathProgram::Uniform: return "uniform";
    case PathProgram::Solid: return "solid";
    case PathProgram::Opaque: return "opaque";
    case PathProgram::Alpha: return "alpha";
    case PathProgram::AlphaOsl: return "alpha_osl";
    case PathProgram::Ramp: return "ramp";
    case PathProgram::Volume: return "volume";
    case PathProgram::Direct: return "direct";
    case PathProgram::Mapped: return "mapped";
    default: return "pathtracer";
    }
}
struct PathFeatures {
    bool film=false, toon=false, projectedVolume=false, meshEmitter=false;
    bool flat=true, compact=true;
    std::vector<uint32_t> transmission;
    bool scattering=false, shadowMatte=false;
    bool meshVolume=false, transmissionMap=false, invalid=false, osl=false;
    std::vector<std::pair<uint32_t,uint32_t>> alpha;
    std::vector<uint32_t> flags;
    void materials(const std::vector<RtxMaterial>& mats) {
        scattering=meshVolume=transmissionMap=invalid=false;
        alpha.clear();
        transmission.clear();
        film=toon=projectedVolume=meshEmitter=false;
        for(const auto& m:mats) {
            scattering |= m.sssWeight!=0 || m.transScatter[0]!=0 || m.transScatter[1]!=0 || m.transScatter[2]!=0;
            meshVolume |= (m.flags & 128u)!=0;
            toon |= (m.flags & 256u)!=0;
            meshEmitter |= (m.flags & 512u)!=0;
            film |= m.thinFilmThickness!=0 || m.transDispersion!=0;
            if(m.transProjLayer>=0) {
                if(m.flags & 128u) projectedVolume=true;
                else transmission.push_back(uint32_t(m.transProjLayer));
            }
            // The volume branch evaluates its own world projection.
            transmissionMap |= m.transProjLayer>=0 && !(m.flags&128u);
            if (m.opacityTexIdx < 0 || !(m.opacityTexIdx&0x40000000)) continue;
            uint32_t offset=m.opacityTexIdx&0x1fffffff;
            if(offset>=m.projLayerCount || m.projLayerStart>UINT32_MAX-m.projLayerCount) {
                invalid=true;
                continue;
            }
            alpha.emplace_back(m.projLayerStart+offset,m.projLayerStart+m.projLayerCount);
        }
    }
    void layers(const RtxWorldProjLayer* src,size_t n) {
        flags.resize(n);
        shadowMatte=osl=false;
        compact=flat=true;
        size_t payloadEnd=0;
        for(size_t i=0;i<n;++i) {
            uint32_t f=flags[i]=src[i].flags;
            uint32_t op=f>>24;
            // A compact program reads literal knots directly. Reject
            // malformed payloads, connected knots, two-axis/four-corner ramps
            // and the full world-space noise / triplanar interpreter.
            if(i<payloadEnd && op!=33)compact=false;
            if(op==33 && (f&7u))compact=false;
            if(op==32) {
                const size_t count=(f>>12)&255;
                payloadEnd=i+1+count;
                if(payloadEnd>n)compact=false;
                const float mode=src[i].worldToProjUv[0];
                if((f&127)==1 && (mode==6 || mode==7 || mode==8))compact=false;
            }
            if((op==0 || op==9) && (f & (16384u|32768u|524288u)))compact=false;
            if(op!=0 || (f & (4096u|8192u)))flat=false;
            // Scanning payload rows too is conservative. A false positive
            // only selects the more general kernel.
            shadowMatte |= op==21;
            osl |= (op>=28 && op<=31) || op==34 || op==35 || op==37;
        }
    }
    bool uvTransmission() const {
        for(uint32_t i:transmission)if(i>=flags.size() || !(flags[i]>>24))return false;
        return !projectedVolume;
    }
    bool rampRange(std::pair<uint32_t,uint32_t> range,bool filesOnly) const {
        if(range.second>flags.size()) return false;
        for(uint32_t i=range.first;i<range.second;++i) {
            uint32_t f=flags[i], op=f>>24;
            if(op==33) continue;
            if(op==32 && ((!filesOnly && (f&127)==1) || (f&127)==6)) {
                uint32_t count=(f>>12)&255;
                if(count>=range.second-i)return false;
                i+=count;
            } else if(op!=9 || (f&2049)!=2049) return false;
            if((((f>>8)&7)|((f>>4)&8))==13)return true;
        }
        return false;
    }
    bool rampsOnly(bool filesOnly=false) const {
        for(auto range:alpha)if(!rampRange(range,filesOnly))return false;
        return true;
    }
    // The compact UV kernel additionally handles two straight-line opacity
    // chains. Keep the generic ramp and file-only kernels on their old grammar.
    bool uvOpacity() const {
        auto target=[](uint32_t f) { return ((f>>8)&7u)|((f>>4)&8u); };
        for(auto range:alpha) {
            if(range.first>=range.second || range.second>flags.size())return false;
            uint32_t i=range.first;
            // A regular opacity graph may coexist with projected masks.
            if(rampRange(range,false))continue;
            const bool projected=flags[i]==(38u<<24);
            if(projected && ++i>=range.second)return false;
            uint32_t src=flags[i], op=src>>24;
            if(target(src)!=0 || (src&2048u))return false;
            if(projected) {
                if(op!=32 || (src&127u)!=1u || ((src>>20)&7u)!=0u)return false;
            } else {
                if((op!=8 && (op!=32 || (src&127u)!=6u)) || ((src>>20)&7u)!=4u)return false;
            }
            // Never enter the next material on stale or malformed tables.
            uint32_t count=op==32 ? (src>>12)&255u : 0;
            if(op==32 && (projected ? count<3 : count!=2))return false;
            if(count>=range.second-i)return false;
            i+=count+1;
            if(i>=range.second)return false;
            uint32_t remap=flags[i];
            if((remap>>24)!=32 || target(remap)!=13u || (remap&2048u)
               || (remap&127u)!=(projected ? 11u : 10u))return false;
            count=(remap>>12)&255u;
            if(count<3 || count>=range.second-i)return false;
        }
        return true;
    }
    PathProgram select(bool transparent,PathLighting light={}) const {
        if(invalid)return PathProgram::Full;
        for(auto range:alpha)if(range.second>flags.size())return PathProgram::Full;
        // Narrow kernels are optional. An unsupported feature returns to
        // the pre-existing generic selection without changing the graph.
        if(compact && !meshEmitter && !light.mesh && !light.fog && !osl && !shadowMatte) {
            const bool direct=!scattering && !film;
            if(!meshVolume && !transmissionMap) {
                if(direct && !light.sky && flat && alpha.empty())return PathProgram::Surface;
                if(direct && uvOpacity())return PathProgram::Uv;
                if(!toon && rampsOnly(true))return PathProgram::Image;
            } else if(direct && !light.sky && !toon && uvTransmission()) {
                return meshVolume ? PathProgram::Uniform : PathProgram::Graph;
            }
        }
        if(!transparent && !meshVolume && alpha.empty() && !transmissionMap)
            return osl ? PathProgram::Opaque : PathProgram::Solid;
        if(transmissionMap || !alpha.empty()) {
            if(osl)return PathProgram::Full;
            if(!meshVolume && !transmissionMap && rampsOnly())return PathProgram::Ramp;
            // Exact direct variant still integrates mesh volumes. Exclude
            // only branches that provably have zero contribution.
            if(!scattering && !shadowMatte && !light.fog)return PathProgram::Direct;
            return PathProgram::Mapped;
        }
        if(meshVolume)return PathProgram::Volume;
        return osl ? PathProgram::AlphaOsl : PathProgram::Alpha;
    }
};
} // namespace reatoon_rtx
