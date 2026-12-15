#pragma once
#include <map>
namespace live {
// Keep the disk frame layout immutable. Geometry edits belong to one object,
// not to the frames that happen to reference it.
struct ObjectEdits {
    static inline void unpackOctNormalVp(uint32_t oct, float& nx, float& ny, float& nz) {
    const int16_t ix = static_cast<int16_t>(oct & 0xFFFFu);
    const int16_t iy = static_cast<int16_t>((oct >> 16u) & 0xFFFFu);
    float x = std::clamp(static_cast<float>(ix) * (1.0f / 32767.0f), -1.0f, 1.0f);
    float y = std::clamp(static_cast<float>(iy) * (1.0f / 32767.0f), -1.0f, 1.0f);
    float z = 1.0f - std::fabs(x) - std::fabs(y);
    if (z < 0.0f) {
        const float ox = x, oy = y;
        x = (1.0f - std::fabs(oy)) * (ox >= 0.0f ? 1.0f : -1.0f);
        y = (1.0f - std::fabs(ox)) * (oy >= 0.0f ? 1.0f : -1.0f);
    }
    float len = std::sqrt(x * x + y * y + z * z);
    if (len > 1e-8f) {
        float inv = 1.0f / len;
        nx = x * inv; ny = y * inv; nz = z * inv;
    } else {
        nx = 0.0f; ny = 1.0f; nz = 0.0f;
    }
}
    struct Patch {
        uint32_t kind=0, instance=~0u;
        int slot=-1;
        RtxGeometryGroup mesh;
        std::vector<std::vector<RtxVertex>> samples;
        std::vector<std::vector<HardEdge>> edges;
        int revision=0;
        unsigned group=0;
        size_t offset=0, capacity=0;
    };
    struct Span {
        std::vector<uint32_t>* materials;
        uint32_t start,size,first,instance,group;
        bool opaque;
    };
    std::map<uint32_t,std::vector<Span>> spans;
    std::map<uint32_t,Patch> edits;
    size_t original[3]{};
    std::vector<HardEdge> fixed;
    bool expanded=false;
    std::vector<RtxVertRange> retired;

    void index(RtxSceneUpload& base){
        spans.clear();
        uint32_t cursor=0;
        auto add=[&](RtxGeometryGroup& g,uint32_t instance,unsigned group){
            for(auto list:{&g.opaqueTriMats,&g.nonOpaqueTriMats}){
                for(uint32_t i=0;i<list->size();){
                    uint32_t id=(*list)[i]>>16,begin=i;
                    while(i<list->size()&&((*list)[i]>>16)==id)++i;
                    if(id)spans[id].push_back({list,begin,i-begin,cursor+begin,instance,group,list==&g.opaqueTriMats});
                }
                cursor+=uint32_t(list->size());
            }
        };
        add(base.groupBoth,~0u,0);add(base.groupShadowOnly,~0u,1);add(base.groupPrimaryOnly,~0u,2);
        uint32_t idx=0;
        for(auto& m:base.instanceMeshes)add(m.geom,idx++,0);
        add(base.dynGroupBoth,~0u,3);add(base.dynGroupShadowOnly,~0u,4);add(base.dynGroupPrimaryOnly,~0u,5);
    }

    static void replace(RtxGeometryGroup& g,uint32_t id,Patch& p){
        // Preserve the original vertex ranges of unrelated meshes.
        auto part=[&](auto& ids,auto& mats,const auto& incoming,const auto& values){
            size_t dst=0;
            for(size_t j=0;j<mats.size();++j)if((mats[j]>>16)!=id){
                if(dst!=j){
                    mats[dst]=mats[j];
                    for(int k=0;k<3;++k)ids[3*dst+k]=ids[3*j+k];
                }
                ++dst;
            }
            mats.resize(dst);ids.resize(3*dst);
            for(auto n:incoming)ids.push_back(uint32_t(n+p.offset));
            mats.insert(mats.end(),values.begin(),values.end());
        };
        part(g.opaqueIndices,g.opaqueTriMats,p.mesh.opaqueIndices,p.mesh.opaqueTriMats);
        part(g.nonOpaqueIndices,g.nonOpaqueTriMats,p.mesh.nonOpaqueIndices,p.mesh.nonOpaqueTriMats);
        std::copy(p.mesh.vertices.begin(),p.mesh.vertices.end(),g.vertices.begin()+p.offset);
    }

