#pragma once
// ReaPencil Live Viewer — Pure Video-Player-Style GPU Post-Process Optical-Flow Frame Interpolation
// Runs 100% decoupled on presentQueue across ALL GPUs with zero render-thread overhead.
// Included by live_display.h after importing D3D12 types and live_outline.h.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <vector>

namespace live {

struct LivePostFg {
    static constexpr UINT kLevels = 5u;       // L0=1/2, L1=1/4, L2=1/8, L3=1/16, L4=1/32
    static constexpr UINT kDescPerStep = 8u;  // u0, u1, t0, t1, t2, t3, t4, t5
    static constexpr UINT kMaxSteps = 44u;    // 33 for computeFlow (+2nd L0 smooth) + 3 for warp

    ComPtr<ID3D12RootSignature> root;
    ComPtr<ID3D12PipelineState> pso;
    ComPtr<ID3D12DescriptorHeap> heap;
    UINT descStride = 0;

    ComPtr<ID3D12Resource> pyr[2][kLevels];     // RGBA16F: (Luma, Edge, Cb, Cr)
    ComPtr<ID3D12Resource> flowFwd[kLevels];    // RG16F: A -> B (in level texels)
    ComPtr<ID3D12Resource> flowBwd[kLevels];    // RG16F: B -> A (in level texels)
    ComPtr<ID3D12Resource> flowTmp[kLevels];    // RG16F: raw/intermediate flow
    ComPtr<ID3D12Resource> interpTex;           // RGBA8_UNORM: full-res warped frame
    ComPtr<ID3D12Resource> cutStatsBuf;         // RWStructuredBuffer<uint> [2]
    ComPtr<ID3D12Resource> midFlowBuf;          // RWStructuredBuffer<uint> [lvlW[0] * lvlH[0]]
    ComPtr<ID3D12Resource> dummyStatsUav;       // dummy UAV bound when auxBuf isn't written
    ComPtr<ID3D12Resource> dummyStatsSrv;       // dummy SRV bound when cutStats/midFlow are UAV

    UINT fullW = 0, fullH = 0;
    UINT lvlW[kLevels] = {};
    UINT lvlH[kLevels] = {};
    UINT midFlowElems = 1;
    int pyrIdxA = 0;
    int pyrIdxB = 1;
    bool ready = false;
    UINT descCursor = 0;

    struct Params {
        uint32_t stage;
        uint32_t dstW;
        uint32_t dstH;
        uint32_t srcW;
        uint32_t srcH;
        uint32_t flags;
        float alpha;
        float cutThreshold;
    };

    void init(ID3D12Device* device, UINT w, UINT h, Path shader = {}) {
        wchar_t exe[32768];
        GetModuleFileNameW(nullptr, exe, 32768);
        if (shader.empty()) {
            const Path exeDir = Path(exe).parent_path();
            const Path cands[] = {
                exeDir.parent_path().parent_path() / "scripts/reatoon/shaders/live_post_fg.dxil",
                exeDir / "shaders/live_post_fg.dxil",
                exeDir / "live_post_fg.dxil",
            };
            for (const auto& c : cands) {
                if (std::filesystem::exists(c)) {
                    shader = c;
                    break;
                }
            }
        }
        std::ifstream input(shader, std::ios::binary);
        std::vector<char> code((std::istreambuf_iterator<char>(input)), std::istreambuf_iterator<char>());
        if (code.empty()) {
            ready = false;
            return;
        }

        D3D12_DESCRIPTOR_RANGE ranges[2]{};
        ranges[0] = { D3D12_DESCRIPTOR_RANGE_TYPE_UAV, 2, 0, 0, 0 }; // u0, u1
        ranges[1] = { D3D12_DESCRIPTOR_RANGE_TYPE_SRV, 6, 0, 0, 2 }; // t0..t5

        D3D12_ROOT_PARAMETER rparams[2]{};
        rparams[0].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
        rparams[0].DescriptorTable = { 2, ranges };
        rparams[1].ParameterType = D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
        rparams[1].Constants = { 0, 0, 8 };

        D3D12_STATIC_SAMPLER_DESC samp{};
        samp.Filter = D3D12_FILTER_MIN_MAG_MIP_LINEAR;
        samp.AddressU = D3D12_TEXTURE_ADDRESS_MODE_CLAMP;
        samp.AddressV = D3D12_TEXTURE_ADDRESS_MODE_CLAMP;
        samp.AddressW = D3D12_TEXTURE_ADDRESS_MODE_CLAMP;
        samp.ShaderRegister = 0;
        samp.RegisterSpace = 0;
        samp.ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

        D3D12_ROOT_SIGNATURE_DESC rs{};
        rs.NumParameters = 2;
        rs.pParameters = rparams;
        rs.NumStaticSamplers = 1;
        rs.pStaticSamplers = &samp;

        ComPtr<ID3DBlob> blob, err;
        check(D3D12SerializeRootSignature(&rs, D3D_ROOT_SIGNATURE_VERSION_1, &blob, &err));
        check(device->CreateRootSignature(0, blob->GetBufferPointer(), blob->GetBufferSize(), IID_PPV_ARGS(&root)));

        D3D12_COMPUTE_PIPELINE_STATE_DESC pd{};
        pd.pRootSignature = root.Get();
        pd.CS = { code.data(), code.size() };
        check(device->CreateComputePipelineState(&pd, IID_PPV_ARGS(&pso)));

        D3D12_DESCRIPTOR_HEAP_DESC hd{};
        hd.Type = D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV;
        hd.NumDescriptors = kMaxSteps * kDescPerStep;
        hd.Flags = D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE;
        check(device->CreateDescriptorHeap(&hd, IID_PPV_ARGS(&heap)));
        descStride = device->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);

