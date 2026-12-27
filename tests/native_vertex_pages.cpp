// Optional GPU integration test. Link against the same RTX objects as the viewer.
// Run with the runtime shader directory as argv[1] and the probe DXIL as argv[2].
#include "rtx_engine.h"
#include <windows.h>
#include <d3d12.h>
#include <d3d12sdklayers.h>
#include <wrl/client.h>
#include <iostream>
#include <fstream>
#include <stdexcept>
using Microsoft::WRL::ComPtr;
using namespace reatoon_rtx;
ComPtr<ID3D12InfoQueue> info;
ComPtr<ID3D12Device> device;
void diagnose() {
    if (info) {
        for (UINT64 i=0;i<info->GetNumStoredMessages();i++) {
            SIZE_T n=0; info->GetMessage(i,nullptr,&n);
            std::vector<char> storage(n);
            auto* m=reinterpret_cast<D3D12_MESSAGE*>(storage.data());
            info->GetMessage(i,m,&n);
            if (m->Severity<=D3D12_MESSAGE_SEVERITY_WARNING) std::cerr<<m->pDescription<<std::endl;
        }
        info->ClearStoredMessages();
    }
}
#define check(x) checkImpl((x),__LINE__)
void checkImpl(HRESULT h,int line) {
    if (FAILED(h)) { diagnose(); std::cerr << "line " << line << " reason " << std::hex << (device ? device->GetDeviceRemovedReason() : S_OK) << " HRESULT " << std::hex << h << std::endl; throw std::runtime_error("DX12"); }
}
int main(int argc, char** argv) try {
    if (argc != 3) return 2;
    ComPtr<ID3D12Debug> debug;
    if (SUCCEEDED(D3D12GetDebugInterface(IID_PPV_ARGS(&debug)))) {
        debug->EnableDebugLayer();
        std::cout<<"debug layer enabled"<<std::endl;
    }
    RtxEngine engine;
    if (!engine.initialize(argv[1])) throw std::runtime_error(engine.lastError());
    auto* queue=static_cast<ID3D12CommandQueue*>(engine.viewerQueue());
    check(queue->GetDevice(IID_PPV_ARGS(&device)));
    device.As(&info); diagnose();
    std::ifstream file(argv[2],std::ios::binary);
    std::vector<char> code((std::istreambuf_iterator<char>(file)),{});
    if (code.empty()) return 2;
    D3D12_ROOT_PARAMETER params[6]{};
    params[0].ParameterType=params[1].ParameterType=D3D12_ROOT_PARAMETER_TYPE_SRV;
    params[1].Descriptor.ShaderRegister=1;
    params[2].ParameterType=D3D12_ROOT_PARAMETER_TYPE_UAV;
    D3D12_DESCRIPTOR_RANGE range{D3D12_DESCRIPTOR_RANGE_TYPE_SRV, kVertexPageCount,0,3,0};
    params[3].ParameterType=D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
    params[3].DescriptorTable={1,&range};
    params[4].ParameterType=D3D12_ROOT_PARAMETER_TYPE_SRV;
    params[4].Descriptor.ShaderRegister=2;
    params[5].ParameterType=D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
    params[5].Constants={0,0,1};
    D3D12_ROOT_SIGNATURE_DESC desc{6,params};
    ComPtr<ID3DBlob> blob,err;
    check(D3D12SerializeRootSignature(&desc,D3D_ROOT_SIGNATURE_VERSION_1,&blob,&err));
    ComPtr<ID3D12RootSignature> root;
    check(device->CreateRootSignature(0,blob->GetBufferPointer(),blob->GetBufferSize(),IID_PPV_ARGS(&root)));
    D3D12_COMPUTE_PIPELINE_STATE_DESC psoDesc{};
    psoDesc.pRootSignature=root.Get();
    psoDesc.CS={code.data(),code.size()};
    ComPtr<ID3D12PipelineState> pso;
    check(device->CreateComputePipelineState(&psoDesc,IID_PPV_ARGS(&pso)));
    for (bool large : {false,true,false}) {
        std::cout<<"loading "<<large<<std::endl;
        const uint32_t firstBeyond4G=uint32_t((1ull<<32)/sizeof(RtxVertex))+1;
        const uint32_t start[4]={0,large?kVertexPageSize-1:3,large?2*kVertexPageSize-1:6,large?firstBeyond4G:9};
        RtxSceneUpload upload;
        auto& geo=upload.groupBoth;
        geo.vertices.resize(start[3]+3);
        for(uint32_t i=0;i<12;i++) {
            uint32_t index=start[i/3]+i%3;
            auto& v=geo.vertices[index];
            v.pos[0]=float(4*(i/3))+float(int(i%3)-1);
            v.pos[1]=i%3==1?1.f:-1.f;
            v.pos[2]=0;
            v.uv1Half2=100+i;
            geo.opaqueIndices.push_back(index);
        }
        // Keep two hits at each end of the 2M-triangle partition. Degenerate
        // padding triangles make the second part use a non-zero instance base.
        const uint32_t gap = large ? 2000000u-2 : 0;
        geo.opaqueIndices.insert(geo.opaqueIndices.begin()+6, size_t(gap)*3, 0u);
        geo.opaqueTriMats.resize(gap+4);
        if(!engine.uploadScene(upload)) { diagnose();throw std::runtime_error(engine.lastError()); }
        diagnose(); check(device->GetDeviceRemovedReason());
        uint64_t addr[5];
        if(!engine.viewerGeometry(addr)) return 3;
        ComPtr<ID3D12CommandAllocator> alloc;
        ComPtr<ID3D12GraphicsCommandList> list;
        check(device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT,IID_PPV_ARGS(&alloc)));
        check(device->CreateCommandList(0,D3D12_COMMAND_LIST_TYPE_DIRECT,alloc.Get(),pso.Get(),IID_PPV_ARGS(&list)));
        ComPtr<ID3D12Resource> out,rb;
        D3D12_HEAP_PROPERTIES heap{D3D12_HEAP_TYPE_DEFAULT};
        D3D12_RESOURCE_DESC rd{D3D12_RESOURCE_DIMENSION_BUFFER,0,64,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
        check(device->CreateCommittedResource(&heap,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&out)));
        rd.Flags=D3D12_RESOURCE_FLAG_NONE;
        heap.Type=D3D12_HEAP_TYPE_READBACK;
        check(device->CreateCommittedResource(&heap,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&rb)));
        list->SetComputeRootSignature(root.Get());
        list->SetComputeRootShaderResourceView(0,addr[0]);
        list->SetComputeRootShaderResourceView(1,addr[3]);
        list->SetComputeRootUnorderedAccessView(2,out->GetGPUVirtualAddress());
        if(!engine.bindViewerVertexPages(list.Get(),3)) return 4;
        list->SetComputeRootShaderResourceView(4,addr[1]);
        list->SetComputeRoot32BitConstant(5,gap,0);
        list->Dispatch(1,1,1);
        diagnose();check(device->GetDeviceRemovedReason());
        D3D12_RESOURCE_BARRIER barrier{};
        barrier.Transition={out.Get(),0,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_COPY_SOURCE};
        list->ResourceBarrier(1,&barrier);
        list->CopyBufferRegion(rb.Get(),0,out.Get(),0,64);
        check(list->Close());
        ID3D12CommandList* lists[]={list.Get()};
        queue->ExecuteCommandLists(1,lists);
        engine.waitInteropDx12Done();
        diagnose();check(device->GetDeviceRemovedReason());
        void* ptr=nullptr; check(rb->Map(0,nullptr,&ptr));
        const auto* result=static_cast<const uint32_t*>(ptr);
        bool ok=true;
        std::cout<<engine.uploadedVertexCount()<<" vertices:";
        for (uint32_t i=0;i<16;i++) {
            std::cout<<" "<<result[i];
            ok &= result[i]==(i<12?100+i:i-11+(i>=14?gap:0));
        }
        rb->Unmap(0,nullptr);
        std::cout<<(ok?" PASS":" FAIL")<<std::endl;
        if(!ok)return 5;
    }
    return 0;
} catch(const std::exception& e) {std::cerr<<e.what()<<std::endl;return 1;}