    bool apply(Path file,RtxSceneUpload& base,int frames,int revision,std::vector<RtxTriMatPatch>& changes){
        retired.clear();
        bool rebuild=false;
        Stream in(file,true);
        for(;;){
            uint32_t id;in.pod(id);if(!id)break;
            Patch p;
            in.pod(p.kind);in.pod(p.slot);in.group(p.mesh);
            p.edges.resize(p.kind==2&&p.slot==-2?frames:1);
            in.vec(p.edges[0]);
            p.revision=revision;
            if(p.kind==2&&p.slot==-2)p.samples.resize(frames);
            auto found=spans.find(id);
            if(found==spans.end())continue;
            auto& first=found->second.front();
            p.instance=first.instance;p.group=first.group;
            size_t count[2]{};
            for(auto& r:found->second)count[r.opaque]+=r.size;
            if(p.slot==-1 && count[1]==p.mesh.opaqueTriMats.size() && count[0]==p.mesh.nonOpaqueTriMats.size()){
                size_t at[2]{};
                for(auto& r:found->second){
                    auto& m=r.opaque?p.mesh.opaqueTriMats:p.mesh.nonOpaqueTriMats;
                    auto from=m.begin()+at[r.opaque];
                    std::copy_n(from,r.size,r.materials->begin()+r.start);
                    changes.push_back({r.first,std::vector<uint32_t>(from,from+r.size)});
                    at[r.opaque]+=r.size;
                }
                auto old=edits.find(id);
                if(old!=edits.end()&&old->second.slot==-2){
                    for(auto& edges:old->second.edges)if(edges.size()==p.edges[0].size())
                        for(size_t n=0;n<edges.size();++n){
                            edges[n].info=p.edges[0][n].info;edges[n].second=p.edges[0][n].second;
                        }
                    continue;
                }
            }else{
                {
                    RtxGeometryGroup* groups[]={&base.groupBoth,&base.groupShadowOnly,&base.groupPrimaryOnly,
                        &base.dynGroupBoth,&base.dynGroupShadowOnly,&base.dynGroupPrimaryOnly};
                    // Keep original frame offsets, retire just the changed mesh.
                    if(p.group<3){
                        auto& source=p.instance==~0u?*groups[p.group]:base.instanceMeshes.at(p.instance).geom;
                        uint32_t low=~0u,high=0;
                        for(auto& r:found->second){
                            auto& ids=r.opaque?source.opaqueIndices:source.nonOpaqueIndices;
                            for(unsigned k=3*r.start;k<3*(r.start+r.size);++k){
                                low=std::min(low,ids[k]);high=std::max(high,ids[k]);
                            }
                            for(unsigned k=r.start;k<r.start+r.size;++k)(*r.materials)[k]&=0xffffu;
                        }
                        if(p.instance==~0u && low<=high){
                            uint32_t start=low;
                            for(unsigned j=0;j<p.group;++j)start+=uint32_t(groups[j]->vertexCount());
                            if(high>=source.vertexCount())throw std::runtime_error("Invalid retired vertex span");
                            source.makeVerticesWritable();
                            retired.push_back({start,high-low+1});
                            for(unsigned j=low;j<=high;++j)source.vertices[j].pos[0]=std::numeric_limits<float>::quiet_NaN();
                        }
                        p.group+=3;
                    }
                    auto& g=*groups[p.group];
                    auto prior=edits.find(id);
                    if(prior!=edits.end()&&prior->second.slot==-2)p.instance=prior->second.instance;
                    if(prior!=edits.end()&&prior->second.slot==-2&&prior->second.capacity>=p.mesh.vertices.size()){
                        p.offset=prior->second.offset;
                        p.capacity=prior->second.capacity;
                    }else{
                        p.offset=g.vertices.size();
                        // Amortize repeated small extrudes instead of leaving
                        // one abandoned copy per newly added polygon.
                        p.capacity=p.mesh.vertices.size()+p.mesh.vertices.size()/4;
                        g.vertices.resize(p.offset+p.capacity);
                    }
                    replace(g,id,p);
                    if(p.group>=3)expanded=true;
                }

                p.slot=-2;
                rebuild=true;
                index(base);
            }
            edits[id]=std::move(p);
        }
        return rebuild;
    }

