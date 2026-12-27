#pragma once
// Included by live_display.h after importing the D3D12 types.
struct LiveInk {
    ComPtr<ID3D12RootSignature> root;
    ComPtr<ID3D12PipelineState> pso;
    ComPtr<ID3D12Resource> hits,rgba,styles,edges;
    UINT width=0,height=0,radius=1;
    ComPtr<ID3D12Resource> vectors,resident;
    std::vector<char> previous;
    std::vector<std::pair<UINT,UINT>> copies;
    UINT changedBytes=0;
    ComPtr<ID3D12Resource> hardEdges[2];
    UINT edgeCounts[2]{};
    bool drawHard=false;
    void uploadHard(ID3D12Device* device,const std::vector<HardEdge>& data,int slot){
        edgeCounts[slot]=UINT(data.size());
        if(data.empty())return;
        size_t bytes=data.size()*sizeof(HardEdge);
        auto& buffer=hardEdges[slot];
        if(!buffer||buffer->GetDesc().Width<bytes){
            D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_BUFFER,0,bytes,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
            D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_UPLOAD};
            check(device->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_GENERIC_READ,nullptr,IID_PPV_ARGS(buffer.ReleaseAndGetAddressOf())));
        }
        void* ptr=nullptr;
        check(buffer->Map(0,nullptr,&ptr));
        memcpy(ptr,data.data(),bytes);
        buffer->Unmap(0,nullptr);
    }
    UINT capacity=0,strokeCount=0;
    Path loaded;
    // Keep completed vector frames on the GPU. A fixed cap avoids allocating a
    // second animation's worth of VRAM on long shots.
    struct Entry {
        std::filesystem::file_time_type stamp;
        ComPtr<ID3D12Resource> result;
    };
    std::map<Path,Entry> cache;
    ComPtr<ID3D12Resource> scratch;
    bool cached=false,worldSpace=false;
    std::filesystem::file_time_type stamp{};
    void clearVectors(){
        cache.clear();loaded.clear();cached=false;
        if(scratch)rgba=scratch;
    }
    bool loadVectors(ID3D12Device* device,const Path& file){
        changedBytes=0;
        cached=false;
        rgba=scratch;
        if(file.empty()){loaded.clear();return false;}
        std::error_code error;
        auto modified=std::filesystem::last_write_time(file,error);
        if(error){loaded.clear();cache.erase(file);return false;}
        auto it=cache.find(file);
        if(it!=cache.end()&&it->second.stamp==modified){
            rgba=it->second.result;cached=true;return true;
        }
        if(file==loaded&&stamp==modified)return true;
        loaded.clear();
        stamp=modified;
        std::ifstream in(file,std::ios::binary|std::ios::ate);
        if(!in){loaded.clear();return false;}
        return uploadVectors(device,in,in.tellg(),file);
    }
    bool uploadVectors(ID3D12Device* device,std::istream& in,std::streamoff bytes,const Path& file,std::vector<char>* memory=nullptr){
        changedBytes=0;
        cached=false;
        rgba=scratch;
        if(bytes<0||bytes>512LL*1024*1024+48)return false;
        worldSpace=false;
        if(bytes%48==16){
            uint32_t header[4]{};
            if(memory)memcpy(header,memory->data(),sizeof(header));
            else if(!in.seekg(0).read(reinterpret_cast<char*>(header),sizeof(header)))return false;
            worldSpace=header[0]==0x42525632;
            if((!worldSpace&&header[0]!=0x42525631)||header[2]>bytes||header[2]<16ull+96ull*header[1])return false;
            strokeCount=header[1];
        }else if(bytes%48==0)strokeCount=UINT(bytes/48);
        else return false;
        if(strokeCount>65535u*64)return false;
        UINT required=UINT((bytes+47)/48);
        if(!vectors||capacity<required){
            UINT count=std::max(256u,required);
            D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_BUFFER,0,UINT64(count)*48,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
            D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_UPLOAD};
            check(device->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_GENERIC_READ,nullptr,IID_PPV_ARGS(vectors.ReleaseAndGetAddressOf())));
            capacity=count;
            resident.Reset();
            previous.clear();
            if(rd.Width<=384ull*1024*1024){
                hp.Type=D3D12_HEAP_TYPE_DEFAULT;
                device->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,nullptr,IID_PPV_ARGS(resident.GetAddressOf()));
            }
        }
        loaded.clear();
        if(!memory)in.seekg(0);
        void* data=nullptr;
        if(resident){
            std::vector<char> fileBytes;
            if(!memory){
                fileBytes.resize(static_cast<size_t>(bytes));
                if(bytes&&!in.read(fileBytes.data(),bytes))return false;
            }
            auto& incoming=memory?*memory:fileBytes;
            const bool full=!copies.empty()||previous.size()!=incoming.size();
            copies.clear();
            for(UINT i=0;i<UINT(bytes);i+=4096){
                UINT n=std::min(4096u,UINT(bytes)-i);
                if(!full&&!memcmp(previous.data()+i,incoming.data()+i,n))continue;
                changedBytes+=n;
                if(!copies.empty()&&copies.back().first+copies.back().second==i)copies.back().second+=n;
                else copies.emplace_back(i,n);
            }
            if(!copies.empty()){
                check(vectors->Map(0,nullptr,&data));
                for(auto range:copies)memcpy(static_cast<char*>(data)+range.first,incoming.data()+range.first,range.second);
                vectors->Unmap(0,nullptr);
            }
            previous.swap(incoming);
        }else{
            copies.clear();
            check(vectors->Map(0,nullptr,&data));
            if(memory)memcpy(data,memory->data(),size_t(bytes));
            else in.read(static_cast<char*>(data),bytes);
            vectors->Unmap(0,nullptr);
            if(!memory&&!in)return false;
            changedBytes=UINT(bytes);
        }
        loaded=file;
        return true;
    }
    bool initialized=false;
    UINT samples=2;
    struct Style {float rgb[3],width,cosine,opacity;UINT flags;float cosineMax;};
    static_assert(sizeof(Style)==32);
    void init(ID3D12Device* device,UINT w,UINT h,Path shader={}){
        width=w;height=h;
        wchar_t exe[32768];GetModuleFileNameW(nullptr,exe,32768);
        if(shader.empty())shader=Path(exe).parent_path().parent_path().parent_path()/"scripts/reatoon/shaders/live_ink.dxil";
        std::ifstream input(shader,std::ios::binary);
        std::vector<char> code((std::istreambuf_iterator<char>(input)),std::istreambuf_iterator<char>());
        if(code.empty())throw std::runtime_error("Missing live_ink.dxil");
        D3D12_ROOT_PARAMETER parameters[13]{};
        parameters[0].ParameterType=D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
        parameters[0].Constants={0,0,40};
        for(UINT i=0;i<9;++i){
            parameters[i+1].ParameterType=i<6?D3D12_ROOT_PARAMETER_TYPE_SRV:D3D12_ROOT_PARAMETER_TYPE_UAV;
            parameters[i+1].Descriptor={i<6?i:i-6,0};
        }
        D3D12_DESCRIPTOR_RANGE pages{D3D12_DESCRIPTOR_RANGE_TYPE_SRV, reatoon_rtx::kVertexPageCount, 0, 3, 0};
        parameters[5].ParameterType=D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
        parameters[5].DescriptorTable={1,&pages};
        parameters[10].ParameterType=D3D12_ROOT_PARAMETER_TYPE_SRV;
        parameters[10].Descriptor={6,0};
        parameters[11].ParameterType=D3D12_ROOT_PARAMETER_TYPE_SRV;
        parameters[11].Descriptor={7,0};
        parameters[12].ParameterType=D3D12_ROOT_PARAMETER_TYPE_SRV;
        parameters[12].Descriptor={8,0};
        D3D12_ROOT_SIGNATURE_DESC rs={13,parameters};
        ComPtr<ID3DBlob> blob,error;
        check(D3D12SerializeRootSignature(&rs,D3D_ROOT_SIGNATURE_VERSION_1,&blob,&error));
        check(device->CreateRootSignature(0,blob->GetBufferPointer(),blob->GetBufferSize(),IID_PPV_ARGS(&root)));
        D3D12_COMPUTE_PIPELINE_STATE_DESC pipeline{};
        pipeline.pRootSignature=root.Get();pipeline.CS={code.data(),code.size()};
        check(device->CreateComputePipelineState(&pipeline,IID_PPV_ARGS(&pso)));
        auto buffer=[&](ComPtr<ID3D12Resource>& dst,UINT64 bytes,bool upload){
            D3D12_HEAP_PROPERTIES hp={upload?D3D12_HEAP_TYPE_UPLOAD:D3D12_HEAP_TYPE_DEFAULT};
            D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_BUFFER,0,bytes,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR,
                                    upload?D3D12_RESOURCE_FLAG_NONE:D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
            check(device->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,
                upload?D3D12_RESOURCE_STATE_GENERIC_READ:D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&dst)));
        };
        buffer(styles,131072ull*sizeof(Style),true);
        // Bound supersampling storage for large render gates.
        samples=UINT64(w)*h<=3000000?2:1;
        buffer(hits,UINT64(w)*h*samples*samples*16,false);
        buffer(edges,UINT64(w)*h*16,false);
        buffer(rgba,UINT64(w)*h*4,false);
        scratch=rgba;
    }
    bool load(Path file){
        std::ifstream input(file,std::ios::binary);
        return loadStyles(input);
    }
    bool loadStyles(std::istream& input){
        UINT count=0;
        Style fallback{};
        if(!input.read((char*)&count,4)||count>131072||!input.read((char*)&fallback,sizeof(Style)))return false;
        std::vector<Style> table(131072,fallback);
        float widest=fallback.width;
        for(UINT i=0;i<count;i++){
            UINT slot=0;
            if(!input.read((char*)&slot,4)||slot>=table.size()||!input.read((char*)&table[slot],sizeof(Style)))return false;
            widest=std::max(widest,table[slot].width);
        }
        drawHard=std::any_of(table.begin(),table.end(),[](const Style& s){return (s.flags&16)!=0;});
        radius=UINT(std::clamp(std::ceil(widest*.5f),1.f,6.f));
        void* data=nullptr;
        check(styles->Map(0,nullptr,&data));
        memcpy(data,table.data(),table.size()*sizeof(Style));
        styles->Unmap(0,nullptr);
        return true;
    }
    // Precise mode reuses root constants 36-39, otherwise occupied by
    // hard-edge counters. Keep the root signature at the 64-DWORD limit.
    float sourceEye[4]={};
    bool screenOnly=false,cacheEnabled=true;
    bool draw(ID3D12GraphicsCommandList* list,RtxEngine& engine,const RtxFrameParams& camera){
        if(cached)return true;
        uint64_t buffers[5];
        if(!engine.viewerGeometry(buffers))return false;
        auto transition=[&](ID3D12Resource* r,bool toRead){
            D3D12_RESOURCE_BARRIER b{};
            b.Transition={r,0,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE};
            if(!toRead)std::swap(b.Transition.StateBefore,b.Transition.StateAfter);
            list->ResourceBarrier(1,&b);
        };
        if(initialized)transition(rgba.Get(),false);
        list->SetComputeRootSignature(root.Get());list->SetPipelineState(pso.Get());
        list->SetComputeRoot32BitConstants(0,16,camera.invViewProjRel,0);

        list->SetComputeRoot32BitConstants(0,3,camera.camWorldOrigin,16);
        list->SetComputeRoot32BitConstants(0,1,&camera.camFar,19);
        UINT info[]={width,height,0,radius|(samples<<8)};
        list->SetComputeRoot32BitConstants(0,4,info,20);
        for(UINT i=0;i<4;i++)list->SetComputeRootShaderResourceView(i+1,buffers[i]);
        if(!engine.bindViewerVertexPages(list,5))return false;
        list->SetComputeRootShaderResourceView(6,styles->GetGPUVirtualAddress());
        list->SetComputeRootUnorderedAccessView(7,hits->GetGPUVirtualAddress());
        list->SetComputeRootUnorderedAccessView(9,edges->GetGPUVirtualAddress());
        list->SetComputeRootUnorderedAccessView(8,rgba->GetGPUVirtualAddress());
        if(resident&&!copies.empty()){
            D3D12_RESOURCE_BARRIER b{};
            b.Transition.pResource=resident.Get();
            b.Transition.StateBefore=D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE;
            b.Transition.StateAfter=D3D12_RESOURCE_STATE_COPY_DEST;
            list->ResourceBarrier(1,&b);
            for(auto range:copies)list->CopyBufferRegion(resident.Get(),range.first,vectors.Get(),range.first,range.second);
            std::swap(b.Transition.StateBefore,b.Transition.StateAfter);
            list->ResourceBarrier(1,&b);
            copies.clear();
        }
        list->SetComputeRootShaderResourceView(10,(resident?resident.Get():vectors?vectors.Get():styles.Get())->GetGPUVirtualAddress());
        for(UINT i=0;i<2;i++)list->SetComputeRootShaderResourceView(11+i,(hardEdges[i]?hardEdges[i].Get():styles.Get())->GetGPUVirtualAddress());
        float projection[12];
        for(int j=0;j<3;j++)for(int k=0;k<4;k++)projection[j*4+k]=camera.viewProj[4*k+(j==2?3:j)];
        list->SetComputeRoot32BitConstants(0,12,projection,24);
        list->SetComputeRoot32BitConstants(0,2,edgeCounts,36);
        const bool precise=!screenOnly&&!loaded.empty();
        UINT scale=precise?2:samples;
        if(precise){
            list->SetComputeRoot32BitConstants(0,4,sourceEye,36);
            list->SetComputeRoot32BitConstant(0,3,22);
            list->SetComputeRoot32BitConstant(0,strokeCount,23);
        }
        list->Dispatch((width*scale+7)/8,(height*scale+7)/8,1);
        D3D12_RESOURCE_BARRIER barrier{};
        barrier.Type=D3D12_RESOURCE_BARRIER_TYPE_UAV;barrier.UAV.pResource=nullptr;
        list->ResourceBarrier(1,&barrier);
        list->SetComputeRoot32BitConstant(0,precise?4:1,22);
        if(precise){if(strokeCount)list->Dispatch((strokeCount+63)/64,1,1);}
        else list->Dispatch((width*samples+7)/8,(height*samples+7)/8,1);
        list->ResourceBarrier(1,&barrier);
        list->SetComputeRoot32BitConstant(0,precise?5:2,22);
        list->Dispatch((width+7)/8,(height+7)/8,1);
        list->ResourceBarrier(1,&barrier);
        if(!precise&&drawHard&&(edgeCounts[0]||edgeCounts[1])){
            list->SetComputeRoot32BitConstant(0,3,22);
            list->Dispatch((width*2+7)/8,(height*2+7)/8,1);
            list->ResourceBarrier(1,&barrier);
            list->SetComputeRoot32BitConstant(0,6,22);
            const UINT count=edgeCounts[0]+edgeCounts[1];
            for(UINT off=0;off<count;off+=65535u*64){
                list->SetComputeRoot32BitConstant(0,off,38);
                list->Dispatch(std::min(65535u,(count-off+63)/64),1,1);
            }
            list->ResourceBarrier(1,&barrier);
            list->SetComputeRoot32BitConstant(0,7,22);
            list->Dispatch((width+7)/8,(height+7)/8,1);
            list->ResourceBarrier(1,&barrier);
        }
        transition(rgba.Get(),true);
        if(precise&&!worldSpace&&cacheEnabled&&UINT64(cache.size()+1)*width*height*4<=384ull*1024*1024){
            ComPtr<ID3D12Device> dev;
            check(list->GetDevice(IID_PPV_ARGS(&dev)));
            auto rd=rgba->GetDesc();
            D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
            ComPtr<ID3D12Resource> slot;
            if(SUCCEEDED(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&slot)))){
                D3D12_RESOURCE_BARRIER b{};
                b.Transition={rgba.Get(),0,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_COPY_SOURCE};
                list->ResourceBarrier(1,&b);
                list->CopyResource(slot.Get(),rgba.Get());
                std::swap(b.Transition.StateBefore,b.Transition.StateAfter);
                list->ResourceBarrier(1,&b);
                b.Transition={slot.Get(),0,D3D12_RESOURCE_STATE_COPY_DEST,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE};
                list->ResourceBarrier(1,&b);
                cache[loaded]={stamp,slot};
            }
        }
        initialized=true;
        return true;
    }
};
