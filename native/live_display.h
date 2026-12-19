#pragma once
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <functional>
#include <mutex>
#include <thread>
#include "gpu_ink.h"
#include "live_post_fg.h"
#include "live_view_lut.h"
namespace live {
struct Display {
    LiveInk gpuInk;
    LiveOutline gpuOutline;
    LivePostFg postFg;
    bool lastHasOutline=false;
    ID3D12CommandQueue* queue;
    ComPtr<ID3D12Device> dev;
    ComPtr<ID3D12CommandQueue> presentQueue;
    ComPtr<IDXGISwapChain3> swap;
    ComPtr<ID3D12CommandAllocator> alloc,presentAlloc,fgFinAlloc;
    ComPtr<ID3D12GraphicsCommandList> cmd,presentCmd,fgFinCmd;
    ComPtr<ID3D12Fence> presentFence;
    HANDLE presentEvent=nullptr;
    uint64_t presentFenceVal=0;
    bool tearingSupported=false;
    ComPtr<ID3D12RootSignature> root,finalizeRoot;
    ComPtr<ID3D12DescriptorHeap> heap,finalizeHeap;
    ComPtr<ID3D12PipelineState> pso,finalizePso;
    ComPtr<ID3D12Resource> target,input[3],focused,fgInput[kRtxFgMaxGenFrames],fgCompTex;
    ComPtr<ID3D12Resource> offTarget,offFocused,offReadback,offPencil;
    UINT offW=0,offH=0;
    D3D12_PLACED_SUBRESOURCE_FOOTPRINT offFootprint{};
    uint64_t gen[3]={},fgGen[kRtxFgMaxGenFrames]={};
    bool lastHasInk=false,lastPreview=false;
    struct BurstBank {
        ComPtr<ID3D12Resource> tex[kRtxFgMaxGenFrames+1];
        uint32_t count=0;
        double intervalSec=0.0;
        uint64_t seq=0;
    };
    BurstBank burstBanks[2];
    int writeBank=0;
    static constexpr int kPostFgRingSize=4;
    ComPtr<ID3D12Resource> postFgRing[kPostFgRingSize];
    struct PostFgJob {
        int slot=-1;
        uint32_t mult=1;
        double spanSec=0.0;
        bool isCut=false;
        uint64_t seq=0;
        Path captureInterpPath;
    };
    int postFgPrevSlot=-1;
    int postFgCurSlot=-1;
    bool postFgPrevPyrBuilt=false;
    bool postFgHasPending=false;
    bool postFgPresenting=false;
    PostFgJob postFgPending{};
    std::mutex burstMutex;
    std::condition_variable burstCv;
    std::thread burstThread;
    bool burstStop=false;
    int pendingBank=-1;
    int presentingBank=-1;
    uint64_t burstSeq=0;
    std::atomic<uint64_t> presentedFrames{0};
    std::atomic<uint64_t> burstAbortedCount{0};
    std::atomic<uint64_t> burstDroppedSubFrames{0};
    HANDLE hiResTimer=nullptr;
    HMODULE hWinmm=nullptr;
    bool timerPeriodActive=false;
    bool hasLastPresent=false;
    std::chrono::steady_clock::time_point lastPresentDone{};
    double emaPresentGpuMs=0.5;
    std::function<void(uint64_t,uint32_t,uint32_t,double,double)> onPresentTelemetry;
    struct CpuFrame {
        const uint16_t* color=nullptr; UINT cw=0,ch=0;
        const float* depth=nullptr;    UINT dw=0,dh=0;
        const uint16_t* volFog=nullptr; UINT vw=0,vh=0;
    };
    struct UploadTex {
        ComPtr<ID3D12Resource> tex,upload;
        UINT w=0,h=0,bpp=0;
        DXGI_FORMAT fmt=DXGI_FORMAT_UNKNOWN;
        D3D12_PLACED_SUBRESOURCE_FOOTPRINT fp{};
        void ensure(ID3D12Device* d,UINT width,UINT height,DXGI_FORMAT format,UINT bytesPerPixel){
            if(tex&&w==width&&h==height&&fmt==format)return;
            tex.Reset();upload.Reset();
            w=width;h=height;fmt=format;bpp=bytesPerPixel;
            D3D12_HEAP_PROPERTIES defHp={D3D12_HEAP_TYPE_DEFAULT};
            D3D12_RESOURCE_DESC td={D3D12_RESOURCE_DIMENSION_TEXTURE2D,0,w,h,1,1,fmt,{1,0},D3D12_TEXTURE_LAYOUT_UNKNOWN,D3D12_RESOURCE_FLAG_NONE};
            check(d->CreateCommittedResource(&defHp,D3D12_HEAP_FLAG_NONE,&td,D3D12_RESOURCE_STATE_COMMON,nullptr,IID_PPV_ARGS(&tex)));
            UINT64 totalBytes=0;
            d->GetCopyableFootprints(&td,0,1,0,&fp,nullptr,nullptr,&totalBytes);
            D3D12_HEAP_PROPERTIES upHp={D3D12_HEAP_TYPE_UPLOAD};
            D3D12_RESOURCE_DESC ud={D3D12_RESOURCE_DIMENSION_BUFFER,0,totalBytes,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
            check(d->CreateCommittedResource(&upHp,D3D12_HEAP_FLAG_NONE,&ud,D3D12_RESOURCE_STATE_GENERIC_READ,nullptr,IID_PPV_ARGS(&upload)));
        }
        void copyFrom(ID3D12GraphicsCommandList* cl,const void* src){
            char* dst=nullptr;
            check(upload->Map(0,nullptr,(void**)&dst));
            const char* bytes=static_cast<const char*>(src);
            const size_t rowBytes=size_t(w)*bpp;
            for(UINT row=0;row<h;++row)
                std::memcpy(dst+size_t(row)*fp.Footprint.RowPitch,bytes+size_t(row)*rowBytes,rowBytes);
            upload->Unmap(0,nullptr);
            D3D12_RESOURCE_BARRIER b1{};
            b1.Transition={tex.Get(),D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_COPY_DEST};
            cl->ResourceBarrier(1,&b1);
            D3D12_TEXTURE_COPY_LOCATION from={upload.Get(),D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT};
            from.PlacedFootprint=fp;
            D3D12_TEXTURE_COPY_LOCATION to={tex.Get(),D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX};
            cl->CopyTextureRegion(&to,0,0,0,&from,nullptr);
            D3D12_RESOURCE_BARRIER b2{};
            b2.Transition={tex.Get(),D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,D3D12_RESOURCE_STATE_COPY_DEST,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE};
            cl->ResourceBarrier(1,&b2);
        }
    };
    UploadTex cpuInput[3];
    bool shading=true, lines=false, beforeFx=true;
    ComPtr<ID3D12Resource> pencil,imager,viewLutBuf;
    UINT viewLutCap=0;
    void setImager(const Imager& values){
        void* data=nullptr;
        check(imager->Map(0,nullptr,&data));
        std::memcpy(data,&values,sizeof(values));
        imager->Unmap(0,nullptr);
    }
    void ensureViewLutBuffer(UINT numTexels){
        const UINT needed=std::max(1u,1u+numTexels);
        if(viewLutBuf&&viewLutCap>=needed)return;
        viewLutBuf.Reset();
        viewLutCap=needed;
        D3D12_HEAP_PROPERTIES upload={D3D12_HEAP_TYPE_UPLOAD};
        D3D12_RESOURCE_DESC buf={D3D12_RESOURCE_DIMENSION_BUFFER,0,UINT64(viewLutCap)*16u,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
        check(dev->CreateCommittedResource(&upload,D3D12_HEAP_FLAG_NONE,&buf,D3D12_RESOURCE_STATE_GENERIC_READ,nullptr,IID_PPV_ARGS(&viewLutBuf)));
        float hdr[4]={0.0f,0.0f,kViewLutDefaultK,0.0f};
        void* data=nullptr;
        check(viewLutBuf->Map(0,nullptr,&data));
        std::memcpy(data,hdr,sizeof(hdr));
        viewLutBuf->Unmap(0,nullptr);
        D3D12_SHADER_RESOURCE_VIEW_DESC srv{};
        srv.Format=DXGI_FORMAT_R32G32B32A32_FLOAT;
        srv.ViewDimension=D3D12_SRV_DIMENSION_BUFFER;
        srv.Shader4ComponentMapping=D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srv.Buffer.NumElements=viewLutCap;
        auto stride=dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        auto loc=heap->GetCPUDescriptorHandleForHeapStart();
        loc.ptr+=5*stride;
        dev->CreateShaderResourceView(viewLutBuf.Get(),&srv,loc);
        loc.ptr+=7*stride;
        dev->CreateShaderResourceView(viewLutBuf.Get(),&srv,loc);
    }
    void bindOutlineAccumSrv(UINT rw,UINT rh){
        ID3D12Resource* res=gpuOutline.accumBuf?gpuOutline.accumBuf.Get():viewLutBuf.Get();
        if(!res)return;
        D3D12_SHADER_RESOURCE_VIEW_DESC srv{};
        srv.ViewDimension=D3D12_SRV_DIMENSION_BUFFER;
        srv.Shader4ComponentMapping=D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        if(gpuOutline.accumBuf){
            srv.Format=DXGI_FORMAT_UNKNOWN;
            srv.Buffer.NumElements=std::max(1u,rw*rh);
            srv.Buffer.StructureByteStride=16u;
        }else{
            srv.Format=DXGI_FORMAT_UNKNOWN;
            srv.Buffer.NumElements=1u;
            srv.Buffer.StructureByteStride=16u;
        }
        auto stride=dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        auto loc=heap->GetCPUDescriptorHandleForHeapStart();
        loc.ptr+=6*stride;
        dev->CreateShaderResourceView(res,&srv,loc);
        loc.ptr+=7*stride;
        dev->CreateShaderResourceView(res,&srv,loc);
    }
    void setViewLut(const ViewLut& lut){
        const UINT texels=(lut.enabled&&lut.size>=2u)?(lut.size*lut.size*lut.size):0u;
        ensureViewLutBuffer(std::max(texels,kViewLutDefaultSize*kViewLutDefaultSize*kViewLutDefaultSize));
        float hdr[4]={
            (lut.enabled&&texels>0u)?1.0f:0.0f,
            float(lut.size),
            lut.shaperK,
            lut.invLogDen
        };
        float* dst=nullptr;
        check(viewLutBuf->Map(0,nullptr,(void**)&dst));
        std::memcpy(dst,hdr,sizeof(hdr));
        if(lut.enabled&&texels>0u&&lut.rgba.size()>=size_t(texels)*4u){
            std::memcpy(dst+4,lut.rgba.data(),size_t(texels)*4u*sizeof(float));
        }
        viewLutBuf->Unmap(0,nullptr);
    }
    float params[48]={};
    UINT w,h;
    bool acescg=false;
    Display(HWND hwnd,RtxEngine& e,UINT width,UINT height):w(width),h(height){
        queue=(ID3D12CommandQueue*)e.viewerQueue();
        check(queue->GetDevice(IID_PPV_ARGS(&dev)));
        gpuInk.init(dev.Get(),w,h);
        gpuOutline.init(dev.Get(),w,h);
        postFg.init(dev.Get(),w,h);
        D3D12_COMMAND_QUEUE_DESC qd{};
        qd.Type=D3D12_COMMAND_LIST_TYPE_DIRECT;
        qd.Priority=D3D12_COMMAND_QUEUE_PRIORITY_HIGH;
        if(FAILED(dev->CreateCommandQueue(&qd,IID_PPV_ARGS(&presentQueue)))){
            qd.Priority=D3D12_COMMAND_QUEUE_PRIORITY_NORMAL;
            check(dev->CreateCommandQueue(&qd,IID_PPV_ARGS(&presentQueue)));
        }
        check(dev->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT,IID_PPV_ARGS(&presentAlloc)));
        check(dev->CreateCommandList(0,D3D12_COMMAND_LIST_TYPE_DIRECT,presentAlloc.Get(),nullptr,IID_PPV_ARGS(&presentCmd)));
        check(presentCmd->Close());
        check(dev->CreateFence(0,D3D12_FENCE_FLAG_NONE,IID_PPV_ARGS(&presentFence)));
        presentEvent=CreateEventW(nullptr,FALSE,FALSE,nullptr);
        if(!presentEvent)throw std::runtime_error("Cannot create DX12 present event");
        ComPtr<IDXGIFactory4> factory;
        check(CreateDXGIFactory1(IID_PPV_ARGS(&factory)));
        ComPtr<IDXGIFactory5> factory5;
        if(SUCCEEDED(factory.As(&factory5))){
            BOOL allow=FALSE;
            if(SUCCEEDED(factory5->CheckFeatureSupport(DXGI_FEATURE_PRESENT_ALLOW_TEARING,&allow,sizeof(allow)))&&allow)
                tearingSupported=true;
        }
        DXGI_SWAP_CHAIN_DESC1 desc{};
        desc.Width=w;desc.Height=h;desc.Format=DXGI_FORMAT_R8G8B8A8_UNORM;
        desc.SampleDesc.Count=1;desc.BufferCount=3;desc.BufferUsage=DXGI_USAGE_RENDER_TARGET_OUTPUT;
        desc.SwapEffect=DXGI_SWAP_EFFECT_FLIP_DISCARD;
        if(tearingSupported)desc.Flags=DXGI_SWAP_CHAIN_FLAG_ALLOW_TEARING;
        ComPtr<IDXGISwapChain1> sc;
        if(FAILED(factory->CreateSwapChainForHwnd(presentQueue.Get(),hwnd,&desc,nullptr,nullptr,&sc))){
            tearingSupported=false;
            desc.Flags=0;
            check(factory->CreateSwapChainForHwnd(presentQueue.Get(),hwnd,&desc,nullptr,nullptr,&sc));
        }
        check(sc.As(&swap));
        factory->MakeWindowAssociation(hwnd,DXGI_MWA_NO_ALT_ENTER);
        check(dev->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT,IID_PPV_ARGS(&alloc)));
        check(dev->CreateCommandList(0,D3D12_COMMAND_LIST_TYPE_DIRECT,alloc.Get(),nullptr,IID_PPV_ARGS(&cmd)));
        check(cmd->Close());
        check(dev->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT,IID_PPV_ARGS(&fgFinAlloc)));
        check(dev->CreateCommandList(0,D3D12_COMMAND_LIST_TYPE_DIRECT,fgFinAlloc.Get(),nullptr,IID_PPV_ARGS(&fgFinCmd)));
        check(fgFinCmd->Close());
        D3D12_DESCRIPTOR_HEAP_DESC hd={D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV,14,D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE,0};
        check(dev->CreateDescriptorHeap(&hd,IID_PPV_ARGS(&heap)));
        D3D12_DESCRIPTOR_RANGE ranges[]={{D3D12_DESCRIPTOR_RANGE_TYPE_UAV,1,0,0,0},{D3D12_DESCRIPTOR_RANGE_TYPE_SRV,3,0,0,1},{D3D12_DESCRIPTOR_RANGE_TYPE_SRV,3,4,0,4}};
        D3D12_ROOT_PARAMETER p[3]{};
        p[0].ParameterType=D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;p[0].DescriptorTable={3,ranges};
        p[1].ParameterType=D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;p[1].Constants={0,0,61};
        p[2].ParameterType=D3D12_ROOT_PARAMETER_TYPE_SRV;p[2].Descriptor={3,0};
        D3D12_ROOT_SIGNATURE_DESC rs={3,p};
        ComPtr<ID3DBlob> blob,err;
        check(D3D12SerializeRootSignature(&rs,D3D_ROOT_SIGNATURE_VERSION_1,&blob,&err));
        check(dev->CreateRootSignature(0,blob->GetBufferPointer(),blob->GetBufferSize(),IID_PPV_ARGS(&root)));
        const char* src=R"(
            RWTexture2D<float4> dst:register(u0);
            Texture2D<float4> color:register(t0),fog:register(t1);
            Texture2D<float> depthMap:register(t2);
            ByteAddressBuffer pencil:register(t3);
            Buffer<float> imager:register(t4);
            Buffer<float4> viewLut:register(t5);
            StructuredBuffer<float4> outlineAccum:register(t6);
            float3 applyViewLut(float3 c){
                float4 hdr=viewLut[0];
                float N=hdr.y;
                float K=max(hdr.z,1e-7);
                float invLogDen=hdr.w;
                float3 u=saturate(log2(1.0+max(c,0.0)/K)*invLogDen);
                float3 p=u*(N-1.0);
                uint3 i0=min(uint3(floor(p)),uint3(N-2.0,N-2.0,N-2.0));
                float3 f=p-float3(i0);
                uint n=uint(N);
                uint nn=n*n;
                uint b0=1u+i0.z*nn+i0.y*n+i0.x;
                float3 c00=lerp(viewLut[b0].rgb,viewLut[b0+1u].rgb,f.x);
                float3 c10=lerp(viewLut[b0+n].rgb,viewLut[b0+n+1u].rgb,f.x);
                float3 c01=lerp(viewLut[b0+nn].rgb,viewLut[b0+nn+1u].rgb,f.x);
                float3 c11=lerp(viewLut[b0+nn+n].rgb,viewLut[b0+nn+n+1u].rgb,f.x);
                return saturate(lerp(lerp(c00,c10,f.y),lerp(c01,c11,f.y),f.z));
            }
            float curve(float x,uint channel){
                float i=saturate(x)*255.;
                uint j=5+channel+3*(uint)i;
                return lerp(imager[j],imager[min(j+3,770+channel)],frac(i))+max(0,x-1);
            }
            float3 applyImager(float3 rgb){
                if(imager[0]<.5)return rgb;
                rgb*=imager[1];
                float pivot=max(imager[4],.0001);
                if(abs(imager[3]-1)>.0001)rgb=pivot*pow(max(rgb,0)/pivot,imager[3]);
                rgb=lerp(dot(rgb,float3(.2722287,.6740818,.0536895)),rgb,imager[2]);
                return float3(curve(rgb.r,0),curve(rgb.g,1),curve(rgb.b,2));
            }
            cbuffer Options:register(b0){
                uint flags;float nearZ;float farZ;float seed;
                float4 data[12];
                float4 eyeAndTan;
                float4 cameraY;
                uint extraFlags;
            }
            #define P(i) data[(i)/4][(i)%4]
            #define RGB(i) float3(P(i),P((i)+1),P((i)+2))
            float4 samplePencil(float2 uv){
                uint w,h;dst.GetDimensions(w,h);
                uint2 p=min(uint2(saturate(uv)*float2(w,h)),uint2(w-1,h-1));
                uint packed=pencil.Load(4*((h-1-p.y)*w+p.x));
                return float4(packed&255,(packed>>8)&255,(packed>>16)&255,packed>>24)/255.;
            }
            float4 sampleOutline(float2 uv){
                uint w,h;dst.GetDimensions(w,h);
                uint2 p=min(uint2(saturate(uv)*float2(w,h)),uint2(w-1,h-1));
                return outlineAccum[(h-1-p.y)*w+p.x];
            }
            float3 composite(float3 c,float2 uv){
                float4 layer=samplePencil(uv);
                return c*(1-layer.a)+layer.rgb;
            }
            float3 sampleScene(float2 uv){
                uint w,h;color.GetDimensions(w,h);
                uv=clamp(uv,0,.999999);
                float3 c=color[uint2(uv*float2(w,h))].rgb;
                if(flags&0x20000000)return c;
                if((flags&12)==12)c=composite(c,uv);
                if(flags&1){
                    fog.GetDimensions(w,h);
                    float4 f=fog[uint2(uv*float2(w,h))];c=c*f.a+f.rgb;
                }
                c=applyImager(c);
                return c;
            }
            float3 film(float3 x){return (x*(.15*x+.05)+.004)/(x*(.15*x+.5)+.06)-.02/.3;}
            float3 grade(float3 c){
                c*=exp2(P(11));
                float t=P(14),k=P(15);
                c*=max(.2,float3(1+t*.22+k*.08,1-k*.16,1-t*.22+k*.08));
                c=pow(max(c*RGB(22)+RGB(16),0),1/max(RGB(19),.05));
                c=max((c-.18)*P(12)+.18,0);
                c=max(0,lerp(dot(c,float3(.2126,.7152,.0722)),c,P(13)));
                if(P(10)==1)return saturate(c*(2.51*c+.03)/(c*(2.43*c+.59)+.14));
                if(P(10)==2){
                    float3 a=mul(c,float3x3(.84247906,.04232824,.04237565,.07843360,.87846864,.07843360,.07922375,.07916613,.87914297));
                    float3 v=saturate((log2(max(a,1e-6))+12.47393)/16.5);
                    float3 v2=v*v,v4=v2*v2;
                    float3 x=15.5*v4*v2-40.14*v4*v+31.96*v4-6.868*v2*v+.4298*v2+.1191*v-.00232;
                    return pow(saturate(mul(x,float3x3(1.196879,-.05289685,-.05297163,-.09802088,1.15190313,-.09804345,-.09902974,-.09896118,1.15107367))),2.2);
                }
                if(P(10)==3)return saturate(film(c*2)/film(float3(11.2,11.2,11.2)));
                return c;
            }
            float invDepth(float2 uv){
                uint w,h;depthMap.GetDimensions(w,h);
                float z=depthMap[uint2(clamp(uv,0,.999999)*float2(w,h))];
                return (1-saturate(z))/max(nearZ,1e-6)+saturate(z)/max(farZ,.001);
            }
            float3 lens(float2 uv,float2 pixel){
                float3 center=sampleScene(uv);
                if(P(47)<=0)return center;
                float invZ=invDepth(uv);
                float scale=P(47)*.5/max(pixel.y*eyeAndTan.w,1e-8);
                float radius=min(32.,scale*abs(invZ-1/max(P(46),1e-5)));
                if(radius<.4)return center;
                float weight=1;
                float3 sum=center;
                float blades=(flags>>4)&63;
                float curve=((flags>>10)&255)/255.;
                float aspect=exp2((((flags>>18)&1023)/1023.-.5)*6.643856);
                int taps=(flags&0x80000000u)?64:20;
                [loop] for(int i=0;i<taps;++i){
                    float a=i*2.39996323+cameraY.w;
                    float r=radius*sqrt((i+.5)/taps);
                    if(blades>=3){
                        float h=3.14159265/blades;
                        float k=cos(h)/cos(frac(i*2.39996323/(2*h))*(2*h)-h);
                        r*=lerp(k,1,curve);
                    }
                    float2 tap=uv+pixel*r*float2(cos(a)*aspect,sin(a));
                    float other=invDepth(tap);
                    float w=other>invZ? saturate(scale*abs(other-1/max(P(46),1e-5))-r+1):1;
                    sum+=sampleScene(tap)*w;
                    weight+=w;
                }
                return lerp(center,sum/weight,saturate(radius-.4));
            }
            uint grainHash(uint v){
                v=v*747796405u+2891336453u;
                v=((v>>((v>>28u)+4u))^v)*277803737u;
                return (v>>22u)^v;
            }
            float3 process(float2 uv,float2 pixel){
                float3 c=sampleScene(uv);
                if(P(0)<.5){
                    if((extraFlags&4u)!=0u){
                        float4 ol=sampleOutline(uv);
                        if(ol.a>1e-4)c=c*(1.0-ol.a)+ol.rgb;
                    }
                    return c;
                }
                float2 d=uv*2-1;
                if(P(32)>0){
                    float2 dc=uv-0.5;
                    float2 shift=dc*dot(dc,dc)*(P(32)*0.032);
                    c.r=sampleScene(uv+shift).r;c.b=sampleScene(uv-shift).b;
                }
                if(P(33)>0){
                    float2 u=float2(pixel.x,0),v=float2(0,pixel.y);
                    float3 sum=sampleScene(uv+u)+sampleScene(uv-u)+sampleScene(uv+v)+sampleScene(uv-v);
                    c=max(0,c+(4*c-sum)*.18*P(33));
                }
                if(P(36)>.5){
                    uint w,h;depthMap.GetDimensions(w,h);
                    float z=depthMap[uint2(uv*float2(w,h))];
                    float factor=P(45)*P(39);
                    if(z<.99999){
                        float viewZ=nearZ/max(1-z+z*nearZ/farZ,1e-8);
                        float3 ray=float3(d*eyeAndTan.w*float2(pixel.y/pixel.x,1),1);
                        float dist=length(ray)*viewZ;
                        float dy=dot(ray,cameraY.xyz)*viewZ;
                        float k=P(41)*.1;
                        float a=clamp((eyeAndTan.y+dy*saturate(P(38)/dist)-P(40))*k,-2.5,40);
                        float b=clamp((eyeAndTan.y+dy-P(40))*k,-2.5,40);
                        float scale=abs(b-a)<.001?exp(-.5*(a+b)):(exp(-a)-exp(-b))/(b-a);
                        factor=min(P(39),1-exp(-max(dist-P(38),0)*P(37)*.02*clamp(scale,0,12)));
                    }
                    c=lerp(c,RGB(42),saturate(factor));
                }
                if(P(1)>.5 && P(4)>0){
                    float3 glow=0;
                    float knee=max(P(2)*P(3),.0001);
                    [loop]for(int j=0;j<24;j++){
                        float s,co;sincos(2.399963*j,s,co);
                        float3 tap=sampleScene(uv+float2(co,s)*pixel*P(5)*(.5+.055*j*j));
                        float peak=max(tap.r,max(tap.g,tap.b));
                        float soft=clamp(peak-P(2)+knee,0,2*knee);
                        glow+=tap*max(soft*soft/(4*knee),peak-P(2))/max(peak,.0001);
                    }
                    c+=glow*RGB(6)*P(4)/24;
                }
                if(P(9)>.5)c=grade(c);
                if((extraFlags&4u)!=0u){
                    float4 ol=sampleOutline(uv);
                    if(ol.a>1e-4)c=c*(1.0-ol.a)+ol.rgb;
                }
                if(P(25)>.5){
                    d.x/=lerp(max(pixel.x/pixel.y,.1),1,saturate(P(28)));
                    c=lerp(c,RGB(29),P(26)*smoothstep(1.35-max(P(27),.05)*1.15,1.35,length(d)));
                }
                if(P(34)>0 && ((flags&0xC0000000u)!=0xC0000000u)){
                    int2 cell=int2(floor(uv/pixel/max(P(35),.5)));
                    uint gs=uint(int(floor(seed+.5)));
                    uint gh=grainHash(uint(cell.x)^grainHash(uint(cell.y)^grainHash(gs)));
                    float weight=clamp(1-dot(c,float3(.2126,.7152,.0722))*.5,.2,1.);
                    float noise=float(gh&0x00FFFFFFu)*(1.0/16777216.0)-.5;
                    c=max(0,c+noise*P(34)*.5*weight);
                }
                return c;
            }
            [numthreads(8,8,1)] void main(uint3 id:SV_DispatchThreadID){
                uint w,h,x,y;dst.GetDimensions(w,h);
                if(id.x>=w||id.y>=h)return;
                bool fgHdrOut=((flags&0xC0000000u)==0xC0000000u);
                float2 uv=(float2(id.x,fgHdrOut?id.y:(h-1-id.y))+0.5)/float2(w,h);
                if((extraFlags&1u)!=0u){
                    float4 layer=(flags&4u)?samplePencil(uv):float4(0,0,0,0);
                    if(flags&0x40000000u){
                        if((extraFlags&2u)!=0u){
                            dst[id.xy]=float4(max(0,layer.rgb),saturate(layer.a));
                        }else{
                            float3 c=float3(1,1,1)*(1.0-layer.a)+layer.rgb;
                            dst[id.xy]=float4(max(0,c),1);
                        }
                        return;
                    }
                    float3 c=float3(1,1,1)*(1.0-layer.a)+layer.rgb;
                    if(flags&2u)c=mul(float3x3(1.70505,-0.62179,-0.08326,
                                               -0.13026,1.14080,-0.01055,
                                               -0.02400,-0.12897,1.15297),c);
                    c=saturate(c);
                    dst[id.xy]=float4(lerp(c*12.92,1.055*pow(c,1./2.4)-0.055,step(0.0031308,c)),1);
                    return;
                }
                if(flags&0x10000000){
                    dst[id.xy]=float4(lens((float2(id.xy)+.5)/float2(w,h),1./float2(w,h)),1);
                    return;
                }
                float3 c=process(uv,1.0/float2(w,h));
                if((flags&12)==4)c=composite(c,uv);
                if(flags&0x40000000u){
                    dst[id.xy]=float4(max(0,c),1);
                    return;
                }
                bool ppTonemapped=(P(0)>=.5 && P(9)>=.5 && P(10)>=.5);
                if(!ppTonemapped && viewLut[0].x>=.5){
                    dst[id.xy]=float4(applyViewLut(c),1);
                    return;
                }
                if(flags&2)c=mul(float3x3(1.70505,-0.62179,-0.08326,
                                           -0.13026,1.14080,-0.01055,
                                           -0.02400,-0.12897,1.15297),c);
                c=max(0,c);
                dst[id.xy]=float4(lerp(c*12.92,1.055*pow(c,1./2.4)-0.055,step(0.0031308,c)),1);
            })";
        if(FAILED(D3DCompile(src,strlen(src),nullptr,nullptr,nullptr,"main","cs_5_1",0,0,blob.ReleaseAndGetAddressOf(),err.ReleaseAndGetAddressOf())))
            throw std::runtime_error(err?(const char*)err->GetBufferPointer():"Live shader compilation failed");
        D3D12_HEAP_PROPERTIES upload={D3D12_HEAP_TYPE_UPLOAD};
        D3D12_RESOURCE_DESC buffer={D3D12_RESOURCE_DIMENSION_BUFFER,0,UINT64(w)*h*4,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
        check(dev->CreateCommittedResource(&upload,D3D12_HEAP_FLAG_NONE,&buffer,D3D12_RESOURCE_STATE_GENERIC_READ,nullptr,IID_PPV_ARGS(&pencil)));
        buffer.Width=sizeof(Imager);
        check(dev->CreateCommittedResource(&upload,D3D12_HEAP_FLAG_NONE,&buffer,D3D12_RESOURCE_STATE_GENERIC_READ,nullptr,IID_PPV_ARGS(&imager)));
        D3D12_SHADER_RESOURCE_VIEW_DESC srv{};
        srv.Format=DXGI_FORMAT_R32_FLOAT;
        srv.ViewDimension=D3D12_SRV_DIMENSION_BUFFER;
        srv.Shader4ComponentMapping=D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srv.Buffer.NumElements=sizeof(Imager)/sizeof(float);
        auto location=heap->GetCPUDescriptorHandleForHeapStart();
        auto inc=dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        location.ptr+=4*inc;
        dev->CreateShaderResourceView(imager.Get(),&srv,location);
        location.ptr+=7*inc;
        dev->CreateShaderResourceView(imager.Get(),&srv,location);
        ensureViewLutBuffer(kViewLutDefaultSize*kViewLutDefaultSize*kViewLutDefaultSize);
        bindOutlineAccumSrv(w,h);
        D3D12_COMPUTE_PIPELINE_STATE_DESC pd{};
        pd.pRootSignature=root.Get();pd.CS={blob->GetBufferPointer(),blob->GetBufferSize()};
        check(dev->CreateComputePipelineState(&pd,IID_PPV_ARGS(&pso)));
        D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
        D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_TEXTURE2D,0,w,h,1,1,desc.Format,{1,0},D3D12_TEXTURE_LAYOUT_UNKNOWN,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
        check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COMMON,nullptr,IID_PPV_ARGS(&target)));
        dev->CreateUnorderedAccessView(target.Get(),nullptr,nullptr,heap->GetCPUDescriptorHandleForHeapStart());
        {
            D3D12_DESCRIPTOR_HEAP_DESC fhd={D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV,UINT((kRtxFgMaxGenFrames+1)*3),D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE,0};
            check(dev->CreateDescriptorHeap(&fhd,IID_PPV_ARGS(&finalizeHeap)));
            D3D12_DESCRIPTOR_RANGE fr[2]={{D3D12_DESCRIPTOR_RANGE_TYPE_UAV,1,0,0,0},{D3D12_DESCRIPTOR_RANGE_TYPE_SRV,2,0,0,1}};
            D3D12_ROOT_PARAMETER fp[2]{};
            fp[0].ParameterType=D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;fp[0].DescriptorTable={2,fr};
            fp[1].ParameterType=D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;fp[1].Constants={0,0,4};
            D3D12_ROOT_SIGNATURE_DESC frs={2,fp};
            ComPtr<ID3DBlob> fblob,ferr;
            check(D3D12SerializeRootSignature(&frs,D3D_ROOT_SIGNATURE_VERSION_1,&fblob,&ferr));
            check(dev->CreateRootSignature(0,fblob->GetBufferPointer(),fblob->GetBufferSize(),IID_PPV_ARGS(&finalizeRoot)));
            const char* finSrc=R"(
                RWTexture2D<float4> dst:register(u0);
                Texture2D<float4> srcHdr:register(t0);
                Buffer<float4> viewLut:register(t1);
                cbuffer FinOpts:register(b0){uint finFlags;float grainAmt;float grainSize;float seed;}
                uint grainHash(uint v){
                    v=v*747796405u+2891336453u;
                    v=((v>>((v>>28u)+4u))^v)*277803737u;
                    return (v>>22u)^v;
                }
                float3 applyViewLut(float3 c){
                    float4 hdr=viewLut[0];
                    float N=hdr.y;
                    float K=max(hdr.z,1e-7);
                    float invLogDen=hdr.w;
                    float3 u=saturate(log2(1.0+max(c,0.0)/K)*invLogDen);
                    float3 p=u*(N-1.0);
                    uint3 i0=min(uint3(floor(p)),uint3(N-2.0,N-2.0,N-2.0));
                    float3 f=p-float3(i0);
                    uint nU=uint(N+.5),n2=nU*nU;
                    uint b0=1u+i0.x+i0.y*nU+i0.z*n2;
                    float3 c000=viewLut[b0].rgb,c100=viewLut[b0+1u].rgb;
                    float3 c010=viewLut[b0+nU].rgb,c110=viewLut[b0+nU+1u].rgb;
                    float3 c001=viewLut[b0+n2].rgb,c101=viewLut[b0+n2+1u].rgb;
                    float3 c011=viewLut[b0+n2+nU].rgb,c111=viewLut[b0+n2+nU+1u].rgb;
                    return saturate(lerp(lerp(lerp(c000,c100,f.x),lerp(c010,c110,f.x),f.y),
                                         lerp(lerp(c001,c101,f.x),lerp(c011,c111,f.x),f.y),f.z));
                }
                [numthreads(8,8,1)] void main(uint3 id:SV_DispatchThreadID){
                    uint w,h;dst.GetDimensions(w,h);
                    if(id.x>=w||id.y>=h)return;
                    float3 c=max(0,srcHdr[uint2(id.x,h-1-id.y)].rgb);
                    if(grainAmt>0){
                        int2 cell=int2(floor(float2(id.x,h-1-id.y)/max(grainSize,.5)));
                        uint gs=uint(int(floor(seed+.5)));
                        uint gh=grainHash(uint(cell.x)^grainHash(uint(cell.y)^grainHash(gs)));
                        float weight=clamp(1-dot(c,float3(.2126,.7152,.0722))*.5,.2,1.);
                        float noise=float(gh&0x00FFFFFFu)*(1.0/16777216.0)-.5;
                        c=max(0,c+noise*grainAmt*.5*weight);
                    }
                    bool ppTonemapped=((finFlags&2u)!=0u);
                    if(!ppTonemapped && viewLut[0].x>=.5){
                        dst[id.xy]=float4(applyViewLut(c),1);
                        return;
                    }
                    if((finFlags&1u)!=0u)c=mul(float3x3(1.70505,-0.62179,-0.08326,
                                                        -0.13026,1.14080,-0.01055,
                                                        -0.02400,-0.12897,1.15297),c);
                    c=max(0,c);
                    dst[id.xy]=float4(lerp(c*12.92,1.055*pow(c,1./2.4)-0.055,step(0.0031308,c)),1);
                })";
            if(FAILED(D3DCompile(finSrc,strlen(finSrc),nullptr,nullptr,nullptr,"main","cs_5_1",0,0,fblob.ReleaseAndGetAddressOf(),ferr.ReleaseAndGetAddressOf())))
                throw std::runtime_error(ferr?(const char*)ferr->GetBufferPointer():"Finalize shader compilation failed");
            D3D12_COMPUTE_PIPELINE_STATE_DESC fpd{};
            fpd.pRootSignature=finalizeRoot.Get();fpd.CS={fblob->GetBufferPointer(),fblob->GetBufferSize()};
            check(dev->CreateComputePipelineState(&fpd,IID_PPV_ARGS(&finalizePso)));
        }
        hWinmm=LoadLibraryW(L"winmm.dll");
        if(hWinmm){
            using TimeBeginFn=UINT(WINAPI*)(UINT);
            auto fnBegin=reinterpret_cast<TimeBeginFn>(GetProcAddress(hWinmm,"timeBeginPeriod"));
            if(fnBegin&&fnBegin(1)==0)timerPeriodActive=true;
        }
        hiResTimer=CreateWaitableTimerExW(nullptr,nullptr,0x00000002u,TIMER_ALL_ACCESS);
        if(!hiResTimer)hiResTimer=CreateWaitableTimerW(nullptr,TRUE,nullptr);
        burstThread=std::thread([this]{burstWorker();});
    }
    ~Display(){
        {
            std::lock_guard<std::mutex> lk(burstMutex);
            burstStop=true;
            pendingBank=-1;
            postFgHasPending=false;
            ++burstSeq;
        }
        burstCv.notify_all();
        if(burstThread.joinable())burstThread.join();
        if(hiResTimer){CloseHandle(hiResTimer);hiResTimer=nullptr;}
        if(hWinmm){
            if(timerPeriodActive){
                using TimeEndFn=UINT(WINAPI*)(UINT);
                auto fnEnd=reinterpret_cast<TimeEndFn>(GetProcAddress(hWinmm,"timeEndPeriod"));
                if(fnEnd)fnEnd(1);
                timerPeriodActive=false;
            }
            FreeLibrary(hWinmm);
            hWinmm=nullptr;
        }
        if(presentEvent){CloseHandle(presentEvent);presentEvent=nullptr;}
    }
    double presentTextureSync(ID3D12Resource* srcTex,uint64_t seq=0,uint32_t subIdx=0,uint32_t burstCount=1){
        using Clock=std::chrono::steady_clock;
        if(!swap||!srcTex)return 0.0;
        const auto tWake=Clock::now();
        ComPtr<ID3D12Resource> back;
        if(FAILED(swap->GetBuffer(swap->GetCurrentBackBufferIndex(),IID_PPV_ARGS(&back))))return 0.0;
        if(FAILED(presentAlloc->Reset())||FAILED(presentCmd->Reset(presentAlloc.Get(),nullptr)))return 0.0;
        D3D12_RESOURCE_BARRIER inB[2]={};
        inB[0].Transition={srcTex,D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_COPY_SOURCE};
        inB[1].Transition={back.Get(),D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,D3D12_RESOURCE_STATE_PRESENT,D3D12_RESOURCE_STATE_COPY_DEST};
        presentCmd->ResourceBarrier(2,inB);
        presentCmd->CopyResource(back.Get(),srcTex);
        D3D12_RESOURCE_BARRIER outB[2]={};
        outB[0].Transition={srcTex,D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,D3D12_RESOURCE_STATE_COPY_SOURCE,D3D12_RESOURCE_STATE_COMMON};
        outB[1].Transition={back.Get(),D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,D3D12_RESOURCE_STATE_COPY_DEST,D3D12_RESOURCE_STATE_PRESENT};
        presentCmd->ResourceBarrier(2,outB);
        if(FAILED(presentCmd->Close()))return 0.0;
        ID3D12CommandList* pl[]={presentCmd.Get()};
        presentQueue->ExecuteCommandLists(1,pl);
        if(tearingSupported){
            if(FAILED(swap->Present(0,DXGI_PRESENT_ALLOW_TEARING))){
                tearingSupported=false;
                swap->Present(0,0);
            }
        }else{
            swap->Present(0,0);
        }
        const uint64_t fv=++presentFenceVal;
        if(SUCCEEDED(presentQueue->Signal(presentFence.Get(),fv))){
            if(presentFence->GetCompletedValue()<fv){
                presentFence->SetEventOnCompletion(fv,presentEvent);
                WaitForSingleObject(presentEvent,INFINITE);
            }
        }
        const auto tDone=Clock::now();
        const double gpuWaitMs=std::chrono::duration<double,std::milli>(tDone-tWake).count();
        presentedFrames.fetch_add(1,std::memory_order_relaxed);
        if(onPresentTelemetry){
            const double doneMs=std::chrono::duration<double,std::milli>(tDone.time_since_epoch()).count();
            onPresentTelemetry(seq,subIdx,burstCount,doneMs,gpuWaitMs);
        }
        return gpuWaitMs;
    }
    double presentWarpSync(ID3D12Resource* frameA,ID3D12Resource* frameB,float alpha,uint64_t seq,uint32_t subIdx,uint32_t burstCount){
        using Clock=std::chrono::steady_clock;
        if(!swap||!frameA||!frameB||!postFg.ready)return 0.0;
        const auto tWake=Clock::now();
        ComPtr<ID3D12Resource> back;
        if(FAILED(swap->GetBuffer(swap->GetCurrentBackBufferIndex(),IID_PPV_ARGS(&back))))return 0.0;
        if(FAILED(presentAlloc->Reset())||FAILED(presentCmd->Reset(presentAlloc.Get(),nullptr)))return 0.0;
        postFg.warp(dev.Get(),presentCmd.Get(),frameA,frameB,alpha,back.Get());
        if(FAILED(presentCmd->Close()))return 0.0;
        ID3D12CommandList* pl[]={presentCmd.Get()};
        presentQueue->ExecuteCommandLists(1,pl);
        if(tearingSupported){
            if(FAILED(swap->Present(0,DXGI_PRESENT_ALLOW_TEARING))){
                tearingSupported=false;
                swap->Present(0,0);
            }
        }else{
            swap->Present(0,0);
        }
        const uint64_t fv=++presentFenceVal;
        if(SUCCEEDED(presentQueue->Signal(presentFence.Get(),fv))){
            if(presentFence->GetCompletedValue()<fv){
                presentFence->SetEventOnCompletion(fv,presentEvent);
                WaitForSingleObject(presentEvent,INFINITE);
            }
        }
        const auto tDone=Clock::now();
        const double gpuWaitMs=std::chrono::duration<double,std::milli>(tDone-tWake).count();
        presentedFrames.fetch_add(1,std::memory_order_relaxed);
        if(onPresentTelemetry){
            const double doneMs=std::chrono::duration<double,std::milli>(tDone.time_since_epoch()).count();
            onPresentTelemetry(seq,subIdx,burstCount,doneMs,gpuWaitMs);
        }
        return gpuWaitMs;
    }
    void capturePostFgInterpSync(ID3D12Resource* frameA,ID3D12Resource* frameB,float alpha,const Path& outPath){
        if(!frameA||!frameB||!postFg.ready||outPath.empty())return;
        if(FAILED(presentAlloc->Reset())||FAILED(presentCmd->Reset(presentAlloc.Get(),nullptr)))return;
        postFg.warp(dev.Get(),presentCmd.Get(),frameA,frameB,alpha,nullptr);
        auto srcDesc=postFg.interpTex->GetDesc();
        D3D12_PLACED_SUBRESOURCE_FOOTPRINT fp{};
        UINT64 bytes=0;
        dev->GetCopyableFootprints(&srcDesc,0,1,0,&fp,nullptr,nullptr,&bytes);
        ComPtr<ID3D12Resource> rb;
        D3D12_HEAP_PROPERTIES rhp{D3D12_HEAP_TYPE_READBACK};
        D3D12_RESOURCE_DESC rbd{D3D12_RESOURCE_DIMENSION_BUFFER,0,bytes,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
        if(FAILED(dev->CreateCommittedResource(&rhp,D3D12_HEAP_FLAG_NONE,&rbd,D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&rb))))return;
        LivePostFg::barrier(presentCmd.Get(),postFg.interpTex.Get(),D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_COPY_SOURCE);
        D3D12_TEXTURE_COPY_LOCATION from{postFg.interpTex.Get(),D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX};
        D3D12_TEXTURE_COPY_LOCATION to{rb.Get(),D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT};
        to.PlacedFootprint=fp;
        presentCmd->CopyTextureRegion(&to,0,0,0,&from,nullptr);
        LivePostFg::barrier(presentCmd.Get(),postFg.interpTex.Get(),D3D12_RESOURCE_STATE_COPY_SOURCE,D3D12_RESOURCE_STATE_COMMON);
        if(FAILED(presentCmd->Close()))return;
        ID3D12CommandList* pl[]={presentCmd.Get()};
        presentQueue->ExecuteCommandLists(1,pl);
        const uint64_t fv=++presentFenceVal;
        if(SUCCEEDED(presentQueue->Signal(presentFence.Get(),fv))){
            if(presentFence->GetCompletedValue()<fv){
                presentFence->SetEventOnCompletion(fv,presentEvent);
                WaitForSingleObject(presentEvent,INFINITE);
            }
        }
        char* data=nullptr;
        if(SUCCEEDED(rb->Map(0,nullptr,(void**)&data))){
            std::ofstream out(outPath,std::ios::binary);
            for(UINT y=0;y<h;++y)out.write(data+size_t(y)*fp.Footprint.RowPitch,size_t(w)*4);
            rb->Unmap(0,nullptr);
        }
    }
    bool waitBurstUntil(std::unique_lock<std::mutex>& lk,std::chrono::steady_clock::time_point target,uint64_t seq){
        using Clock=std::chrono::steady_clock;
        for(;;){
            if(burstStop||pendingBank>=0||postFgHasPending||burstSeq!=seq)return false;
            const auto now=Clock::now();
            if(now>=target)return true;
            const auto remUs=std::chrono::duration_cast<std::chrono::microseconds>(target-now).count();
            if(remUs>2500){
                const auto wakeBefore=target-std::chrono::microseconds(2000);
                burstCv.wait_until(lk,wakeBefore,[&]{return burstStop||pendingBank>=0||postFgHasPending||burstSeq!=seq;});
            }else if(remUs>400&&hiResTimer){
                lk.unlock();
                LARGE_INTEGER due{};
                due.QuadPart=-static_cast<LONGLONG>(remUs-250)*10LL;
                if(SetWaitableTimer(hiResTimer,&due,0,nullptr,nullptr,FALSE)){
                    WaitForSingleObject(hiResTimer,2);
                }else{
                    std::this_thread::yield();
                }
                lk.lock();
            }else{
                lk.unlock();
                std::this_thread::yield();
                lk.lock();
            }
        }
    }
    void burstWorker(){
        using Clock=std::chrono::steady_clock;
        SetThreadPriority(GetCurrentThread(),THREAD_PRIORITY_HIGHEST);
        for(;;){
            bool isPostFg=false;
            PostFgJob fgJob{};
            int bank=-1;
            uint32_t count=0;
            double intervalSec=0.0;
            uint64_t seq=0;
            {
                std::unique_lock<std::mutex> lk(burstMutex);
                burstCv.wait(lk,[&]{return burstStop||postFgHasPending||pendingBank>=0;});
                if(burstStop)break;
                if(postFgHasPending){
                    isPostFg=true;
                    fgJob=std::move(postFgPending);
                    postFgHasPending=false;
                    postFgPresenting=true;
                    postFgCurSlot=fgJob.slot;
                }else{
                    bank=pendingBank;
                    pendingBank=-1;
                    presentingBank=bank;
                    count=burstBanks[bank].count;
                    intervalSec=burstBanks[bank].intervalSec;
                    seq=burstBanks[bank].seq;
                }
            }
            if(isPostFg){
                ID3D12Resource* texB=(fgJob.slot>=0&&fgJob.slot<kPostFgRingSize)?postFgRing[fgJob.slot].Get():nullptr;
                ID3D12Resource* texA=(postFgPrevSlot>=0&&postFgPrevSlot<kPostFgRingSize)?postFgRing[postFgPrevSlot].Get():nullptr;
                if(texB){
                    if(fgJob.isCut||!texA||fgJob.mult<2u||!postFg.ready){
                        const double gpuMs=presentTextureSync(texB,fgJob.seq,0u,1u);
                        emaPresentGpuMs=emaPresentGpuMs*0.75+std::clamp(gpuMs,0.05,30.0)*0.25;
                        lastPresentDone=Clock::now();
                        hasLastPresent=true;
                        postFgPrevPyrBuilt=false;
                    }else{
                        if(SUCCEEDED(presentAlloc->Reset())&&SUCCEEDED(presentCmd->Reset(presentAlloc.Get(),nullptr))){
                            postFg.computeFlow(dev.Get(),presentCmd.Get(),texA,texB,!postFgPrevPyrBuilt);
                            if(SUCCEEDED(presentCmd->Close())){
                                ID3D12CommandList* pl[]={presentCmd.Get()};
                                presentQueue->ExecuteCommandLists(1,pl);
                                const uint64_t fv=++presentFenceVal;
                                if(SUCCEEDED(presentQueue->Signal(presentFence.Get(),fv))){
                                    if(presentFence->GetCompletedValue()<fv){
                                        presentFence->SetEventOnCompletion(fv,presentEvent);
                                        WaitForSingleObject(presentEvent,INFINITE);
                                    }
                                }
                                postFgPrevPyrBuilt=true;
                            }
                        }
                        if(!fgJob.captureInterpPath.empty()){
                            capturePostFgInterpSync(texA,texB,0.5f,fgJob.captureInterpPath);
                        }
                        const uint32_t subCount=std::clamp(fgJob.mult,2u,6u);
                        const double totalSpan=std::clamp(fgJob.spanSec,0.004,0.50);
                        const double stepSec=std::clamp(totalSpan/double(subCount),1.0/360.0,0.25);
                        const auto tFlowDone=Clock::now();
                        auto tAnchor=tFlowDone;
                        if(hasLastPresent){
                            const double sinceLast=std::chrono::duration<double>(tFlowDone-lastPresentDone).count();
                            if(sinceLast>=0.0&&sinceLast<stepSec*0.92){
                                const double wait0=std::max(0.0,stepSec-sinceLast-std::clamp(emaPresentGpuMs*0.001*0.5,0.0,stepSec*0.35));
                                if(wait0>0.0003){
                                    const auto target0=tFlowDone+std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(wait0));
                                    std::unique_lock<std::mutex> lk(burstMutex);
                                    waitBurstUntil(lk,target0,fgJob.seq);
                                }
                            }
                            tAnchor=Clock::now();
                        }
                        bool interruptedByNewFrame=false;
                        bool flushCancelled=false;
                        for(uint32_t i=1u;i<subCount;++i){
                            if(i>1u){
                                const double leadSec=std::clamp(emaPresentGpuMs*0.001*0.75,0.0,stepSec*0.40);
                                const double offsetSec=std::max(0.0,stepSec*double(i-1u)-leadSec);
                                const auto nextAt=tAnchor+std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(offsetSec));
                                std::unique_lock<std::mutex> lk(burstMutex);
                                if(!waitBurstUntil(lk,nextAt,fgJob.seq)){
                                    if(burstStop||!postFgHasPending){flushCancelled=true;}
                                    else{interruptedByNewFrame=true;}
                                    burstAbortedCount.fetch_add(1,std::memory_order_relaxed);
                                    burstDroppedSubFrames.fetch_add(subCount-i,std::memory_order_relaxed);
                                    break;
                                }
                            }
                            const float alpha=float(i)/float(subCount);
                            const double gpuMs=presentWarpSync(texA,texB,alpha,fgJob.seq,i-1u,subCount);
                            emaPresentGpuMs=emaPresentGpuMs*0.75+std::clamp(gpuMs,0.05,30.0)*0.25;
                            lastPresentDone=Clock::now();
                            hasLastPresent=true;
                        }
                        if(!flushCancelled){
                            if(!interruptedByNewFrame){
                                const double leadSec=std::clamp(emaPresentGpuMs*0.001*0.75,0.0,stepSec*0.40);
                                const double offsetSec=std::max(0.0,stepSec*double(subCount-1u)-leadSec);
                                const auto realAt=tAnchor+std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(offsetSec));
                                std::unique_lock<std::mutex> lk(burstMutex);
                                if(!waitBurstUntil(lk,realAt,fgJob.seq)){
                                    if(burstStop||!postFgHasPending)flushCancelled=true;
                                }
                            }
                            if(!flushCancelled){
                                const double gpuMs=presentTextureSync(texB,fgJob.seq,subCount-1u,subCount);
                                emaPresentGpuMs=emaPresentGpuMs*0.75+std::clamp(gpuMs,0.05,30.0)*0.25;
                                lastPresentDone=Clock::now();
                                hasLastPresent=true;
                            }
                        }
                        postFg.swapPyramids();
                    }
                }
                {
                    std::lock_guard<std::mutex> lk(burstMutex);
                    postFgPrevSlot=fgJob.slot;
                    postFgCurSlot=-1;
                    postFgPresenting=false;
                }
                burstCv.notify_all();
                continue;
            }
            const auto tArr=Clock::now();
            const double totalSpanSec=intervalSec*double(count);
            double effIntervalSec=intervalSec;
            bool aborted=false;
            if(hasLastPresent&&intervalSec>0.0005){
                const double sinceLastSec=std::chrono::duration<double>(tArr-lastPresentDone).count();
                if(sinceLastSec>=0.0&&sinceLastSec<intervalSec*0.90){
                    const double lead0=std::clamp(emaPresentGpuMs*0.001*0.35,0.0,intervalSec*0.25);
                    const double delaySec=std::min(std::max(0.0,intervalSec-sinceLastSec-lead0),intervalSec*0.70);
                    if(delaySec>0.0004){
                        const auto target0=tArr+std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(delaySec));
                        std::unique_lock<std::mutex> lk(burstMutex);
                        if(!waitBurstUntil(lk,target0,seq)){
                            aborted=true;
                            burstAbortedCount.fetch_add(1,std::memory_order_relaxed);
                            burstDroppedSubFrames.fetch_add(count,std::memory_order_relaxed);
                        }
                    }
                    if(!aborted){
                        effIntervalSec=std::max(0.001,(totalSpanSec-delaySec)/double(count));
                    }
                }
            }
            if(!aborted&&count>0u){
                presentTextureSync(burstBanks[bank].tex[0].Get(),seq,0u,count);
                const auto t0=Clock::now();
                lastPresentDone=t0;
                hasLastPresent=true;
                for(uint32_t i=1;i<count;++i){
                    if(effIntervalSec>0.0005){
                        const double leadSec=std::clamp(emaPresentGpuMs*0.001*0.85,0.0,effIntervalSec*0.45);
                        const double offsetSec=std::max(0.0,effIntervalSec*double(i)-leadSec);
                        const auto nextAt=t0+std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(offsetSec));
                        std::unique_lock<std::mutex> lk(burstMutex);
                        if(!waitBurstUntil(lk,nextAt,seq)){
                            burstAbortedCount.fetch_add(1,std::memory_order_relaxed);
                            burstDroppedSubFrames.fetch_add(count-i,std::memory_order_relaxed);
                            break;
                        }
                    }
                    const double gpuMs=presentTextureSync(burstBanks[bank].tex[i].Get(),seq,i,count);
                    emaPresentGpuMs=emaPresentGpuMs*0.75+std::clamp(gpuMs,0.05,30.0)*0.25;
                    lastPresentDone=Clock::now();
                }
            }
            {
                std::lock_guard<std::mutex> lk(burstMutex);
                presentingBank=-1;
            }
            burstCv.notify_all();
        }
    }
    void flushBurst(){
        std::unique_lock<std::mutex> lk(burstMutex);
        pendingBank=-1;
        postFgHasPending=false;
        ++burstSeq;
        burstCv.notify_all();
        burstCv.wait(lk,[&]{return presentingBank<0&&!postFgPresenting;});
        postFgPrevSlot=-1;
        postFgCurSlot=-1;
        postFgPrevPyrBuilt=false;
        hasLastPresent=false;
    }
    ID3D12Resource* acquirePostFgSlot(int& outSlot){
        std::lock_guard<std::mutex> lk(burstMutex);
        int chosen=-1;
        for(int s=0;s<kPostFgRingSize;++s){
            if(s!=postFgPrevSlot&&s!=postFgCurSlot&&(!postFgHasPending||s!=postFgPending.slot)){
                chosen=s;
                break;
            }
        }
        if(chosen<0)chosen=0;
        if(!postFgRing[chosen]){
            D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
            D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_TEXTURE2D,0,w,h,1,1,DXGI_FORMAT_R8G8B8A8_UNORM,{1,0},D3D12_TEXTURE_LAYOUT_UNKNOWN,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
            check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COMMON,nullptr,IID_PPV_ARGS(&postFgRing[chosen])));
        }
        outSlot=chosen;
        return postFgRing[chosen].Get();
    }
    void submitPostFgFrame(int slot,uint32_t mult,double spanSec,bool isCut,Path captureInterpPath={}){
        {
            std::lock_guard<std::mutex> lk(burstMutex);
            postFgPending={slot,mult,spanSec,isCut,++burstSeq,std::move(captureInterpPath)};
            postFgHasPending=true;
        }
        burstCv.notify_all();
    }
    int acquireWriteBank(uint32_t neededCount){
        std::unique_lock<std::mutex> lk(burstMutex);
        if(presentingBank==writeBank){
            // If worker is still finishing the bank we want to reuse, try the other bank first.
            if(presentingBank!=(writeBank^1))writeBank^=1;
            else{
                ++burstSeq;
                burstCv.notify_all();
                burstCv.wait(lk,[&]{return presentingBank!=writeBank;});
            }
        }
        auto& bank=burstBanks[writeBank];
        for(uint32_t i=0;i<neededCount&&i<=kRtxFgMaxGenFrames;++i){
            if(!bank.tex[i]){
                D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
                D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_TEXTURE2D,0,w,h,1,1,DXGI_FORMAT_R8G8B8A8_UNORM,{1,0},D3D12_TEXTURE_LAYOUT_UNKNOWN,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
                check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COMMON,nullptr,IID_PPV_ARGS(&bank.tex[i])));
            }
        }
        return writeBank;
    }
    void submitBurst(int bank,uint32_t count,double intervalSec){
        {
            std::lock_guard<std::mutex> lk(burstMutex);
            burstBanks[bank].count=count;
            burstBanks[bank].intervalSec=intervalSec;
            burstBanks[bank].seq=++burstSeq;
            pendingBank=bank;
            writeBank=bank^1;
        }
        burstCv.notify_all();
    }
    uint64_t takePresentedFrames(){return presentedFrames.exchange(0,std::memory_order_relaxed);}
    void transition(ID3D12Resource* r,D3D12_RESOURCE_STATES from,D3D12_RESOURCE_STATES to){
        D3D12_RESOURCE_BARRIER b{};
        b.Transition={r,D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,from,to};
        cmd->ResourceBarrier(1,&b);
    }
    void releaseOffscreen(){
        offTarget.Reset();offFocused.Reset();offReadback.Reset();offPencil.Reset();
        offW=offH=0;
    }
    void ensureOffscreen(UINT rw,UINT rh){
        if(offTarget&&offW==rw&&offH==rh)return;
        releaseOffscreen();
        offW=rw;offH=rh;
        D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
        D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_TEXTURE2D,0,rw,rh,1,1,DXGI_FORMAT_R16G16B16A16_FLOAT,{1,0},D3D12_TEXTURE_LAYOUT_UNKNOWN,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
        check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&offTarget)));
        UINT64 bytes=0;
        dev->GetCopyableFootprints(&rd,0,1,0,&offFootprint,nullptr,nullptr,&bytes);
        D3D12_HEAP_PROPERTIES rhp={D3D12_HEAP_TYPE_READBACK};
        D3D12_RESOURCE_DESC rb={D3D12_RESOURCE_DIMENSION_BUFFER,0,bytes,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
        check(dev->CreateCommittedResource(&rhp,D3D12_HEAP_FLAG_NONE,&rb,D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&offReadback)));
    }
    // High-quality offline compositor at arbitrary resolution rw x rh outputting Linear HDR RGBA16F.
    void compositeOffscreenHdr(
        RtxEngine& e,const RtxInteropFrame& frame,const RtxFrameParams& camera,int time,
        UINT rw,UINT rh,const Path& layer,const CpuFrame& cpuFrame,LiveInk* customInk,
        bool skipTonemapForExr,std::vector<uint16_t>& outRgba16f,float ssaaScale=1.0f,bool transparentBg=false
    ){
        flushBurst();
        ensureOffscreen(rw,rh);
        bool hasInk=false;
        ID3D12Resource* exactBuf=pencil.Get();
        if(lines&&!layer.empty()&&rw==w&&rh==h){
            std::ifstream src(layer,std::ios::binary);
            if(src){
                char* dst=nullptr;
                check(pencil->Map(0,nullptr,(void**)&dst));
                hasInk=bool(src.read(dst,size_t(w)*h*4));
                pencil->Unmap(0,nullptr);
            }
        }
        float localParams[48]={};
        std::memcpy(localParams,params,sizeof(localParams));
        if(skipTonemapForExr)localParams[10]=0.0f;
        if(ssaaScale>1.001f)localParams[35]=std::max(localParams[35],0.5f)*ssaaScale;
        const bool hasVol=frame.valid?frame.hasVolFog:(cpuFrame.volFog&&cpuFrame.vw&&cpuFrame.vh);
        const bool hasDepth=frame.valid?bool(frame.depth.ntHandle):(cpuFrame.depth&&cpuFrame.dw&&cpuFrame.dh);
        localParams[46]=camera.dofFocusDist;
        localParams[47]=(hasDepth&&localParams[46]>0)?camera.dofApertureRadius:0.f;
        const bool useDepth=hasDepth&&((localParams[0]&&localParams[36])||localParams[47]>0);
        if(!useDepth)localParams[36]=0;

        check(alloc->Reset());check(cmd->Reset(alloc.Get(),pso.Get()));
        auto stride=dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        auto cpu=heap->GetCPUDescriptorHandleForHeapStart();
        ID3D12Resource* bound[3]={};
        if(frame.valid){
            for(int i=0;i<3;++i){
                cpu.ptr+=stride;
                const auto& tex=i==2?frame.depth:i?frame.volFog:frame.color;
                if((i==1&&!hasVol)||(i==2&&!useDepth)){dev->CreateShaderResourceView(bound[0],nullptr,cpu);continue;}
                if(!input[i]||gen[i]!=tex.generation){
                    input[i].Reset();
                    check(dev->OpenSharedHandle(tex.ntHandle,IID_PPV_ARGS(&input[i])));
                    gen[i]=tex.generation;
                }
                bound[i]=input[i].Get();
                dev->CreateShaderResourceView(bound[i],nullptr,cpu);
                transition(bound[i],D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            }
        }else{
            if(!cpuFrame.color||!cpuFrame.cw||!cpuFrame.ch)
                throw std::runtime_error("DX12 rendered surface unavailable");
            cpuInput[0].ensure(dev.Get(),cpuFrame.cw,cpuFrame.ch,DXGI_FORMAT_R16G16B16A16_FLOAT,8);
            cpuInput[0].copyFrom(cmd.Get(),cpuFrame.color);
            bound[0]=cpuInput[0].tex.Get();
            if(hasVol){
                cpuInput[1].ensure(dev.Get(),cpuFrame.vw,cpuFrame.vh,DXGI_FORMAT_R16G16B16A16_FLOAT,8);
                cpuInput[1].copyFrom(cmd.Get(),cpuFrame.volFog);
                bound[1]=cpuInput[1].tex.Get();
            }
            if(useDepth){
                cpuInput[2].ensure(dev.Get(),cpuFrame.dw,cpuFrame.dh,DXGI_FORMAT_R32_FLOAT,4);
                cpuInput[2].copyFrom(cmd.Get(),cpuFrame.depth);
                bound[2]=cpuInput[2].tex.Get();
            }
            for(int i=0;i<3;++i){
                cpu.ptr+=stride;
                dev->CreateShaderResourceView(bound[i]?bound[i]:bound[0],nullptr,cpu);
            }
        }
        const bool blur=shading&&localParams[47]>0;
        if(blur){
            if(!offFocused){
                auto rd=offTarget->GetDesc();
                D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
                check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&offFocused)));
            }
            auto slot=heap->GetCPUDescriptorHandleForHeapStart();
            slot.ptr+=7*stride;
            dev->CreateUnorderedAccessView(offTarget.Get(),nullptr,nullptr,slot);
            slot.ptr+=stride;
            dev->CreateShaderResourceView(offFocused.Get(),nullptr,slot);
            slot.ptr+=stride;
            dev->CreateShaderResourceView(offFocused.Get(),nullptr,slot);
            slot.ptr+=stride;
            dev->CreateShaderResourceView(bound[2]?bound[2]:bound[0],nullptr,slot);
        }
        dev->CreateUnorderedAccessView(blur?offFocused.Get():offTarget.Get(),nullptr,nullptr,heap->GetCPUDescriptorHandleForHeapStart());
        LiveInk* activeInk=customInk?customInk:&gpuInk;
        const bool preview=lines&&!hasInk&&activeInk&&activeInk->draw(cmd.Get(),e,camera);
        const bool hasOutline=shading&&gpuOutline.draw(cmd.Get(),dev.Get(),e,camera,rw,rh,time);
        bindOutlineAccumSrv(rw,rh);
        cmd->SetPipelineState(pso.Get());
        ID3D12DescriptorHeap* heaps[]={heap.Get()};
        cmd->SetDescriptorHeaps(1,heaps);
        cmd->SetComputeRootSignature(root.Get());
        cmd->SetComputeRootDescriptorTable(0,heap->GetGPUDescriptorHandleForHeapStart());
        cmd->SetComputeRootShaderResourceView(2,(preview?activeInk->rgba.Get():exactBuf)->GetGPUVirtualAddress());
        UINT flags=UINT(hasVol)|(acescg?2u:0u)|((hasInk||preview)?4u:0u)|(beforeFx?8u:0u)|0x40000000u|0x80000000u;
        flags|=(camera.dofBlades&63u)<<4;
        flags|=UINT(std::clamp(camera.dofCurvature,0.f,1.f)*255.f)<<10;
        flags|=UINT((std::log2(std::clamp(camera.dofAspectRatio,.1f,10.f))/6.643857f+.5f)*1023.f+.5f)<<18;
        cmd->SetComputeRoot32BitConstant(1,flags|(blur?0x10000000u:0u),0);
        float lens[]={camera.camNear,camera.camFar,float(time)};
        float view[]={camera.camPos[0],camera.camPos[1],camera.camPos[2],std::tan(camera.camFovY*.5f),
                      camera.camRight[1],camera.camUp[1],camera.camFwd[1],camera.dofRotationRad};
        cmd->SetComputeRoot32BitConstants(1,3,lens,1);
        cmd->SetComputeRoot32BitConstants(1,48,localParams,4);
        cmd->SetComputeRoot32BitConstants(1,8,view,52);
        const UINT extraFlags=(shading?0u:1u)|((!shading&&transparentBg)?2u:0u)|(hasOutline?4u:0u);
        cmd->SetComputeRoot32BitConstant(1,extraFlags,60);
        cmd->Dispatch((rw+7)/8,(rh+7)/8,1);
        if(blur){
            transition(offFocused.Get(),D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            auto gpu=heap->GetGPUDescriptorHandleForHeapStart();
            gpu.ptr+=7*stride;
            cmd->SetComputeRootDescriptorTable(0,gpu);
            cmd->SetComputeRoot32BitConstant(1,flags|0x20000000u,0);
            cmd->Dispatch((rw+7)/8,(rh+7)/8,1);
            transition(offFocused.Get(),D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        }
        for(int i=0;i<3;++i)
            if(bound[i])transition(bound[i],D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_COMMON);
        transition(offTarget.Get(),D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_COPY_SOURCE);
        D3D12_TEXTURE_COPY_LOCATION from={offTarget.Get(),D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX};
        D3D12_TEXTURE_COPY_LOCATION to={offReadback.Get(),D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT};
        to.PlacedFootprint=offFootprint;
        cmd->CopyTextureRegion(&to,0,0,0,&from,nullptr);
        transition(offTarget.Get(),D3D12_RESOURCE_STATE_COPY_SOURCE,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        check(cmd->Close());
        ID3D12CommandList* list[]={cmd.Get()};
        queue->ExecuteCommandLists(1,list);
        e.waitInteropDx12Done();

        // Restore descriptor slots 8 & 9 if live viewer uses `focused` later.
        if(focused){
            auto slot=heap->GetCPUDescriptorHandleForHeapStart();
            slot.ptr+=8*stride;
            dev->CreateShaderResourceView(focused.Get(),nullptr,slot);
            slot.ptr+=stride;
            dev->CreateShaderResourceView(focused.Get(),nullptr,slot);
        }

        char* mapped=nullptr;
        check(offReadback->Map(0,nullptr,(void**)&mapped));
        outRgba16f.resize(size_t(rw)*rh*4u);
        const size_t rowBytes=size_t(rw)*8u;
        for(UINT y=0;y<rh;++y){
            std::memcpy(reinterpret_cast<char*>(outRgba16f.data())+size_t(y)*rowBytes,
                        mapped+size_t(y)*offFootprint.Footprint.RowPitch,rowBytes);
        }
        offReadback->Unmap(0,nullptr);
    }
    void present(RtxEngine& e,const RtxInteropFrame& frame,const RtxFrameParams& camera,int time,Path layer,Path capture={},const CpuFrame& cpuFrame={},int fgSlot=-1,bool reuseInk=false,ID3D12Resource* outTexOverride=nullptr,bool postCompositeFgHdr=false){
        if(!outTexOverride&&!postCompositeFgHdr)flushBurst();
        if(postCompositeFgHdr&&!fgCompTex){
            D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
            D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_TEXTURE2D,0,w,h,1,1,DXGI_FORMAT_R16G16B16A16_FLOAT,{1,0},D3D12_TEXTURE_LAYOUT_UNKNOWN,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
            check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COMMON,nullptr,IID_PPV_ARGS(&fgCompTex)));
        }
        ID3D12Resource* dstTarget=postCompositeFgHdr?fgCompTex.Get():(outTexOverride?outTexOverride:target.Get());
        bool hasInk=false;
        if(reuseInk){
            hasInk=lastHasInk;
        }else if(lines&&!layer.empty()){
            std::ifstream src(layer,std::ios::binary);
            if(src){
                char* dst=nullptr;
                check(pencil->Map(0,nullptr,(void**)&dst));
                hasInk=bool(src.read(dst,size_t(w)*h*4));
                pencil->Unmap(0,nullptr);
            }
        }
        ComPtr<ID3D12Resource> readback,inkReadback;
        D3D12_PLACED_SUBRESOURCE_FOOTPRINT footprint{};
        check(alloc->Reset());check(cmd->Reset(alloc.Get(),pso.Get()));
        transition(dstTarget,D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        const bool hasVol=frame.valid?frame.hasVolFog:(cpuFrame.volFog&&cpuFrame.vw&&cpuFrame.vh);
        const bool hasDepth=frame.valid?bool(frame.depth.ntHandle):(cpuFrame.depth&&cpuFrame.dw&&cpuFrame.dh);
        params[46]=camera.dofFocusDist;
        params[47]=(hasDepth&&params[46]>0)?camera.dofApertureRadius:0.f;
        const bool useDepth=hasDepth&&((params[0]&&params[36])||params[47]>0);
        if(!useDepth)params[36]=0;
        auto stride=dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        auto cpu=heap->GetCPUDescriptorHandleForHeapStart();
        ID3D12Resource* bound[3]={};
        if(frame.valid){
            const bool useFgSlot=(fgSlot>=0&&fgSlot<int(kRtxFgMaxGenFrames)&&fgSlot<int(frame.fgGenCount)&&frame.fgGen[fgSlot].ntHandle);
            for(int i=0;i<3;++i){
                cpu.ptr+=stride;
                const auto& tex=i==2?frame.depth:i?frame.volFog:(useFgSlot?frame.fgGen[fgSlot]:frame.color);
                if((i==1&&!hasVol)||(i==2&&!useDepth)){dev->CreateShaderResourceView(bound[0],nullptr,cpu);continue;}
                auto& cacheRes=(i==0&&useFgSlot)?fgInput[fgSlot]:input[i];
                auto& cacheGen=(i==0&&useFgSlot)?fgGen[fgSlot]:gen[i];
                if(!cacheRes||cacheGen!=tex.generation){
                    cacheRes.Reset();
                    check(dev->OpenSharedHandle(tex.ntHandle,IID_PPV_ARGS(&cacheRes)));
                    cacheGen=tex.generation;
                }
                bound[i]=cacheRes.Get();
                dev->CreateShaderResourceView(bound[i],nullptr,cpu);
                transition(bound[i],D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            }
        }else{
            if(!cpuFrame.color||!cpuFrame.cw||!cpuFrame.ch)
                throw std::runtime_error("DX12 rendered surface unavailable");
            cpuInput[0].ensure(dev.Get(),cpuFrame.cw,cpuFrame.ch,DXGI_FORMAT_R16G16B16A16_FLOAT,8);
            cpuInput[0].copyFrom(cmd.Get(),cpuFrame.color);
            bound[0]=cpuInput[0].tex.Get();
            if(hasVol){
                cpuInput[1].ensure(dev.Get(),cpuFrame.vw,cpuFrame.vh,DXGI_FORMAT_R16G16B16A16_FLOAT,8);
                cpuInput[1].copyFrom(cmd.Get(),cpuFrame.volFog);
                bound[1]=cpuInput[1].tex.Get();
            }
            if(useDepth){
                cpuInput[2].ensure(dev.Get(),cpuFrame.dw,cpuFrame.dh,DXGI_FORMAT_R32_FLOAT,4);
                cpuInput[2].copyFrom(cmd.Get(),cpuFrame.depth);
                bound[2]=cpuInput[2].tex.Get();
            }
            for(int i=0;i<3;++i){
                cpu.ptr+=stride;
                dev->CreateShaderResourceView(bound[i]?bound[i]:bound[0],nullptr,cpu);
            }
        }
        const bool blur=shading&&params[47]>0;
        if(blur){
            auto slot=heap->GetCPUDescriptorHandleForHeapStart();
            slot.ptr+=7*stride;
            if(!focused){
                auto rd=target->GetDesc();
                rd.Format=DXGI_FORMAT_R16G16B16A16_FLOAT;
                D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
                check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&focused)));
                slot.ptr+=stride;
                dev->CreateShaderResourceView(focused.Get(),nullptr,slot);
                slot.ptr+=stride;
                dev->CreateShaderResourceView(focused.Get(),nullptr,slot);
            }
            slot=heap->GetCPUDescriptorHandleForHeapStart();
            slot.ptr+=7*stride;
            dev->CreateUnorderedAccessView(dstTarget,nullptr,nullptr,slot);
            slot=heap->GetCPUDescriptorHandleForHeapStart();
            slot.ptr+=10*stride;
            dev->CreateShaderResourceView(bound[2]?bound[2]:bound[0],nullptr,slot);
        }
        dev->CreateUnorderedAccessView(blur?focused.Get():dstTarget,nullptr,nullptr,heap->GetCPUDescriptorHandleForHeapStart());
        const bool preview=reuseInk?(lines&&!hasInk&&lastPreview):(lines&&!hasInk&&gpuInk.draw(cmd.Get(),e,camera));
        const bool hasOutline=reuseInk?(shading&&lastHasOutline):(shading&&gpuOutline.draw(cmd.Get(),dev.Get(),e,camera,w,h,time));
        if(!reuseInk){lastHasInk=hasInk;lastPreview=preview;lastHasOutline=hasOutline;}
        bindOutlineAccumSrv(w,h);
        cmd->SetPipelineState(pso.Get());
        ID3D12DescriptorHeap* heaps[]={heap.Get()};
        cmd->SetDescriptorHeaps(1,heaps);
        cmd->SetComputeRootSignature(root.Get());
        cmd->SetComputeRootDescriptorTable(0,heap->GetGPUDescriptorHandleForHeapStart());
        cmd->SetComputeRootShaderResourceView(2,(preview?gpuInk.rgba.Get():pencil.Get())->GetGPUVirtualAddress());
        UINT flags=UINT(hasVol)|(acescg?2u:0u)|((hasInk||preview)?4u:0u)|(beforeFx?8u:0u);
        flags|=(camera.dofBlades&63u)<<4;
        flags|=UINT(std::clamp(camera.dofCurvature,0.f,1.f)*255.f)<<10;
        flags|=UINT((std::log2(std::clamp(camera.dofAspectRatio,.1f,10.f))/6.643857f+.5f)*1023.f+.5f)<<18;
        const UINT hdrFlag=postCompositeFgHdr?0xC0000000u:0u;
        cmd->SetComputeRoot32BitConstant(1,flags|(blur?0x10000000u:hdrFlag),0);
        float lens[]={camera.camNear,camera.camFar,float(time)};
        float view[]={camera.camPos[0],camera.camPos[1],camera.camPos[2],std::tan(camera.camFovY*.5f),
                      camera.camRight[1],camera.camUp[1],camera.camFwd[1],camera.dofRotationRad};
        cmd->SetComputeRoot32BitConstants(1,3,lens,1);
        cmd->SetComputeRoot32BitConstants(1,48,params,4);
        cmd->SetComputeRoot32BitConstants(1,8,view,52);
        const UINT extraFlags=(shading?0u:1u)|(hasOutline?4u:0u);
        cmd->SetComputeRoot32BitConstant(1,extraFlags,60);
        cmd->Dispatch((w+7)/8,(h+7)/8,1);
        if(blur){
            // Sharpen, chromatic aberration and bloom must all sample the
            // same focused HDR image, never the sharp original RGB channels.
            transition(focused.Get(),D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            auto gpu=heap->GetGPUDescriptorHandleForHeapStart();
            gpu.ptr+=7*stride;
            cmd->SetComputeRootDescriptorTable(0,gpu);
            cmd->SetComputeRoot32BitConstant(1,flags|0x20000000u|hdrFlag,0);
            cmd->Dispatch((w+7)/8,(h+7)/8,1);
            transition(focused.Get(),D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        }
        for(int i=0;i<3;++i)
            if(bound[i])transition(bound[i],D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_COMMON);
        if(!capture.empty()){
            transition(dstTarget,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_COPY_SOURCE);
            auto src=dstTarget->GetDesc();UINT64 bytes=0;
            dev->GetCopyableFootprints(&src,0,1,0,&footprint,nullptr,nullptr,&bytes);
            D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_BUFFER,0,bytes,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
            D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_READBACK};
            check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&readback)));
            if(preview && capture.extension()==".rgba"){
                rd.Width=UINT64(w)*h*4;
                check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&inkReadback)));
                transition(gpuInk.rgba.Get(),D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_COPY_SOURCE);
                cmd->CopyBufferRegion(inkReadback.Get(),0,gpuInk.rgba.Get(),0,rd.Width);
                transition(gpuInk.rgba.Get(),D3D12_RESOURCE_STATE_COPY_SOURCE,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            }
            D3D12_TEXTURE_COPY_LOCATION from={dstTarget,D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX};
            D3D12_TEXTURE_COPY_LOCATION to={readback.Get(),D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT};
            to.PlacedFootprint=footprint;
            cmd->CopyTextureRegion(&to,0,0,0,&from,nullptr);
            transition(dstTarget,D3D12_RESOURCE_STATE_COPY_SOURCE,D3D12_RESOURCE_STATE_COMMON);
        }else{
            transition(dstTarget,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_COMMON);
        }
        check(cmd->Close());
        ID3D12CommandList* list[]={cmd.Get()};
        queue->ExecuteCommandLists(1,list);
        if(postCompositeFgHdr)return;
        e.waitInteropDx12Done();
        if(!outTexOverride){
            presentTextureSync(dstTarget);
        }
        if(readback){
            char* data=nullptr;
            check(readback->Map(0,nullptr,(void**)&data));
            std::ofstream out(capture,std::ios::binary);
            for(UINT i=0;i<h;++i)out.write(data+i*footprint.Footprint.RowPitch,w*4);
            readback->Unmap(0,nullptr);
            out.close();
            if(!out)throw std::runtime_error("Cannot write capture file");
            if(inkReadback){
                check(inkReadback->Map(0,nullptr,(void**)&data));
                std::ofstream ink(Path(capture).replace_extension(".ink"),std::ios::binary);
                ink.write(data,size_t(w)*h*4);
                inkReadback->Unmap(0,nullptr);
            }
        }
    }
    // Converts post-composite DLSS-G outputs (fgGen[0..totalGen-1] + fgCompTex) from bottom-up Linear HDR
    // into top-down display-ready RGBA8 burst slots in ONE command list + ONE GPU sync.
    // Pass bank < 0 and totalGen == 0 to finalize fgCompTex directly to screen (e.g. on FG reset frame).
    void finalizeFrameGenBurst(RtxEngine& e,const RtxInteropFrame& frame,int bank,uint32_t totalGen,int time){
        if(!fgCompTex)return;
        if(bank<0)flushBurst();
        const uint32_t count=(bank>=0)?(totalGen+1u):1u;
        check(fgFinAlloc->Reset());
        check(fgFinCmd->Reset(fgFinAlloc.Get(),finalizePso.Get()));
        ID3D12DescriptorHeap* heaps[]={finalizeHeap.Get()};
        fgFinCmd->SetDescriptorHeaps(1,heaps);
        fgFinCmd->SetComputeRootSignature(finalizeRoot.Get());
        auto stride=dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        D3D12_SHADER_RESOURCE_VIEW_DESC lutSrv{};
        lutSrv.Format=DXGI_FORMAT_R32G32B32A32_FLOAT;
        lutSrv.ViewDimension=D3D12_SRV_DIMENSION_BUFFER;
        lutSrv.Shader4ComponentMapping=D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        lutSrv.Buffer.NumElements=viewLutCap;
        const bool ppTonemapped=!shading||(params[0]>=0.5f&&params[9]>=0.5f&&params[10]>=0.5f);
        const UINT finFlags=(acescg?1u:0u)|(ppTonemapped?2u:0u);
        const float grainAmt=(shading&&params[0]>=0.5f&&params[34]>0.0f)?params[34]:0.0f;
        const float grainSz=std::max(params[35],0.5f);
        auto tr=[&](ID3D12Resource* r,D3D12_RESOURCE_STATES from,D3D12_RESOURCE_STATES to){
            D3D12_RESOURCE_BARRIER b{};
            b.Transition={r,D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,from,to};
            fgFinCmd->ResourceBarrier(1,&b);
        };
        for(uint32_t s=0u;s<count;++s){
            ID3D12Resource* srcTex=fgCompTex.Get();
            if(bank>=0&&s<totalGen&&s<kRtxFgMaxGenFrames&&s<frame.fgGenCount&&frame.fgGen[s].ntHandle){
                const auto& tex=frame.fgGen[s];
                if(!fgInput[s]||fgGen[s]!=tex.generation){
                    fgInput[s].Reset();
                    check(dev->OpenSharedHandle(tex.ntHandle,IID_PPV_ARGS(&fgInput[s])));
                    fgGen[s]=tex.generation;
                }
                srcTex=fgInput[s].Get();
            }
            ID3D12Resource* dstTex=(bank>=0)?burstBanks[bank].tex[s].Get():target.Get();
            auto cpu=finalizeHeap->GetCPUDescriptorHandleForHeapStart();
            cpu.ptr+=size_t(s)*3u*stride;
            dev->CreateUnorderedAccessView(dstTex,nullptr,nullptr,cpu);
            cpu.ptr+=stride;
            dev->CreateShaderResourceView(srcTex,nullptr,cpu);
            cpu.ptr+=stride;
            dev->CreateShaderResourceView(viewLutBuf.Get(),&lutSrv,cpu);
            tr(srcTex,D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            tr(dstTex,D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
            auto gpu=finalizeHeap->GetGPUDescriptorHandleForHeapStart();
            gpu.ptr+=size_t(s)*3u*stride;
            fgFinCmd->SetComputeRootDescriptorTable(0,gpu);
            struct FinConsts{UINT flags;float grainAmt;float grainSize;float seed;} fc{finFlags,grainAmt,grainSz,float(time*8+int(s))};
            fgFinCmd->SetComputeRoot32BitConstants(1,4,&fc,0);
            fgFinCmd->Dispatch((w+7)/8,(h+7)/8,1);
            tr(srcTex,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_COMMON);
            tr(dstTex,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_COMMON);
        }
        check(fgFinCmd->Close());
        ID3D12CommandList* list[]={fgFinCmd.Get()};
        queue->ExecuteCommandLists(1,list);
        e.waitInteropDx12Done();
        if(bank<0){
            presentTextureSync(target.Get());
        }
    }
};
}
