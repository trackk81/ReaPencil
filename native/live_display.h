#pragma once
#include "gpu_ink.h"
namespace live {
struct Display {
    LiveInk gpuInk;
    ID3D12CommandQueue* queue;
    ComPtr<ID3D12Device> dev;
    ComPtr<IDXGISwapChain3> swap;
    ComPtr<ID3D12CommandAllocator> alloc;
    ComPtr<ID3D12GraphicsCommandList> cmd;
    ComPtr<ID3D12RootSignature> root;
    ComPtr<ID3D12DescriptorHeap> heap;
    ComPtr<ID3D12PipelineState> pso;
    ComPtr<ID3D12Resource> target,input[3],focused;
    uint64_t gen[3]={};
    bool lines=false, beforeFx=true;
    ComPtr<ID3D12Resource> pencil,imager;
    void setImager(const Imager& values){
        void* data=nullptr;
        check(imager->Map(0,nullptr,&data));
        std::memcpy(data,&values,sizeof(values));
        imager->Unmap(0,nullptr);
    }
    float params[48]={};
    UINT w,h;
    bool acescg=false;
    Display(HWND hwnd,RtxEngine& e,UINT width,UINT height):w(width),h(height){
        queue=(ID3D12CommandQueue*)e.viewerQueue();
        check(queue->GetDevice(IID_PPV_ARGS(&dev)));
        gpuInk.init(dev.Get(),w,h);
        ComPtr<IDXGIFactory4> factory;
        check(CreateDXGIFactory1(IID_PPV_ARGS(&factory)));
        DXGI_SWAP_CHAIN_DESC1 desc{};
        desc.Width=w;desc.Height=h;desc.Format=DXGI_FORMAT_R8G8B8A8_UNORM;
        desc.SampleDesc.Count=1;desc.BufferCount=2;desc.BufferUsage=DXGI_USAGE_RENDER_TARGET_OUTPUT;
        desc.SwapEffect=DXGI_SWAP_EFFECT_FLIP_DISCARD;
        ComPtr<IDXGISwapChain1> sc;
        check(factory->CreateSwapChainForHwnd(queue,hwnd,&desc,nullptr,nullptr,&sc));
        check(sc.As(&swap));
        factory->MakeWindowAssociation(hwnd,DXGI_MWA_NO_ALT_ENTER);
        check(dev->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT,IID_PPV_ARGS(&alloc)));
        check(dev->CreateCommandList(0,D3D12_COMMAND_LIST_TYPE_DIRECT,alloc.Get(),nullptr,IID_PPV_ARGS(&cmd)));
        check(cmd->Close());
        D3D12_DESCRIPTOR_HEAP_DESC hd={D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV,10,D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE,0};
        check(dev->CreateDescriptorHeap(&hd,IID_PPV_ARGS(&heap)));
        D3D12_DESCRIPTOR_RANGE ranges[]={{D3D12_DESCRIPTOR_RANGE_TYPE_UAV,1,0,0,0},{D3D12_DESCRIPTOR_RANGE_TYPE_SRV,3,0,0,1},{D3D12_DESCRIPTOR_RANGE_TYPE_SRV,1,4,0,4}};
        D3D12_ROOT_PARAMETER p[3]{};
        p[0].ParameterType=D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;p[0].DescriptorTable={3,ranges};
        p[1].ParameterType=D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;p[1].Constants={0,0,60};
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
            }
            #define P(i) data[(i)/4][(i)%4]
            #define RGB(i) float3(P(i),P((i)+1),P((i)+2))
            float3 composite(float3 c,float2 uv){
                uint w,h;dst.GetDimensions(w,h);
                uint2 p=min(uint2(saturate(uv)*float2(w,h)),uint2(w-1,h-1));
                uint packed=pencil.Load(4*((h-1-p.y)*w+p.x));
                float4 layer=float4(packed&255,(packed>>8)&255,(packed>>16)&255,packed>>24)/255.;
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
                int taps=20;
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
            float3 process(float2 uv,float2 pixel){
                float3 c=sampleScene(uv);
                if(P(0)<.5)return c;
                float2 d=uv*2-1;
                if(P(32)>0){
                    float2 shift=d*dot(d,d)*pixel*P(32);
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
                if(P(25)>.5){
                    d.x/=lerp(max(pixel.x/pixel.y,.1),1,saturate(P(28)));
                    c=lerp(c,RGB(29),P(26)*smoothstep(1.35-max(P(27),.05)*1.15,1.35,length(d)));
                }
                if(P(34)>0){
                    float2 cell=floor(uv/pixel/max(P(35),.5))+float2(seed,seed*1.37);
                    float weight=clamp(1-dot(c,float3(.2126,.7152,.0722))*.5,.2,1.);
                    float noise=frac(sin(dot(cell,float2(12.9898,78.233)))*43758.5453)-.5;
                    c=max(0,c+noise*P(34)*.5*weight);
                }
                return c;
            }
            [numthreads(8,8,1)] void main(uint3 id:SV_DispatchThreadID){
                uint w,h,x,y;dst.GetDimensions(w,h);
                if(id.x>=w||id.y>=h)return;
                float2 uv=(float2(id.x,h-1-id.y)+0.5)/float2(w,h);
                if(flags&0x10000000){
                    dst[id.xy]=float4(lens((float2(id.xy)+.5)/float2(w,h),1./float2(w,h)),1);
                    return;
                }
                float3 c=process(uv,1.0/float2(w,h));
                if((flags&12)==4)c=composite(c,uv);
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
        location.ptr+=4*dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        dev->CreateShaderResourceView(imager.Get(),&srv,location);
        location.ptr+=5*dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        dev->CreateShaderResourceView(imager.Get(),&srv,location);
        D3D12_COMPUTE_PIPELINE_STATE_DESC pd{};
        pd.pRootSignature=root.Get();pd.CS={blob->GetBufferPointer(),blob->GetBufferSize()};
        check(dev->CreateComputePipelineState(&pd,IID_PPV_ARGS(&pso)));
        D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
        D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_TEXTURE2D,0,w,h,1,1,desc.Format,{1,0},D3D12_TEXTURE_LAYOUT_UNKNOWN,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
        check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&target)));
        dev->CreateUnorderedAccessView(target.Get(),nullptr,nullptr,heap->GetCPUDescriptorHandleForHeapStart());
    }
    void transition(ID3D12Resource* r,D3D12_RESOURCE_STATES from,D3D12_RESOURCE_STATES to){
        D3D12_RESOURCE_BARRIER b{};
        b.Transition={r,D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES,from,to};
        cmd->ResourceBarrier(1,&b);
    }
    void present(RtxEngine& e,const RtxInteropFrame& frame,const RtxFrameParams& camera,int time,Path layer,Path capture={}){
        bool hasInk=false;
        if(lines&&!layer.empty()){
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
        params[46]=camera.dofFocusDist;
        params[47]=(frame.depth.ntHandle&&params[46]>0)?camera.dofApertureRadius:0.f;
        const bool useDepth=frame.depth.ntHandle&&((params[0]&&params[36])||params[47]>0);
        if(!useDepth)params[36]=0;
        auto cpu=heap->GetCPUDescriptorHandleForHeapStart();
        for(int i=0;i<3;++i){
            cpu.ptr+=dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
            const auto& tex=i==2?frame.depth:i?frame.volFog:frame.color;
            if((i==1&&!frame.hasVolFog)||(i==2&&!useDepth)){dev->CreateShaderResourceView(input[0].Get(),nullptr,cpu);continue;}
            if(!input[i]||gen[i]!=tex.generation){
                input[i].Reset();
                check(dev->OpenSharedHandle(tex.ntHandle,IID_PPV_ARGS(&input[i])));
                gen[i]=tex.generation;
            }
            dev->CreateShaderResourceView(input[i].Get(),nullptr,cpu);
            transition(input[i].Get(),D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        }
        const bool blur=params[47]>0;
        auto stride=dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        if(blur){
            auto slot=heap->GetCPUDescriptorHandleForHeapStart();
            slot.ptr+=5*stride;
            if(!focused){
                auto rd=target->GetDesc();
                rd.Format=DXGI_FORMAT_R16G16B16A16_FLOAT;
                D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_DEFAULT};
                check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&focused)));
                dev->CreateUnorderedAccessView(target.Get(),nullptr,nullptr,slot);
                slot.ptr+=stride;
                dev->CreateShaderResourceView(focused.Get(),nullptr,slot);
                slot.ptr+=stride;
                dev->CreateShaderResourceView(focused.Get(),nullptr,slot);
            }
            slot=heap->GetCPUDescriptorHandleForHeapStart();
            slot.ptr+=8*stride;
            dev->CreateShaderResourceView(input[2].Get(),nullptr,slot);
        }
        dev->CreateUnorderedAccessView(blur?focused.Get():target.Get(),nullptr,nullptr,heap->GetCPUDescriptorHandleForHeapStart());
        const bool preview=lines&&!hasInk&&gpuInk.draw(cmd.Get(),e,camera);
        cmd->SetPipelineState(pso.Get());
        ID3D12DescriptorHeap* heaps[]={heap.Get()};
        cmd->SetDescriptorHeaps(1,heaps);
        cmd->SetComputeRootSignature(root.Get());
        cmd->SetComputeRootDescriptorTable(0,heap->GetGPUDescriptorHandleForHeapStart());
        cmd->SetComputeRootShaderResourceView(2,(preview?gpuInk.rgba.Get():pencil.Get())->GetGPUVirtualAddress());
        UINT flags=UINT(frame.hasVolFog)|(acescg?2u:0u)|((hasInk||preview)?4u:0u)|(beforeFx?8u:0u);
        flags|=(camera.dofBlades&63u)<<4;
        flags|=UINT(std::clamp(camera.dofCurvature,0.f,1.f)*255.f)<<10;
        flags|=UINT((std::log2(std::clamp(camera.dofAspectRatio,.1f,10.f))/6.643857f+.5f)*1023.f+.5f)<<18;
        cmd->SetComputeRoot32BitConstant(1,flags|(blur?0x10000000u:0u),0);
        float lens[]={camera.camNear,camera.camFar,float(time)};
        float view[]={camera.camPos[0],camera.camPos[1],camera.camPos[2],std::tan(camera.camFovY*.5f),
                      camera.camRight[1],camera.camUp[1],camera.camFwd[1],camera.dofRotationRad};
        cmd->SetComputeRoot32BitConstants(1,3,lens,1);
        cmd->SetComputeRoot32BitConstants(1,48,params,4);
        cmd->SetComputeRoot32BitConstants(1,8,view,52);
        cmd->Dispatch((w+7)/8,(h+7)/8,1);
        if(blur){
            // Sharpen, chromatic aberration and bloom must all sample the
            // same focused HDR image, never the sharp original RGB channels.
            transition(focused.Get(),D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            auto gpu=heap->GetGPUDescriptorHandleForHeapStart();
            gpu.ptr+=5*stride;
            cmd->SetComputeRootDescriptorTable(0,gpu);
            cmd->SetComputeRoot32BitConstant(1,flags|0x20000000u,0);
            cmd->Dispatch((w+7)/8,(h+7)/8,1);
            transition(focused.Get(),D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        }
        if(useDepth)transition(input[2].Get(),D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_COMMON);
        for(int i=0;i<=int(frame.hasVolFog);++i)
            transition(input[i].Get(),D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_COMMON);
        ComPtr<ID3D12Resource> back;
        if(swap)check(swap->GetBuffer(swap->GetCurrentBackBufferIndex(),IID_PPV_ARGS(&back)));
        transition(target.Get(),D3D12_RESOURCE_STATE_UNORDERED_ACCESS,D3D12_RESOURCE_STATE_COPY_SOURCE);
        if(back)transition(back.Get(),D3D12_RESOURCE_STATE_PRESENT,D3D12_RESOURCE_STATE_COPY_DEST);
        if(back)cmd->CopyResource(back.Get(),target.Get());
        if(!capture.empty()){
            auto src=target->GetDesc();UINT64 bytes=0;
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
            D3D12_TEXTURE_COPY_LOCATION from={target.Get(),D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX};
            D3D12_TEXTURE_COPY_LOCATION to={readback.Get(),D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT};
            to.PlacedFootprint=footprint;
            cmd->CopyTextureRegion(&to,0,0,0,&from,nullptr);
        }
        if(back)transition(back.Get(),D3D12_RESOURCE_STATE_COPY_DEST,D3D12_RESOURCE_STATE_PRESENT);
        transition(target.Get(),D3D12_RESOURCE_STATE_COPY_SOURCE,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        check(cmd->Close());
        ID3D12CommandList* list[]={cmd.Get()};
        queue->ExecuteCommandLists(1,list);
        if(swap)check(swap->Present(0,0));
        e.waitInteropDx12Done();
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
};
}