        auto makeBuf = [&](ComPtr<ID3D12Resource>& dst, UINT64 bytes, D3D12_RESOURCE_STATES st) {
            D3D12_HEAP_PROPERTIES hp{ D3D12_HEAP_TYPE_DEFAULT };
            D3D12_RESOURCE_DESC rd{};
            rd.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
            rd.Width = std::max<UINT64>(bytes, 16ull);
            rd.Height = 1;
            rd.DepthOrArraySize = 1;
            rd.MipLevels = 1;
            rd.SampleDesc = { 1, 0 };
            rd.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
            rd.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
            check(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &rd, st, nullptr, IID_PPV_ARGS(&dst)));
        };
        makeBuf(cutStatsBuf, 16, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        makeBuf(dummyStatsUav, 16, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        makeBuf(dummyStatsSrv, 16, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

        ensureSize(device, std::max(w, 64u), std::max(h, 64u));
        ready = true;
    }

    void ensureSize(ID3D12Device* device, UINT w, UINT h) {
        if (!device || (interpTex && fullW == w && fullH == h)) return;
        fullW = w;
        fullH = h;
        interpTex.Reset();
        midFlowBuf.Reset();
        for (UINT l = 0; l < kLevels; ++l) {
            pyr[0][l].Reset();
            pyr[1][l].Reset();
            flowFwd[l].Reset();
            flowBwd[l].Reset();
            flowTmp[l].Reset();
        }
        auto makeTex = [&](ComPtr<ID3D12Resource>& dst, UINT tw, UINT th, DXGI_FORMAT fmt, D3D12_RESOURCE_STATES st) {
            D3D12_HEAP_PROPERTIES hp{ D3D12_HEAP_TYPE_DEFAULT };
            D3D12_RESOURCE_DESC rd{};
            rd.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
            rd.Width = std::max(tw, 1u);
            rd.Height = std::max(th, 1u);
            rd.DepthOrArraySize = 1;
            rd.MipLevels = 1;
            rd.Format = fmt;
            rd.SampleDesc = { 1, 0 };
            rd.Layout = D3D12_TEXTURE_LAYOUT_UNKNOWN;
            rd.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
            check(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &rd, st, nullptr, IID_PPV_ARGS(&dst)));
        };
        makeTex(interpTex, w, h, DXGI_FORMAT_R8G8B8A8_UNORM, D3D12_RESOURCE_STATE_COMMON);
        UINT cw = std::max(1u, (w + 1u) / 2u);
        UINT ch = std::max(1u, (h + 1u) / 2u);
        for (UINT l = 0; l < kLevels; ++l) {
            lvlW[l] = cw;
            lvlH[l] = ch;
            makeTex(pyr[0][l], cw, ch, DXGI_FORMAT_R16G16B16A16_FLOAT, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            makeTex(pyr[1][l], cw, ch, DXGI_FORMAT_R16G16B16A16_FLOAT, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            makeTex(flowFwd[l], cw, ch, DXGI_FORMAT_R16G16_FLOAT, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            makeTex(flowBwd[l], cw, ch, DXGI_FORMAT_R16G16_FLOAT, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            makeTex(flowTmp[l], cw, ch, DXGI_FORMAT_R16G16_FLOAT, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            cw = std::max(1u, (cw + 1u) / 2u);
            ch = std::max(1u, (ch + 1u) / 2u);
        }
        midFlowElems = std::max(1u, lvlW[0] * lvlH[0]);
        {
            D3D12_HEAP_PROPERTIES hp{ D3D12_HEAP_TYPE_DEFAULT };
            D3D12_RESOURCE_DESC rd{};
            rd.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
            rd.Width = UINT64(midFlowElems) * sizeof(uint32_t);
            rd.Height = 1;
            rd.DepthOrArraySize = 1;
            rd.MipLevels = 1;
            rd.SampleDesc = { 1, 0 };
            rd.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
            rd.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
            check(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &rd,
                D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, nullptr, IID_PPV_ARGS(&midFlowBuf)));
        }
        pyrIdxA = 0;
        pyrIdxB = 1;
    }

    static void barrier(ID3D12GraphicsCommandList* cl, ID3D12Resource* r, D3D12_RESOURCE_STATES from, D3D12_RESOURCE_STATES to) {
        D3D12_RESOURCE_BARRIER b{};
        b.Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
        b.Transition = { r, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, from, to };
        cl->ResourceBarrier(1, &b);
    }

    static void uavBarrier(ID3D12GraphicsCommandList* cl, ID3D12Resource* r) {
        D3D12_RESOURCE_BARRIER b{};
        b.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
        b.UAV.pResource = r;
        cl->ResourceBarrier(1, &b);
    }

    void bindAndDispatch(
        ID3D12Device* device,
        ID3D12GraphicsCommandList* cl,
        UINT stepSlot,
        ID3D12Resource* u0Tex,
        ID3D12Resource* u1Buf,
        UINT u1Elems,
        ID3D12Resource* t0Tex,
        ID3D12Resource* t1Tex,
        ID3D12Resource* t2Tex,
        ID3D12Resource* t3Tex,
        ID3D12Resource* t4Stats,
        ID3D12Resource* t5MidFlow,
        UINT t5Elems,
        const Params& p,
        UINT groupsX,
        UINT groupsY
    ) {
        auto cpu = heap->GetCPUDescriptorHandleForHeapStart();
        cpu.ptr += size_t(stepSlot) * kDescPerStep * descStride;

        ID3D12Resource* fallbackTex = pyr[0][kLevels - 1].Get();
        device->CreateUnorderedAccessView(u0Tex ? u0Tex : flowTmp[kLevels - 1].Get(), nullptr, nullptr, cpu);
        cpu.ptr += descStride;

        D3D12_UNORDERED_ACCESS_VIEW_DESC uavBuf{};
        uavBuf.Format = DXGI_FORMAT_UNKNOWN;
        uavBuf.ViewDimension = D3D12_UAV_DIMENSION_BUFFER;
        uavBuf.Buffer.NumElements = std::max(u1Elems, 1u);
        uavBuf.Buffer.StructureByteStride = 4;
        device->CreateUnorderedAccessView(u1Buf, nullptr, &uavBuf, cpu);
        cpu.ptr += descStride;

        ID3D12Resource* srvs[4] = {
            t0Tex ? t0Tex : fallbackTex,
            t1Tex ? t1Tex : fallbackTex,
            t2Tex ? t2Tex : fallbackTex,
            t3Tex ? t3Tex : fallbackTex
        };
        for (int i = 0; i < 4; ++i) {
            device->CreateShaderResourceView(srvs[i], nullptr, cpu);
            cpu.ptr += descStride;
        }

        D3D12_SHADER_RESOURCE_VIEW_DESC srvBuf{};
        srvBuf.Format = DXGI_FORMAT_UNKNOWN;
        srvBuf.ViewDimension = D3D12_SRV_DIMENSION_BUFFER;
        srvBuf.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvBuf.Buffer.NumElements = 2;
        srvBuf.Buffer.StructureByteStride = 4;
        device->CreateShaderResourceView(t4Stats, &srvBuf, cpu);
        cpu.ptr += descStride;

        D3D12_SHADER_RESOURCE_VIEW_DESC srvMid{};
        srvMid.Format = DXGI_FORMAT_UNKNOWN;
        srvMid.ViewDimension = D3D12_SRV_DIMENSION_BUFFER;
        srvMid.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvMid.Buffer.NumElements = std::max(t5Elems, 1u);
        srvMid.Buffer.StructureByteStride = 4;
        device->CreateShaderResourceView(t5MidFlow, &srvMid, cpu);

        auto gpu = heap->GetGPUDescriptorHandleForHeapStart();
        gpu.ptr += size_t(stepSlot) * kDescPerStep * descStride;
        cl->SetComputeRootDescriptorTable(0, gpu);
        cl->SetComputeRoot32BitConstants(1, 8, &p, 0);
        cl->Dispatch(groupsX, groupsY, 1);
    }

    void buildPyramid(ID3D12Device* device, ID3D12GraphicsCommandList* cl, ID3D12Resource* srcFrameSrv, int slot) {
        barrier(cl, pyr[slot][0].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        Params p0{ 0u, lvlW[0], lvlH[0], fullW, fullH, 0u, 0.0f, 0.22f };
        bindAndDispatch(device, cl, descCursor++,
                        pyr[slot][0].Get(), dummyStatsUav.Get(), 2u,
                        srcFrameSrv, nullptr, nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                        p0, (lvlW[0] + 7u) / 8u, (lvlH[0] + 7u) / 8u);
        barrier(cl, pyr[slot][0].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

        for (UINT l = 1; l < kLevels; ++l) {
            barrier(cl, pyr[slot][l].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
            Params pl{ 1u, lvlW[l], lvlH[l], lvlW[l - 1], lvlH[l - 1], 0u, 0.0f, 0.22f };
            bindAndDispatch(device, cl, descCursor++,
                            pyr[slot][l].Get(), dummyStatsUav.Get(), 2u,
                            pyr[slot][l - 1].Get(), nullptr, nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                            pl, (lvlW[l] + 7u) / 8u, (lvlH[l] + 7u) / 8u);
            barrier(cl, pyr[slot][l].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        }
    }

    void computeFlow(ID3D12Device* device, ID3D12GraphicsCommandList* cl,
                     ID3D12Resource* frameA, ID3D12Resource* frameB, bool rebuildPyrA) {
        if (!ready || !frameA || !frameB) return;
        descCursor = 0;

        ID3D12DescriptorHeap* heaps[] = { heap.Get() };
        cl->SetPipelineState(pso.Get());
        cl->SetDescriptorHeaps(1, heaps);
        cl->SetComputeRootSignature(root.Get());

        if (rebuildPyrA) {
            barrier(cl, frameA, D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            buildPyramid(device, cl, frameA, pyrIdxA);
            barrier(cl, frameA, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COMMON);
        }
        barrier(cl, frameB, D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        buildPyramid(device, cl, frameB, pyrIdxB);
        barrier(cl, frameB, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COMMON);

        barrier(cl, cutStatsBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        barrier(cl, flowTmp[kLevels - 1].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        Params pClr{ 5u, 1u, 1u, 1u, 1u, 0u, 0.0f, 0.22f };
        bindAndDispatch(device, cl, descCursor++,
                        flowTmp[kLevels - 1].Get(), cutStatsBuf.Get(), 2u,
                        nullptr, nullptr, nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                        pClr, 1u, 1u);
        uavBarrier(cl, cutStatsBuf.Get());
        barrier(cl, flowTmp[kLevels - 1].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

        for (int li = int(kLevels) - 1; li >= 0; --li) {
            const UINT l = UINT(li);
            const bool hasCoarse = (l + 1u < kLevels);
            const UINT cw = hasCoarse ? lvlW[l + 1u] : lvlW[l];
            const UINT ch = hasCoarse ? lvlH[l + 1u] : lvlH[l];
            const UINT gx = (lvlW[l] + 7u) / 8u;
            const UINT gy = (lvlH[l] + 7u) / 8u;

            // Forward (A -> B)
            const uint32_t fwdFlags = (hasCoarse ? 2u : 1u);
            ID3D12Resource* statsUav = (!hasCoarse) ? cutStatsBuf.Get() : dummyStatsUav.Get();
            barrier(cl, flowTmp[l].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
            Params pFwd{ 2u, lvlW[l], lvlH[l], cw, ch, fwdFlags, 0.0f, 0.22f };
            bindAndDispatch(device, cl, descCursor++,
                            flowTmp[l].Get(), statsUav, 2u,
                            pyr[pyrIdxA][l].Get(), pyr[pyrIdxB][l].Get(),
                            hasCoarse ? flowFwd[l + 1u].Get() : nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                            pFwd, gx, gy);
            barrier(cl, flowTmp[l].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

            barrier(cl, flowFwd[l].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
            Params pFwdSm{ 3u, lvlW[l], lvlH[l], lvlW[l], lvlH[l], 0u, 0.0f, 0.22f };
            bindAndDispatch(device, cl, descCursor++,
                            flowFwd[l].Get(), dummyStatsUav.Get(), 2u,
                            flowTmp[l].Get(), pyr[pyrIdxA][l].Get(), nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                            pFwdSm, gx, gy);
            barrier(cl, flowFwd[l].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

            // Second outlier-kill smoothing pass at L0 eliminates any remaining 2-pixel clusters in flat sky!
            if (l == 0u) {
                barrier(cl, flowTmp[0].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
                bindAndDispatch(device, cl, descCursor++,
                                flowTmp[0].Get(), dummyStatsUav.Get(), 2u,
                                flowFwd[0].Get(), pyr[pyrIdxA][0].Get(), nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                                pFwdSm, gx, gy);
                barrier(cl, flowTmp[0].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

                barrier(cl, flowFwd[0].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
                bindAndDispatch(device, cl, descCursor++,
                                flowFwd[0].Get(), dummyStatsUav.Get(), 2u,
                                flowTmp[0].Get(), pyr[pyrIdxA][0].Get(), nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                                pFwdSm, gx, gy);
                barrier(cl, flowFwd[0].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            }

            // Backward (B -> A)
            const uint32_t bwdFlags = hasCoarse ? 2u : 0u;
            barrier(cl, flowTmp[l].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
            Params pBwd{ 2u, lvlW[l], lvlH[l], cw, ch, bwdFlags, 0.0f, 0.22f };
            bindAndDispatch(device, cl, descCursor++,
                            flowTmp[l].Get(), dummyStatsUav.Get(), 2u,
                            pyr[pyrIdxB][l].Get(), pyr[pyrIdxA][l].Get(),
                            hasCoarse ? flowBwd[l + 1u].Get() : nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                            pBwd, gx, gy);
            barrier(cl, flowTmp[l].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

            barrier(cl, flowBwd[l].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
            Params pBwdSm{ 3u, lvlW[l], lvlH[l], lvlW[l], lvlH[l], 0u, 0.0f, 0.22f };
            bindAndDispatch(device, cl, descCursor++,
                            flowBwd[l].Get(), dummyStatsUav.Get(), 2u,
                            flowTmp[l].Get(), pyr[pyrIdxB][l].Get(), nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                            pBwdSm, gx, gy);
            barrier(cl, flowBwd[l].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

            if (l == 0u) {
                barrier(cl, flowTmp[0].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
                bindAndDispatch(device, cl, descCursor++,
                                flowTmp[0].Get(), dummyStatsUav.Get(), 2u,
                                flowBwd[0].Get(), pyr[pyrIdxB][0].Get(), nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                                pBwdSm, gx, gy);
                barrier(cl, flowTmp[0].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

                barrier(cl, flowBwd[0].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
                bindAndDispatch(device, cl, descCursor++,
                                flowBwd[0].Get(), dummyStatsUav.Get(), 2u,
                                flowTmp[0].Get(), pyr[pyrIdxB][0].Get(), nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                                pBwdSm, gx, gy);
                barrier(cl, flowBwd[0].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            }
        }

        barrier(cl, cutStatsBuf.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
    }

    void warp(ID3D12Device* device, ID3D12GraphicsCommandList* cl,
              ID3D12Resource* frameA, ID3D12Resource* frameB,
              float alpha, ID3D12Resource* backBuffer = nullptr, float cutThreshold = 0.22f) {
        if (!ready || !frameA || !frameB) return;

        const float clampedAlpha = std::clamp(alpha, 0.0f, 1.0f);
        ID3D12DescriptorHeap* heaps[] = { heap.Get() };
        cl->SetPipelineState(pso.Get());
        cl->SetDescriptorHeaps(1, heaps);
        cl->SetComputeRootSignature(root.Get());

        const UINT gx0 = (lvlW[0] + 7u) / 8u;
        const UINT gy0 = (lvlH[0] + 7u) / 8u;
        barrier(cl, midFlowBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        barrier(cl, flowTmp[kLevels - 1].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        Params pClrMid{ 6u, lvlW[0], lvlH[0], lvlW[0], lvlH[0], 0u, clampedAlpha, cutThreshold };
        bindAndDispatch(device, cl, kMaxSteps - 3u,
                        flowTmp[kLevels - 1].Get(), midFlowBuf.Get(), midFlowElems,
                        nullptr, nullptr, nullptr, nullptr, dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                        pClrMid, gx0, gy0);
        uavBarrier(cl, midFlowBuf.Get());

        Params pSplat{ 7u, lvlW[0], lvlH[0], lvlW[0], lvlH[0], 0u, clampedAlpha, cutThreshold };
        bindAndDispatch(device, cl, kMaxSteps - 2u,
                        flowTmp[kLevels - 1].Get(), midFlowBuf.Get(), midFlowElems,
                        flowFwd[0].Get(), flowBwd[0].Get(), pyr[pyrIdxA][0].Get(), pyr[pyrIdxB][0].Get(),
                        dummyStatsSrv.Get(), dummyStatsSrv.Get(), 2u,
                        pSplat, gx0, gy0);

        D3D12_RESOURCE_BARRIER preWarp[5]{};
        preWarp[0].Transition = { midFlowBuf.Get(), D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE };
        preWarp[1].Transition = { flowTmp[kLevels - 1].Get(), D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE };
        preWarp[2].Transition = { frameA, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE };
        preWarp[3].Transition = { frameB, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE };
        preWarp[4].Transition = { interpTex.Get(), D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_UNORDERED_ACCESS };
        cl->ResourceBarrier(5, preWarp);

        Params pw{ 4u, fullW, fullH, lvlW[0], lvlH[0], 0u, clampedAlpha, cutThreshold };
        bindAndDispatch(device, cl, kMaxSteps - 1u,
                        interpTex.Get(), dummyStatsUav.Get(), 2u,
                        frameA, frameB, flowFwd[0].Get(), flowBwd[0].Get(), cutStatsBuf.Get(), midFlowBuf.Get(), midFlowElems,
                        pw, (fullW + 7u) / 8u, (fullH + 7u) / 8u);

        if (backBuffer) {
            D3D12_RESOURCE_BARRIER midB[4]{};
            midB[0].Transition = { frameA, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COMMON };
            midB[1].Transition = { frameB, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COMMON };
            midB[2].Transition = { interpTex.Get(), D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE };
            midB[3].Transition = { backBuffer, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_PRESENT, D3D12_RESOURCE_STATE_COPY_DEST };
            cl->ResourceBarrier(4, midB);

            cl->CopyResource(backBuffer, interpTex.Get());

            D3D12_RESOURCE_BARRIER outB[2]{};
            outB[0].Transition = { interpTex.Get(), D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_COMMON };
            outB[1].Transition = { backBuffer, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_PRESENT };
            cl->ResourceBarrier(2, outB);
        } else {
            D3D12_RESOURCE_BARRIER outB[3]{};
            outB[0].Transition = { frameA, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COMMON };
            outB[1].Transition = { frameB, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COMMON };
            outB[2].Transition = { interpTex.Get(), D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COMMON };
            cl->ResourceBarrier(3, outB);
        }
    }

    void swapPyramids() {
        std::swap(pyrIdxA, pyrIdxB);
    }
};

} // namespace live
