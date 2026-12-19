#pragma once
// Included by live_display.h after importing D3D12 types and live_ink.h.
#include <algorithm>
#include <cmath>
#include <cstring>
#include <fstream>
#include <vector>

struct LiveOutline {
    struct SetSpec {
        bool enabled = true;
        int scope = 0;
        float width = 1.45f;
        float offset = 2.0f;
        float opacity = 0.92f;
        float spacing = 2.8f;
        float wobble = 1.2f;
        float breaks = 0.28f;
        int passes = 2;
        int seed = 17;
        int boil = 0;
        float color[3] = { 0.012f, 0.009f, 0.021f };
        bool distanceScale = false;
        float refDistance = 10.0f;
        bool hasTargets = false;
        bool isDrawable() const {
            return enabled && width > 1e-4f && opacity > 1e-4f && (scope != 0 || hasTargets);
        }
    };

    ComPtr<ID3D12RootSignature> root;
    ComPtr<ID3D12PipelineState> pso;
    ComPtr<ID3D12Resource> objMasks;
    ComPtr<ID3D12Resource> hitBuf;
    ComPtr<ID3D12Resource> jfaBuf[2];
    ComPtr<ID3D12Resource> accumBuf;
    UINT bufW = 0, bufH = 0;
    bool ready = false;
    bool masterEnabled = false;
    std::vector<SetSpec> sets;

    bool hasActiveSets() const {
        if (!ready || !masterEnabled) return false;
        for (const auto& s : sets) {
            if (s.isDrawable()) return true;
        }
        return false;
    }

    void init(ID3D12Device* device, UINT w, UINT h, Path shader = {}) {
        wchar_t exe[32768];
        GetModuleFileNameW(nullptr, exe, 32768);
        if (shader.empty()) {
            shader = Path(exe).parent_path().parent_path().parent_path() / "scripts/reatoon/shaders/live_outline.dxil";
        }
        std::ifstream input(shader, std::ios::binary);
        std::vector<char> code((std::istreambuf_iterator<char>(input)), std::istreambuf_iterator<char>());
        if (code.empty()) {
            ready = false;
            return;
        }
        D3D12_ROOT_PARAMETER params[10]{};
        params[0].ParameterType = D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
        params[0].Constants = { 0, 0, 44 };
        for (UINT i = 0; i < 6; ++i) {
            params[1 + i].ParameterType = D3D12_ROOT_PARAMETER_TYPE_SRV;
            params[1 + i].Descriptor = { i, 0 };
        }
        for (UINT i = 0; i < 3; ++i) {
            params[7 + i].ParameterType = D3D12_ROOT_PARAMETER_TYPE_UAV;
            params[7 + i].Descriptor = { i, 0 };
        }
        D3D12_ROOT_SIGNATURE_DESC rs = { 10, params };
        ComPtr<ID3DBlob> blob, err;
        check(D3D12SerializeRootSignature(&rs, D3D_ROOT_SIGNATURE_VERSION_1, &blob, &err));
        check(device->CreateRootSignature(0, blob->GetBufferPointer(), blob->GetBufferSize(), IID_PPV_ARGS(&root)));
        D3D12_COMPUTE_PIPELINE_STATE_DESC pd{};
        pd.pRootSignature = root.Get();
        pd.CS = { code.data(), code.size() };
        check(device->CreateComputePipelineState(&pd, IID_PPV_ARGS(&pso)));

        D3D12_HEAP_PROPERTIES upHp = { D3D12_HEAP_TYPE_UPLOAD };
        D3D12_RESOURCE_DESC maskRd = {
            D3D12_RESOURCE_DIMENSION_BUFFER, 0, 65536ull * sizeof(uint32_t), 1, 1, 1,
            DXGI_FORMAT_UNKNOWN, { 1, 0 }, D3D12_TEXTURE_LAYOUT_ROW_MAJOR, D3D12_RESOURCE_FLAG_NONE
        };
        check(device->CreateCommittedResource(&upHp, D3D12_HEAP_FLAG_NONE, &maskRd,
            D3D12_RESOURCE_STATE_GENERIC_READ, nullptr, IID_PPV_ARGS(&objMasks)));
        void* ptr = nullptr;
        check(objMasks->Map(0, nullptr, &ptr));
        std::memset(ptr, 0, 65536ull * sizeof(uint32_t));
        objMasks->Unmap(0, nullptr);

        ensureSize(device, std::max(w, 1u), std::max(h, 1u));
        ready = true;
    }