    bool sample(Path folder,int current,int first){
        bool changed=false;
        for(auto& kv:edits){
            auto& p=kv.second;
            if(p.samples.empty())continue;
            auto n=current-first;
            if(!p.samples.at(n).empty())continue;
            auto file=folder/("sample_"+std::to_string(p.revision)+"_"+std::to_string(kv.first)+"_"+std::to_string(current));
            if(!std::filesystem::exists(file))continue;
            {
                Stream in(file,true);
                uint32_t id,kind;int slot;
                in.pod(id);in.pod(kind);in.pod(slot);
                in.vec(p.samples[n]);in.vec(p.edges[n]);
                if(p.samples[n].size()!=p.mesh.vertices.size()){
                    p.samples[n].clear();p.edges[n].clear();
                }else changed=true;
            }
            std::filesystem::remove(file);
        }
        return changed;
    }
    void vertices(RtxSceneUpload& base,std::vector<RtxVertex>& stream,int frame,std::vector<RtxInstanceDesc>& instances){
        if(!expanded)return;
        const size_t sizes[]={base.dynGroupBoth.vertices.size(),base.dynGroupShadowOnly.vertices.size(),base.dynGroupPrimaryOnly.vertices.size()};
        stream.resize(sizes[0]+sizes[1]+sizes[2]);
        size_t starts[]={0,sizes[0],sizes[0]+sizes[1]};
        for(int j=2;j>=1;--j){
            size_t src=j==1?original[0]:original[0]+original[1];
            if(starts[j]!=src&&original[j])std::memmove(stream.data()+starts[j],stream.data()+src,original[j]*sizeof(RtxVertex));
        }
        for(auto& kv:edits){
            auto& p=kv.second;
            if(p.group<3||p.slot!=-2)continue;
            auto& v=p.samples.empty()||p.samples.at(frame).empty()?p.mesh.vertices:p.samples.at(frame);
            auto dst=stream.begin()+starts[p.group-3]+p.offset;
            std::copy(v.begin(),v.end(),dst);
            if(p.kind!=1)continue;
            auto it=std::find_if(instances.begin(),instances.end(),[&](auto& x){return x.meshIdx==p.instance;});
            if(it==instances.end()||!it->instanceMask){
                for(size_t j=0;j<v.size();++j)dst[j].pos[0]=std::numeric_limits<float>::quiet_NaN();
                continue;
            }
            it->instanceMask=0;
            const auto* m=it->transform;
            float normal[9];
            for(int j=0;j<3;++j)for(int k=0;k<3;++k){
                auto a=m+4*((j+1)%3),b=m+4*((j+2)%3);
                normal[3*j+k]=a[(k+1)%3]*b[(k+2)%3]-a[(k+2)%3]*b[(k+1)%3];
            }
            if(m[0]*normal[0]+m[1]*normal[1]+m[2]*normal[2]<0)for(auto& x:normal)x=-x;
            for(size_t j=0;j<v.size();++j){
                auto a=v[j].pos;
                float x,y,z,n[3];
                unpackOctNormalVp(v[j].octNormal,x,y,z);
                for(int k=0;k<3;++k){
                    auto r=m+4*k;
                    dst[j].pos[k]=a[0]*r[0]+a[1]*r[1]+a[2]*r[2]+r[3];
                    n[k]=normal[k*3]*x+normal[k*3+1]*y+normal[k*3+2]*z;
                }
                dst[j].setNormal(n[0],n[1],n[2]);
            }
        }
    }
    void lines(std::vector<HardEdge>& data,const std::vector<RtxInstanceDesc>& instances,int frame,bool dynamic){
        if(edits.empty())return;
        std::map<uint32_t,size_t> cursors;
        data.erase(std::remove_if(data.begin(),data.end(),[&](HardEdge& edge){
            uint32_t id=edge.info>>16;
            auto it=edits.find(id);
            if(it==edits.end())return false;
            auto& p=it->second;
            if(p.kind==2 && p.slot==-1){
                auto n=cursors[id]++;
                if(n<p.edges[0].size()){
                    edge.info=p.edges[0][n].info;edge.second=p.edges[0][n].second;
                }
                return false;
            }
            return true;
        }),data.end());
        for(auto& kv:edits){
            auto& p=kv.second;
            if((p.kind!=0)!=dynamic||(p.kind==2&&p.slot==-1))continue;
            const auto& edges=p.edges[p.samples.empty()||p.samples.at(frame).empty()?0:frame];
            if(p.kind!=1){data.insert(data.end(),edges.begin(),edges.end());continue;}
            for(auto& inst:instances)if(inst.meshIdx==p.instance&&inst.instanceMask){
                auto move=[&](float* pos){
                    float x=pos[0],y=pos[1],z=pos[2];
                    for(int i=0;i<3;++i){auto r=inst.transform+i*4;pos[i]=r[0]*x+r[1]*y+r[2]*z+r[3];}
                };
                for(auto e:edges){move(e.a);move(e.b);data.push_back(e);}
            }
        }
    }
};
}