    void ensureSize(ID3D12Device* device, UINT w, UINT h) {
        if (hitBuf && bufW == w && bufH == h) return;
        hitBuf.Reset();
        jfaBuf[0].Reset();
        jfaBuf[1].Reset();
        accumBuf.Reset();
        bufW = w;
        bufH = h;
        const UINT64 pixels = UINT64(w) * UINT64(h);
        auto makeDefault = [&](ComPtr<ID3D12Resource>& dst, UINT64 bytes, D3D12_RESOURCE_STATES initState) {
            D3D12_HEAP_PROPERTIES hp = { D3D12_HEAP_TYPE_DEFAULT };
            D3D12_RESOURCE_DESC rd = {
                D3D12_RESOURCE_DIMENSION_BUFFER, 0, std::max<UINT64>(bytes, 16ull), 1, 1, 1,
                DXGI_FORMAT_UNKNOWN, { 1, 0 }, D3D12_TEXTURE_LAYOUT_ROW_MAJOR,
                D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS
            };
            check(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &rd, initState, nullptr, IID_PPV_ARGS(&dst)));
        };
        makeDefault(hitBuf, pixels * 8ull, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        makeDefault(jfaBuf[0], pixels * 16ull, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        makeDefault(jfaBuf[1], pixels * 16ull, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        makeDefault(accumBuf, pixels * 16ull, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
    }

    bool load(const Path& file) {
        if (!ready) return false;
        std::ifstream in(file, std::ios::binary);
        if (!in) return false;
        uint32_t hdr[2] = {};
        if (!in.read(reinterpret_cast<char*>(hdr), sizeof(hdr))) return false;
        const bool enabled = (hdr[0] != 0u);
        const uint32_t count = std::min<uint32_t>(hdr[1], 32u);
        std::vector<SetSpec> nextSets;
        nextSets.reserve(count);
        for (uint32_t i = 0; i < count; ++i) {
            float p[16] = {};
            if (!in.read(reinterpret_cast<char*>(p), sizeof(p))) return false;
            SetSpec s;
            s.enabled = (p[0] > 0.5f);
            s.scope = (p[1] > 0.5f) ? 1 : 0;
            s.width = std::clamp(p[2], 0.0f, 12.0f);
            s.offset = std::clamp(p[3], 0.0f, 32.0f);
            s.opacity = std::clamp(p[4], 0.0f, 1.0f);
            s.spacing = std::clamp(p[5], 0.0f, 12.0f);
            s.wobble = std::clamp(p[6], 0.0f, 12.0f);
            s.breaks = std::clamp(p[7], 0.0f, 1.0f);
            s.passes = std::clamp(int(std::round(p[8])), 1, 5);
            s.seed = std::clamp(int(std::round(p[9])), 0, 999);
            s.boil = std::clamp(int(std::round(p[10])), 0, 3);
            s.color[0] = std::clamp(p[11], 0.0f, 4.0f);
            s.color[1] = std::clamp(p[12], 0.0f, 4.0f);
            s.color[2] = std::clamp(p[13], 0.0f, 4.0f);
            s.distanceScale = (p[14] > 0.5f);
            s.refDistance = std::clamp(p[15], 0.5f, 10000.0f);
            nextSets.push_back(s);
        }
        uint32_t entryCount = 0;
        if (!in.read(reinterpret_cast<char*>(&entryCount), 4)) return false;
        if (entryCount > 65536u) return false;
        std::vector<uint32_t> masks(65536u, 0u);
        uint32_t usedBits = 0u;
        for (uint32_t i = 0; i < entryCount; ++i) {
            uint32_t pair[2] = {};
            if (!in.read(reinterpret_cast<char*>(pair), sizeof(pair))) return false;
            if (pair[0] < 65536u) {
                masks[pair[0]] |= pair[1];
                usedBits |= pair[1];
            }
        }
        for (uint32_t i = 0; i < count; ++i) {
            nextSets[i].hasTargets = ((usedBits & (1u << i)) != 0u);
        }
        void* dst = nullptr;
        check(objMasks->Map(0, nullptr, &dst));
        std::memcpy(dst, masks.data(), masks.size() * sizeof(uint32_t));
        objMasks->Unmap(0, nullptr);
        masterEnabled = enabled;
        sets = std::move(nextSets);
        return true;
    }

    bool draw(ID3D12GraphicsCommandList* list, ID3D12Device* device, RtxEngine& engine,
              const RtxFrameParams& camera, UINT w, UINT h, int frameNum) {
        if (!hasActiveSets() || w == 0 || h == 0) return false;
        uint64_t geom[5] = {};
        if (!engine.viewerGeometry(geom)) return false;
        ensureSize(device, w, h);

        auto barrierTrans = [&](ID3D12Resource* r, D3D12_RESOURCE_STATES before, D3D12_RESOURCE_STATES after) {
            D3D12_RESOURCE_BARRIER b{};
            b.Transition = { r, 0, before, after };
            list->ResourceBarrier(1, &b);
        };
        auto barrierUav = [&]() {
            D3D12_RESOURCE_BARRIER b{};
            b.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
            b.UAV.pResource = nullptr;
            list->ResourceBarrier(1, &b);
        };

        const UINT gx = (w + 7u) / 8u;
        const UINT gy = (h + 7u) / 8u;
        const float orthoW = camera.camIsOrtho
            ? (2.0f / std::max(std::abs(camera.projMatrix[0]), 1e-5f))
            : 0.0f;

        struct OutlineCB {
            float invVP[16];
            float eye[3];
            float farPlane;
            float camFwd[3];
            float orthoWidth;
            uint32_t width;
            uint32_t height;
            uint32_t stage;
            uint32_t stepOrBit;
            uint32_t scope;
            uint32_t passes;
            uint32_t seedEff;
            uint32_t depthOcclude;
            float olWidth;
            float olOffset;
            float olOpacity;
            float olSpacing;
            float olWobble;
            float olBreaks;
            float olReach;
            float olDistScaleOn;
            float olRefDist;
            float olColor[3];
        };
        static_assert(sizeof(OutlineCB) == 44 * 4);

        OutlineCB cb{};
        std::memcpy(cb.invVP, camera.invViewProjRel, sizeof(cb.invVP));
        std::memcpy(cb.eye, camera.camWorldOrigin, sizeof(cb.eye));
        cb.farPlane = camera.camFar;
        std::memcpy(cb.camFwd, camera.camFwd, sizeof(cb.camFwd));
        cb.orthoWidth = orthoW;
        cb.width = w;
        cb.height = h;

        list->SetComputeRootSignature(root.Get());
        list->SetPipelineState(pso.Get());
        list->SetComputeRootShaderResourceView(1, geom[0]);
        list->SetComputeRootShaderResourceView(2, geom[1]);
        list->SetComputeRootShaderResourceView(3, geom[2]);
        list->SetComputeRootShaderResourceView(4, objMasks->GetGPUVirtualAddress());
        list->SetComputeRootUnorderedAccessView(7, hitBuf->GetGPUVirtualAddress());
        list->SetComputeRootUnorderedAccessView(9, accumBuf->GetGPUVirtualAddress());

        // Clear accumBuf (NON_PIXEL_SHADER_RESOURCE -> UAV)
        barrierTrans(accumBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        cb.stage = 4u;
        list->SetComputeRootShaderResourceView(5, jfaBuf[0]->GetGPUVirtualAddress());
        list->SetComputeRootShaderResourceView(6, jfaBuf[1]->GetGPUVirtualAddress());
        list->SetComputeRootUnorderedAccessView(8, jfaBuf[0]->GetGPUVirtualAddress());
        list->SetComputeRoot32BitConstants(0, 44, &cb, 0);
        list->Dispatch(gx, gy, 1);

        // Stage 0: Primary RayQuery -> hitBuf (already in UAV state)
        cb.stage = 0u;
        list->SetComputeRoot32BitConstants(0, 44, &cb, 0);
        list->Dispatch(gx, gy, 1);
        barrierTrans(hitBuf.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        list->SetComputeRootShaderResourceView(6, hitBuf->GetGPUVirtualAddress());

        // Loop over enabled Outline Sets bottom-to-top (Set 0 has top-most draw priority in open sky)
        for (int si = int(sets.size()) - 1; si >= 0; --si) {
            const SetSpec& os = sets[size_t(si)];
            if (!os.isDrawable()) continue;

            const float maxScale = os.distanceScale ? 3.0f : 1.0f;
            const float effMaxW = os.distanceScale
                ? std::max(os.width * maxScale, std::min(os.width, 0.70f))
                : os.width;
            int setReach = 3 + int(std::ceil(
                os.offset * maxScale + effMaxW * 1.5f +
                os.spacing * maxScale * float(os.passes - 1) +
                os.wobble * maxScale * 1.8f
            ));
            setReach = std::clamp(setReach, 4, 128);

            const int boilHold = std::clamp(os.boil, 0, 3);
            const int boilStep = (boilHold > 0) ? int(std::floor(double(frameNum - 1) / double(boilHold))) : 0;
            const uint32_t effSeed = uint32_t(std::max(0, os.seed + boilStep * 1033));

            cb.scope = uint32_t(os.scope);
            cb.passes = uint32_t(os.passes);
            cb.seedEff = effSeed;
            cb.depthOcclude = (os.scope == 0) ? 1u : 0u;
            cb.olWidth = os.width;
            cb.olOffset = os.offset;
            cb.olOpacity = os.opacity;
            cb.olSpacing = os.spacing;
            cb.olWobble = os.wobble;
            cb.olBreaks = os.breaks;
            cb.olReach = float(setReach);
            cb.olDistScaleOn = os.distanceScale ? 1.0f : 0.0f;
            cb.olRefDist = os.refDistance;
            cb.olColor[0] = os.color[0];
            cb.olColor[1] = os.color[1];
            cb.olColor[2] = os.color[2];

            // Stage 1: SeedInit -> jfaBuf[0]
            barrierTrans(jfaBuf[0].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
            cb.stage = 1u;
            cb.stepOrBit = (1u << uint32_t(si));
            list->SetComputeRootShaderResourceView(5, jfaBuf[1]->GetGPUVirtualAddress());
            list->SetComputeRootUnorderedAccessView(8, jfaBuf[0]->GetGPUVirtualAddress());
            list->SetComputeRoot32BitConstants(0, 44, &cb, 0);
            list->Dispatch(gx, gy, 1);
            barrierTrans(jfaBuf[0].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);

            // Stage 2: JFA ping-pong + 1-px refinement
            int maxStep = 1;
            while (maxStep * 2 <= setReach && maxStep < 64) maxStep *= 2;
            int srcIdx = 0;
            cb.stage = 2u;
            auto runJfa = [&](int step) {
                const int dstIdx = 1 - srcIdx;
                barrierTrans(jfaBuf[dstIdx].Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
                cb.stepOrBit = uint32_t(step);
                list->SetComputeRootShaderResourceView(5, jfaBuf[srcIdx]->GetGPUVirtualAddress());
                list->SetComputeRootUnorderedAccessView(8, jfaBuf[dstIdx]->GetGPUVirtualAddress());
                list->SetComputeRoot32BitConstants(0, 44, &cb, 0);
                list->Dispatch(gx, gy, 1);
                barrierTrans(jfaBuf[dstIdx].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
                srcIdx = dstIdx;
            };
            for (int step = maxStep; step >= 1; step /= 2) runJfa(step);
            runJfa(1);

            // Stage 3: Composite into accumBuf
            cb.stage = 3u;
            list->SetComputeRootShaderResourceView(5, jfaBuf[srcIdx]->GetGPUVirtualAddress());
            list->SetComputeRootUnorderedAccessView(8, jfaBuf[1 - srcIdx]->GetGPUVirtualAddress());
            list->SetComputeRoot32BitConstants(0, 44, &cb, 0);
            list->Dispatch(gx, gy, 1);
            barrierUav();
        }

        // Restore hitBuf to UAV and accumBuf to SRV for Display::pso
        barrierTrans(hitBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        barrierTrans(accumBuf.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        return true;
    }
};
